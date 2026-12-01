"""#45: 既定の設定＋上書き設定の二層と、現地データ領域（データルート）の解決。"""

from __future__ import annotations

import asyncio
from functools import partial
import os
from pathlib import Path
import time

import httpx
import psutil
import pytest
import yaml
from pydantic import ValidationError

from server.config import load_config

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "config.yaml"


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("override_text", [None, "", "# コメントだけ\n"])
def test_absent_or_empty_override_equals_base_only(tmp_path, override_text):
    override = tmp_path / "config.yaml"
    if override_text is not None:
        write(override, override_text)

    layered = load_config(BASE, override=override)

    assert layered == load_config(BASE)


def test_override_changes_only_its_keys_and_replaces_lists(tmp_path):
    override = write(tmp_path / "config.yaml", (
        "mt:\n"
        "  engine: nllb\n"
        "  hy_mt2: { threads: 2 }\n"
        "languages:\n"
        "  - { code: ko, label: 한국어 }\n"
    ))

    base = load_config(BASE)
    layered = load_config(BASE, override=override)

    assert layered.mt.engine == "nllb"
    assert layered.mt.hy_mt2.threads == 2
    # 上書きに無い兄弟キーは既定の設定のまま
    assert layered.mt.hy_mt2.gguf_path == base.mt.hy_mt2.gguf_path
    assert layered.mt.nllb == base.mt.nllb
    assert layered.asr == base.asr
    # リストは継ぎ足しではなく丸ごと置き換え
    assert layered.language_codes == ["ko"]
    rest = {"mt", "languages"}
    assert layered.model_dump(exclude=rest) == base.model_dump(exclude=rest)


@pytest.mark.parametrize(("keys", "value"), [
    (("turn", "strategy"), "bogus"),
    (("limits", "mt_replay_watermark"), 999),
    (("server", "advertise_ip"), "not-an-ip"),
    (("languages",), []),
])
def test_invalid_override_value_raises_the_same_validation_error(tmp_path, keys, value):
    # 同じ値を既定の設定へ直接書いたときと同じ検証エラーになる
    edited = yaml.safe_load(BASE.read_text(encoding="utf-8"))
    nested: dict = {}
    target, patch = edited, nested
    for key in keys[:-1]:
        target, patch = target[key], patch.setdefault(key, {})
    target[keys[-1]] = patch[keys[-1]] = value
    direct_file = write(tmp_path / "direct.yaml", yaml.safe_dump(edited, allow_unicode=True))
    override = write(tmp_path / "override.yaml", yaml.safe_dump(nested, allow_unicode=True))

    with pytest.raises(ValidationError) as direct:
        load_config(direct_file)
    with pytest.raises(ValidationError) as layered:
        load_config(BASE, override=override)

    assert _errors(layered.value) == _errors(direct.value)


def test_non_mapping_override_is_rejected(tmp_path):
    override = write(tmp_path / "config.yaml", "- engine: nllb\n")
    with pytest.raises(ValueError, match="上書き設定"):
        load_config(BASE, override=override)


def test_non_mapping_base_fails_validation_as_before(tmp_path):
    base = write(tmp_path / "base.yaml", "- server\n")
    override = write(tmp_path / "config.yaml", "mt: { engine: nllb }\n")
    with pytest.raises(ValidationError):
        load_config(base, override=override)


def test_data_root_resolves_certificates_and_sessions_but_not_models(tmp_path):
    base = load_config(BASE)
    data = load_config(BASE, data_root=tmp_path)

    assert data.server.cert_path() == tmp_path / "certs" / "cert.pem"
    assert data.server.key_path() == tmp_path / "certs" / "key.pem"
    assert data.recording.resolved_out_dir == tmp_path / "sessions"
    assert data.models.resolved_dir == base.models.resolved_dir
    assert data.mt.hy_mt2 == base.mt.hy_mt2


def test_data_root_leaves_absolute_output_paths_alone(tmp_path):
    certs, sessions = tmp_path / "elsewhere-certs", tmp_path / "elsewhere-sessions"
    override = write(tmp_path / "config.yaml", (
        f"server: {{ cert_dir: '{certs.as_posix()}' }}\n"
        f"recording: {{ out_dir: '{sessions.as_posix()}' }}\n"
    ))

    data = load_config(BASE, override=override, data_root=tmp_path / "data")

    assert data.server.cert_path() == certs / "cert.pem"
    assert data.recording.resolved_out_dir == sessions


def test_without_data_root_outputs_resolve_under_repository_root():
    config = load_config(BASE)

    assert config.server.cert_path() == ROOT / "certs" / "cert.pem"
    assert config.recording.resolved_out_dir == ROOT / "sessions"


def test_relative_models_dir_resolves_inside_app_regardless_of_cwd_and_data_root(
    tmp_path, monkeypatch
):
    """#46: 配布パッケージの既定の設定は models.dir を app 内の相対パスで持つ。"""
    base = write(tmp_path / "config.yaml", "models: { dir: models/ }\n")
    monkeypatch.chdir(tmp_path)

    config = load_config(base, data_root=tmp_path / "data")

    assert config.models.resolved_dir == ROOT / "models"
    assert config.models.resolve("hy-mt2/x.gguf") == ROOT / "models" / "hy-mt2" / "x.gguf"


def _errors(exc: ValidationError) -> list[tuple]:
    return [(e["loc"], e["type"], e["msg"]) for e in exc.errors()]


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("-inf"), float("nan")])
def test_startup_timeout_override_rejects_nonpositive_or_nonfinite_values(tmp_path, value):
    override = write(tmp_path / "override.yaml", yaml.safe_dump({
        "limits": {"inference_startup_timeout_s": value},
    }))
    with pytest.raises(ValidationError, match="inference_startup_timeout_s"):
        load_config(BASE, override=override)


def test_startup_timeout_defaults_when_key_is_absent(tmp_path):
    assert load_config(write(tmp_path / "base.yaml", "{}\n")).limits.inference_startup_timeout_s == 120


class HangingStartup:
    model_version = "config-startup-probe"

    def __init__(self, directory, config):
        self.directory = directory

    def warmup(self):
        (self.directory / "startup-pid").write_text(str(os.getpid()))
        while True:
            time.sleep(0.01)


@pytest.mark.parametrize("kind", ["asr", "mt"])
def test_startup_timeout_override_reaches_app_and_keeps_failed_startup_unready(tmp_path, monkeypatch, caplog, kind):
    from server.main import create_app
    from server.publication import Publication

    override = write(tmp_path / "override.yaml", yaml.safe_dump({
        "asr": {"engine": "fake"}, "mt": {"engine": "fake"},
        "vad": {"engine": "energy", "threshold": 300}, "turn": {"strategy": "simple"},
        "limits": {"inference_startup_timeout_s": 1.5},
    }))
    config = load_config(BASE, override=override)
    monkeypatch.setattr(f"server.engines.build_{kind}_engine", partial(HangingStartup, tmp_path))

    async def scenario():
        app = create_app(config, Publication(config.server))
        pipeline = app.state.pipeline
        try:
            await pipeline.start()
            await asyncio.wait_for(pipeline._warmup_task, 5)
            pid = int((tmp_path / "startup-pid").read_text())
            assert not psutil.pid_exists(pid)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                assert (await client.get("/ready")).status_code == 503
            assert not pipeline.ready
            assert "モデルの事前ロードに失敗" in caplog.text
        finally:
            await pipeline.stop()

    asyncio.run(scenario())
