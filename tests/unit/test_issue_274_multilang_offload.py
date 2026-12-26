"""Issue #274: 設定ベースの多言語レジストリ・同時3言語スケジューリング・任意オフロード安全フォールバック・UIフォールバック。"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from pydantic import ValidationError

from server.asr import haas_onnx_engine as haas_mod
from server.asr.fake_engine import FakeASREngine
from server.caption_delivery import CaptionDelivery
from server.config import (
    AppConfig,
    HyMt2Config,
    Language,
    LimitsConfig,
    ModelsConfig,
    MtConfig,
    load_config,
)
from server.engines import build_mt_engine
from server.hardware import (
    CPU_PROVIDER,
    DML_PROVIDER,
    OPENVINO_PROVIDER,
    QNN_PROVIDER,
    detect_hardware,
    select_llama_gpu_layers,
    select_onnx_providers,
)
from server.main import create_app
from server.model_files import TranslationModelError
from server.mt.fake_engine import FakeTranslationEngine
from server.mt.hymt_engine import HYMT_LANG_LABELS, HyMt2Engine
from server.mt.languages import resolve_hymt_lang_labels
from server.publication import Publication
from server.recorder import SessionRecorder
from server.roster import Roster
from server.turn.assembler import Turn
from tests.helpers import RecordingSocket, TestClient, make_ws_test_config
from tests.net_guard import guard_network

ROOT = Path(__file__).resolve().parents[2]


def test_default_config_keeps_two_languages_and_safe_defaults():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.language_codes == ["en", "zh"]
    assert cfg.asr.haas_onnx.device == "cpu"
    assert cfg.mt.hy_mt2.offload == "cpu"
    assert cfg.mt.hy_mt2.n_gpu_layers == 0
    assert cfg.mt.hy_mt2.threads_batch is None
    assert cfg.mt.hy_mt2.n_batch == 512
    assert cfg.limits.idle_unload_s == 0.0


def test_limits_rejects_negative_or_nonfinite_idle_unload():
    for bad in (-0.1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            LimitsConfig(idle_unload_s=bad)


@pytest.mark.parametrize("codes", [("ja",), ("JA",), ("en", "EN"), ("zh-tw", "zh-TW")])
def test_languages_cannot_overwrite_original_or_other_transcripts(codes):
    languages = [Language(code=code, label=code, prompt_name=code) for code in codes]
    with pytest.raises(ValidationError, match="languages"):
        AppConfig(languages=languages)


def test_language_variants_with_distinct_transcripts_keep_their_codes():
    languages = [Language(code=code, label=code) for code in ("en", "zh", "zh-tw")]
    assert AppConfig(languages=languages).language_codes == ["en", "zh", "zh-tw"]


def test_multilang_registry_resolves_builtin_and_custom_prompt_names():
    for code in ("en", "zh", "zh-tw", "ko", "vi", "es", "pt", "fr", "de", "id", "th", "fil"):
        assert code in HYMT_LANG_LABELS

    langs = [
        Language(code="en", label="English"),
        Language(code="zh", label="中文（简体）"),
        Language(code="ko", label="한국어"),
        Language(code="tl", label="Tagalog", prompt_name="Tagalog"),
    ]
    resolved = resolve_hymt_lang_labels(langs)
    assert resolved == {
        "en": "English",
        "zh": "Simplified Chinese",
        "ko": "Korean",
        "tl": "Tagalog",
    }

    with pytest.raises(ValueError, match="xx"):
        resolve_hymt_lang_labels([Language(code="en", label="English"), Language(code="xx", label="Unknown")])


def test_hymt_engine_accepts_dynamic_languages_and_custom_batch_threads(tmp_path: Path, monkeypatch):
    gguf = tmp_path / "hy-mt2" / "Hy-MT2-1.8B-Q4_K_M.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(b"stub")

    prompts: list[str] = []
    llm = Mock()
    llm.metadata = {"tokenizer.chat_template": "template"}
    llm.tokenize.return_value = [1, 2, 3]

    def fake_chat(*, messages, **_kwargs):
        prompts.append(messages[0]["content"])
        return {"choices": [{"message": {"content": "translated"}}]}

    llm.create_chat_completion.side_effect = fake_chat
    llama_cls = Mock(return_value=llm)
    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=llama_cls))
    monkeypatch.setattr("server.mt.hymt_engine.load_cpu_backends", lambda: None)

    # Configure only ko + custom tl (without en!) to prove warmup does not hardcode "en"
    config = AppConfig(
        models=ModelsConfig(dir=str(tmp_path)),
        mt=MtConfig(
            engine="hy-mt2",
            hy_mt2=HyMt2Config(threads=4, threads_batch=3, n_batch=256),
        ),
        languages=[
            Language(code="ko", label="한국어"),
            Language(code="tl", label="Tagalog", prompt_name="Tagalog"),
        ],
    )
    monkeypatch.setattr("server.engines.require_model_files", lambda *args, **kwargs: None)
    engine = build_mt_engine(config)
    assert isinstance(engine, HyMt2Engine)
    assert engine.supported_languages() == ["ko", "tl"]

    engine.warmup()
    assert llama_cls.call_args.kwargs["n_threads"] == 4
    assert llama_cls.call_args.kwargs["n_threads_batch"] == 3
    assert llama_cls.call_args.kwargs["n_batch"] == 256
    assert llama_cls.call_args.kwargs["n_gpu_layers"] == 0
    assert engine.active_device == "cpu"
    assert "Korean" in prompts[0]

    assert engine.translate("光合成の説明です。", "tl") == "translated"
    assert "Tagalog" in prompts[-1]

    with pytest.raises(ValueError, match="en"):
        engine.translate("光合成の説明です。", "en")


def test_api_config_excludes_internal_prompt_name():
    config = make_ws_test_config()
    config.languages = [
        Language(code="en", label="English"),
        Language(code="ko", label="한국어", prompt_name="Korean"),
    ]
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(config.language_codes),
    )
    with TestClient(app) as client:
        body = client.get("/api/config").json()
        assert body == {
            "languages": [
                {"code": "en", "label": "English"},
                {"code": "ko", "label": "한국어"},
            ]
        }


def test_fair_multilang_scheduling_rotates_start_language_and_records_three_languages(tmp_path: Path):
    async def scenario() -> list[tuple[str, str]]:
        config = AppConfig(
            mt=MtConfig(engine="fake", cache_size=0),
            languages=[
                Language(code="en", label="English"),
                Language(code="zh", label="中文（简体）"),
                Language(code="ko", label="한국어"),
            ],
        )
        roster = Roster(config.limits)
        mt = FakeTranslationEngine(config.language_codes)
        delivery = CaptionDelivery(
            roster, config, mt, notify_overload=lambda _c, _m: asyncio.sleep(0),
        )
        recorder = SessionRecorder(tmp_path, config.language_codes)
        sockets = {lang: RecordingSocket() for lang in ("en", "zh", "ko")}
        delivery.start()
        try:
            for lang, sock in sockets.items():
                await roster.add(sock, "student", lang)
            for idx in range(1, 7):
                turn = Turn(f"発話{idx}です。", 0.0, 1.0, 5, time.monotonic(), 1, "strong_end")
                utt = delivery.confirm(turn)
                recorder.add(utt)
                await delivery.publish(utt, closed_at=turn.closed_at)
            await delivery.drain(timeout=5.0)
        finally:
            await delivery.stop()
            await roster.aclose()

        saved = recorder.write(final=True)
        assert saved is not None
        for lang in ("ja", "en", "zh", "ko"):
            assert (saved / f"transcript.{lang}.md").is_file()
        return mt.calls

    calls = asyncio.run(scenario())
    # 6 utterances x 3 languages = 18 calls; each language gets equal 1st-slot turns (2 each)
    assert len(calls) == 18
    first_langs = [calls[i * 3][1] for i in range(6)]
    assert {lang: first_langs.count(lang) for lang in ("en", "ko", "zh")} == {
        "en": 2,
        "ko": 2,
        "zh": 2,
    }


def test_hardware_selection_and_offline_detection(caplog):
    with guard_network() as guard:
        caps = detect_hardware()
        assert CPU_PROVIDER in caps.onnx_providers or len(caps.onnx_providers) >= 1
    guard.assert_no_external_traffic()

    assert select_onnx_providers("cpu", (DML_PROVIDER, CPU_PROVIDER)) == [CPU_PROVIDER]
    assert select_onnx_providers("auto", (DML_PROVIDER, OPENVINO_PROVIDER, CPU_PROVIDER)) == [
        DML_PROVIDER,
        CPU_PROVIDER,
    ]
    assert select_onnx_providers("auto", (OPENVINO_PROVIDER, QNN_PROVIDER, CPU_PROVIDER)) == [
        OPENVINO_PROVIDER,
        CPU_PROVIDER,
    ]
    assert select_onnx_providers("auto", (QNN_PROVIDER, CPU_PROVIDER)) == [QNN_PROVIDER, CPU_PROVIDER]
    assert select_onnx_providers("auto", (CPU_PROVIDER,)) == [CPU_PROVIDER]

    with caplog.at_level(logging.WARNING):
        assert select_onnx_providers("dml", (CPU_PROVIDER,)) == [CPU_PROVIDER]
    assert "CPU にフォールバック" in caplog.text

    assert select_llama_gpu_layers("cpu", -1, gpu_supported=True) == 0
    assert select_llama_gpu_layers("auto", 0, gpu_supported=True) == -1
    assert select_llama_gpu_layers("gpu", 12, gpu_supported=True) == 12
    assert select_llama_gpu_layers("auto", 0, gpu_supported=False) == 0
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert select_llama_gpu_layers("gpu", -1, gpu_supported=False) == 0
    assert "CPU にフォールバック" in caplog.text


def test_haas_onnx_offload_and_safe_cpu_fallback_on_init_error(tmp_path: Path, monkeypatch, caplog):
    paths = {
        "encoder": tmp_path / "enc.onnx",
        "prediction": tmp_path / "pred.onnx",
        "joint": tmp_path / "joint.onnx",
        "frontend": tmp_path / "frontend.json",
        "decoding": tmp_path / "decoding.json",
        "tokens": tmp_path / "tokens.json",
    }
    monkeypatch.setattr(haas_mod, "verified_model_paths", lambda *args, **kwargs: paths)

    # 1. Offload succeeds
    calls: list[list[str]] = []

    class FakeDecoder:
        def __init__(self, _paths, _threads, *, providers=None, **_kwargs):
            requested = list(providers or [CPU_PROVIDER])
            calls.append(requested)
            self.active_provider = requested[0]

        def transcribe(self, _audio):
            return "テスト"

    monkeypatch.setattr(haas_mod, "_HaasDecoder", FakeDecoder)
    monkeypatch.setattr(haas_mod, "select_onnx_providers", lambda _device: [DML_PROVIDER, CPU_PROVIDER])
    engine = haas_mod.HaasOnnxEngine(tmp_path, device="dml")
    engine.warmup()
    assert calls == [[DML_PROVIDER, CPU_PROVIDER]]
    assert engine.active_provider == DML_PROVIDER
    assert engine.active_device == "dml"

    # 2. Offload raises during init/warmup -> logs Japanese warning and falls back to CPU
    calls.clear()

    class FailingDmlDecoder:
        def __init__(self, _paths, _threads, *, providers=None, **_kwargs):
            requested = list(providers or [CPU_PROVIDER])
            calls.append(requested)
            if requested[0] != CPU_PROVIDER:
                raise RuntimeError("DirectML device creation failed")
            self.active_provider = CPU_PROVIDER

        def transcribe(self, _audio):
            return "テスト"

    monkeypatch.setattr(haas_mod, "_HaasDecoder", FailingDmlDecoder)
    engine_fallback = haas_mod.HaasOnnxEngine(tmp_path, device="dml")
    with caplog.at_level(logging.WARNING):
        engine_fallback.warmup()
    assert calls == [[DML_PROVIDER, CPU_PROVIDER], [CPU_PROVIDER]]
    assert engine_fallback.active_provider == CPU_PROVIDER
    assert engine_fallback.active_device == "cpu"
    assert "CPU にフォールバック" in caplog.text
    result = engine_fallback.transcribe(np.ones(1600, dtype=np.int16), 16000)
    assert result.text == "テスト"


def test_hymt_gpu_offload_and_safe_cpu_fallback_on_init_error(tmp_path: Path, monkeypatch, caplog):
    gguf = tmp_path / "Hy-MT2-1.8B-Q4_K_M.gguf"
    gguf.write_bytes(b"stub")

    monkeypatch.setattr("server.mt.hymt_engine.load_cpu_backends", lambda: None)
    monkeypatch.setattr("server.mt.hymt_engine.select_llama_gpu_layers", lambda offload, layers: -1 if offload != "cpu" else 0)

    # 1. GPU offload succeeds
    gpu_llm = Mock()
    gpu_llm.metadata = {"tokenizer.chat_template": "template"}
    gpu_llm.tokenize.return_value = [1]
    gpu_llm.create_chat_completion.return_value = {"choices": [{"message": {"content": "Hello."}}]}
    llama_ok = Mock(return_value=gpu_llm)
    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=llama_ok))

    engine_gpu = HyMt2Engine(gguf, offload="auto")
    engine_gpu.warmup()
    assert llama_ok.call_args.kwargs["n_gpu_layers"] == -1
    assert engine_gpu.active_device == "gpu"
    assert engine_gpu.active_gpu_layers == -1

    # 2. GPU offload raises -> logs warning and falls back to CPU (n_gpu_layers=0)
    attempted_layers: list[int] = []

    def flaky_llama(**kwargs):
        attempted_layers.append(kwargs["n_gpu_layers"])
        if kwargs["n_gpu_layers"] != 0:
            raise RuntimeError("GPU backend OOM")
        return gpu_llm

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=flaky_llama))
    engine_fb = HyMt2Engine(gguf, offload="gpu")
    with caplog.at_level(logging.WARNING):
        engine_fb.warmup()
    assert attempted_layers == [-1, 0]
    assert engine_fb.active_device == "cpu"
    assert engine_fb.active_gpu_layers == 0
    assert "CPU にフォールバック" in caplog.text
    assert engine_fb.translate("こんにちは。", "en") == "Hello."

    # 3. Missing chat_template still raises TranslationModelError directly
    bad_llm = Mock()
    bad_llm.metadata = {}
    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=Mock(return_value=bad_llm)))
    with pytest.raises(TranslationModelError):
        HyMt2Engine(gguf, offload="gpu").warmup()


def test_student_js_graceful_i18n_fallback_for_third_languages():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js が必要")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = process.cwd();
const i18nSrc = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");
const recSrc = fs.readFileSync(path.join(root, "web/caption-recovery.js"), "utf8");
const studentSrc = fs.readFileSync(path.join(root, "web/student.js"), "utf8");

function makeEl() {
  return {
    textContent: "", value: "", hidden: false, disabled: false, checked: false,
    className: "", dataset: {}, children: [],
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {}, append() {}, appendChild(c) { this.children.push(c); },
    setAttribute() {}, focus() {}, replaceChildren() {}, querySelectorAll() { return []; },
  };
}
const els = new Map();
const getEl = (id) => { if (!els.has(id)) els.set(id, makeEl()); return els.get(id); };
const sandbox = {
  URLSearchParams,
  document: {
    documentElement: { lang: "ja" },
    getElementById: getEl,
    createElement: () => makeEl(),
    querySelectorAll: () => [],
    addEventListener() {},
  },
  window: { addEventListener() {} },
  location: { protocol: "http:", host: "127.0.0.1:8000", search: "" },
  localStorage: { getItem: () => null, setItem() {} },
  fetch: async () => ({
    ok: true,
    json: async () => ({
      languages: [
        { code: "en", label: "English" },
        { code: "zh", label: "中文（简体）" },
        { code: "ko", label: "한국어" },
        { code: "vi", label: "Tiếng Việt" },
        { code: "zh-tw", label: "中文（繁體）" },
      ],
    }),
  }),
};
vm.createContext(sandbox);
vm.runInContext(i18nSrc, sandbox);
vm.runInContext(recSrc, sandbox);
vm.runInContext(studentSrc.replace(/init\(\);\s*$/, ""), sandbox);

(async () => {
  await vm.runInContext("init()", sandbox);
  // 5 configured languages render cleanly in join screen and selector
  assert.equal(getEl("lang-options").children.length, 5);
  assert.equal(getEl("lang-select").children.length, 5);
  // ko and vi fall back gracefully to English UI (I18N.en)
  vm.runInContext('selectJoinLanguage("ko")', sandbox);
  assert.equal(vm.runInContext('t("banner_live")', sandbox), vm.runInContext('I18N.en.banner_live', sandbox));
  assert.equal(sandbox.document.documentElement.lang, "ko");
  vm.runInContext('selectJoinLanguage("vi")', sandbox);
  assert.equal(vm.runInContext('t("latest")', sandbox), vm.runInContext('I18N.en.latest', sandbox));
  // zh-tw falls back to base "zh" UI (I18N.zh)
  vm.runInContext('selectJoinLanguage("zh-tw")', sandbox);
  assert.equal(vm.runInContext('t("banner_live")', sandbox), vm.runInContext('I18N.zh.banner_live', sandbox));
  // Pre-selection (null) preserves Japanese default
  vm.runInContext('state.lang = null', sandbox);
  assert.equal(vm.runInContext('t("err_connection_failed")', sandbox), vm.runInContext('I18N.ja.err_connection_failed', sandbox));
})();
"""
    result = subprocess.run(
        [node, "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_language_code_rejects_path_separators_and_joined_excludes_prompt_name():
    from pydantic import ValidationError
    from server.lesson import Lesson
    from server.pipeline import Pipeline
    from server.asr.fake_engine import FakeASREngine
    from server.mt.fake_engine import FakeTranslationEngine
    from server.roster import Roster
    from server import ws_protocol as proto
    from tests.helpers import RecordingSocket

    with pytest.raises(ValidationError):
        Language(code="zh/tw", label="Chinese", prompt_name="Traditional Chinese")
    with pytest.raises(ValidationError):
        Language(code="../en", label="English")

    async def scenario() -> None:
        config = AppConfig(
            languages=[Language(code="ko", label="한국어", prompt_name="Korean")],
        )
        roster = Roster(config.limits)
        pipeline = Pipeline(
            roster, config, FakeASREngine(), FakeTranslationEngine(["ko"]),
        )
        lesson = Lesson(pipeline, config, join_code="4831", teacher_code="604831")
        ws = RecordingSocket()
        await lesson.join(
            ws, None,
            proto.JoinMessage(type="join", role="student", code="4831", lang="ko"),
            "127.0.0.1",
        )
        await asyncio.sleep(0.05)
        joined = next(m for m in ws.sent if m["type"] == "joined")
        assert joined["languages"] == [{"code": "ko", "label": "한국어"}]
        assert "prompt_name" not in joined["languages"][0]
        await roster.aclose()

    asyncio.run(scenario())


def test_cancel_idle_unload_mid_unload_still_reprepares_and_awaits_on_stop():
    from server.asr.fake_engine import FakeASREngine
    from server.inference import InferenceSucceeded
    from server.mt.fake_engine import FakeTranslationEngine
    from server.pipeline import Pipeline
    from server.roster import Roster

    async def scenario() -> None:
        unload_started = asyncio.Event()
        allow_unload_finish = asyncio.Event()
        warmup_calls = 0

        class SlowUnloadRunner:
            def __init__(self) -> None:
                self._unloaded = False
                self.repreparing = False
                self.on_state_change = None

            @property
            def unloaded(self) -> bool:
                return self._unloaded

            async def run(self, op, *, timeout=None):
                nonlocal warmup_calls
                if op.__name__ == "warmup":
                    warmup_calls += 1
                    self._unloaded = False
                return InferenceSucceeded(value=op(), elapsed_ms=1)

            async def unload(self) -> bool:
                unload_started.set()
                try:
                    await asyncio.shield(allow_unload_finish.wait())
                finally:
                    self._unloaded = True
                return True

            async def aclose(self) -> None:
                pass

        config = AppConfig(limits=LimitsConfig(idle_unload_s=0.01))
        asr_runner = SlowUnloadRunner()
        mt_runner = SlowUnloadRunner()
        pipeline = Pipeline(
            Roster(config.limits), config,
            FakeASREngine(), FakeTranslationEngine(["en", "zh"]),
            asr_runner=asr_runner, mt_runner=mt_runner,  # type: ignore[arg-type]
        )
        pipeline.ready = True
        pipeline.schedule_idle_unload()
        await asyncio.wait_for(unload_started.wait(), timeout=2.0)

        # Start arrives mid-unload -> cancel_idle_unload cancels task, ensure_ready awaits unload then warms up!
        reprepare_task = pipeline.ensure_ready()
        assert reprepare_task is not None
        allow_unload_finish.set()
        await asyncio.wait_for(reprepare_task, timeout=2.0)
        assert warmup_calls == 2
        assert pipeline.idle_unloaded is False
        await pipeline.stop()
        assert not pipeline._cancelling_idle_tasks

    asyncio.run(scenario())
