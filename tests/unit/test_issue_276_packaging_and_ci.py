"""#276: 配布パッケージの依存整理・非商用 NLLB 分離・設定既定値整合・復旧/終了案内・CI 契約。"""
from __future__ import annotations

import builtins
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from scripts import build_package as package
from scripts.check_repo_contracts import check_markdown_links
from server.config import AppConfig, VadConfig, load_config
from server.launch_commands import is_distribution_mode

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.usefixtures("small_package_model")


def _populate_models(root: Path) -> None:
    files = {
        "haas-ja-onecompression": [
            "manifest.json",
            "LICENSE",
            "NOTICE",
            "int8/encoder.onnx",
            "int8/encoder.onnx.data",
            "common/decoding.json",
            "common/frontend.json",
            "common/joint.onnx",
            "common/prediction.onnx",
            "common/tokens.json",
        ],
        "hy-mt2": ["Hy-MT2-1.8B-Q4_K_M.gguf"],
        "reazonspeech-k2-v2": [
            "encoder-epoch-99-avg-1.int8.onnx",
            "decoder-epoch-99-avg-1.onnx",
            "decoder-epoch-99-avg-1.int8.onnx",
            "joiner-epoch-99-avg-1.int8.onnx",
            "tokens.txt",
            "README.md",
        ],
        "kotoba-whisper-v2.0-faster": ["model.bin", "config.json"],
        "nllb-200-distilled-600M-ct2": ["model.bin", "config.json"],
        "nllb-tokenizer": [
            "sentencepiece.bpe.model",
            "tokenizer.json",
            "tokenizer_config.json",
            "special_tokens_map.json",
        ],
    }
    for subdir, names in files.items():
        for name in names:
            target = root / subdir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x")


def _req_names(path: Path) -> set[str]:
    names: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        pkg = line.split("[", 1)[0].split(">=", 1)[0].split("==", 1)[0].strip().lower()
        if pkg:
            names.add(pkg)
    return names


def test_requirements_separates_unused_and_non_commercial_engines():
    core = _req_names(ROOT / "requirements.txt")
    optional = _req_names(ROOT / "requirements-optional-engines.txt")
    optional_text = (ROOT / "requirements-optional-engines.txt").read_text(encoding="utf-8")

    for removed in ("faster-whisper", "sherpa-onnx", "transformers", "sentencepiece"):
        assert removed not in core
        assert removed in optional
    assert {"fastapi", "uvicorn", "pydantic", "pyyaml", "numpy", "onnxruntime", "llama-cpp-python"} <= core
    assert "CC-BY-NC 4.0" in optional_text


def test_bundle_plan_selects_optional_packages_and_flags_non_commercial(tmp_path):
    _populate_models(tmp_path)

    default_plan = package.plan_bundle(ROOT / "config.yaml", models_dir=tmp_path)
    assert package.required_optional_packages(default_plan) == ()
    assert package.required_native_modules(default_plan) == ("llama_cpp", "onnxruntime")
    assert package.non_commercial_models(default_plan) == ()
    rendered_default = package.render_plan(default_plan)
    assert "CC-BY-NC" not in rendered_default
    assert "任意エンジン追加パッケージ" not in rendered_default

    reazon_plan = package.plan_bundle(ROOT / "config.yaml", models_dir=tmp_path, include=("reazonspeech",))
    assert package.required_optional_packages(reazon_plan) == ("sherpa-onnx",)
    assert package.required_native_modules(reazon_plan) == ("llama_cpp", "onnxruntime", "sherpa_onnx")
    assert package.non_commercial_models(reazon_plan) == ()

    nllb_plan = package.plan_bundle(ROOT / "config.yaml", models_dir=tmp_path, include=("nllb",))
    assert package.required_optional_packages(nllb_plan) == ("ctranslate2", "transformers", "sentencepiece")
    assert package.required_native_modules(nllb_plan) == ("llama_cpp", "onnxruntime", "ctranslate2")
    assert package.non_commercial_models(nllb_plan) == ("nllb", "nllb-tokenizer")
    rendered_nllb = package.render_plan(nllb_plan)
    assert "CC-BY-NC 4.0" in rendered_nllb
    assert "ctranslate2, transformers, sentencepiece" in rendered_nllb

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    version = package.write_version(app_dir, datetime.now(timezone.utc), "abc1234", False, nllb_plan)
    assert version["optional_packages"] == ["ctranslate2", "transformers", "sentencepiece"]
    assert version["non_commercial_models"] == ["nllb", "nllb-tokenizer"]


def test_install_dependencies_omits_optional_engines_for_default_build(tmp_path, monkeypatch):
    seen_commands: list[list[str]] = []

    def fake_run(command, what, **kwargs):
        seen_commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(package, "_run", fake_run)
    wheel = tmp_path / "llama_cpp_python-0.3.33-cp312-win_amd64.whl"
    frozen = "llama-cpp-python==0.3.33\nsherpa-onnx==1.13.8\n"

    package.install_dependencies(tmp_path / "site", tmp_path, frozen, wheel)
    assert len(seen_commands) == 1
    assert "sherpa-onnx" not in seen_commands[0]
    assert "transformers" not in seen_commands[0]
    assert str(wheel) in seen_commands[0]

    package.install_dependencies(
        tmp_path / "site2", tmp_path, frozen, wheel, optional_packages=("sherpa-onnx",)
    )
    assert seen_commands[1][-1] == "sherpa-onnx"

    with pytest.raises(package.BuildError, match="transformers"):
        package.install_dependencies(
            tmp_path / "site3", tmp_path, frozen, wheel, optional_packages=("transformers",)
        )


def test_app_config_defaults_align_with_config_yaml():
    schema_default = AppConfig().model_dump()
    file_default = load_config(ROOT / "config.yaml").model_dump()

    # テスト・診断呼び出しでの意図しない副作用を避ける意図的差分のみを許容する
    intentional_diffs = {
        ("server", "auto_cert"): (False, True),
        ("asr", "sherpa", "hotwords_file"): (None, "server/asr/hotwords/geography.txt"),
    }

    diffs: dict[tuple[str, ...], tuple[object, object]] = {}

    def walk(a: object, b: object, path: tuple[str, ...] = ()) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                walk(a.get(key), b.get(key), (*path, str(key)))
        elif a != b:
            diffs[path] = (a, b)

    walk(schema_default, file_default)
    assert diffs == intentional_diffs


def test_vad_config_continue_threshold_default_depends_on_engine():
    assert VadConfig().continue_threshold == 0.35
    assert VadConfig(engine="silero", threshold=0.5, continue_threshold=None).continue_threshold is None
    assert VadConfig(engine="silero", threshold=0.3).continue_threshold is None
    assert VadConfig(engine="energy", threshold=300).continue_threshold is None


@pytest.mark.parametrize("source", ["development", "package", "interactive"])
def test_site_vad_threshold_survives_an_application_upgrade(tmp_path, monkeypatch, source):
    default = ROOT / "config.yaml"
    if source != "development":
        _populate_models(tmp_path)
        if source == "interactive":
            monkeypatch.setattr(builtins, "input", lambda _: "")
            selected, extra = package._interactive_config(load_config(default))
            plan = package._inspect_bundle(selected, models_dir=tmp_path, include=extra)
        else:
            plan = package.plan_bundle(default, models_dir=tmp_path)
        default = tmp_path / "app.yaml"
        package.write_distribution_config(plan, default)
    site = tmp_path / "site.yaml"
    for values in (
        {"threshold": 0.25}, {"threshold": 0.3}, {"threshold": 0.5},
        {"engine": "energy", "threshold": 300},
        {"threshold": 0.3, "continue_threshold": 0.25},
        {"threshold": 0.5, "continue_threshold": None},
    ):
        raw = yaml.safe_dump({"vad": values}).encode("utf-8")
        site.write_bytes(raw)
        assert load_config(default, override=site).vad == VadConfig(**values)
        assert site.read_bytes() == raw
    site.write_text("vad: {threshold: 0.3, continue_threshold: 0.35}", encoding="utf-8")
    with pytest.raises(ValueError, match="continue_threshold"):
        load_config(default, override=site)


@pytest.mark.parametrize("continuation", [0.35, 0.2, None])
def test_packaging_preserves_an_explicit_vad_continuation(tmp_path, continuation):
    _populate_models(tmp_path)
    override = tmp_path / "profile.yaml"
    override.write_text(yaml.safe_dump({"vad": {"continue_threshold": continuation}}), encoding="utf-8")
    plan = package.plan_bundle(ROOT / "config.yaml", override=override, models_dir=tmp_path)
    default = tmp_path / "app.yaml"
    package.write_distribution_config(plan, default)
    assert load_config(default).vad.continue_threshold == continuation
    site = tmp_path / "site.yaml"
    site.write_text("vad: {threshold: 0.3}", encoding="utf-8")
    if continuation == 0.35:
        with pytest.raises(ValueError, match="continue_threshold"):
            load_config(default, override=site)
    else:
        assert load_config(default, override=site).vad.continue_threshold == continuation


def test_distribution_mode_and_make_cert_missing_cryptography_guidance(tmp_path, monkeypatch, capsys):
    from scripts import make_cert

    app = tmp_path / "app"
    bundled_py = app / "python" / "python.exe"
    bundled_py.parent.mkdir(parents=True)
    bundled_py.write_bytes(b"")
    assert is_distribution_mode(str(bundled_py), app) is True
    assert is_distribution_mode(str(tmp_path / ".venv" / "Scripts" / "python.exe"), app) is False

    real_import = builtins.__import__

    def fail_crypto(name, *args, **kwargs):
        if name == "cryptography":
            raise ImportError("no cryptography")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_crypto)
    monkeypatch.setattr(sys, "argv", ["make_cert.py"])
    monkeypatch.setattr("server.launch_commands.is_distribution_mode", lambda *a, **k: True)
    assert make_cert.main() == 1
    out_dist = capsys.readouterr().out
    assert ".venv" not in out_dist
    assert "app フォルダを展開し直してください" in out_dist

    monkeypatch.setattr("server.launch_commands.is_distribution_mode", lambda *a, **k: False)
    assert make_cert.main() == 1
    out_dev = capsys.readouterr().out
    assert ".venv\\Scripts\\pip install cryptography" in out_dev


def test_run_ps1_and_main_include_distribution_diagnose_and_exit_guidance():
    run_ps1 = (ROOT / "scripts" / "run.ps1").read_text(encoding="utf-8")
    assert 'if ($plan.Mode -eq "distribution")' in run_ps1
    assert "同梱の Python" in run_ps1
    assert "サーバーを正常に終了しました" in run_ps1
    assert "サーバーが異常終了しました" in run_ps1

    main_py = (ROOT / "server" / "main.py").read_text(encoding="utf-8")
    assert "停止方法" in main_py
    assert "Live Translation サーバーを停止しました。" in main_py
    assert "授業記録フォルダ" in main_py


def test_markdown_link_checker_covers_readme_and_docs_and_ignores_code_fences(tmp_path):
    assert check_markdown_links(ROOT) == []

    (tmp_path / "README.md").write_text(
        "Good: [ctx](CONTEXT.md)\n"
        "```markdown\n[ignored](does/not/exist.md)\n```\n"
        "Broken: [missing](docs/missing.md)\n",
        encoding="utf-8",
    )
    (tmp_path / "CONTEXT.md").write_text("# Context\n", encoding="utf-8")
    errors = check_markdown_links(tmp_path)
    assert len(errors) == 1
    assert "README.md" in errors[0]
    assert "docs/missing.md" in errors[0]


def test_ci_workflow_preserves_server_imports_and_runs_full_checks():
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "architecture.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert "server-imports" in jobs
    assert "tests-and-typecheck" in jobs

    import_steps = "\n".join(step.get("run", "") for step in jobs["server-imports"]["steps"])
    assert "test_architecture.py" in import_steps
    assert "test_repo_contracts.py" in import_steps
    assert "check_markdown_links.py" in import_steps
    assert "scripts/formal/run.py --check" in import_steps

    test_steps = "\n".join(step.get("run", "") for step in jobs["tests-and-typecheck"]["steps"])
    assert "pytest tests/unit tests/invariants" in test_steps
    assert "node --test tests/*.cjs" in test_steps
    assert "-m mypy" in test_steps
    assert "scripts/formal/run.py --name" in test_steps
