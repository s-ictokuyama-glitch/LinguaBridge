"""Verification runs must never reuse the classroom certificate or key."""

from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

from scripts import build_package
from scripts.formal.idle_inference_recovery import make_lesson
from server.certificates import ensure_self_signed_certificate
from server.config import AppConfig, ServerConfig, load_config
from server.publication import Publication

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=[True, False], ids=["automatic", "manual"])
def classroom(tmp_path, request):
    directory = tmp_path / "classroom"
    server = ServerConfig(
        auto_cert=request.param, cert_dir=str(directory),
        cert_file=str(directory / "school.pem"), key_file=str(directory / "school-key.pem"),
    )
    ensure_self_signed_certificate(server, "192.0.2.11")
    path = tmp_path / "config.yaml"
    path.write_text(AppConfig(server=server).model_dump_json(), encoding="utf-8")
    return path


def certificate_digests(server):
    return [sha256(path.read_bytes()).hexdigest() for path in (server.cert_path(), server.key_path())]


def check_server(base, override, data):
    classroom = load_config(base).server
    original = certificate_digests(classroom)
    server = load_config(base, override=override, data_root=data).server
    publication = Publication(server)
    # Windows の一時領域は 8.3 形式の短いパスで渡されることがある。
    certs = data.resolve() / "certs"
    assert publication.cert_path == certs / "cert.pem"
    assert publication.key_path == certs / "key.pem"
    assert publication.https_available is classroom.auto_cert
    assert certificate_digests(classroom) == original


def test_checkout_and_package_override_isolates_certificates(tmp_path, classroom):
    package = runpy.run_path(str(ROOT / ".agents/skills/verify/scripts/package.py"))
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"server": package["server_override"]()}), encoding="utf-8")
    check_server(classroom, override, tmp_path / "data")


def test_build_selfcheck_isolates_certificates(monkeypatch, classroom):
    class LaunchCaptured(Exception):
        pass

    def launch(command, **kwargs):
        check_server(
            command[command.index("--config") + 1],
            command[command.index("--config-override") + 1],
            Path(command[command.index("--data-root") + 1]),
        )
        raise LaunchCaptured

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0, raising=False)
    with pytest.raises(LaunchCaptured):
        build_package.verify_server_ready(classroom.parent, Path(sys.executable))


def test_formal_lesson_uses_an_empty_certificate_directory(monkeypatch, tmp_path, classroom):
    config = load_config(classroom)
    original = config.server.model_copy()
    pair = certificate_digests(original)
    scratch = tmp_path / "run"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    with patch("server.main.create_app") as create_app:
        make_lesson(config, native=True)
    _, publication = create_app.call_args.args
    assert publication.cert_path.is_relative_to(scratch)
    assert publication.key_path.is_relative_to(scratch)
    assert not publication.https_available
    assert config.server == original
    assert certificate_digests(original) == pair
