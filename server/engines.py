"""設定に従って音声認識と翻訳のエンジンを構築する。"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from server.asr.base import ASREngine
from server.asr.fake_engine import FakeASREngine
from server.config import AppConfig
from server.model_files import require_model_files
from server.mt.base import TranslationEngine
from server.mt.fake_engine import FakeTranslationEngine

if TYPE_CHECKING:
    from server.asr.haas_onnx_engine import VerifiedSnapshot
    from server.asr.hotwords import HotwordEntry


def build_asr_engine(
    config: AppConfig,
    *,
    haas_verified_snapshot: VerifiedSnapshot | None = None,
    haas_hotwords: tuple[HotwordEntry, ...] | None = None,
) -> ASREngine:
    if config.asr.engine == "fake":
        return FakeASREngine()
    if config.asr.engine == "faster-whisper":
        # 遅延import: fake構成やテストでは faster-whisper を要求しない
        from server.asr.fw_engine import FasterWhisperEngine

        model_dir = config.models.resolve(config.asr.model)
        require_model_files(model_dir, 10_000_000, "ASRモデル")
        return FasterWhisperEngine(
            model_dir,
            compute_type=config.asr.compute_type,
            language=config.asr.language,
            cpu_threads=config.asr.cpu_threads,
        )
    if config.asr.engine == "sherpa":
        # 遅延import: 他構成では sherpa-onnx を要求しない
        from server.asr.sherpa_engine import SherpaOnnxEngine

        model_dir = config.models.resolve(config.asr.sherpa.model)
        require_model_files(model_dir, 10_000_000, "ASRモデル")
        hotwords = config.asr.sherpa.resolved_hotwords_file()
        return SherpaOnnxEngine(
            model_dir,
            num_threads=config.asr.cpu_threads,
            decoding_method=config.asr.sherpa.decoding_method,
            lead_in_ms=config.asr.sherpa.lead_in_ms,
            hotwords_file=hotwords,
            hotwords_score=config.asr.sherpa.hotwords_score,
            blank_penalty=config.asr.sherpa.blank_penalty,
            refill_gap_s=config.asr.sherpa.refill_gap_s,
        )
    if config.asr.engine == "haas-sherpa":
        from server.asr.haas_sherpa_engine import HaasSherpaEngine

        haas = config.asr.haas_sherpa
        return HaasSherpaEngine(
            config.models.resolve(haas.model),
            num_threads=config.asr.cpu_threads,
            decoding_method=haas.decoding_method,
            hotwords_file=haas.resolved_hotwords_file(),
            hotwords_score=haas.hotwords_score,
        )
    if config.asr.engine == "haas-onnx":
        from server.asr.haas_onnx_engine import HaasOnnxEngine, verify_and_snapshot
        from server.asr.hotwords import load_hotwords

        onnx = config.asr.haas_onnx
        model_dir = config.models.resolve(onnx.model)
        snapshot = (
            haas_verified_snapshot
            if haas_verified_snapshot is not None
            else verify_and_snapshot(model_dir, onnx.quantization)
        )
        loaded_hotwords = (
            haas_hotwords
            if haas_hotwords is not None
            else load_hotwords(onnx.resolved_hotwords_file())
        )
        return HaasOnnxEngine(
            model_dir,
            quantization=onnx.quantization,
            num_threads=onnx.cpu_threads if onnx.cpu_threads is not None else config.asr.cpu_threads,
            device=onnx.device,
            verified_snapshot=snapshot,
            hotwords=loaded_hotwords,
            hotwords_score=onnx.hotwords_score,
        )
    raise NotImplementedError(f"未知のASRエンジン: '{config.asr.engine}'")


def asr_engine_factory(config: AppConfig, engine: ASREngine) -> Callable[[], ASREngine]:
    snapshot = getattr(engine, "verified_snapshot", None)
    hotwords = getattr(engine, "hotwords", None)
    if snapshot is not None and hotwords is not None:
        return partial(
            build_asr_engine,
            config,
            haas_verified_snapshot=snapshot,
            haas_hotwords=hotwords,
        )
    if snapshot is not None:
        return partial(build_asr_engine, config, haas_verified_snapshot=snapshot)
    if hotwords is not None:
        return partial(build_asr_engine, config, haas_hotwords=hotwords)
    return partial(build_asr_engine, config)


def _require_language_coverage(config: AppConfig, supported: set[str]) -> None:
    missing = set(config.language_codes) - supported
    if missing:
        # 対応外言語を設定したまま起動しない（E-14 は join 時にも検証される）
        raise ValueError(
            f"翻訳モデルが未対応の言語が languages にある: {sorted(missing)}"
        )


def build_mt_engine(
    config: AppConfig, *, hymt_glossary: tuple[str, ...] | None = None,
) -> TranslationEngine:
    # 言語カバレッジ検証 → モデルファイル検証 → 構築、の順（設定ミスを先に報告する）
    if config.mt.engine == "fake":
        return FakeTranslationEngine(config.language_codes)
    if config.mt.engine == "nllb":
        # 遅延import: 使わないエンジンの依存を要求しない
        from server.mt.nllb_engine import NLLB_LANG_CODES, NllbEngine

        _require_language_coverage(config, set(NLLB_LANG_CODES))
        model_dir = config.models.resolve(config.mt.nllb.model_dir)
        tokenizer_dir = config.models.resolve(config.mt.nllb.tokenizer_dir)
        require_model_files(model_dir, 100_000_000, "翻訳モデル",
                            translation_models_dir=config.models.resolved_dir)
        require_model_files(tokenizer_dir, 100_000, "翻訳モデル",
                            translation_models_dir=config.models.resolved_dir)
        return NllbEngine(model_dir, tokenizer_dir, beam_size=config.mt.nllb.beam_size)
    if config.mt.engine == "hy-mt2":
        from server.mt.glossary import load_glossary
        from server.mt.hymt_engine import HyMt2Engine
        from server.mt.languages import resolve_hymt_lang_labels

        lang_labels = resolve_hymt_lang_labels(config.languages)
        gguf_path = config.models.resolve(config.mt.hy_mt2.gguf_path)
        require_model_files(gguf_path, 500_000_000, "翻訳モデル",
                            translation_models_dir=config.models.resolved_dir)
        glossary = (
            hymt_glossary
            if hymt_glossary is not None
            else load_glossary(config.mt.resolved_glossary_file())
        )
        return HyMt2Engine(
            gguf_path,
            threads=config.mt.hy_mt2.threads,
            temperature=config.mt.hy_mt2.temperature,
            max_tokens_cap=config.mt.hy_mt2.max_tokens_cap,
            glossary=glossary,
            lang_labels=lang_labels,
            threads_batch=config.mt.hy_mt2.threads_batch,
            n_batch=config.mt.hy_mt2.n_batch,
            offload=config.mt.hy_mt2.offload,
            n_gpu_layers=config.mt.hy_mt2.n_gpu_layers,
        )
    raise ValueError("未知の翻訳エンジンです。設定を確認してください")


def mt_engine_factory(config: AppConfig, engine: TranslationEngine) -> Callable[[], TranslationEngine]:
    glossary = getattr(engine, "glossary", None)
    if glossary is not None:
        return partial(build_mt_engine, config, hymt_glossary=glossary)
    return partial(build_mt_engine, config)
