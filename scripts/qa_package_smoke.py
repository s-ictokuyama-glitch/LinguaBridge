"""配布パッケージ展開後（またはポータブル配置）の実モデル＋実 WebSocket 配信スモーク検証（#276）。

使い方:
  # 展開済み配布パッケージを検証:
  python scripts/qa_package_smoke.py --package-dir C:\\LinguaBridge --wav tests/fixtures/ja/03.wav

  # 独自の音声は、認識結果とは独立に決めた確定発話数を指定する。
  python scripts/qa_package_smoke.py --package-dir C:\\LinguaBridge --wav two.wav --expected-utterances 2

  # 現在のコード＋実モデルから一時的なポータブル配置（app/ + data/）を作って検証:
  python scripts/qa_package_smoke.py --stage-current --models-dir "%LOCALAPPDATA%/LinguaBridge/models"
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_package import (  # noqa: E402
    BuildError, copy_code, owned_server_port, plan_bundle, probe_server, server_ports, write_distribution_config,
)
from scripts.evaluation_outputs import check_output_paths  # noqa: E402
from server.config import load_config  # noqa: E402
from server.network import list_addresses  # noqa: E402


def _advertise_ip() -> str:
    usable = [item.ip for item in list_addresses() if item.usable]
    if not usable:
        raise RuntimeError("稼働中のネットワークインターフェースが見つかりません")
    return usable[0]


def _default_wav() -> Path:
    candidates = [
        ROOT / "tests" / "fixtures" / "ja" / "03.wav",
        ROOT.parent.parent / "tests" / "fixtures" / "ja" / "03.wav",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("tests/fixtures/ja/03.wav が見つかりません（--wav で指定してください）")


def _read_wav_pcm16(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != 16000:
            raise ValueError(f"16kHz mono PCM16 WAV が必要です: {path}")
        return wf.readframes(wf.getnframes())


def _wait_ready(base_url: str, proc: subprocess.Popen[bytes], timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    last_status: int | str = "unreachable"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"サーバーが準備完了前に終了しました（exit={proc.returncode}）")
        try:
            last_status, body = probe_server(proc, f"{base_url}/ready", timeout=3)
            if last_status == 200:
                return json.loads(body)
        except OSError as exc:
            last_status = str(exc)
        time.sleep(0.5)
    raise TimeoutError(f"{timeout_s:.0f}秒以内に /ready が 200 になりませんでした（最後: {last_status}）")


async def _receive(ws) -> dict:
    message = json.loads(await ws.recv())
    if message["type"] in ("error", "join_rejected") or message.get("untranslated"):
        raise RuntimeError(f"配信に失敗しました: {message}")
    if message.get("audio_frames_rejected") or message.get("asr_dropped_segments"):
        raise RuntimeError(f"音声が破棄されました: {message}")
    return message


async def _collect_utterances(teacher, students: dict, expected_utterances: int) -> list[dict]:
    # 一時停止で音声が確定しても、ASR 待ちの発話はその後に届く。
    await teacher.send(json.dumps({"type": "control", "action": "pause"}))
    rows: list[dict] = []
    paused = False
    while True:
        msg = await _receive(teacher)
        if msg["type"] == "asr_final":
            if msg["seq"] != len(rows) + 1 or not msg["ja"].strip():
                raise RuntimeError(f"発話の欠落・重複または原文が空です: {msg}")
            rows.append({"asr_final": msg})
        elif msg["type"] == "session":
            paused = msg["state"] == "paused"
        elif paused and msg["type"] == "stats":
            if not msg.get("live_pending") and (
                msg["queue_depth"] == msg["audio_queue_seconds"] == msg["mt_queue_depth"] == 0
            ):
                break
    if len(rows) != expected_utterances:
        raise RuntimeError(f"確定発話数が一致しません（期待 {expected_utterances} 件、受信 {len(rows)} 件）")

    for lang, ws in students.items():
        for row in rows:
            while (msg := await _receive(ws))["type"] != "caption":
                if msg["type"] == "session" and msg["state"] == "ended":
                    raise RuntimeError(f"{lang} 字幕が不足しています")
            final = row["asr_final"]
            if msg["lang"] != lang or msg["seq"] != final["seq"] or msg["ja"] != final["ja"]:
                raise RuntimeError(f"{lang} 字幕が発話 {final['seq']} と一致しません: {msg}")
            if not msg["text"].strip() or msg["text"].startswith(f"[{lang}]"):
                raise RuntimeError(f"{lang} 訳文が空または模擬翻訳です: {msg}")
            row[f"{lang}_caption"] = msg

    await teacher.send(json.dumps({"type": "control", "action": "end"}))
    for ws in (teacher, *students.values()):
        while True:
            msg = await _receive(ws)
            if msg["type"] == "session" and msg["state"] == "ended":
                break
            if msg["type"] in ("asr_final", "caption"):
                raise RuntimeError(f"対応しない発話または字幕があります: {msg}")
    return rows


async def _run_live_ws_smoke(
    base_http: str, wav_path: Path, proc: subprocess.Popen[bytes], *, expected_utterances: int,
    timeout_s: float = 90.0,
) -> dict:
    import websockets

    status, body = probe_server(proc, f"{base_http}/api/teacher-info", timeout=5)
    if status != 200:
        raise RuntimeError(f"先生の参加情報を取得できません（HTTP {status}）")
    teacher_info = json.loads(body)
    teacher_code = teacher_info["teacher_code"]
    ws_url = base_http.replace("http://", "ws://") + "/ws"

    pcm = _read_wav_pcm16(wav_path) + bytes(16000 * 2 * 2)  # 末尾に 2 秒の無音を追加して Turn 確定
    packet = 3200  # 100ms @ 16kHz PCM16

    def connect():
        owned_server_port(proc, ws_url)
        if "proxy" in inspect.signature(websockets.connect).parameters:
            return websockets.connect(ws_url, open_timeout=10, proxy=None)
        return websockets.connect(ws_url, open_timeout=10)

    async with connect() as teacher_ws, connect() as en_ws, connect() as zh_ws:
        await teacher_ws.send(json.dumps({"type": "join", "role": "teacher", "code": teacher_code}))
        teacher_joined = json.loads(await asyncio.wait_for(teacher_ws.recv(), timeout=10))
        if teacher_joined.get("type") != "joined":
            raise RuntimeError(f"先生参加に失敗: {teacher_joined}")
        join_code = teacher_joined["join_code"]

        await en_ws.send(json.dumps({"type": "join", "role": "student", "code": join_code, "lang": "en"}))
        await zh_ws.send(json.dumps({"type": "join", "role": "student", "code": join_code, "lang": "zh"}))
        en_joined = json.loads(await asyncio.wait_for(en_ws.recv(), timeout=10))
        zh_joined = json.loads(await asyncio.wait_for(zh_ws.recv(), timeout=10))
        if en_joined.get("type") != "joined" or zh_joined.get("type") != "joined":
            raise RuntimeError(f"生徒参加に失敗: en={en_joined}, zh={zh_joined}")

        await teacher_ws.send(json.dumps({"type": "control", "action": "start"}))
        t_start = time.monotonic()

        async with asyncio.timeout(timeout_s):
            for offset in range(0, len(pcm), packet):
                await teacher_ws.send(pcm[offset : offset + packet])
                await asyncio.sleep(0.02)
            rows = await _collect_utterances(teacher_ws, {"en": en_ws, "zh": zh_ws}, expected_utterances)
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        return {"elapsed_ms": elapsed_ms, "expected_utterances": expected_utterances, **rows[0], "utterances": rows}


def _stage_portable_package(stage_root: Path, models_dir: Path) -> tuple[Path, Path]:
    app = stage_root / "app"
    data = stage_root / "data"
    app.mkdir(parents=True)
    data.mkdir(parents=True)

    plan = plan_bundle(ROOT / "config.yaml", models_dir=models_dir)
    copy_code(app, stage_root)
    write_distribution_config(plan, app / "config.yaml")

    # モデルは大容量のためコピーせず設定ファイル経由で実モデルディレクトリを指す
    override = data / "config.yaml"
    override.write_text(
        f'models:\n  dir: "{models_dir.as_posix()}"\n',
        encoding="utf-8",
    )
    return app, data


def run_smoke(
    *,
    package_dir: Path | None,
    stage_current: bool,
    models_dir: Path | None,
    wav_path: Path,
    expected_utterances: int,
    ready_timeout_s: float = 180.0,
) -> dict:
    with tempfile.TemporaryDirectory(prefix="lb-pkg-smoke-") as temp:
        tmp = Path(temp)
        if stage_current:
            resolved_models = (
                models_dir.resolve()
                if models_dir is not None
                else load_config(ROOT / "config.yaml").models.resolved_dir
            )
            app, data = _stage_portable_package(tmp / "pkg", resolved_models)
            python_exe = Path(sys.executable)
            mode = "staged-portable"
        else:
            assert package_dir is not None
            app = package_dir / "app"
            python_exe = app / "python" / "python.exe"
            if not python_exe.is_file():
                raise FileNotFoundError(f"配布パッケージの Python がありません: {python_exe}")
            data = tmp / "data"
            data.mkdir()
            mode = "distribution-package"

        if not (app / "config.yaml").is_file() or not (app / "server" / "main.py").is_file():
            raise FileNotFoundError(f"app 領域の構成が不完全です: {app}")

        http_port, https_port = server_ports()
        override = data / "config.yaml"
        existing_override = override.read_text(encoding="utf-8") if override.is_file() else ""
        override.write_text(
            existing_override
            + f"\nserver:\n  http_port: {http_port}\n  https_port: {https_port}\n  auto_cert: false\n",
            encoding="utf-8",
        )

        config_path = app / "config.yaml"
        config = load_config(config_path, override=override, data_root=data)
        if config.vad.engine != "silero":
            raise BuildError(f"実モデルの検証には silero が必要です（vad.engine: {config.vad.engine}）")
        if not stage_current:
            if Path(config.models.dir) != Path("models"):
                raise BuildError("配布パッケージの models.dir は app 配下の models/ にしてください")
            plan_bundle(config_path, override=override, models_dir=app / "models")

        log_path = tmp / "server.log"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        if stage_current:
            env["PYTHONPATH"] = str(app)

        with log_path.open("wb") as log_file:
            proc = subprocess.Popen(
                [
                    str(python_exe),
                    "-B",
                    "-m",
                    "server.main",
                    "--config",
                    str(config_path),
                    "--config-override",
                    str(override),
                    "--data-root",
                    str(data),
                    "--advertise-ip",
                    _advertise_ip(),
                ],
                cwd=str(app),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            try:
                base_http = f"http://127.0.0.1:{http_port}"
                ready_body = _wait_ready(base_http, proc, ready_timeout_s)
                live = asyncio.run(_run_live_ws_smoke(
                    base_http, wav_path, proc, expected_utterances=expected_utterances,
                ))
            except Exception as exc:
                log_file.flush()
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                raise RuntimeError(f"{exc}\n--- server.log ---\n{tail}") from exc
            finally:
                children: list[psutil.Process] = []
                try:
                    children = psutil.Process(proc.pid).children(recursive=True)
                except psutil.NoSuchProcess:
                    pass
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=15)
                _, alive = psutil.wait_procs(children, timeout=15)
                for child in alive:
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
                _, lingering = psutil.wait_procs(alive, timeout=10)

        return {
            "status": "PASS" if not lingering else "FAIL",
            "mode": mode,
            "engines": {"asr": config.asr.engine, "mt": config.mt.engine, "vad": config.vad.engine},
            "wav": str(wav_path),
            "ready": ready_body,
            "live": live,
            "lingering_children": [p.pid for p in lingering],
            "app_data_separated": app.resolve() != data.resolve(),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--package-dir", type=Path, help="展開済み配布パッケージのルートフォルダ")
    source.add_argument("--stage-current", action="store_true", help="現在のコードから一時ポータブル配置を作成して検証")
    parser.add_argument("--models-dir", type=Path, default=None, help="実モデルディレクトリ（--stage-current 時）")
    parser.add_argument("--wav", type=Path, default=None, help="16kHz mono PCM16 日本語テスト音声 WAV")
    parser.add_argument("--expected-utterances", type=int, help="音声の期待確定発話数（付属の03.wavは1件）")
    parser.add_argument("--json", type=Path, default=None, help="結果 JSON の出力先")
    args = parser.parse_args()

    wav_path = args.wav.resolve() if args.wav else _default_wav()
    expected = args.expected_utterances
    if expected is None:
        try:
            known_fixture = wav_path == _default_wav().resolve()
        except FileNotFoundError:
            known_fixture = False
        if not known_fixture:
            parser.error("独自の音声には --expected-utterances で確定発話数を指定してください")
        expected = 1
    if expected < 1:
        parser.error("--expected-utterances は1以上を指定してください")
    if args.json:
        if args.package_dir:
            protected = [args.package_dir / "app", args.package_dir / "data"]
        else:
            models = args.models_dir or load_config(ROOT / "config.yaml").models.resolved_dir
            protected = [models, ROOT / "server", ROOT / "web"]
        try:
            check_output_paths([args.json], [wav_path, ROOT / "config.yaml"], protected)
        except ValueError as error:
            parser.error(str(error))
    report = run_smoke(
        package_dir=args.package_dir.resolve() if args.package_dir else None,
        stage_current=args.stage_current,
        models_dir=args.models_dir,
        wav_path=wav_path,
        expected_utterances=expected,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
