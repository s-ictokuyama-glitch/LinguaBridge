from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import math
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

import numpy as np

from server.asr.base import ASREngine, ASRResult
from server.asr.hotwords import ContextGraph, ContextState, HotwordEntry, load_hotwords
from server.hardware import AsrDevice, CPU_PROVIDER, provider_to_device, select_onnx_providers

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
HOP_LENGTH = 160
FFT_SIZE = 512
MANIFEST_SHA256 = "93a64b20a6270fc6a75a897a869aa8d24594580321fb7e0ec814e2a5fe09e83d"
FORMATS = {"int4": "int4-onecomp", "int8": "int8"}
_FINGERPRINT_SAMPLE_BYTES = 4096
_BEAM_SIZE = 3
_ROOT_BRANCH_MARGIN = 3.0
_ACTIVE_BEAM_MARGIN = 4.0
_SILENCE_BLANK_MARGIN = 2.0
_ALT_DURATION_MARGIN = 3.0
_ACTIVE_BLANK_MARGIN = 2.5

FileFingerprint = tuple[int, int, bytes, bytes]


def _available_cpu_count() -> int:
    """プロセスに割り当てられた論理 CPU 数を返す（アフィニティ制限も反映）。"""
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            get_current_process = kernel32.GetCurrentProcess
            get_current_process.argtypes = []
            get_current_process.restype = ctypes.c_void_p
            get_affinity = kernel32.GetProcessAffinityMask
            get_affinity.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
            ]
            get_affinity.restype = ctypes.c_int
            proc_mask = ctypes.c_size_t()
            sys_mask = ctypes.c_size_t()
            if get_affinity(
                get_current_process(),
                ctypes.byref(proc_mask),
                ctypes.byref(sys_mask),
            ):
                count = int(proc_mask.value).bit_count()
                if count > 0:
                    return count
        except Exception:
            pass
    elif hasattr(os, "sched_getaffinity"):
        try:
            count = len(os.sched_getaffinity(0))
            if count > 0:
                return count
        except OSError:
            pass
    return max(1, os.cpu_count() or 1)


@dataclass(slots=True)
class _BeamHyp:
    score: float
    tokens: tuple[int, ...]
    projection: np.ndarray
    kda: np.ndarray
    conv: np.ndarray
    ctx: ContextState


_T = TypeVar("_T")


def _beam_order(
    items: list[_T],
    graph: ContextGraph,
    score: Callable[[_T], float],
    context: Callable[[_T], ContextState],
) -> Iterator[_T]:
    """未完成の用語が外れたときの首位を1枠残し、残りは仮加点込みで選ぶ。"""
    items.sort(key=score, reverse=True)
    best = items[0]
    cutoff = score(best) - _ACTIVE_BEAM_MARGIN
    if len(items) > 1 and context(best).node_score:
        best = max(items, key=lambda item: score(item) + graph.finalize(context(item)))
    yield best
    for item in items:
        if score(item) < cutoff:
            break
        if item is not best:
            yield item


@dataclass(frozen=True)
class VerifiedSnapshot:
    model_dir: Path
    quantization: Literal["int4", "int8"]
    manifest_sha256: str
    paths: dict[str, Path]
    fingerprints: dict[str, FileFingerprint]


_VERIFIED_CACHE: dict[
    tuple[Path, Literal["int4", "int8"], tuple[str, ...], str],
    VerifiedSnapshot,
] = {}


def _file_fingerprint(path: Path) -> FileFingerprint:
    stat = path.stat()
    with path.open("rb") as stream:
        head = stream.read(_FINGERPRINT_SAMPLE_BYTES)
        if stat.st_size > _FINGERPRINT_SAMPLE_BYTES:
            stream.seek(stat.st_size - _FINGERPRINT_SAMPLE_BYTES)
            tail = stream.read(_FINGERPRINT_SAMPLE_BYTES)
        else:
            tail = head
    return (stat.st_size, stat.st_mtime_ns, head, tail)


def _snapshot_valid(
    model_dir: Path,
    quantization: Literal["int4", "int8"],
    snapshot: VerifiedSnapshot,
) -> bool:
    if (
        snapshot.model_dir != model_dir.resolve()
        or snapshot.quantization != quantization
        or snapshot.manifest_sha256 != MANIFEST_SHA256
    ):
        return False
    try:
        return all(
            _file_fingerprint(model_dir / name) == expected
            for name, expected in snapshot.fingerprints.items()
        )
    except OSError:
        return False


def _chunks(audio: np.ndarray) -> Iterator[np.ndarray]:
    target = 28 * SAMPLE_RATE
    search = 2 * SAMPLE_RATE
    half_window = SAMPLE_RATE // 20
    while audio.size > target:
        first_cut = target - search
        last_cut = min(target + search, audio.size - half_window)
        local = audio[first_cut - half_window : last_cut + half_window]
        energy = np.concatenate(([0.0], np.cumsum(local.astype(np.float64) ** 2)))
        window = 2 * half_window
        cut = first_cut + int(np.argmin(energy[window:] - energy[:-window]))
        yield audio[:cut]
        audio = audio[cut:]
    yield audio


def verified_model_paths(
    model_dir: Path,
    quantization: Literal["int4", "int8"],
    *,
    additional_files: tuple[str, ...] = (),
    verified_snapshot: VerifiedSnapshot | None = None,
) -> dict[str, Path]:
    resolved_dir = model_dir.resolve()
    if (
        verified_snapshot is not None
        and not additional_files
        and _snapshot_valid(resolved_dir, quantization, verified_snapshot)
    ):
        return dict(verified_snapshot.paths)
    cache_key = (resolved_dir, quantization, additional_files, MANIFEST_SHA256)
    cached = _VERIFIED_CACHE.get(cache_key)
    if cached is not None and _snapshot_valid(resolved_dir, quantization, cached):
        return dict(cached.paths)

    manifest_path = model_dir / "manifest.json"
    try:
        manifest_bytes = manifest_path.read_bytes()
        if hashlib.sha256(manifest_bytes).hexdigest() != MANIFEST_SHA256:
            raise ValueError(f"Haas-ja の manifest が固定版と一致しません: {manifest_path}")
        manifest = json.loads(manifest_bytes)
        encoder = manifest["formats"][FORMATS[quantization]]["encoder"]
        files = {"encoder": encoder, "weights": f"{encoder}.data", **manifest["common"]}
        fingerprints: dict[str, FileFingerprint] = {
            "manifest.json": _file_fingerprint(manifest_path),
        }
        for name in (*files.values(), *additional_files):
            path = model_dir / name
            expected = manifest["files"][name]
            if path.stat().st_size != expected["bytes"]:
                raise ValueError(f"Haas-ja モデルのサイズが一致しません: {path}")
            with path.open("rb") as stream:
                sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
            if sha256 != expected["sha256"]:
                raise ValueError(f"Haas-ja モデルの SHA256 が一致しません: {path}")
            fingerprints[name] = _file_fingerprint(path)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Haas-ja の必須ファイルが見つかりません: {exc.filename}") from exc
    paths = {key: resolved_dir / name for key, name in files.items()}
    _VERIFIED_CACHE[cache_key] = VerifiedSnapshot(
        model_dir=resolved_dir,
        quantization=quantization,
        manifest_sha256=MANIFEST_SHA256,
        paths=dict(paths),
        fingerprints=fingerprints,
    )
    return paths


def verify_and_snapshot(
    model_dir: Path, quantization: Literal["int4", "int8"],
) -> VerifiedSnapshot:
    verified_model_paths(model_dir, quantization)
    return _VERIFIED_CACHE[(model_dir.resolve(), quantization, (), MANIFEST_SHA256)]


class _HaasDecoder:
    def __init__(
        self,
        paths: dict[str, Path],
        threads: int,
        *,
        providers: Sequence[str] | None = None,
        hotwords: Sequence[HotwordEntry] = (),
        hotwords_score: float = 3.0,
    ) -> None:
        import onnxruntime as ort  # type: ignore[import-untyped]

        encoder_providers = list(providers) if providers else [CPU_PROVIDER]
        available_cpus = _available_cpu_count()
        enc_threads = max(1, min(threads, available_cpus))
        pred_threads = max(1, min(enc_threads, 2))
        joint_threads = max(1, min(enc_threads, 4))

        def session(
            key: str,
            num_threads: int,
            session_providers: list[str],
        ) -> ort.InferenceSession:
            options = ort.SessionOptions()
            options.intra_op_num_threads = num_threads
            options.inter_op_num_threads = 1
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
            options.add_session_config_entry("session.set_denormal_as_zero", "1")
            return ort.InferenceSession(str(paths[key]), options, providers=session_providers)

        frontend = json.loads(paths["frontend"].read_text(encoding="utf-8"))
        self._window = np.zeros(FFT_SIZE, dtype=np.float64)
        window = frontend["window"]
        offset = (FFT_SIZE - len(window)) // 2
        self._window[offset : offset + len(window)] = window
        self._mel_filter = np.asarray(frontend["mel_filter"], dtype=np.float32)
        self._preemphasis = np.float32(frontend["preemph"])
        self._log_floor = np.float32(frontend["log_zero_guard_value"])
        self._pad_to = frontend["pad_to"]

        decoding = json.loads(paths["decoding"].read_text(encoding="utf-8"))
        self._blank = decoding["blank_id"]
        self._durations = decoding["durations"]
        self._max_symbols = decoding["max_symbols"]
        tokens = json.loads(paths["tokens"].read_text(encoding="utf-8"))
        self._pieces = tokens["pieces"]
        self._unknown = tokens["unk_id"]
        self._token_buf = np.empty(1, dtype=np.int64)

        self._context_graph: ContextGraph | None = None
        self._root_tokens_arr: np.ndarray | None = None
        if hotwords:
            graph = ContextGraph(self._pieces, hotwords, hotwords_score)
            if not graph.empty:
                self._context_graph = graph
                self._root_tokens_arr = np.asarray(graph.root_tokens, dtype=np.int64)

        self._encoder = session("encoder", enc_threads, encoder_providers)
        self._prediction = session("prediction", pred_threads, [CPU_PROVIDER])
        self._joint = session("joint", joint_threads, [CPU_PROVIDER])
        active_providers = (
            self._encoder.get_providers()
            if hasattr(self._encoder, "get_providers")
            else encoder_providers
        )
        self.active_provider = str(active_providers[0]) if active_providers else CPU_PROVIDER
        self._start = self._predict(
            self._blank,
            np.zeros((2, 1, 5, 64, 64), dtype=np.float32),
            np.zeros((2, 1, 3, 320, 4), dtype=np.float32),
        )

    def _features(self, audio: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if audio.size < 2 * HOP_LENGTH:
            audio = np.pad(audio, (0, 2 * HOP_LENGTH - audio.size))
        valid = audio.size // HOP_LENGTH
        samples = audio.copy()
        samples[1:] -= self._preemphasis * audio[:-1]
        padded = np.pad(samples, FFT_SIZE // 2)
        frames = np.lib.stride_tricks.sliding_window_view(padded, FFT_SIZE)[::HOP_LENGTH]
        power = (np.abs(np.fft.rfft(frames * self._window)) ** 2).astype(np.float32)
        mel = np.log(self._mel_filter @ power.T + self._log_floor)
        active = mel[:, :valid]
        mel[:, :valid] = (active - active.mean(axis=1, keepdims=True)) / (
            active.std(axis=1, ddof=1, keepdims=True) + np.float32(1e-5)
        )
        mel[:, valid:] = 0
        mel = np.pad(mel, ((0, 0), (0, -mel.shape[1] % self._pad_to)))
        return np.ascontiguousarray(mel[None]), np.array([valid], dtype=np.int64)

    def _predict(
        self, token: int, kda: np.ndarray, conv: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        token_buf = getattr(self, "_token_buf", None)
        if token_buf is None:
            token_arr = np.array([token], dtype=np.int64)
        else:
            token_buf[0] = token
            token_arr = token_buf
        projection, kda, conv = self._prediction.run(
            ["pred_proj", "kda_state_out", "conv_state_out"],
            {"token": token_arr, "kda_state": kda, "conv_state": conv},
        )
        return projection, kda, conv

    def _decode(self, encoded: np.ndarray) -> Iterator[int]:
        projection, kda, conv = self._start
        frame = symbols_at_frame = 0
        blank = self._blank
        durations = self._durations
        joint_run = self._joint.run
        while frame < len(encoded):
            (logits,) = joint_run(
                ["logits"], {"enc_frame": encoded[frame : frame + 1], "pred_proj": projection},
            )
            scores = logits[0]
            token = int(np.argmax(scores[: blank + 1]))
            duration = durations[int(np.argmax(scores[blank + 1 :]))]
            if token != self._blank:
                yield token
                projection, kda, conv = self._predict(token, kda, conv)
                symbols_at_frame += 1
            if duration or token == self._blank or symbols_at_frame >= self._max_symbols:
                frame += max(1, duration)
                symbols_at_frame = 0

    def _decode_with_hotwords(self, encoded: np.ndarray, graph: ContextGraph) -> Iterator[int]:
        """Aho-Corasick 文脈グラフを用いた適応的コンパクトビーム探索。

        hotword の先頭トークンが音響的マージン内に入ったフレームだけビームを分岐し、
        それ以外のフレームは単一ビームの高速経路で処理する。
        """
        total_frames = len(encoded)
        if total_frames == 0:
            return
        blank = self._blank
        durations = self._durations
        max_symbols = self._max_symbols
        joint_run = self._joint.run
        root = graph.root
        root_tokens_arr = self._root_tokens_arr
        if root_tokens_arr is None:
            root_tokens_arr = np.asarray(graph.root_tokens, dtype=np.int64)
        max_token_score = graph.max_token_score
        root_gap = _ROOT_BRANCH_MARGIN + max_token_score
        active_gap = _ACTIVE_BEAM_MARGIN + max_token_score

        start_proj, start_kda, start_conv = self._start
        buckets: list[list[_BeamHyp]] = [[] for _ in range(total_frames + 1)]
        buckets[0].append(_BeamHyp(0.0, (), start_proj, start_kda, start_conv, root))
        in_flight = 1

        for frame in range(total_frames):
            hyps = buckets[frame]
            if not hyps:
                continue
            buckets[frame] = []
            in_flight -= len(hyps)

            if len(hyps) > 1:
                kept: list[_BeamHyp] = []
                seen_root = False
                seen_keys: set[tuple[tuple[int, ...], int]] = set()
                for hyp in _beam_order(hyps, graph, lambda item: item.score, lambda item: item.ctx):
                    if hyp.ctx is root:
                        if seen_root:
                            continue
                        seen_root = True
                    else:
                        key = (hyp.tokens, hyp.ctx.id)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                    kept.append(hyp)
                    if len(kept) >= _BEAM_SIZE:
                        break
                hyps = kept

            enc_slice = encoded[frame : frame + 1]
            active = hyps
            for sym in range(max_symbols):
                if not active:
                    break
                if len(active) == 1:
                    (logits_2d,) = joint_run(
                        ["logits"], {"enc_frame": enc_slice, "pred_proj": active[0].projection},
                    )
                else:
                    logits_2d = np.vstack([
                        joint_run(
                            ["logits"], {"enc_frame": enc_slice, "pred_proj": hyp.projection},
                        )[0]
                        for hyp in active
                    ])

                # 単一ビームかつ他フレームの未合流候補が無いときは、hotword 候補が無ければ即座に貪欲進行する
                if len(active) == 1 and in_flight == 0 and active[0].ctx is root:
                    scores = logits_2d[0]
                    tok_scores = scores[: blank + 1]
                    top1 = int(np.argmax(tok_scores))
                    top1_val = float(tok_scores[top1])
                    is_confident_silence = (
                        top1 == blank
                        and (top1_val - float(np.max(tok_scores[:blank])) > _SILENCE_BLANK_MARGIN)
                    )
                    if is_confident_silence or not np.any(
                        tok_scores[root_tokens_arr] >= top1_val - root_gap
                    ):
                        dur = durations[int(np.argmax(scores[blank + 1 :]))]
                        sole = active[0]
                        sole.score = 0.0
                        if top1 == blank:
                            dest = min(total_frames, frame + max(1, dur))
                            buckets[dest].append(sole)
                            in_flight += 1
                            active = []
                        else:
                            nproj, nkda, nconv = self._predict(top1, sole.kda, sole.conv)
                            next_hyp = _BeamHyp(0.0, sole.tokens + (top1,), nproj, nkda, nconv, root)
                            if dur == 0 and sym + 1 < max_symbols:
                                active = [next_hyp]
                            else:
                                dest = min(total_frames, frame + max(1, dur))
                                buckets[dest].append(next_hyp)
                                in_flight += 1
                                active = []
                        continue

                tok_logits = logits_2d[:, : blank + 1]
                dur_logits = logits_2d[:, blank + 1 :]
                tok_max = tok_logits.max(axis=1)
                tok_lse = tok_max + np.log(
                    np.exp(tok_logits - tok_max[:, None]).sum(axis=1)
                )
                dur_max = dur_logits.max(axis=1, keepdims=True)
                dur_logp = dur_logits - (
                    dur_max + np.log(np.exp(dur_logits - dur_max).sum(axis=1, keepdims=True))
                )

                # (score, is_blank, hyp_idx, token, duration, next_ctx)
                candidates: list[tuple[float, bool, int, int, int, ContextState]] = []
                for hi, hyp in enumerate(active):
                    raw_tok = tok_logits[hi]
                    lse = float(tok_lse[hi])
                    dlp = dur_logp[hi]
                    best_d_idx = int(np.argmax(dlp))
                    best_d = durations[best_d_idx]
                    best_d_lp = float(dlp[best_d_idx])
                    top1 = int(np.argmax(raw_tok))
                    top1_val = float(raw_tok[top1])

                    blank_val = float(raw_tok[blank])
                    if top1 == blank or (
                        hyp.ctx is not root and blank_val >= top1_val - _ACTIVE_BLANK_MARGIN
                    ):
                        candidates.append(
                            (hyp.score + (blank_val - lse) + best_d_lp, True, hi, blank, max(1, best_d), hyp.ctx)
                        )

                    cand_tokens: set[int] = set()
                    if top1 != blank:
                        cand_tokens.add(top1)
                    if hyp.ctx is not root:
                        active_thresh = top1_val - active_gap
                        cur = hyp.ctx
                        while cur is not root:
                            for next_tok in cur.next:
                                if float(raw_tok[next_tok]) >= active_thresh:
                                    cand_tokens.add(next_tok)
                            cur = cur.fail
                    if hyp.ctx is root or not hyp.ctx.next or hyp.ctx.is_end:
                        is_confident_silence = (
                            top1 == blank
                            and (top1_val - float(np.max(raw_tok[:blank])) > _SILENCE_BLANK_MARGIN)
                        )
                        if not is_confident_silence:
                            root_scores = raw_tok[root_tokens_arr]
                            for idx in np.flatnonzero(root_scores >= top1_val - root_gap):
                                cand_tokens.add(int(root_tokens_arr[idx]))

                    for cand_tok in cand_tokens:
                        next_ctx, delta = graph.step(hyp.ctx, cand_tok)
                        base_score = hyp.score + (float(raw_tok[cand_tok]) - lse) + delta
                        candidates.append((base_score + best_d_lp, False, hi, cand_tok, best_d, next_ctx))
                        if next_ctx is not root and best_d >= 2:
                            for di, dval in enumerate(durations):
                                if (
                                    di != best_d_idx
                                    and dval < best_d
                                    and float(dlp[di]) >= best_d_lp - _ALT_DURATION_MARGIN
                                ):
                                    candidates.append(
                                        (base_score + float(dlp[di]), False, hi, cand_tok, dval, next_ctx)
                                    )

                if not candidates:
                    break
                ranked = _beam_order(candidates, graph, lambda item: item[0], lambda item: item[5])

                next_same_frame: list[_BeamHyp] = []
                pred_cache: dict[tuple[int, int], tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
                stay_count = adv_count = 0
                adv_has_root = False
                for sc, is_blank, hi, cand_tok, dur, next_ctx in ranked:
                    hyp = active[hi]
                    if is_blank:
                        if adv_count >= _BEAM_SIZE:
                            continue
                        if hyp.ctx is root:
                            if adv_has_root:
                                continue
                            adv_has_root = True
                        adv_count += 1
                        dest = min(total_frames, frame + max(1, dur))
                        buckets[dest].append(
                            _BeamHyp(sc, hyp.tokens, hyp.projection, hyp.kda, hyp.conv, hyp.ctx)
                        )
                        in_flight += 1
                    else:
                        stays = dur == 0 and sym + 1 < max_symbols
                        if stays:
                            if stay_count >= _BEAM_SIZE:
                                continue
                            stay_count += 1
                        else:
                            if adv_count >= _BEAM_SIZE:
                                continue
                            if next_ctx is root:
                                if adv_has_root:
                                    continue
                                adv_has_root = True
                            adv_count += 1
                        pkey = (hi, cand_tok)
                        predicted = pred_cache.get(pkey)
                        if predicted is None:
                            predicted = self._predict(cand_tok, hyp.kda, hyp.conv)
                            pred_cache[pkey] = predicted
                        nproj, nkda, nconv = predicted
                        next_hyp = _BeamHyp(sc, hyp.tokens + (cand_tok,), nproj, nkda, nconv, next_ctx)
                        if stays:
                            next_same_frame.append(next_hyp)
                        else:
                            dest = min(total_frames, frame + max(1, dur))
                            buckets[dest].append(next_hyp)
                            in_flight += 1
                    if stay_count >= _BEAM_SIZE and adv_count >= _BEAM_SIZE:
                        break
                active = next_same_frame

        final_hyps = buckets[total_frames]
        if not final_hyps:
            return
        best = max(final_hyps, key=lambda item: item.score + graph.finalize(item.ctx))
        yield from best.tokens

    def _text(self, ids: Iterator[int]) -> str:
        text = []
        pending = bytearray()
        for token in ids:
            piece = self._pieces[token]
            if piece.startswith("<0x") and piece.endswith(">") and len(piece) == 6:
                pending.append(int(piece[3:5], 16))
                continue
            if pending:
                text.append(pending.decode("utf-8", errors="replace"))
                pending.clear()
            text.append(" ⁇ " if token == self._unknown else piece.replace("▁", " "))
        text.append(pending.decode("utf-8", errors="replace"))
        return "".join(text).strip()

    def transcribe(self, audio: np.ndarray) -> str:
        mel, length = self._features(audio)
        encoded, frames = self._encoder.run(
            ["enc_proj", "enc_length"], {"mel": mel, "mel_length": length},
        )
        enc = np.ascontiguousarray(encoded[0, : int(frames[0])])
        graph = getattr(self, "_context_graph", None)
        ids = self._decode_with_hotwords(enc, graph) if graph is not None else self._decode(enc)
        return self._text(ids)


class HaasOnnxEngine(ASREngine):
    def __init__(
        self,
        model_dir: Path,
        *,
        quantization: Literal["int4", "int8"] = "int4",
        num_threads: int = 4,
        device: AsrDevice = "cpu",
        verified_snapshot: VerifiedSnapshot | None = None,
        hotwords_file: Path | None = None,
        hotwords: Sequence[HotwordEntry] | None = None,
        hotwords_score: float = 3.0,
    ) -> None:
        if not math.isfinite(hotwords_score) or hotwords_score < 0.0:
            raise ValueError(f"hotwords_score は0以上の有限値にしてください: {hotwords_score}")
        self._model_dir = model_dir
        self._quantization = quantization
        self._num_threads = num_threads or 4
        self._device: AsrDevice = device
        self._active_provider = CPU_PROVIDER
        self._verified_snapshot = verified_snapshot
        if hotwords is not None:
            self._hotwords: tuple[HotwordEntry, ...] = tuple(hotwords)
        else:
            self._hotwords = load_hotwords(hotwords_file)
        self._hotwords_score = hotwords_score
        self._decoder: _HaasDecoder | None = None

    @property
    def verified_snapshot(self) -> VerifiedSnapshot | None:
        return self._verified_snapshot

    @property
    def hotwords(self) -> tuple[HotwordEntry, ...]:
        return self._hotwords

    @property
    def active_provider(self) -> str:
        return self._active_provider

    @property
    def active_device(self) -> str:
        return provider_to_device(self._active_provider)

    def warmup(self) -> None:
        if self._decoder is None:
            paths = verified_model_paths(
                self._model_dir,
                self._quantization,
                verified_snapshot=self._verified_snapshot,
            )
            providers = select_onnx_providers(self._device)
            if providers != [CPU_PROVIDER]:
                try:
                    decoder = _HaasDecoder(
                        paths,
                        self._num_threads,
                        providers=providers,
                        hotwords=self._hotwords,
                        hotwords_score=self._hotwords_score,
                    )
                    decoder.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))
                    self._decoder = decoder
                    self._active_provider = decoder.active_provider
                    return
                except Exception as exc:
                    logger.warning(
                        "音声認識のオフロード初期化（%s）に失敗したため CPU にフォールバックします: %s",
                        providers[0],
                        exc,
                    )
            decoder = _HaasDecoder(
                paths,
                self._num_threads,
                providers=[CPU_PROVIDER],
                hotwords=self._hotwords,
                hotwords_score=self._hotwords_score,
            )
            decoder.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))
            self._decoder = decoder
            self._active_provider = decoder.active_provider

    def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
        if sample_rate != SAMPLE_RATE:
            raise ValueError(f"サンプルレートは{SAMPLE_RATE}固定（got {sample_rate}）")
        if pcm16.size == 0:
            return ASRResult(text="", no_speech_prob=1.0)
        self.warmup()
        assert self._decoder is not None
        audio = pcm16.astype(np.float32) / 32768.0
        text = "".join(self._decoder.transcribe(chunk) for chunk in _chunks(audio))
        return ASRResult(text=text) if text else ASRResult(text="", no_speech_prob=1.0)
