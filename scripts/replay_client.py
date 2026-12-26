"""性能受け入れ試験（イシュー#17 / plan.md §9 受け入れ基準）。

録音済みの授業音声（既定45分）を実時間でリプレイする先生クライアントと、
擬似生徒10接続（英語5・中国語5）を実エンジン構成のサーバーに対して走らせ、
発話終了→caption の遅延分布・サーバー常駐メモリ推移・クラッシュ/切断復元失敗を
計測し、PRD の N-01/N-05/N-08 に照らして合否判定する。1コマンドで実行できる。

合否判定に加えて、ベースライン計測（#24）用の観測値も残す:
first caption latency / サーバーのCPU使用率 / `audio_queue_seconds`（ASR滞留の実時間）。
これらは合否には使わない（基準が無いので「今どうなっているか」の記録）。

    python scripts/replay_client.py                    # 既定エンジンで45分試験。予備があれば不合格時に再判定
    python scripts/replay_client.py --minutes 2        # 短縮（スモーク用）
    python scripts/replay_client.py --audio rec.wav    # 実録音（16kHz mono WAV）をリプレイ
    python scripts/replay_client.py --engine nllb      # エンジン固定
    python scripts/replay_client.py --no-config-update # 合格構成をconfig.yamlへ反映しない

音源を --audio で与えない場合は tests/fixtures/ja/*.wav を無音を挟んでループ合成する
（速度・安定性の計測用。実授業の認識精度検証は実地検証#19）。レポートは docs/accept/。
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import contextlib
import datetime
import hashlib
import json
import os
import random
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(os.path.abspath(Path(__file__).parent.parent))


def _replay_real_directory_chain(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    components = [Path(absolute.parts[0])]
    for part in absolute.parts[1:]:
        components.append(components[-1] / part)

    def snapshot() -> tuple[tuple[str, int, int], ...] | None:
        result: list[tuple[str, int, int]] = []
        try:
            for component in components:
                state = component.lstat()
                if (
                    not stat.S_ISDIR(state.st_mode)
                    or stat.S_ISLNK(state.st_mode)
                    or bool(
                        getattr(state, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    )
                    or bool(
                        getattr(os.path, "isjunction", lambda _path: False)(
                            component
                        )
                    )
                ):
                    return None
                result.append((str(component), state.st_dev, state.st_ino))
        except OSError:
            return None
        return tuple(result)

    before = snapshot()
    return before is not None and snapshot() == before


def _replay_venv_site_packages() -> Path:
    venv_root = Path(os.path.abspath(sys.executable)).parent.parent
    candidates = (
        venv_root / "Lib" / "site-packages",
        venv_root
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages",
    )
    existing = [path for path in candidates if path.is_dir()]
    if len(existing) != 1 or not (venv_root / "pyvenv.cfg").is_file():
        raise RuntimeError("replay requires one auditable virtualenv site-packages")
    site_packages = Path(os.path.abspath(existing[0]))
    if not _replay_real_directory_chain(site_packages):
        raise RuntimeError(
            "replay site-packages and its ancestors must be real directories"
        )
    return site_packages


def _replay_isolated_base_paths() -> tuple[Path, ...]:
    base = Path(os.path.abspath(sys.base_prefix))
    if os.name != "nt":
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        return (
            base / "lib" / f"{version.replace('.', '')}.zip",
            base / "lib" / version,
            base / "lib" / version / "lib-dynload",
        )
    return (
        base / f"python{sys.version_info.major}{sys.version_info.minor}.zip",
        base / "DLLs",
        base / "Lib",
        base,
    )


def _replay_bootstrap_isolated_process() -> bool:
    qualified_flags = bool(
        sys.flags.isolated
        and sys.flags.no_site
        and sys.flags.ignore_environment
        and sys.flags.safe_path
        and sys.dont_write_bytecode
    )
    if __name__ == "__main__" and not qualified_flags:
        with tempfile.TemporaryDirectory(
            prefix="linguabridge-replay-qualified-pycache-"
        ) as directory:
            environment = {
                key: value
                for key, value in os.environ.items()
                if not key.upper().startswith("PYTHON")
            }
            command = [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-X",
                f"pycache_prefix={Path(os.path.abspath(directory))}",
                str(Path(os.path.abspath(__file__))),
                *sys.argv[1:],
            ]
            raise SystemExit(subprocess.call(command, env=environment))
    if not qualified_flags:
        return False
    site_packages = _replay_venv_site_packages()
    if not _replay_real_directory_chain(ROOT):
        raise RuntimeError("replay root and its ancestors must be real directories")
    if (site_packages / "scripts").exists() or (site_packages / "server").exists():
        raise RuntimeError("site-packages shadows a repository package")
    base_paths = tuple(str(path) for path in _replay_isolated_base_paths())
    expected = (*base_paths, str(site_packages), str(ROOT))
    if tuple(sys.path) == base_paths:
        sys.path.extend((str(site_packages), str(ROOT)))
    return tuple(sys.path) == expected


_QUALIFIED_BOOTSTRAP = _replay_bootstrap_isolated_process()
_REPLAY_PREIMPORT_MODULE_NAMES = frozenset(sys.modules)
_REPLAY_CRITICAL_PREFIXES = (
    "numpy",
    "psutil",
    "scripts.acceptance",
    "scripts.text_metrics",
    "server.ws_protocol",
    "websockets",
)
_PRELOADED_REPLAY_CRITICAL_MODULES = frozenset(
    name
    for name in _REPLAY_PREIMPORT_MODULE_NAMES
    if any(
        name == prefix or name.startswith(prefix + ".")
        for prefix in _REPLAY_CRITICAL_PREFIXES
    )
)
if __name__ == "__main__" and "scripts" in _REPLAY_PREIMPORT_MODULE_NAMES:
    _PRELOADED_REPLAY_CRITICAL_MODULES |= {"scripts"}

import scripts.performance_evidence as performance_evidence_module  # noqa: E402


def _safe_replay_cache_prefix(value: object) -> Path | None:
    return performance_evidence_module._safe_empty_cache_prefix(value)


_IMPORT_PYCACHE_DIRECTORY: tempfile.TemporaryDirectory[str] | None = None
_IMPORT_PYCACHE_ROOT = (
    _safe_replay_cache_prefix(sys.pycache_prefix)
    if sys.dont_write_bytecode
    else None
)
if _IMPORT_PYCACHE_ROOT is None:
    _IMPORT_PYCACHE_DIRECTORY = tempfile.TemporaryDirectory(
        prefix="linguabridge-replay-import-pycache-"
    )
    _IMPORT_PYCACHE_ROOT = _safe_replay_cache_prefix(
        _IMPORT_PYCACHE_DIRECTORY.name
    )
    if _IMPORT_PYCACHE_ROOT is None:
        raise RuntimeError("replay import pycache prefix is not a fresh real directory")
    sys.pycache_prefix = str(_IMPORT_PYCACHE_ROOT)
sys.dont_write_bytecode = True

import numpy as np  # noqa: E402
import psutil  # type: ignore[import-untyped]  # noqa: E402
import websockets  # noqa: E402
import yaml  # noqa: E402

_monotonic = time.monotonic

import scripts.acceptance as acceptance_module  # noqa: E402
import scripts.text_metrics as text_metrics_module  # noqa: E402
import server.config as server_config_module  # noqa: E402
from scripts.acceptance import (  # noqa: E402
    DRIFT_WINDOW_S,
    DroppedAudio,
    restore_gaps,
    LatencyDrift,
    ResourceTrend,
    Verdict,
    judge,
    latency_drift,
    latency_stats,
    memory_trend,
    resource_trend,
)
from scripts.performance_evidence import (  # noqa: E402
    SOAK_CONFIG_INPUT,
    begin_performance_run,
    capture_imported_module_state,
    complete_performance_run,
    ensure_new_performance_run,
    fresh_python_child_environment,
    isolated_python_module_command,
    nllb_fallback_available,
    recheck_imported_module_state,
    recheck_performance_run_state,
    require_qualified_producer_bootstrap,
)
from server.config import AppConfig, ServerConfig, load_config  # noqa: E402
from server.ws_protocol import (  # noqa: E402
    AsrFinal,
    Caption,
    ErrorMsg,
    InferenceStatus,
    Joined,
    JoinRejected,
    ProtocolError,
    ServerMessage,
    SessionStateMsg,
    Stats,
    TurnPartial,
    parse_server_message,
)

_PRODUCER_MODULE_STATE = capture_imported_module_state(
    sys.modules["scripts"],
    sys.modules[__name__],
    acceptance_module,
    performance_evidence_module,
    text_metrics_module,
    server_config_module,
    sys.modules["server.ws_protocol"],
    np,
    psutil,
    websockets,
    yaml,
)


def _assert_producer_modules_current() -> None:
    """Reject a run made by imported code that no longer matches disk."""

    if not _QUALIFIED_BOOTSTRAP or _PRELOADED_REPLAY_CRITICAL_MODULES:
        raise performance_evidence_module.PerformanceEvidenceError(
            "replay evidence requires a fresh -I -S interpreter with no "
            "preloaded runtime modules"
        )
    require_qualified_producer_bootstrap()
    recheck_imported_module_state(_PRODUCER_MODULE_STATE)

FIXTURE_DIR = ROOT / "tests" / "fixtures" / "ja"
# #22 の拡張音源（話速×3・文中の間・言い淀み・雑音SNR 20/10dB・無発話の雑音のみ）。
# 長時間試験ではこちらを使う: 同じ10文をループするより、実授業に近い揺れで
# VAD・区切り・幻覚フィルタを踏み続けられる
EXT_INDEX = ROOT / "tests" / "fixtures" / "ja_ext" / "index.json"
SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100ms @16kHz PCM16
GAP_S = 1.5  # 合成音源で発話間に挟む無音（VADの発話終了を誘発）
RSS_INTERVAL_S = 2.0
ACCEPT_PORT = 8100  # 別プロジェクトが使う8000を避ける


def percentile(values: list[float], pct: float) -> float:
    """パーセンタイル。scripts/acceptance.py の latency_stats と同じ数え方に揃える。"""
    ordered = sorted(values)
    idx = min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1)))
    return ordered[idx]


# ---- 音源 ----


def read_wav_16k_mono(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        if w.getframerate() != SAMPLE_RATE or w.getnchannels() != 1:
            sys.exit(f"{path.name}: 16kHz mono ではない（{w.getframerate()}Hz/{w.getnchannels()}ch）")
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def corpus_clips(corpus: str) -> list[Path]:
    """ループ合成に使う wav の一覧。

    `ja` は #17 以来の既定（10文）。`ja_ext` は #22 の拡張コーパスで、
    `index.json` の並び順を守る（カテゴリが混ざる順序そのものが揺れの一部）。
    """
    if corpus == "ja":
        return sorted(FIXTURE_DIR.glob("*.wav"))
    if not EXT_INDEX.exists():
        sys.exit(f"拡張コーパスが無い: {EXT_INDEX}。scripts/build_fixture_corpus.py を実行のこと")
    index = json.loads(EXT_INDEX.read_text(encoding="utf-8"))
    return [ROOT / clip["path"] for clip in index["clips"]]


def build_stream(minutes: float, audio_path: str | None, corpus: str = "ja") -> np.ndarray:
    if audio_path:
        path = Path(audio_path)
        return read_wav_16k_mono(path if path.is_absolute() else ROOT / path)
    fixtures = corpus_clips(corpus)
    if not fixtures:
        sys.exit(f"fixture が無い: {FIXTURE_DIR}。scripts/make_fixture_audio.ps1 を実行のこと")
    gap = np.zeros(int(SAMPLE_RATE * GAP_S), dtype=np.int16)
    target = int(minutes * 60 * SAMPLE_RATE)
    parts: list[np.ndarray] = []
    total = 0
    i = 0
    while total < target:
        utt = read_wav_16k_mono(fixtures[i % len(fixtures)])
        parts.extend((utt, gap))
        total += utt.size + gap.size
        i += 1
    return np.concatenate(parts)[:target]


# ---- 計測状態 ----


@dataclass
class Results:
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    measurement_started: asyncio.Event = field(default_factory=asyncio.Event)
    measurement_done: asyncio.Event = field(default_factory=asyncio.Event)
    captions: dict[tuple[int, str], int] = field(default_factory=dict)  # (seq,lang)->delay_ms
    untranslated_by_lang: Counter[str] = field(default_factory=Counter)  # 生徒の未訳受信件数
    # 遅延ドリフト（#32）用の (配信開始から発話確定までの経過秒, delay_ms)。
    # 受信時刻を使うと、終盤のバックログほど drain 扱いで消えるため確定時刻へ戻す。
    lat_samples: list[tuple[float, int]] = field(default_factory=list)
    rss_mb: list[float] = field(default_factory=list)
    cpu_percent: list[float] = field(default_factory=list)  # プロセスツリー合計（1コア=100%）
    # リソースリーク（#32）。スレッド・ハンドルはプロセスツリーから、
    # asyncio タスク数はサーバー自身の stats から取る（外からは見えない）
    threads: list[float] = field(default_factory=list)
    handles: list[float] = field(default_factory=list)
    tasks: list[float] = field(default_factory=list)
    resource_samples: list[dict[str, float | None]] = field(default_factory=list)
    # 先生が受けた過負荷通知の内訳（code -> 件数）。クールダウンで間引かれるので
    # 「起きたか」は分かるが「何件起きたか」はサーバーの計数器の側で見る
    notices: dict[str, int] = field(default_factory=dict)
    # 切断注入（#35）。再接続の差分復元が効いているかは**生徒ごとに**
    # 「自分の言語で配信された seq を全部持っているか」でしか見えない
    student_seqs: dict[str, set[int]] = field(default_factory=dict)  # sid -> 受け取った seq
    student_langs: dict[str, str] = field(default_factory=dict)  # sid -> 言語
    # サーバーが配信した seq の真値。先生の asr_final から取る（生徒側の集合だと
    # 「全員が取りこぼした seq」を配信されなかったものと区別できない）
    published_seqs: set[int] = field(default_factory=set)
    live_ws: dict[str, Any] = field(default_factory=dict)  # sid -> 生きている接続
    injected_pending: set[str] = field(default_factory=set)  # 注入で閉じた直後の生徒
    injected_disconnects: int = 0
    injected_by_student: dict[str, int] = field(default_factory=dict)
    injection_close_failures: int = 0
    injection_events: list[dict] = field(default_factory=list)
    pending_injections: dict[str, dict] = field(default_factory=dict)
    restored_by_student: dict[str, int] = field(default_factory=dict)
    injected_at: dict[str, float] = field(default_factory=dict)  # sid -> 注入時刻
    restore_times: list[float] = field(default_factory=list)  # 注入→復帰までの秒数
    stats_samples: list[dict] = field(default_factory=list)  # 先生が受けた stats メッセージ
    session_ended: bool = False
    repreparing: bool = False
    stats_confirm_end: bool = False
    audio_started_at: float | None = None  # 先生が音声送信を始めた時刻（monotonic）
    measurement_seconds: float = 0.0  # 音声送出開始→end送信。drainは含めない
    audio_bytes_planned: int = 0
    audio_bytes_sent: int = 0
    measurement_students: int = 0
    measurement_langs: dict[str, int] = field(default_factory=dict)
    first_caption_at: float | None = None  # 最初の caption が生徒に届いた時刻
    disconnects: int = 0
    reconnect_failures: int = 0
    # partial 字幕（#29）。turn_id -> その turn で受けた partial の ja（revision 順）
    partials: dict[int, list[str]] = field(default_factory=dict)
    first_partial_at: float | None = None  # 最初の turn.partial を受けた時刻
    first_final_at: float | None = None  # 最初の asr_final を受けた時刻
    finals: dict[int, str] = field(default_factory=dict)  # turn_id -> 確定した ja
    # turn_id -> 最初の partial / 確定 を受けた時刻。差が「先生が何秒早く読めたか」
    partial_at: dict[int, float] = field(default_factory=dict)
    final_at: dict[int, float] = field(default_factory=dict)
    crashes: int = 0
    ran_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)

    @property
    def first_caption_s(self) -> float | None:
        """配信開始→最初の字幕。最初の発話が終わるまでの待ち時間を含む（#24）。

        delay_ms（発話終了→送出）と違い「話し始めてから画面に何か出るまで」を表す。
        生徒の体感の入り口なので、partial字幕（#29）の before 値として残す。
        """
        if self.audio_started_at is None or self.first_caption_at is None:
            return None
        return self.first_caption_at - self.audio_started_at

    @property
    def first_partial_s(self) -> float | None:
        """配信開始→最初の partial（#29）。first_caption_s と背中合わせで読む。"""
        if self.audio_started_at is None or self.first_partial_at is None:
            return None
        return self.first_partial_at - self.audio_started_at

    @property
    def first_final_s(self) -> float | None:
        """配信開始→先生の最初の確定文字起こし（#29）。

        **partial の比較対象はこれ**。生徒の first_caption_s は翻訳と配信を含むので、
        先生画面の先出し量をこれと比べると効果を過大に見積もる。
        """
        if self.audio_started_at is None or self.first_final_at is None:
            return None
        return self.first_final_at - self.audio_started_at

    def partial_summary(self) -> dict:
        """partial の実効値（#29 の判定材料）。

        - revisions_per_turn: 1 turn あたり何回先出しできたか
        - mismatch_rate: 最後の partial と確定 ja の文字距離（読み直しの量）
        - preceded_rate: 確定した turn のうち partial が先行した割合
        """
        revisions = [len(v) for v in self.partials.values()]
        paired = [
            (self.partials[tid][-1], ja)
            for tid, ja in self.finals.items()
            if self.partials.get(tid)
        ]
        # 参照＝確定した ja、仮説＝最後の partial。短い turn が過大評価されないよう
        # クリップ単位の平均ではなく編集距離の総和で取る（#22 の text_metrics の作法）
        counts = [
            text_metrics_module.cer_counts(final, last) for last, final in paired
        ]
        mismatch_rate = text_metrics_module.corpus_rate(counts)
        exact = sum(1 for c in counts if c.distance == 0)
        # 先生が何秒早く読めたか。**turn ごとに**取る（最初の1発話だけでは音源の
        # 出だしの長さに引きずられる）
        leads = [
            self.final_at[tid] - self.partial_at[tid]
            for tid in self.final_at
            if tid in self.partial_at
        ]
        return {
            "turns": len(self.finals),
            "turns_with_partial": len(paired),
            "preceded_rate": (len(paired) / len(self.finals)) if self.finals else None,
            "partials": sum(revisions),
            "revisions_per_turn": (statistics.mean(revisions) if revisions else None),
            "revisions_max": max(revisions) if revisions else None,
            "mismatch_rate": mismatch_rate,
            "exact_match_rate": (exact / len(counts)) if counts else None,
            "first_partial_s": self.first_partial_s,
            "first_final_s": self.first_final_s,
            # partial が確定より何秒早く出たか（turn ごと）。partial の価値そのもの
            "lead_median_s": (round(statistics.median(leads), 3) if leads else None),
            "lead_max_s": (round(max(leads), 3) if leads else None),
            "lead_min_s": (round(min(leads), 3) if leads else None),
        }

    @property
    def stats_after_audio(self) -> bool:
        last_at = self.stats_samples[-1]["at_s"] if self.stats_samples else None
        return last_at is not None and last_at >= self.measurement_seconds

    def dropped_audio(self) -> DroppedAudio:
        """一度観測した音声破棄は、後の累計値がリセットされても残す。"""
        return DroppedAudio(
            segments=max((s["asr_dropped_segments"] for s in self.stats_samples), default=0),
            seconds=max((s["asr_dropped_seconds"] for s in self.stats_samples), default=0.0),
            frames_rejected=max((s["audio_frames_rejected"] for s in self.stats_samples), default=0),
        )

    def record_student_caption(
        self, sid: str, msg: Caption, history_head: int, history_seen: set[int],
    ) -> bool:
        """生徒が受け取った発話と、遅延を測れるライブ翻訳を分ける。"""
        if msg.lang != self.student_langs[sid]:
            self.errors.append(f"生徒 {sid} の字幕言語が不一致 (seq={msg.seq})")
            return False
        if msg.seq < 1 or msg.delay_ms < 0 or not msg.text.strip():
            self.errors.append(f"生徒 {sid} に不正な字幕 (seq={msg.seq})")
            return False
        received = self.student_seqs[sid]
        replayed = msg.seq <= history_head and msg.delay_ms == 0
        if msg.untranslated or (not replayed and msg.seq not in received):
            self.record_caption(msg.model_dump())
        if msg.seq in received and (not replayed or msg.seq in history_seen):
            self.errors.append(f"生徒 {sid} に字幕を重複配信 (seq={msg.seq})")
            return False
        if msg.seq <= history_head:
            history_seen.add(msg.seq)
        received.add(msg.seq)
        return True

    def record_caption(self, msg: dict) -> None:
        if msg.get("untranslated"):
            lang = msg["lang"]
            self.untranslated_by_lang[lang] += 1
            if self.untranslated_by_lang[lang] == 1:
                self.errors.append(f"未訳の字幕を受信 ({lang})")
            return
        key = (msg["seq"], msg["lang"])
        if key in self.captions:
            return  # 同じ言語の生徒数で遅延分布が偏らないようにする。
        received_at = time.monotonic()
        if self.first_caption_at is None:
            self.first_caption_at = received_at
        if self.audio_started_at is not None:
            received_elapsed = received_at - self.audio_started_at
            # 受信時刻からサーバー側の処理時間を引いて音声の確定時刻を推定し、
            # 観測区間内なら終盤のバックログとして最後の窓へ残す。
            closed_elapsed = max(0.0, received_elapsed - msg["delay_ms"] / 1000)
            self.lat_samples.append((closed_elapsed, msg["delay_ms"]))
        self.captions[key] = msg["delay_ms"]


# ---- クライアント ----


def ws_url(port: int) -> str:
    return f"ws://127.0.0.1:{port}/ws"


# ローカル負荷試験ではクライアント側のキープアライブpingを無効化する。
# 実エンジンの重い翻訳推論が一時的にサーバーのイベントループを占有すると
# ping応答が遅れて誤切断になり得るが、それは実授業の失敗ではない（実遅延は
# delay_ms=N-01で、クラッシュは proc.poll/RSS で別途検出する）。
_WS_KW: dict[str, Any] = {"ping_interval": None, "close_timeout": 5}


def _record_teacher_message(msg: ServerMessage, results: Results) -> None:
    if isinstance(msg, TurnPartial):
        if results.first_partial_at is None:
            results.first_partial_at = time.monotonic()
        results.partials.setdefault(msg.turn_id, []).append(msg.ja)
        results.partial_at.setdefault(msg.turn_id, time.monotonic())
    elif isinstance(msg, SessionStateMsg):
        results.session_ended = msg.state == "ended"
        results.stats_confirm_end = False
    elif isinstance(msg, InferenceStatus):
        results.repreparing = msg.state == "repreparing"
        results.stats_confirm_end = False
    elif isinstance(msg, AsrFinal):
        results.stats_confirm_end = False
        if msg.seq in results.published_seqs:
            results.errors.append(f"先生の確定発話番号が重複 (seq={msg.seq})")
        if results.first_final_at is None:
            results.first_final_at = time.monotonic()
        results.finals[msg.turn_id] = msg.ja
        results.published_seqs.add(msg.seq)  # 復元判定の真値（#35）
        results.final_at[msg.turn_id] = time.monotonic()
    elif isinstance(msg, Stats):
        start = results.audio_started_at
        results.stats_confirm_end = results.session_ended and not results.repreparing
        results.stats_samples.append(
            {
                "at_s": time.monotonic() - start if start is not None else None,
                "students": msg.students,
                "langs": msg.langs,
                "queue_depth": msg.queue_depth,
                "audio_queue_seconds": msg.audio_queue_seconds,
                "asr_wait_seconds": msg.asr_wait_seconds,
                "asr_active_seconds": msg.asr_active_seconds,
                "live_pending": msg.live_pending,
                "median_delay_ms": msg.median_delay_ms,
                "mt_queue_depth": msg.mt_queue_depth,
                "overloaded": msg.overloaded,
                "mt_cache_hit_rate": msg.mt_cache_hit_rate,
                "mt_cache_hits": msg.mt_cache_hits,
                "mt_cache_size": msg.mt_cache_size,
                "asr_calls": msg.asr_calls,
                "asr_partial_calls": msg.asr_partial_calls,
                "mt_calls": msg.mt_calls,
                "audio_frames_rejected": msg.audio_frames_rejected,
                "asr_dropped_segments": msg.asr_dropped_segments,
                "asr_dropped_seconds": msg.asr_dropped_seconds,
                "tasks": msg.tasks,
            }
        )
        if msg.tasks:
            results.tasks.append(float(msg.tasks))
    elif isinstance(msg, ErrorMsg):
        # 過負荷通知（audio_dropped / mt_backlog / asr_timeout / mt_timeout）と
        # 無音警告（mic_silent）。授業中に先生の画面へ出るものがそのまま来る
        code = msg.code
        results.notices[code] = results.notices.get(code, 0) + 1


async def drain_teacher(ws, results: Results) -> None:
    try:
        async for raw in ws:
            _record_teacher_message(parse_server_message(raw), results)
    except ProtocolError as exc:
        results.errors.append(f"teacher protocol error: {exc}")
    except Exception:
        pass  # 送信側の切断は run_teacher が記録する


async def sleep_at_least(seconds: float) -> None:
    """Wait through early Windows timer wakeups until the deadline is real."""

    deadline = _monotonic() + max(0.0, seconds)
    while True:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(remaining)


async def run_teacher(
    port: int,
    code: str,
    pcm: np.ndarray,
    results: Results,
    drain_s: float = 0.0,
) -> None:
    data = pcm.tobytes()
    results.audio_bytes_planned = len(data)
    reader: asyncio.Task[None] | None = None
    try:
        async with websockets.connect(ws_url(port), max_size=None, **_WS_KW) as ws:
            await ws.send(json.dumps({"type": "join", "role": "teacher", "code": code}))
            while True:
                msg = parse_server_message(await ws.recv())
                if isinstance(msg, Joined):
                    break
                if isinstance(msg, JoinRejected):
                    results.errors.append(f"teacher: join_rejected {msg.reason}")
                    return
                _record_teacher_message(msg, results)
            await ws.send(json.dumps({"type": "control", "action": "start"}))
            reader = asyncio.create_task(drain_teacher(ws, results))
            loop = asyncio.get_running_loop()
            start = loop.time()
            results.audio_started_at = time.monotonic()
            results.measurement_started.set()
            for i in range(0, len(data), CHUNK_BYTES):
                chunk = data[i : i + CHUNK_BYTES]
                await ws.send(chunk)
                results.audio_bytes_sent += len(chunk)
                # 実時間ペース（絶対スケジュールでドリフトを避ける）
                target = start + (i // CHUNK_BYTES + 1) * 0.1
                delay = target - loop.time()
                if delay > 0:
                    await sleep_at_least(delay)
            await ws.send(json.dumps({"type": "control", "action": "end"}))  # 最後の発話を確定
            results.measurement_seconds = time.monotonic() - results.audio_started_at
            results.measurement_done.set()
            # reader と先生WSを維持し、最終ASR/MT後の通算counterを受け取る。
            await sleep_at_least(drain_s)
    except ProtocolError as exc:
        results.errors.append(f"teacher protocol error: {exc}")
    except Exception as exc:  # 想定外の切断＝サーバー側の異常。試験は続行し記録する
        results.errors.append(f"teacher切断: {type(exc).__name__}")
    finally:
        if results.audio_started_at is not None and results.measurement_seconds == 0:
            results.measurement_seconds = time.monotonic() - results.audio_started_at
        results.measurement_done.set()
        # Unblock the coordinator even if teacher setup failed before audio.
        results.measurement_started.set()
        if reader is not None:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader


def _finish_injected_restore(results: Results, sid: str) -> None:
    """Complete one injection only after every recoverable seq has arrived."""
    event = results.pending_injections.get(sid)
    if (
        event is None
        or event.get("close_succeeded") is not True
        or event.get("joined") is not True
    ):
        return
    expected = set(event.get("expected_seqs", []))
    missing = expected - results.student_seqs.get(sid, set())
    if missing:
        return
    event["restore_complete"] = True
    event["missing_seqs"] = []
    injected_at = results.injected_at.pop(sid, None)
    if injected_at is not None:
        elapsed = time.monotonic() - injected_at
        event["restore_seconds"] = round(elapsed, 3)
        results.restore_times.append(elapsed)
    results.restored_by_student[sid] = results.restored_by_student.get(sid, 0) + 1
    results.pending_injections.pop(sid, None)


def injection_event_summary(results: Results) -> list[dict]:
    """Finalize per-injection expected/missing sets for the sealed report."""
    summaries = []
    for event in results.injection_events:
        item = dict(event)
        expected = set(item.get("expected_seqs", []))
        missing = sorted(expected - results.student_seqs.get(str(item["student"]), set()))
        item["missing_seqs"] = missing
        item["restore_complete"] = (
            item.get("close_succeeded") is True
            and item.get("joined") is True
            and not missing
            and item.get("restore_complete") is True
        )
        summaries.append(item)
    return summaries


def continuous_delivery_summary(results: Results) -> dict[str, dict]:
    """Prove no old loss was hidden by the final history window.

    A student's own reconnect may legitimately lose seqs older than the server
    history floor; only those per-event ranges are exempt. Every other published
    seq must remain in that student's cumulative receive set, including seqs
    emitted while a different student was being disconnected.
    """
    exempt_by_student: dict[str, set[int]] = {
        sid: set() for sid in results.student_seqs
    }
    for event in results.injection_events:
        sid = str(event.get("student", ""))
        if event.get("close_succeeded") is True and sid in exempt_by_student:
            published_head_at_close = int(event.get("published_head_at_close", 0))
            exempt_by_student[sid].update(
                seq
                for seq in event.get("beyond_history_seqs", [])
                if isinstance(seq, int) and seq > published_head_at_close
            )
    summary = {}
    for sid, received in results.student_seqs.items():
        exempt = exempt_by_student[sid]
        expected = results.published_seqs - exempt
        missing = sorted(expected - received)
        summary[sid] = {
            "published": len(results.published_seqs),
            "received": len(received),
            "exempt_own_history": sorted(exempt),
            "expected": len(expected),
            "missing_seqs": missing,
            "unexpected_seqs": sorted(received - results.published_seqs),
            "gaps": len(missing),
        }
    return summary


def measurement_errors(results: Results, delivery: dict[str, dict]) -> list[str]:
    """授業全体で音声破棄の観測と各生徒への字幕配信を確認する。"""
    errors = results.errors.copy()
    if not results.stats_after_audio:
        errors.append("音声送信終了後の統計が未着で、音声破棄の累計を確認できない")
    elif not results.stats_confirm_end:
        errors.append("授業終了・再準備完了・最後の発話確定を反映した統計が未着")
    else:
        last = results.stats_samples[-1]
        pending = {key: last[key] for key in (
            "queue_depth", "audio_queue_seconds", "asr_wait_seconds", "asr_active_seconds",
            "mt_queue_depth", "live_pending",
        ) if last[key]}
        if pending:
            errors.append(f"終了後の最終統計に未完了の認識・翻訳が残った: {pending}")
    for code in ("audio_dropped", "asr_timeout", "mt_timeout"):
        if results.notices.get(code):
            errors.append(f"先生が {code} の通知を受信")
    published = results.published_seqs
    if not published:
        errors.append("先生の確定発話が未着")
    elif min(published) != 1 or max(published) != len(published):
        errors.append("先生の確定発話番号に欠番がある")
    for sid, detail in delivery.items():
        if detail["gaps"]:
            errors.append(f"生徒 {sid} に字幕が {detail['gaps']} 件未達")
        if detail["unexpected_seqs"]:
            errors.append(f"生徒 {sid} が先生の確定発話にない字幕を受信")
    return errors


async def run_student(port: int, code: str, lang: str, results: Results, sid: str) -> None:
    """擬似生徒。切断されたら last_seq で再接続して復元する（N-08）。

    disconnects: 確立済み接続が**想定外に**切れた回数。
    reconnect_failures: 切断後の再接続（本接続）に失敗した回数（＝復元失敗）。
    injected_disconnects: 試験が意図的に切った回数（#35）。**上の2つには混ぜない** —
    混ぜると「注入すればするほど不合格に近づく」という無意味な判定になる。
    """
    results.student_langs[sid] = lang
    results.student_seqs.setdefault(sid, set())
    last_seq = 0
    backoff = 1.0
    need_reconnect = False  # 直前に切断された＝この接続試行は「復元」
    while not results.stop.is_set():
        try:
            async with websockets.connect(ws_url(port), **_WS_KW) as ws:
                join: dict[str, Any] = {
                    "type": "join",
                    "role": "student",
                    "code": code,
                    "lang": lang,
                }
                if need_reconnect:
                    join["last_seq"] = last_seq
                await ws.send(json.dumps(join))
                backoff = 1.0  # 接続成功でバックオフ回復
                history_head = 0
                history_seen: set[int] = set()  # 別接続での復元は許し、同一接続の再送は検出する。
                async for raw in ws:
                    if results.stop.is_set():
                        return
                    msg = parse_server_message(raw)
                    if isinstance(msg, Caption):
                        if not results.record_student_caption(sid, msg, history_head, history_seen):
                            continue
                        last_seq = max(last_seq, msg.seq)
                        _finish_injected_restore(results, sid)
                    elif isinstance(msg, Joined):
                        history_head = msg.seq_head
                        # TCP接続やjoin送信だけでは復帰成功ではない。サーバーが返した
                        # 復元可能範囲を固定し、その全caption到着までイベントを閉じない。
                        need_reconnect = False
                        results.live_ws[sid] = ws
                        event = results.pending_injections.get(sid)
                        if event is not None:
                            history_from = int(msg.history_from)
                            seq_head = int(msg.seq_head)
                            event["joined"] = True
                            event["requested_last_seq"] = last_seq
                            event["history_from"] = history_from
                            event["seq_head"] = seq_head
                            event["expected_seqs"] = list(
                                range(max(last_seq + 1, history_from), seq_head + 1)
                            )
                            # Only captions published *after* the injected close
                            # may be excused when they have already aged out of
                            # server history.  A gap that existed before the
                            # injection must never disappear behind this waiver.
                            published_head_at_close = int(event["published_head_at_close"])
                            event["beyond_history_seqs"] = list(
                                range(
                                    max(last_seq + 1, published_head_at_close + 1),
                                    min(history_from, seq_head + 1),
                                )
                            )
                            _finish_injected_restore(results, sid)
                    elif isinstance(msg, JoinRejected):
                        results.errors.append(f"student {lang}: join_rejected {msg.reason}")
                        return
            # 例外なしで async-for を抜けた＝サーバーが接続を閉じた
            if results.stop.is_set():
                return
            _count_disconnect(results, sid)
            need_reconnect = True
        except ProtocolError as exc:
            results.errors.append(f"student {lang} protocol error: {exc}")
            return
        except Exception:
            if results.stop.is_set():
                return
            if need_reconnect:
                results.reconnect_failures += 1  # 切断後の再接続に失敗＝復元失敗
            else:
                _count_disconnect(results, sid)
                need_reconnect = True
        finally:
            results.live_ws.pop(sid, None)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 15.0)


def _count_disconnect(results: Results, sid: str) -> None:
    """切断を数える。**試験が自分で切ったぶんは想定外に数えない**（#35）。"""
    if sid in results.injected_pending:
        results.injected_pending.discard(sid)
        return
    results.disconnects += 1


async def inject_disconnects(results: Results, every_s: float, seed: int = 0) -> None:
    """N秒ごとにランダムな生徒1名の接続を切る（#35）。

    実授業で起きるのは Wi-Fi 瞬断と端末スリープで、どちらもクライアントから見れば
    「接続が閉じた」になる。close code 1001（going away）はスリープ相当。
    **生徒側の再接続実装は触らない** — 触ると「試験のために作った経路」を試すことになる。

    生徒の再接続バックオフは 1.0s 起点なので、`every_s` をそれより短くすると
    復元の失敗ではなく**試験の設計ミス**として欠落が出る。
    """
    rng = random.Random(seed)
    while not results.stop.is_set() and not results.measurement_done.is_set():
        try:
            await asyncio.wait_for(results.measurement_done.wait(), timeout=every_s)
        except asyncio.TimeoutError:
            pass
        if results.stop.is_set() or results.measurement_done.is_set():
            return
        live = [
            (sid, ws)
            for sid, ws in results.live_ws.items()
            if ws is not None and sid not in results.pending_injections
        ]
        if not live:
            continue
        sid, ws = rng.choice(live)
        received_at_close = results.student_seqs.get(sid, set())
        event = {
            "attempt": len(results.injection_events) + 1,
            "student": sid,
            "lang": results.student_langs.get(sid),
            "close_succeeded": False,
            "joined": False,
            "restore_complete": False,
            "requested_last_seq": None,
            "history_from": None,
            "seq_head": None,
            "expected_seqs": [],
            "beyond_history_seqs": [],
            "published_head_at_close": max(results.published_seqs, default=0),
            "published_count_at_close": len(results.published_seqs),
            "received_head_at_close": max(received_at_close, default=0),
            "received_count_at_close": len(received_at_close),
            "attempted_at_s": (
                round(time.monotonic() - results.audio_started_at, 3)
                if results.audio_started_at is not None
                else None
            ),
            "missing_seqs": [],
            "restore_seconds": None,
        }
        results.injection_events.append(event)
        results.pending_injections[sid] = event
        results.injected_pending.add(sid)
        results.injected_at[sid] = time.monotonic()
        try:
            await ws.close(code=1001)  # going away（端末スリープ相当）
        except Exception as exc:
            event["close_error"] = f"{type(exc).__name__}: {exc}"
            results.injection_close_failures += 1
            results.errors.append(f"student {sid}: 注入close失敗 {type(exc).__name__}")
            results.pending_injections.pop(sid, None)
            results.injected_pending.discard(sid)
            results.injected_at.pop(sid, None)
        else:
            event["close_succeeded"] = True
            results.injected_disconnects += 1
            results.injected_by_student[sid] = results.injected_by_student.get(sid, 0) + 1
            _finish_injected_restore(results, sid)


def proc_tree(root: psutil.Process) -> list[psutil.Process] | None:
    """root＋子孫のプロセス一覧。rootが既に消えていれば None。

    venv の python ランチャや実行環境によっては `-m server.main` の実体が
    子プロセスになるため、メモリ計測も終了もツリー全体を対象にする
    （親stubだけを見ると過小評価・取りこぼしになる）。
    """
    try:
        return [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return None


def tree_rss_mb(root: psutil.Process) -> float | None:
    """プロセスツリー全体の常駐メモリ合計MB。rootが消えていれば None。"""
    procs = proc_tree(root)
    if procs is None:
        return None
    total = 0
    for p in procs:
        try:
            total += p.memory_info().rss
        except psutil.NoSuchProcess:
            pass
    return total / 1e6


def tree_counts(root: psutil.Process) -> tuple[float, float | None] | None:
    """プロセスツリー全体の (スレッド数, ハンドル数) 合計（#32）。

    ハンドルは Windows の `num_handles()`、POSIX では `num_fds()` を使う。
    **どちらも取れない環境ではハンドルを None で返す**。0 を返すと
    レポートに `0→0` と出て「測ったが増えなかった」と誤読されるが、
    実際には測れていない（レポートは `-` になるべき）。
    """
    procs = proc_tree(root)
    if procs is None:
        return None
    threads = 0.0
    handles: float | None = None
    for p in procs:
        try:
            threads += p.num_threads()
            counter = getattr(p, "num_handles", None) or getattr(p, "num_fds", None)
            if counter is not None:
                handles = (handles or 0.0) + counter()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return threads, handles


class TreeCpuSampler:
    """プロセスツリー全体のCPU使用率（前回呼び出しからの区間平均、1コア=100%）。

    psutil の cpu_percent(interval=None) は **Process オブジェクトごとに**前回の
    CPU時間を覚えて差分を返す。毎回ツリーを取り直して新しい Process を作ると
    常に「初回」＝0.0 になるので、pid ごとに Process を使い回す。
    論理コア数×100 が上限。初回サンプルは基準作りなので None を返す。
    """

    def __init__(self, root: psutil.Process) -> None:
        self._root = root
        self._procs: dict[int, psutil.Process] = {}
        self._primed = False

    def sample(self) -> float | None:
        procs = proc_tree(self._root)
        if procs is None:
            return None
        total = 0.0
        alive: dict[int, psutil.Process] = {}
        for proc in procs:
            tracked = self._procs.get(proc.pid, proc)
            alive[proc.pid] = tracked
            try:
                total += tracked.cpu_percent(interval=None)
            except psutil.NoSuchProcess:
                pass
        self._procs = alive
        if not self._primed:
            self._primed = True
            return None  # 差分の基準を作っただけ
        return total


async def sample_rss(proc: subprocess.Popen, results: Results) -> None:
    try:
        root = psutil.Process(proc.pid)
        seen_high = False
        cpu_sampler = TreeCpuSampler(root)
        while not results.stop.is_set():
            if proc.poll() is not None:  # サーバープロセスが終了＝クラッシュ（N-08）
                results.crashes += 1
                results.stop.set()
                return
            rss = tree_rss_mb(root)
            if rss is None:
                results.crashes += 1
                results.stop.set()
                return
            # 実サーバーは起動後ずっと数百MB以上。高値を見た後に激減＝実体プロセス消失
            if rss > 500:
                seen_high = True
            elif seen_high and rss < 50:
                results.crashes += 1
                results.stop.set()
                return
            results.rss_mb.append(rss)
            counts = tree_counts(root)
            if counts is not None:
                results.threads.append(counts[0])
                if counts[1] is not None:
                    results.handles.append(counts[1])
            cpu = cpu_sampler.sample()
            if cpu is not None:
                results.cpu_percent.append(cpu)
            if results.audio_started_at is not None:
                results.resource_samples.append({
                    "at_s": round(time.monotonic() - results.audio_started_at, 3),
                    "rss_mb": rss,
                    "threads": counts[0] if counts is not None else None,
                    "handles": counts[1] if counts is not None else None,
                    "cpu_percent": cpu,
                })
            await asyncio.sleep(RSS_INTERVAL_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        results.errors.append(f"resource sampler失敗: {type(exc).__name__}: {exc}")
        results.stop.set()


def _timing_coverage(samples: list[dict], measurement_s: float) -> dict[str, float | int | None]:
    """Summarize sample continuity inside the measurement interval.

    Count plus a final timestamp is insufficient: hundreds of early samples and
    one late sample could hide a long sampler outage.  The maximum gap includes
    both measurement boundaries, so missing the beginning or end is visible too.
    """
    times = sorted(
        float(sample["at_s"])
        for sample in samples
        if isinstance(sample, dict)
        and isinstance(sample.get("at_s"), (int, float))
        and not isinstance(sample.get("at_s"), bool)
        and 0 <= float(sample["at_s"]) <= measurement_s
    )
    all_times = sorted(
        float(sample["at_s"])
        for sample in samples
        if isinstance(sample, dict)
        and isinstance(sample.get("at_s"), (int, float))
        and not isinstance(sample.get("at_s"), bool)
        and float(sample["at_s"]) >= 0
    )
    boundaries = [0.0, *times, max(0.0, measurement_s)]
    max_gap = max(
        (later - earlier for earlier, later in zip(boundaries, boundaries[1:])),
        default=0.0,
    )
    return {
        "measurement_samples": len(times),
        "first_at_s": round(times[0], 3) if times else None,
        "measurement_last_at_s": round(times[-1], 3) if times else None,
        "last_at_s": round(all_times[-1], 3) if all_times else None,
        "max_gap_s": round(max_gap, 3) if times else None,
    }


async def _drive(
    port: int,
    codes: JoinCodes,
    pcm: np.ndarray,
    n_students: int,
    drain_s: float,
    proc: subprocess.Popen,
    langs: list[str] | None = None,
    disconnect_every_s: float | None = None,
) -> Results:
    results = Results()
    langs = langs or ["en", "zh"]
    students = [
        asyncio.create_task(run_student(port, codes.student, langs[i % len(langs)], results, f"s{i}"))
        for i in range(n_students)
    ]
    sampler = asyncio.create_task(sample_rss(proc, results))
    injector: asyncio.Task[None] | None = None
    expected_langs = dict(Counter(langs[i % len(langs)] for i in range(n_students)))
    join_deadline = time.monotonic() + 30.0
    while time.monotonic() < join_deadline:
        connected = set(results.live_ws)
        observed_langs = dict(Counter(results.student_langs[sid] for sid in connected))
        if len(connected) == n_students and observed_langs == expected_langs:
            break
        await asyncio.sleep(0.1)
    else:
        results.errors.append(
            f"計測開始前の生徒join不足: expected={n_students}/{expected_langs}, "
            f"observed={len(results.live_ws)}/{observed_langs}"
        )
        results.stop.set()
        extra = [task for task in (sampler, injector) if task is not None]
        for task in (*students, *extra):
            task.cancel()
        await asyncio.gather(*students, *extra, return_exceptions=True)
        return results
    results.measurement_students = len(results.live_ws)
    results.measurement_langs = observed_langs
    started = time.monotonic()
    teacher = asyncio.create_task(run_teacher(port, codes.teacher, pcm, results, drain_s))
    await results.measurement_started.wait()
    if (
        disconnect_every_s
        and results.audio_started_at is not None
        and not results.measurement_done.is_set()
    ):
        injector = asyncio.create_task(inject_disconnects(results, disconnect_every_s))
    await results.measurement_done.wait()
    if injector is not None:
        # The measurement_done event wakes a sleeping injector immediately. If
        # a close was already in flight, let that bounded close finish so its
        # event is not left half-recorded; student restoration can use drain.
        await injector
        injector = None
    await teacher  # drain完了まで先生readerを維持する
    results.ran_seconds = time.monotonic() - started
    results.stop.set()
    extra = [t for t in (sampler, injector) if t is not None]
    for task in (*students, *extra):
        task.cancel()
    await asyncio.gather(*students, *extra, return_exceptions=True)
    return results


# ---- サーバー起動 ----


def isolated_replay_config(source: AppConfig, port: int, runtime: Path) -> AppConfig:
    """HTTP だけで試験し、授業用の証明書・秘密鍵・記録に触れない。"""
    config = source.model_copy(deep=True)
    # 証跡が空の証明書ディレクトリだけを監視できるよう、ログや記録と分ける。
    certs = runtime / "certs"
    certs.mkdir()
    config.server = ServerConfig(
        advertise_ip=source.server.advertise_ip,
        http_port=port,
        cert_dir=str(certs),
        auto_cert=False,
    )
    config.recording.out_dir = str(runtime / "sessions")
    return config


def write_config(
    engine: str,
    port: int,
    dest: Path,
    asr_engine: str | None = None,
    partial: bool | None = None,
    langs: list[str] | None = None,
    mt_cache_size: int | None = None,
    *,
    base_config: AppConfig | None = None,
) -> Path:
    """試験用の config を書き出す。

    `asr_engine` は #28 の ASR A/B 用、`partial` は #29 の partial A/B 用、
    `langs` は #32 のスケーリング試験用（いずれも None なら config.yaml のまま）。
    """
    if base_config is None:
        base_config = load_config(ROOT / "config.yaml")
    runtime = Path(tempfile.mkdtemp(prefix="replay-", dir=dest))
    base = isolated_replay_config(base_config, port, runtime).model_dump()
    base["mt"]["engine"] = engine
    if asr_engine:
        base["asr"]["engine"] = asr_engine
    suffix = f"{'-' + asr_engine if asr_engine else ''}"
    if partial is not None:
        base["partial"]["enabled"] = partial
        suffix += f"-partial{'on' if partial else 'off'}"
    if langs:
        # 既存言語は授業と同じ翻訳指示で測り、追加した言語だけコードから補う。
        configured = {item["code"]: item for item in base["languages"]}
        base["languages"] = [configured.get(c, {"code": c, "label": c}) for c in langs]
        suffix += f"-{len(langs)}lang"
    if mt_cache_size is not None:
        # 0 でキャッシュ無効＝**MT負荷の上界**を測る（#32）。ループ合成の音源は
        # 同じ原文が何周も来るのでヒット率が実授業よりはるかに高くなり、
        # 既定のままでは Hy-MT2 がほとんど動かない状態を計測してしまう
        base["mt"]["cache_size"] = mt_cache_size
        suffix += f"-cache{mt_cache_size}"
    cfg = dest / f"accept-{engine}{suffix}.yaml"
    cfg.write_text(yaml.safe_dump(base, allow_unicode=True), encoding="utf-8")
    return cfg


def _owns_replay_port(proc: subprocess.Popen, port: int) -> bool:
    """別の授業の /ready 応答を、試験サーバーの起動成功として扱わない。"""
    with contextlib.suppress(psutil.NoSuchProcess):
        for process in proc_tree(psutil.Process(proc.pid)) or ():
            connections = getattr(process, "net_connections", None) or process.connections
            if any(
                conn.status == psutil.CONN_LISTEN
                and conn.laddr in (("127.0.0.1", port), ("0.0.0.0", port))
                for conn in connections(kind="tcp4")
            ):
                return True
    return False


def wait_ready(port: int, proc: subprocess.Popen, timeout_s: float = 300) -> None:
    deadline = time.monotonic() + timeout_s
    url = f"http://127.0.0.1:{port}/ready"  # readiness（#25 W-2）。/healthz は liveness
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"サーバーが起動前に終了しました (exit {proc.returncode})")
        if not _owns_replay_port(proc, port):
            time.sleep(1.0)
            continue
        try:
            with urllib.request.urlopen(url, timeout=3) as res:
                if res.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1.0)
    raise TimeoutError(f"サーバーが {timeout_s}s 以内に ready になりませんでした")


@dataclass(frozen=True, repr=False)
class JoinCodes:
    student: str
    teacher: str


def fetch_codes(port: int) -> JoinCodes:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/teacher-info", timeout=5) as res:
        info = json.load(res)
    return JoinCodes(student=info["code"], teacher=info["teacher_code"])


def _terminate_tree(proc: subprocess.Popen) -> None:
    """サーバーのプロセスツリー全体を終了する（実体が子プロセスの場合の取りこぼし防止）。"""
    try:
        root = psutil.Process(proc.pid)
    except psutil.NoSuchProcess:
        return
    procs = proc_tree(root)
    if procs is None:
        return
    for p in procs:
        with contextlib.suppress(psutil.NoSuchProcess):
            p.terminate()
    _, alive = psutil.wait_procs(procs, timeout=10)
    for p in alive:
        with contextlib.suppress(psutil.NoSuchProcess):
            p.kill()


def run_engine_test(
    engine: str,
    args: argparse.Namespace,
    scratch: Path,
    cfg: Path | None = None,
    *,
    source_manifest: Path,
) -> dict:
    if cfg is None:
        cfg = write_config(
            engine,
            args.port,
            scratch,
            getattr(args, "asr", None),
            getattr(args, "partial", None),
            getattr(args, "langs", None),
            getattr(args, "mt_cache_size", None),
        )
    resolved_config = load_config(cfg)
    log = open(scratch / f"server-{engine}.log", "w", encoding="utf-8")
    print(f"\n=== エンジン {engine}: サーバー起動 ===", flush=True)
    with fresh_python_child_environment() as child_environment:
        child_command = isolated_python_module_command(
            "server.main",
            root=ROOT,
            environment=child_environment,
            arguments=("--config", str(cfg)),
        )
        recheck_performance_run_state(source_manifest)
        proc = subprocess.Popen(
            child_command,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            env=child_environment,
        )
        try:
            wait_ready(args.port, proc)
            codes = fetch_codes(args.port)
            pcm = build_stream(args.minutes, args.audio, getattr(args, "corpus", "ja"))
            print(f"    参加コード {codes.student} / 音源 {pcm.size / SAMPLE_RATE:.0f}s / 生徒{args.students}名", flush=True)
            results = asyncio.run(
                _drive(
                    args.port,
                    codes,
                    pcm,
                    args.students,
                    args.drain_seconds,
                    proc,
                    resolved_config.language_codes,
                    getattr(args, "disconnect_every_s", None),
                )
            )
        finally:
            _terminate_tree(proc)
            log.close()

    measurement_resources = [
        sample for sample in results.resource_samples
        if sample["at_s"] is not None
        and 0 <= float(sample["at_s"]) <= results.measurement_seconds
    ]
    measurement_stats = [
        sample for sample in results.stats_samples
        if sample["at_s"] is not None
        and 0 <= float(sample["at_s"]) <= results.measurement_seconds
    ]
    rss_values = [float(s["rss_mb"]) for s in measurement_resources if s["rss_mb"] is not None]
    thread_values = [
        float(s["threads"]) for s in measurement_resources if s["threads"] is not None
    ]
    handle_values = [
        float(s["handles"]) for s in measurement_resources if s["handles"] is not None
    ]
    cpu_values = [
        float(s["cpu_percent"])
        for s in measurement_resources
        if s["cpu_percent"] is not None
    ]
    task_values = [float(s["tasks"]) for s in measurement_stats]
    queued = [float(s["audio_queue_seconds"]) for s in measurement_stats]
    depths = [int(s["queue_depth"]) for s in measurement_stats]
    mt_depths = [float(s["mt_queue_depth"]) for s in measurement_stats]
    process_coverage = _timing_coverage(results.resource_samples, results.measurement_seconds)
    stats_coverage = _timing_coverage(results.stats_samples, results.measurement_seconds)
    stats_interval_s = float(resolved_config.monitoring.stats_interval_s)
    dropped = results.dropped_audio()
    injection_events = injection_event_summary(results)
    continuous_delivery = continuous_delivery_summary(results)
    errors = measurement_errors(results, continuous_delivery)
    restore = restore_gaps(
        results.student_seqs,
        results.student_langs,
        dict.fromkeys(set(results.student_langs.values()), results.published_seqs),
        history_limit=resolved_config.history_resend,
    )
    lat = latency_stats(list(results.captions.values()))
    mem = memory_trend(rss_values)
    # 長時間試験の追加判定（#32）。短い周では窓が1つしか作れず drift は None になり、
    # そのときは判定に効かない（＝スモークを長時間試験の基準で落とさない）
    # 音声送出の目標時間を越えた drain 中の字幕は、最後の推論を待つための
    # 後処理であって定常運転ではない。少数の終了時字幕を新しい5分窓として
    # ドリフト判定へ混ぜない。
    drift = latency_drift(results.lat_samples, observation_s=args.minutes * 60)
    resources = [
        resource_trend("threads", thread_values),
        resource_trend("handles", handle_values),
        resource_trend("tasks", task_values),
        # queue growth（チケットが名指しした確認項目）。最大値だけでは
        # 「一度跳ねた」と「増え続けている」が区別できないので、
        # メモリと同じ前半/後半の中央値で見る
        resource_trend("audio_queue_seconds", queued),
        resource_trend("mt_queue_depth", mt_depths),
    ]
    verdict = judge(
        lat,
        mem,
        crashes=results.crashes,
        reconnect_failures=results.reconnect_failures,
        ran_seconds=results.measurement_seconds,
        target_seconds=args.minutes * 60,
        drift=drift,
        resources=resources,
        dropped=dropped,
        restore=restore,
        errors=errors,
    )
    return {
        "engine": engine,
        "asr_engine": resolved_config.asr.engine,
        "minutes": args.minutes,
        "students": args.students,
        "measurement_students": results.measurement_students,
        "measurement_langs": results.measurement_langs,
        "measurement_seconds": round(results.measurement_seconds, 3),
        "audio_bytes_planned": results.audio_bytes_planned,
        "audio_bytes_sent": results.audio_bytes_sent,
        "corpus": getattr(args, "corpus", "ja"),
        "effective_config": cfg.resolve().relative_to((ROOT / args.out_dir).resolve()).as_posix(),
        "disconnect_every_s": getattr(args, "disconnect_every_s", None),
        "mt_cache_size": getattr(args, "mt_cache_size", None),
        "langs": resolved_config.language_codes,
        "captions": len(results.captions),
        "untranslated_by_lang": dict(results.untranslated_by_lang),
        "latency": lat.__dict__ if lat else None,
        "memory": mem.__dict__ if mem else None,
        # 以下は #24 のベースライン用の観測値（合否判定には使わない）
        "first_caption_s": (
            round(results.first_caption_s, 2) if results.first_caption_s is not None else None
        ),
        "cpu_percent": (
            {
                "cores": psutil.cpu_count(logical=True),
                "median": round(statistics.median(cpu_values), 1),
                "p95": round(percentile(cpu_values, 95), 1),
                "max": round(max(cpu_values), 1),
                "samples": len(cpu_values),
            }
            if cpu_values
            else None
        ),
        "audio_queue_seconds": (
            {
                "median": round(statistics.median(queued), 2),
                "p95": round(percentile(queued, 95), 2),
                "max": round(max(queued), 2),
                "samples": len(queued),
            }
            if queued
            else None
        ),
        "queue_depth": (
            {"median": round(statistics.median(depths), 1), "max": max(depths)}
            if depths
            else None
        ),
        "overloaded_samples": sum(1 for s in results.stats_samples if s["overloaded"]),
        # partial 字幕（#29）。partial 無効の周でも空の要約が入り、A/B が同じ形で並ぶ
        "partial": results.partial_summary(),
        # 翻訳キャッシュ（#26 B-4）。最後のサンプルが通算値になる
        "mt_cache": (
            {
                "hit_rate": results.stats_samples[-1]["mt_cache_hit_rate"],
                "hits": results.stats_samples[-1]["mt_cache_hits"],
                "size": results.stats_samples[-1]["mt_cache_size"],
            }
            if results.stats_samples
            else None
        ),
        # 連続動作の健全性（#32）
        "drift": (
            {
                "window_s": DRIFT_WINDOW_S,
                "first_median_s": drift.first_median_s,
                "last_median_s": drift.last_median_s,
                "increase_s": drift.increase_s,
                "drifting": drift.drifting,
                "empty_windows": drift.empty_windows,
                "windows": [w.__dict__ for w in drift.windows],
            }
            if drift
            else None
        ),
        "resources": [r.__dict__ for r in resources if r is not None],
        "resource_observation": {
            "sampler_interval_s": RSS_INTERVAL_S,
            "stats_interval_s": stats_interval_s,
            "process_samples": process_coverage["measurement_samples"],
            "process_first_at_s": process_coverage["first_at_s"],
            "process_measurement_last_at_s": process_coverage["measurement_last_at_s"],
            "process_last_at_s": process_coverage["last_at_s"],
            "process_max_gap_s": process_coverage["max_gap_s"],
            "rss_samples": len(rss_values),
            "thread_samples": len(thread_values),
            "handle_samples": len(handle_values),
            "stats_samples": stats_coverage["measurement_samples"],
            "stats_first_at_s": stats_coverage["first_at_s"],
            "stats_measurement_last_at_s": stats_coverage["measurement_last_at_s"],
            "stats_last_at_s": stats_coverage["last_at_s"],
            "stats_after_audio": results.stats_after_audio,
            "stats_confirm_end": results.stats_confirm_end,
            "stats_max_gap_s": stats_coverage["max_gap_s"],
        },
        "dropped": {**dropped.__dict__, "notices": results.notices},
        "restore": (
            {
                **restore.__dict__,
                "injected_disconnects": results.injected_disconnects,
                "injection_attempts": len(injection_events),
                "injection_close_failures": results.injection_close_failures,
                "injected_by_student": {
                    sid: results.injected_by_student.get(sid, 0)
                    for sid in sorted(results.student_seqs)
                },
                "restored_by_student": {
                    sid: results.restored_by_student.get(sid, 0)
                    for sid in sorted(results.student_seqs)
                },
                "injection_events": injection_events,
                "continuous_delivery_by_student": continuous_delivery,
                "restore_median_s": (
                    round(statistics.median(results.restore_times), 2)
                    if results.restore_times
                    else None
                ),
                "restore_max_s": (
                    round(max(results.restore_times), 2) if results.restore_times else None
                ),
                "published_seqs": len(results.published_seqs),
            }
            if restore
            else None
        ),
        "calls": (
            {
                "asr": results.stats_samples[-1]["asr_calls"],
                "asr_partial": results.stats_samples[-1]["asr_partial_calls"],
                "mt": results.stats_samples[-1]["mt_calls"],
                "tasks": results.stats_samples[-1]["tasks"],
            }
            if results.stats_samples
            else None
        ),
        "disconnects": results.disconnects,
        "reconnect_failures": results.reconnect_failures,
        "crashes": results.crashes,
        "errors": errors,
        "ran_seconds": round(results.ran_seconds, 3),
        "total_elapsed_seconds": round(results.ran_seconds, 3),
        "final_stats": results.stats_samples[-1] if results.stats_samples else None,
        "verdict": {"passed": verdict.passed, "reasons": verdict.reasons},
    }


# ---- レポート ----


def build_report(results: list[dict], system: dict) -> str:
    lines: list[str] = []
    add = lines.append
    add(f"# 性能受け入れ試験レポート（イシュー#17） — {system['date']}")
    add("")
    add(f"- 計測機: **{system['cpu']}**（{system['cores']}C/{system['threads']}T, RAM {system['ram_gb']}GB, {system['os']}, Python {system.get('python', '?')}）")
    add(
        f"- 試験長: {results[0]['minutes']}分 / 擬似生徒 {results[0]['students']}名"
        f"（{'/'.join(results[0].get('langs') or ['en', 'zh'])} を順に割当）"
    )
    add(f"- 音源: {results[0].get('corpus', 'ja')}（`--audio` 指定時は録音そのもの）")
    if results[0].get("mt_cache_size") is not None:
        add(
            f"- **翻訳キャッシュを `{results[0]['mt_cache_size']}` に上書きして計測**"
            "（0 = 無効）。ループ合成の音源はヒット率が実授業よりはるかに高くなるので、"
            "既定のままでは Hy-MT2 がほとんど動かない状態を測ることになる"
        )
    add("- 遅延は音声確定からサーバーでの字幕送出準備までの `delay_ms`。端末での表示は未計測です。")
    add("")
    add("> **注意**: 授業投入の正式判定は**実機（学校のi5）で45分の実授業録音**を `--audio` に与えて")
    add("> 再実行すること。合成音源（fixtureループ）は速度・安定性の確認用で、認識精度は実地検証#19で見る。")
    add("")
    add("## 受け入れ基準（PRD）")
    add("")
    add("- N-01: 発話終了→表示 中央値 ≤ 5s / 最大 ≤ 8s（この試験では `delay_ms` で判定）")
    add("- N-05: サーバー常駐メモリ ≤ 5GB")
    add("- N-08: 試験長を通してクラッシュ・切断復元失敗・メモリ増加傾向なし")
    add("")
    add("## 結果")
    add("")
    add("| エンジン | 判定 | 翻訳字幕数 | 未訳受信数 | 遅延中央値 | 遅延p95 | 遅延最大 | ピークRSS | メモリ増分 | 切断 | 復元失敗 | クラッシュ |")
    add("|---------|------|----------|----------|----------|--------|--------|----------|----------|------|---------|----------|")
    for r in results:
        lat = r["latency"]
        mem = r["memory"]
        verdict = "✅ 合格" if r["verdict"]["passed"] else "❌ 不合格"
        untranslated = r.get("untranslated_by_lang")
        add(
            f"| {r['engine']} | {verdict} | {r['captions']} | "
            f"{sum(untranslated.values()) if untranslated is not None else '-'} | "
            f"{lat['median_s'] if lat else '-'}s | {lat['p95_s'] if lat else '-'}s | {lat['max_s'] if lat else '-'}s | "
            f"{mem['peak_mb'] if mem else '-'}MB | {('+' + str(mem['increase_mb']) + 'MB') if mem else '-'} | "
            f"{r['disconnects']} | {r['reconnect_failures']} | {r['crashes']} |"
        )
    add("")
    add("翻訳字幕数は発話番号と言語ごとに1件、未訳受信数は生徒が受け取った原文の代替表示ごとに1件です。")
    add("")
    add("## 観測値（#24 ベースライン。合否判定には使わない）")
    add("")
    add("| エンジン | 初回字幕 | CPU中央値 | CPU最大 | ASR滞留中央値 | ASR滞留最大 | キュー深度最大 | 過負荷サンプル |")
    add("|---------|---------|----------|--------|-------------|-----------|-------------|-------------|")
    for r in results:
        cpu = r.get("cpu_percent")
        aq = r.get("audio_queue_seconds")
        qd = r.get("queue_depth")
        first = f"{r['first_caption_s']}s" if r.get("first_caption_s") is not None else "-"
        add(
            f"| {r['engine']} | {first} | "
            f"{str(cpu['median']) + '%' if cpu else '-'} | {str(cpu['max']) + '%' if cpu else '-'} | "
            f"{str(aq['median']) + 's' if aq else '-'} | {str(aq['max']) + 's' if aq else '-'} | "
            f"{qd['max'] if qd else '-'} | {r.get('overloaded_samples', '-')} |"
        )
    add("")
    add("### 連続動作の健全性（#32）")
    add("")
    add("| エンジン | 遅延ドリフト | スレッド | ハンドル | asyncioタスク | ASR滞留 | MTキュー | 破棄 | 過負荷通知 |")
    add("|---------|------------|--------|---------|-------------|--------|---------|-----|----------|")
    for r in results:
        d = r.get("drift")
        res = {x["name"]: x for x in r.get("resources", [])}

        def cell(name: str) -> str:
            x = res.get(name)
            if not x:
                return "-"
            mark = " ⚠️" if x["growing"] else ""
            return f"{x['baseline']:g}→{x['final']:g}{mark}"

        drift_cell = (
            f"{d['first_median_s']}s→{d['last_median_s']}s"
            + (" ⚠️" if d["drifting"] else "")
            if d
            else "-（窓が1つ）"
        )
        dropped = r.get("dropped", {})
        notices = dropped.get("notices") or {}
        loss = (
            f"容量{dropped.get('segments', 0)}件"
            f"（{dropped.get('seconds', 0.0):.1f}s）/ 上限超過{dropped.get('frames_rejected', 0)}枚"
        )
        if not dropped or r.get("resource_observation", {}).get("stats_after_audio") is False:
            observed_loss = dropped.get("segments") or dropped.get("frames_rejected")
            loss = f"{loss}（観測分のみ）" if observed_loss else "不明（統計未着）"
        add(
            f"| {r['engine']} | {drift_cell} | {cell('threads')} | {cell('handles')} | "
            f"{cell('tasks')} | {cell('audio_queue_seconds')} | {cell('mt_queue_depth')} | "
            f"{loss} | "
            f"{', '.join(f'{k}×{v}' for k, v in notices.items()) if notices else 'なし'} |"
        )
    add("")
    add(f"- ドリフト = {DRIFT_WINDOW_S:.0f}秒窓ごとの遅延中央値の、最初の窓と最後の窓の比較。")
    add("  「遅いか」ではなく**「だんだん遅くなるか」**を見る（p95 では前半の速さに薄められる）")
    add("- スレッド/ハンドル/タスク/キューは前半中央値→後半中央値。⚠️ は増加傾向の判定に当たったもの")
    add("  （`-` は測れなかった指標。0→0 と区別する）")
    add("- ASR滞留・MTキューは **queue growth** の判定。最大値だけでは「一度跳ねた」と")
    add("  「増え続けている」が区別できないので、メモリと同じ前半/後半の中央値で見る")
    add("- 破棄は2種類で意味が違う。**容量** = `limits.asr_queue_seconds` 到達で捨てた")
    add("  Segment（0でなければ授業で字幕が欠けている）。**上限超過** = `limits.max_audio_bytes`")
    add("  を超えたフレーム（不正入力側で、正常なクライアントでは 0）。")
    add("  送信キュー溢れ（遅い生徒）は破棄ではなく切断なので、上の表の「切断」に出る")
    add("- `asyncio` タスク数は**生徒ごとのWSハンドラを含む**ので、接続数が動く試験では")
    add("  リークではなく接続数の増減を見ていることになる。生徒数が一定の試験でだけ読める")
    add("")
    for r in results:
        d = r.get("drift")
        if not d or not d["windows"]:
            continue
        add(f"<details><summary>{r['engine']}: 窓ごとの遅延推移</summary>")
        add("")
        add("| 窓 | 開始 | caption数 | 中央値 | 最大 |")
        add("|----|------|----------|-------|------|")
        for w in d["windows"]:
            add(
                f"| {w['index']} | {w['start_s'] / 60:.0f}分 | {w['count']} | "
                f"{w['median_s']}s | {w['max_s']}s |"
            )
        add("")
        add("</details>")
        add("")
    if any(r.get("restore") and r["restore"]["injected_disconnects"] for r in results):
        add("### 切断注入と差分復元（#35）")
        add("")
        add("| エンジン | 注入した切断 | 復帰 中央値 / 最大 | 配信seq | 復元されなかった | 終了時の履歴外 | 想定外の切断 | 復元失敗 |")
        add("|---------|------------|------------------|--------|----------------|------------------|------------|--------|")
        for r in results:
            restore_summary = r.get("restore")
            if not restore_summary:
                continue
            mark = " ⚠️" if restore_summary["gaps"] else ""
            add(
                f"| {r['engine']} | {restore_summary['injected_disconnects']}回 | "
                f"{restore_summary['restore_median_s']}s / "
                f"{restore_summary['restore_max_s']}s | "
                f"{restore_summary['published_seqs']} | "
                f"{restore_summary['gaps']}件{mark} | "
                f"{restore_summary['beyond_history']}件 | "
                f"{r['disconnects']} | {r['reconnect_failures']} |"
            )
        add("")
        add(f"- 注入間隔 {results[0].get('disconnect_every_s')}秒。ランダムに1名を選び close code 1001")
        add("  （going away＝端末スリープ相当）で切る。**生徒側の再接続実装は触っていない**")
        add("- 「復元されなかった」= 履歴上限（`history_resend`）の**内側**なのに最後まで")
        add("  届かなかった seq。**0 でなければ再接続の差分復元が効いていない**")
        add("- 終了時の履歴外も未達を検査する。本人の切断中に発生し、再参加時に履歴から外れた発話だけを除く。")
        add("- 「想定外の切断」は注入したぶんを**含まない**。含めると注入するほど不合格に近づく")
        add("- 音声送出が終わった時点で注入を止め、drain の間に最後の復元を完了させている")
        add("")
    add("### 推論回数（#32）")
    add("")
    add("| エンジン | ASR（確定） | ASR（partial） | Hy-MT2/NLLB | キャッシュヒット | 生存タスク |")
    add("|---------|-----------|--------------|------------|--------------|----------|")
    for r in results:
        c = r.get("calls") or {}
        cache = r.get("mt_cache") or {}
        add(
            f"| {r['engine']} | {c.get('asr', '-')} | {c.get('asr_partial', '-')} | "
            f"{c.get('mt', '-')} | {cache.get('hits', '-')} | {c.get('tasks', '-')} |"
        )
    add("")
    add("- 生徒人数に対する回数の不変性はスケーリングベンチ（`scripts/scale_bench.py`）で測る")
    add("")
    add("- 初回字幕 = 配信開始→最初の翻訳字幕の到達。**最初の発話が終わるまでの待ちを含む**")
    add(f"- CPU はサーバープロセスツリー合計（1コア=100%、論理{results[0].get('cpu_percent', {}).get('cores', '?') if results[0].get('cpu_percent') else '?'}コア）")
    add("- ASR滞留 = `audio_queue_seconds`（ASR待ち＋処理中の音声の秒数）。サーバーの統計通知から集計")
    add("")
    for r in results:
        if not r["verdict"]["passed"]:
            add(f"### {r['engine']} の不合格理由")
            add("")
            for reason in r["verdict"]["reasons"]:
                add(f"- {reason}")
            add("")
    # エラー明細（N-08 の切断・拒否・先生切断の内訳。件数は上表、内容はここ）
    if any(r["errors"] for r in results):
        add("## エラー明細")
        add("")
        for r in results:
            if r["errors"]:
                add(f"- **{r['engine']}**（{len(r['errors'])}件）")
                for err in r["errors"][:20]:
                    add(f"  - {err}")
                if len(r["errors"]) > 20:
                    add(f"  - …ほか {len(r['errors']) - 20} 件（詳細は .json 参照）")
        add("")
    add("## 結論")
    add("")
    passed = [r for r in results if r["verdict"]["passed"]]
    if passed:
        chosen = passed[0]["engine"]
        add(f"- **合格構成: 翻訳エンジン = {chosen}**")
        if len(results) > 1:
            add(f"- 既定エンジン {results[0]['engine']} が基準を満たさなかったため {chosen} で再判定し合格")
    else:
        add("- **どのエンジン構成も基準を満たさなかった** → plan.md R-01 に従い構成再検討")
    add("")
    return "\n".join(lines)


def system_info() -> dict:
    cpu = "unknown"
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name"],
            capture_output=True, text=True, timeout=15,
        )
        if out.stdout.strip():
            cpu = out.stdout.strip()
    except Exception:
        pass
    import platform

    return {
        "cpu": cpu,
        "cores": psutil.cpu_count(logical=False),
        "threads": psutil.cpu_count(logical=True),
        "ram_gb": round(psutil.virtual_memory().total / 1e9, 1),
        "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "date": datetime.date.today().isoformat(),
    }


def update_config_default(engine: str) -> None:
    """合格したエンジンを config.yaml の既定 mt.engine に反映する。

    値が hy-mt2/nllb の engine 行（＝mt.engine）だけを対象にする（asr=faster-whisper,
    vad=silero は値が違うため一致しない）。mt.engine が fake 等でこの正規表現に
    一致しない場合は書き換えられないので、その旨を警告する。
    """
    import re

    path = ROOT / "config.yaml"
    text = path.read_text(encoding="utf-8")
    new, n = re.subn(
        r'(?m)^(\s*engine:\s*)("?)(hy-mt2|nllb)("?)(\s*(?:#.*)?)$',
        lambda m: f"{m.group(1)}{engine}{m.group(5)}",
        text,
        count=1,
    )
    if n == 0:
        print(
            f"警告: config.yaml の mt.engine を自動更新できませんでした"
            f"（現在の値が hy-mt2/nllb でない可能性）。手動で mt.engine: {engine} に設定してください。"
        )
        return
    if new != text:
        path.write_text(new, encoding="utf-8")
        print(f"config.yaml の mt.engine を {engine} に更新しました。")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=45, help="試験長（分・既定45）")
    parser.add_argument("--students", type=int, default=10, help="擬似生徒数（既定10）")
    parser.add_argument("--audio", default=None, help="リプレイする録音WAV（16kHz mono）")
    parser.add_argument(
        "--corpus", default="ja", choices=["ja", "ja_ext"],
        help="--audio 未指定時にループする合成音源（既定 ja。ja_ext は #22 の拡張コーパス）",
    )
    parser.add_argument(
        "--langs", default=None,
        help="生徒の言語をカンマ区切りで指定（既定は config.yaml の languages）",
    )
    parser.add_argument(
        "--disconnect-every-s", type=float, default=None,
        help="N秒ごとにランダムな生徒1名の接続を切る（#35 の切断注入。既定は注入しない）",
    )
    parser.add_argument(
        "--mt-cache-size", type=int, default=None,
        help="翻訳キャッシュの上限件数を上書き（0 = 無効＝MT負荷の上界を測る・#32）",
    )
    parser.add_argument("--engine", default=None, choices=["hy-mt2", "nllb"], help="エンジン固定")
    parser.add_argument(
        "--asr", default=None, choices=["haas-onnx", "faster-whisper", "sherpa"],
        help="ASRエンジン固定（#28 の A/B 用。既定は config.yaml の値）",
    )
    parser.add_argument(
        "--partial", default=None, choices=["on", "off"],
        help="partial字幕の有効/無効を固定（#29 の A/B 用。既定は config.yaml の値）",
    )
    parser.add_argument("--port", type=int, default=ACCEPT_PORT)
    parser.add_argument("--drain-seconds", type=float, default=20)
    parser.add_argument("--out-dir", default=str(ROOT / "docs" / "accept"))
    parser.add_argument("--config", type=Path, help="試験の元設定（指定時は設定を更新しない）")
    parser.add_argument("--no-config-update", action="store_true", help="合格構成をconfigへ反映しない")
    args = parser.parse_args()
    # "on"/"off" → bool/None（None なら config.yaml の値のまま）
    args.partial = None if args.partial is None else args.partial == "on"
    args.langs = [c.strip() for c in args.langs.split(",")] if args.langs else None

    out_dir = ROOT / args.out_dir
    ensure_new_performance_run(out_dir)
    scratch = out_dir / "_work"
    scratch.mkdir(parents=True, exist_ok=True)
    arguments = vars(args)
    config_input_sha256 = None
    if args.config is None:
        base_config = load_config(ROOT / "config.yaml")
    else:
        config_input = args.config.absolute()
        config_bytes = config_input.read_bytes()
        base_config = AppConfig.model_validate(yaml.safe_load(config_bytes.decode("utf-8")) or {})
        (out_dir / SOAK_CONFIG_INPUT).write_bytes(config_bytes)
        config_input_sha256 = hashlib.sha256(config_bytes).hexdigest()
        args.no_config_update = True
        arguments = vars(args) | {
            "config": {"source": str(config_input), "snapshot": SOAK_CONFIG_INPUT},
        }
    default_engine = base_config.mt.engine
    engines = [args.engine or default_engine]
    if not args.engine:
        if default_engine != "hy-mt2":
            engines.append("hy-mt2")
        elif nllb_fallback_available(base_config):
            engines.append("nllb")

    effective_configs = {
        engine: write_config(
            engine,
            args.port,
            scratch,
            args.asr,
            args.partial,
            args.langs,
            args.mt_cache_size,
            base_config=base_config,
        )
        for engine in engines
    }
    _assert_producer_modules_current()
    source_manifest = begin_performance_run(
        out_dir,
        kind="soak",
        arguments=arguments,
        effective_configs=effective_configs.values(),
        root=ROOT,
        config_input_sha256=config_input_sha256,
    )
    system = system_info()

    results: list[dict] = []
    for engine in engines:
        r = run_engine_test(
            engine,
            args,
            scratch,
            effective_configs[engine],
            source_manifest=source_manifest,
        )
        results.append(r)
        print(f"    {engine}: {'合格' if r['verdict']['passed'] else '不合格 ' + '; '.join(r['verdict']['reasons'])}", flush=True)
        if r["verdict"]["passed"]:
            break  # 合格したら他エンジンは試さない

    stem = f"{system['date']}-acceptance"
    json_path = out_dir / f"{stem}.json"
    markdown_path = out_dir / f"{stem}.md"
    json_path.write_text(
        json.dumps({"system": system, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    markdown_path.write_text(build_report(results, system), encoding="utf-8")
    _assert_producer_modules_current()
    complete_performance_run(
        source_manifest,
        primary_report=json_path,
        artifacts=[json_path, markdown_path],
        effective_configs=effective_configs.values(),
        root=ROOT,
    )
    print(f"\nレポート: {markdown_path}")

    passed = next((r for r in results if r["verdict"]["passed"]), None)
    if passed and not args.no_config_update and passed["engine"] != default_engine:
        update_config_default(passed["engine"])

    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
