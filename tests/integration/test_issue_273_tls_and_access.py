"""Issue #273: 実TCP/TLSハンドシェイク、自動証明書更新、参加コード保護、役割別レート制限、ヘルプ分離の統合テスト。"""

from __future__ import annotations

import asyncio
import socket
import ssl

import httpx
import pytest
from cryptography import x509

from server.asr.fake_engine import FakeASREngine
from server.certificates import sanitize_local_hostname
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.network import InterfaceAddress
from server.publication import Publication
from server.rate_limit import JoinRateLimiter
from server.serving import ListenerSpec, TLSFiles, start_listeners
from tests.certificates import write_pair
from tests.helpers import JOIN_CODE, TEACHER_CODE, TestClient, make_ws_test_config
from tests.listeners import run_in_worker


@pytest.mark.timeout(30)
def test_real_tls_handshake_serves_auto_generated_cert_with_ip_and_local_dns_san(
    tmp_path, monkeypatch,
):
    addresses = [InterfaceAddress("Wi-Fi", "192.168.50.10", True, "physical")]
    monkeypatch.setattr("server.network.list_addresses", lambda: list(addresses))

    config = make_ws_test_config()
    config.server.cert_dir = str(tmp_path)
    config.server.auto_cert = True

    now = [100.0]
    publication = Publication(config.server, cache_ttl_s=1.0, clock=lambda: now[0])
    assert publication.https_available is True
    app = create_app(
        config,
        publication,
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    tls = TLSFiles(publication.cert_path, publication.key_path)

    async def scenario():
        async with start_listeners(
            app,
            [ListenerSpec("127.0.0.1", 0, lifespan=True, tls=tls)],
            install_signals=False,
        ) as running:
            (https_port,) = running.ports
            # Real TCP + TLS handshake inspecting presented peer certificate
            ctx = ssl.create_default_context(cafile=str(tls.cert))

            def _read_peer_der() -> bytes | None:
                with socket.create_connection(("127.0.0.1", https_port), timeout=5) as raw_sock:
                    with ctx.wrap_socket(raw_sock, server_hostname="127.0.0.1") as tls_sock:
                        return tls_sock.getpeercert(binary_form=True)

            der = await asyncio.to_thread(_read_peer_der)
            assert der is not None
            cert = x509.load_der_x509_certificate(der)
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            san_ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
            san_dns = set(san.get_values_for_type(x509.DNSName))
            expected_local = f"{sanitize_local_hostname(socket.gethostname())}.local"
            assert {"127.0.0.1", "192.168.50.10"} <= san_ips
            assert {"localhost", expected_local} <= san_dns

            async with httpx.AsyncClient(verify=ctx, trust_env=False, timeout=5) as client:
                res = await client.get(f"https://127.0.0.1:{https_port}/api/teacher-info")
                assert res.status_code == 200
                body = res.json()
                assert body["code"] == JOIN_CODE
                assert body["teacher_code"] == TEACHER_CODE
                assert body["cert_warning"] is None

                # Simulate LAN IP change -> Publication.current regenerates cert & reports cert_warning
                addresses[:] = [InterfaceAddress("Wi-Fi", "192.168.50.77", True, "physical")]
                now[0] = 105.0
                res2 = await client.get(f"https://127.0.0.1:{https_port}/api/teacher-info")
                assert res2.status_code == 200
                body2 = res2.json()
                assert "192.168.50.77" in body2["join_url"]
                assert body2["cert_warning"] is not None
                assert "192.168.50.77" in body2["cert_warning"]

    run_in_worker(scenario, timeout=20)
    updated_cert = x509.load_pem_x509_certificate((tmp_path / "cert.pem").read_bytes())
    updated_san = updated_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "192.168.50.77" in {str(ip) for ip in updated_san.get_values_for_type(x509.IPAddress)}


def test_expiring_cert_warning_remote_code_protection_role_rate_limit_and_help_separation(tmp_path):
    config = make_ws_test_config()
    config.server.cert_dir = str(tmp_path)
    write_pair(tmp_path, ip="192.168.5.25", days=7, starts=-1)

    now = [0.0]
    limiter = JoinRateLimiter(max_failures=5, block_seconds=60.0, failure_ttl_seconds=120.0, clock=lambda: now[0])
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
        join_limiter=limiter,
        diagnostics_command=r'.venv\Scripts\python -m server.diagnostics --config "config.yaml" --json',
    )

    # 1. Remote unauthenticated LAN peer does NOT get join_code or join_url from /api/teacher-info,
    #    but DOES get cert_warning, and receives join_code + join_url only after teacher WS auth
    with TestClient(app, base_url="https://192.168.5.25", client=("192.168.5.99", 54321)) as remote:
        info = remote.get("/api/teacher-info").json()
        assert "code" not in info
        assert "join_url" not in info
        assert "teacher_code" not in info
        assert info.get("student_url") == "http://192.168.5.25:8000/"
        assert info["cert_warning"] is not None
        assert "有効期限が近づいています" in info["cert_warning"]

        # 2. Student rate limit on IP 192.168.5.99 does NOT block teacher auth from same IP
        for _ in range(5):
            with remote.websocket_connect("/ws") as ws:
                ws.send_json({"type": "join", "role": "student", "code": "0000", "lang": "en"})
                assert ws.receive_json() == {"type": "join_rejected", "reason": "bad_code"}
        with remote.websocket_connect("/ws") as ws:
            ws.send_json({"type": "join", "role": "student", "code": JOIN_CODE, "lang": "en"})
            assert ws.receive_json() == {"type": "join_rejected", "reason": "rate_limited"}

        # Teacher from the SAME IP succeeds and receives join_code & join_url in Joined
        with remote.websocket_connect("/ws") as ws:
            ws.send_json({"type": "join", "role": "teacher", "code": TEACHER_CODE})
            joined = ws.receive_json()
            assert joined["type"] == "joined"
            assert joined["join_code"] == JOIN_CODE
            assert joined["join_url"] == f"http://192.168.5.25:8000/?code={JOIN_CODE}"

        # Student after rate-limit expires does NOT receive join_code or join_url in Joined
        now[0] = 61.0
        with remote.websocket_connect("/ws") as ws:
            ws.send_json({"type": "join", "role": "student", "code": JOIN_CODE, "lang": "en"})
            student_joined = ws.receive_json()
            assert student_joined["type"] == "joined"
            assert "join_code" not in student_joined
            assert "join_url" not in student_joined

        # 3. Student /connection-help is multilingual and contains zero admin commands or repo paths
        student_help = remote.get("/connection-help")
        assert student_help.status_code == 200
        assert 'lang="ja"' in student_help.text
        assert 'lang="en"' in student_help.text
        assert 'lang="zh"' in student_help.text
        for forbidden in (
            "start.bat --diagnose",
            "connection-report.json",
            "server.diagnostics",
            "docs/certificate-recovery.md",
            "docs/connection-diagnostics.md",
            "{{",
            JOIN_CODE,
            TEACHER_CODE,
        ):
            assert forbidden not in student_help.text

        # Remote peer hitting /diagnostics-help does not see local server PC command paths
        remote_diag = remote.get("/diagnostics-help")
        assert remote_diag.status_code == 200
        assert "connection-report.json" not in remote_diag.text

    # Local peer hitting /diagnostics-help sees full admin command
    with TestClient(app) as local:
        local_diag = local.get("/diagnostics-help")
        assert local_diag.status_code == 200
        assert "start.bat --diagnose" in local_diag.text
        assert "connection-report.json" in local_diag.text
