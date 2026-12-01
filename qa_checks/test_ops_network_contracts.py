"""OPS-08 / OPS-10 の、実端末を必要としないサーバー側境界を検証する。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography import x509

from scripts import make_cert
from server import main as server_main, network, serving
from server.asr.fake_engine import FakeASREngine
from server.config import ServerConfig
from server.mt.fake_engine import FakeTranslationEngine
from server.publication import Publication
from tests.conftest import JOIN_CODE, make_ws_test_config
from tests.helpers import TestClient


def test_teacher_info_publishes_startup_ip_port_and_code_until_network_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    addresses = [network.InterfaceAddress("Wi-Fi", "192.168.10.23", True, "physical")]
    monkeypatch.setattr(network, "list_addresses", lambda: addresses)
    config = make_ws_test_config()
    config.server = ServerConfig(http_port=18080, cert_dir=str(tmp_path))
    app = server_main.create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
    )

    with TestClient(app, base_url="http://127.0.0.1") as client:
        first = client.get("/api/teacher-info")
        assert first.status_code == 200
        assert first.json()["code"] == JOIN_CODE
        assert len(JOIN_CODE) == 4 and JOIN_CODE.isdigit()
        assert first.json()["join_url"] == f"http://192.168.10.23:18080/?code={JOIN_CODE}"

        addresses[:] = [network.InterfaceAddress("Wi-Fi", "192.168.77.41", True, "physical")]
        changed = client.get("/api/teacher-info")
        assert changed.status_code == 503
        assert "join_url" not in changed.json()


def test_tls_ready_serves_http_and_https_and_opens_secure_teacher_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有効な証明書で生徒HTTPと先生HTTPSを同時に待ち受ける。"""

    ip = "192.0.2.10"
    monkeypatch.setattr(network, "list_addresses", lambda: [
        network.InterfaceAddress("Wi-Fi", ip, True, "physical"),
    ])
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    make_cert.generate(cert_path, key_path, ip=ip)
    config = make_ws_test_config()
    config.server = ServerConfig(http_port=18008, https_port=18448, cert_dir=str(tmp_path))
    publication = Publication(config.server)
    app = server_main.create_app(
        config, publication,
        asr_engine=FakeASREngine(), mt_engine=FakeTranslationEngine(["en", "zh"]),
    )

    wait = AsyncMock()
    open_page = AsyncMock()

    @asynccontextmanager
    async def start_listeners(candidate_app, specs, *, before_shutdown, on_ready):
        assert candidate_app is app
        assert specs == [
            serving.ListenerSpec("0.0.0.0", 18008, lifespan=True),
            serving.ListenerSpec(
                "0.0.0.0", 18448, tls=serving.TLSFiles(cert_path, key_path),
            ),
        ]
        assert before_shutdown == app.state.lesson.shutdown
        await on_ready()
        yield SimpleNamespace(wait=wait)

    monkeypatch.setattr(serving, "start_listeners", start_listeners)
    monkeypatch.setattr(server_main, "_open_teacher_page_when_ready", open_page)

    asyncio.run(server_main._serve(app, open_browser=True))

    assert publication.https_available is True
    wait.assert_awaited_once()
    open_page.assert_awaited_once_with(app.state.pipeline, f"https://{ip}:18448/teacher")


def test_ops08_does_not_advertise_https_lan_url_when_certificate_san_is_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A certificate for an old DHCP address cannot secure the current LAN URL."""
    issued_for_ip = "192.0.2.10"
    current_ip = "192.0.2.11"
    cert_dir = tmp_path / "certs"
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    make_cert.generate(cert_path, key_path, ip=issued_for_ip)

    certificate = x509.load_pem_x509_certificate(cert_path.read_bytes())
    san = certificate.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value
    san_ips = {str(value) for value in san.get_values_for_type(x509.IPAddress)}
    assert issued_for_ip in san_ips
    assert current_ip not in san_ips

    config = make_ws_test_config()
    config.asr.engine = "fake"
    config.mt.engine = "fake"
    config.server = ServerConfig(http_port=18008, https_port=18448, cert_dir=str(cert_dir))
    monkeypatch.setattr(network, "list_addresses", lambda: [
        network.InterfaceAddress("Wi-Fi", current_ip, True, "physical"),
    ])
    monkeypatch.setattr(sys, "argv", ["server/main.py", "--config", "isolated.yaml"])
    monkeypatch.setattr(server_main, "load_config", lambda *args, **kwargs: config)
    serve = AsyncMock()
    monkeypatch.setattr(server_main, "_serve", serve)

    server_main.main()

    output = capsys.readouterr().out
    serve.assert_awaited_once()
    assert f"http://127.0.0.1:{config.server.http_port}/teacher" in output
    assert f"https://{current_ip}:{config.server.https_port}/teacher" not in output
