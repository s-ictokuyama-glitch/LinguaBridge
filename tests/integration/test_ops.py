"""運用パッケージ（イシュー#16）のサーバー側挙動テスト。

- /ready がモデルロード完了まで 503、完了で 200（E-13）。/healthz は liveness で常に200（#25 W-2）
- /api/teacher-info はサーバーPC自身にだけ先生コードを返す
- モデル欠損時に build_*_engine が復旧手順つきで失敗する
"""

from __future__ import annotations

import threading
import time

import pytest

from server.publication import Publication
from server.asr.fake_engine import FakeASREngine
from server.config import ServerConfig, AppConfig, AsrConfig, ModelsConfig, MtConfig
from server.engines import build_asr_engine
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.network import InterfaceAddress
from tests.helpers import JOIN_CODE, TEACHER_CODE, TestClient, make_ws_test_config


def make_app(*, asr_engine=None):
    config = make_ws_test_config()
    return create_app(
        config, Publication(config.server),
        asr_engine=asr_engine or FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
    )


class TestHealthzReadiness:
    def test_503_until_model_loaded_then_200(self):
        gate = threading.Event()  # warmup を止めてロード中を再現
        app = make_app(asr_engine=FakeASREngine(warmup_gate=gate))
        with TestClient(app) as client:
            assert client.get("/ready").status_code == 503  # ロード中
            gate.set()
            for _ in range(200):
                if client.get("/ready").status_code == 200:
                    break
                time.sleep(0.02)
            assert client.get("/ready").status_code == 200

    def test_liveness_is_200_even_while_models_load(self):
        """liveness と readiness の分離（#25 W-2）。ロード中でもプロセスは生きている。"""
        gate = threading.Event()
        app = make_app(asr_engine=FakeASREngine(warmup_gate=gate))
        try:
            with TestClient(app) as client:
                assert client.get("/ready").status_code == 503
                res = client.get("/healthz")
                assert res.status_code == 200
                assert res.json() == {"status": "ok", "ready": False, "repreparing": False}
        finally:
            gate.set()  # 止めた warmup スレッドを解放


class TestTeacherInfoAccess:
    @pytest.mark.parametrize("scheme", ["http", "https"])
    @pytest.mark.parametrize("peer", ["127.0.0.1", "192.168.1.50"])
    def test_server_pc_receives_teacher_code(self, app, scheme, peer):
        with TestClient(
            app, base_url=f"{scheme}://192.168.1.50", client=(peer, 55000)
        ) as client:
            res = client.get("/api/teacher-info")
        assert res.status_code == 200
        assert res.headers["cache-control"] == "no-store"
        assert res.json()["teacher_code"] == TEACHER_CODE

    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_other_device_does_not_receive_unauthenticated_join_or_teacher_codes(self, app, scheme):
        with TestClient(
            app, base_url=f"{scheme}://192.168.1.50", client=("192.168.1.51", 55000)
        ) as client:
            res = client.get("/api/teacher-info", headers={
                "Host": "192.168.1.51", "X-Forwarded-For": "127.0.0.1",
            })
        assert res.status_code == 200
        info = res.json()
        assert set(info) == {"teacher_url", "student_url", "tls", "languages", "cert_warning"}
        assert info["student_url"] == "http://192.168.5.25:8000/"
        assert "code" not in info
        assert "join_url" not in info
        assert "teacher_code" not in info
        assert JOIN_CODE not in res.text
        assert TEACHER_CODE not in res.text

    def test_each_app_generates_a_six_digit_teacher_code(self):
        codes = []
        for _ in range(3):
            with TestClient(make_app()) as client:
                code = client.get("/api/teacher-info").json()["teacher_code"]
                assert len(code) == 6 and code.isascii() and code.isdecimal()
                codes.append(code)
        assert len(set(codes)) > 1


class TestModelValidation:
    def test_missing_model_reports_recovery_steps(self, tmp_path):
        config = AppConfig(
            models=ModelsConfig(dir=str(tmp_path)),
            asr=AsrConfig(engine="faster-whisper", model="faster-whisper-small"),
            mt=MtConfig(engine="fake"),
        )
        with pytest.raises(FileNotFoundError, match="download_models"):
            build_asr_engine(config)


class TestConnectionDiagnostics:
    @pytest.mark.timeout(90)
    def test_windows_launcher_preserves_os_settings(self):
        import json
        import os
        import subprocess
        from pathlib import Path

        if os.name != "nt":
            pytest.skip("Windows OS設定の比較")
        root = Path(__file__).resolve().parents[2]
        snapshot = r"""
        $ErrorActionPreference = 'Stop'
        [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
        try {
            @{
                profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore | Sort-Object Name | Select-Object Name, Enabled, DefaultInboundAction, AllowInboundRules, AllowLocalFirewallRules)
                rules = @(Get-NetFirewallRule -PolicyStore ActiveStore | Sort-Object Name | Select-Object Name, Enabled, Direction, Action, Profile)
                addresses = @(Get-NetIPAddress -AddressFamily IPv4 | Sort-Object InterfaceIndex, IPAddress | Select-Object InterfaceIndex, IPAddress, PrefixLength)
                dns = @(Get-DnsClientServerAddress | Sort-Object InterfaceIndex, AddressFamily | Select-Object InterfaceIndex, AddressFamily, ServerAddresses)
                policies = @(Get-ExecutionPolicy -List | Select-Object Scope, ExecutionPolicy)
                roots = @(Get-ChildItem Cert:\LocalMachine\Root, Cert:\CurrentUser\Root | Sort-Object Thumbprint | Select-Object Thumbprint)
            } | ConvertTo-Json -Depth 5 -Compress
        } catch { exit 3 }
        """

        def settings():
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", snapshot],
                capture_output=True, encoding="utf-8", timeout=25,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode:
                pytest.skip("OS設定を取得する権限が無いため比較は未確認")
            return json.loads(result.stdout)

        before = settings()
        paths = [root / "config.yaml", root / ".venv" / ".setup-complete"]
        paths.extend((root / "certs").glob("*.pem"))
        files_before = {path: path.read_bytes() for path in paths if path.is_file()}
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(root / "scripts" / "run.ps1"), "-Diagnose"],
            cwd=root, capture_output=True, timeout=35, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert result.returncode == 0
        assert settings() == before
        assert {path: path.read_bytes() for path in files_before} == files_before

    def test_help_uses_configured_ports_and_separates_unconfirmed_stages(self, monkeypatch):
        config = make_ws_test_config()
        config.server.http_port = 18081
        config.server.https_port = 18444
        app = create_app(config, Publication(config.server), asr_engine=FakeASREngine(),
                         mt_engine=FakeTranslationEngine(["en", "zh"]), join_code=JOIN_CODE)
        with TestClient(app) as client:
            response = client.get("/diagnostics-help")
            assert response.status_code == 200
            assert "http://192.168.5.25:18081/healthz" in response.text
            assert "https://192.168.5.25:18444/healthz" in response.text
            assert "http://127.0.0.1:18081/healthz" in response.text
            assert "start.bat --diagnose" in response.text
            assert "connection-report.json" not in response.text
            assert "server.diagnostics" not in response.text
            assert "{{" not in response.text
            assert "AP分離と断定" in response.text
            assert "モデル" in response.text
            assert "WS参加: 未確認" in response.text
            assert JOIN_CODE not in response.text
            assert "?code=" not in response.text
            assert 'href="/connection-help"' in client.get("/").text
            assert 'href="/diagnostics-help"' in client.get("/teacher").text

    def test_unavailable_observations_are_unknown_and_report_has_no_secrets(
        self, tmp_path, monkeypatch, capsys
    ):
        import json
        import socket
        import subprocess
        from http.client import HTTPConnection

        from server.diagnostics import main

        config = tmp_path / "config.yaml"
        config.write_text(
            "server:\n  http_port: 18081\n  https_port: 18444\n"
            f"  cert_dir: '{tmp_path.as_posix()}'\n",
            encoding="utf-8",
        )

        def denied(*args, **kwargs):
            raise PermissionError("sensitive detail must not be included")

        monkeypatch.setattr("server.network.list_addresses", lambda: [])
        monkeypatch.setattr(socket, "getaddrinfo", denied)
        monkeypatch.setattr(subprocess, "run", denied)
        monkeypatch.setattr(HTTPConnection, "connect", denied)
        before = config.read_bytes()
        assert main(["--config", str(config), "--json"]) == 0
        output = capsys.readouterr().out
        report = json.loads(output)
        assert report["ports"] == {"http": 18081, "https": 18444}
        assert report["network"]["status"] == "unknown"
        assert report["network"]["usable_for_remote"] is False
        assert "別端末用の接続先として案内できません" in report["next_steps"][0]
        assert report["listeners"]["status"] == "unknown"
        assert report["firewall"]["status"] == "unknown"
        assert report["probes"]["loopback_http"]["status"] == "unknown"
        assert set(report["remote"]) == {"http", "tls", "page", "ws_join"}
        assert all(check["status"] == "unknown" for check in report["remote"].values())
        assert report["runtime"]["python"]
        assert report["record"]["next_stage"] == ""
        assert "sensitive detail" not in output
        assert JOIN_CODE not in output
        assert "PRIVATE KEY" not in output
        assert config.read_bytes() == before

    def test_live_http_is_distinct_from_models_and_remote_checks(self, tmp_path, monkeypatch, capsys):
        import json
        import socket
        import subprocess
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from server.diagnostics import diagnose, print_report

        paths = []
        inventory_started = threading.Event()
        page_requested = threading.Event()

        def list_addresses():
            assert inventory_started.wait(timeout=5), "NIC照会の完了待ちでOS照会が始まらない"
            return [InterfaceAddress("Wi-Fi", "192.168.5.25", True, "physical")]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                if self.path == "/":
                    page_requested.set()
                self.send_response(503 if self.path == "/ready" else 200)
                self.end_headers()
                self.wfile.write({
                    "/healthz": b'{"status":"ok","ready":false}',
                    "/ready": b'{"status":"loading"}',
                    "/": b"<!doctype html><title>Live Translation</title>",
                }[self.path])

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        config = make_ws_test_config()
        config.server.http_port = server.server_port
        config.server.cert_dir = str(tmp_path)
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", server.server_port))
        ])

        def windows_read(args, **kwargs):
            # OS境界: 読み取り専用スクリプトだけを受け付ける。
            assert args[args.index("-File") + 1].endswith("diagnose_windows.ps1")
            inventory_started.set()
            assert page_requested.wait(timeout=5), "OS照会の完了待ちでページ検査が止まった"
            return subprocess.CompletedProcess(args, 0, json.dumps({
                "listeners": {"status": "observed", "detail": "取得済み", "items": [
                    {"LocalAddress": "127.0.0.1", "LocalPort": server.server_port,
                     "OwningProcess": 123, "ProcessName": "python"}
                ]},
                "firewall": {"status": "unknown", "detail": "権限不足"},
            }), "")

        monkeypatch.setattr("server.network.list_addresses", list_addresses)
        monkeypatch.setattr(subprocess, "run", windows_read)
        monkeypatch.setattr("platform.system", lambda: "Windows")
        try:
            report = diagnose(config)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)
        assert report["probes"]["loopback_http"]["status"] == "ok"
        assert report["probes"]["selected_ip_http"]["status"] == "ok"
        assert report["probes"]["models"]["status"] == "failed"
        assert report["probes"]["models"]["http_status"] == 503
        assert report["probes"]["page"]["status"] == "ok"
        assert report["listeners"]["items"][0]["ProcessName"] == "python"
        assert report["firewall"]["status"] == "unknown"
        assert all(item["status"] == "unknown" for item in report["remote"].values())
        assert set(paths) == {"/healthz", "/ready", "/"}
        print_report(report)
        assert capsys.readouterr().out.startswith("Live Translation 接続診断（読み取り専用）")

    @pytest.mark.parametrize("as_bytes", [True, False], ids=["bytes", "text"])
    def test_slow_firewall_does_not_discard_listener_results(self, tmp_path, monkeypatch, as_bytes):
        import json
        import subprocess
        from http.client import HTTPConnection

        from server.diagnostics import diagnose

        def slow(args, **kwargs):
            output = json.dumps({"listeners": {
                "status": "observed", "detail": "取得済み", "items": [{"OwningProcess": 456}]
            }}, ensure_ascii=False)
            raise subprocess.TimeoutExpired(args, 20, output=output.encode("utf-8") if as_bytes else output)

        def denied(*args, **kwargs):
            raise PermissionError()

        monkeypatch.setattr("platform.system", lambda: "Windows")
        monkeypatch.setattr(subprocess, "run", slow)
        monkeypatch.setattr(HTTPConnection, "connect", denied)
        config = make_ws_test_config()
        config.server.cert_dir = str(tmp_path)
        report = diagnose(config)
        assert report["listeners"]["items"] == [{"OwningProcess": 456}]
        assert report["listeners"]["detail"] == "取得済み"
        assert report["firewall"]["status"] == "unknown"

    def test_tls_checks_ip_and_key_without_changing_or_exporting_files(self, tmp_path, monkeypatch):
        import json
        import socket
        from http.client import HTTPConnection

        from scripts.make_cert import generate
        from server.diagnostics import diagnose

        cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
        generate(cert, key)
        config = make_ws_test_config()
        config.server.cert_dir = str(tmp_path)
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.5.25", 0))
        ])

        def denied(*args, **kwargs):
            raise PermissionError()

        monkeypatch.setattr(HTTPConnection, "connect", denied)
        monkeypatch.setattr("subprocess.run", denied)
        original = (cert.read_bytes(), key.read_bytes())
        report = diagnose(config)
        assert report["tls"]["certificate"]["status"] == "ok"
        assert report["tls"]["key_pair"]["status"] == "ok"
        assert report["tls"]["remote_trust"]["status"] == "unknown"
        assert (cert.read_bytes(), key.read_bytes()) == original
        assert "PRIVATE KEY" not in json.dumps(report)
        monkeypatch.setattr("server.network.list_addresses", lambda: [
            InterfaceAddress("Wi-Fi", "192.168.5.26", True, "physical")
        ])
        assert diagnose(config)["tls"]["certificate"]["status"] == "failed"
        generate(tmp_path / "other.pem", key)
        assert diagnose(config)["tls"]["key_pair"]["status"] == "failed"

    def test_text_report_shows_unobtainable_as_unconfirmed(self, tmp_path, monkeypatch, capsys):
        import socket
        import subprocess
        from http.client import HTTPConnection

        from server.diagnostics import main

        config = tmp_path / "config.yaml"
        config.write_text(
            "server:\n  http_port: 18081\n  https_port: 18444\n"
            f"  cert_dir: '{tmp_path.as_posix()}'\n",
            encoding="utf-8",
        )

        def denied(*args, **kwargs):
            raise PermissionError("sensitive detail must not be included")

        monkeypatch.setattr("server.network.list_addresses", lambda: [])
        monkeypatch.setattr(socket, "getaddrinfo", denied)
        monkeypatch.setattr(subprocess, "run", denied)
        monkeypatch.setattr(HTTPConnection, "connect", denied)
        assert main(["--config", str(config)]) == 0
        output = capsys.readouterr().out
        assert "採用IP: 未確認" in output
        assert "None" not in output
        assert "設定ポート: HTTP=18081 / HTTPS=18444" in output
        for name in ("待受プロセス", "ファイアウォール", "ループバックHTTP", "モデル準備"):
            assert f"{name}: 未確認" in output
        assert "確認済み" not in output
        assert "別端末用の接続先として案内できません" in output
        assert "sensitive detail" not in output

    @staticmethod
    def steps_report(certificate="ok"):
        return {
            "network": {"selected_ip": "192.168.5.25", "usable_for_remote": True},
            "ports": {"http": 18081, "https": 18444},
            "probes": {"loopback_http": {"status": "ok"}, "selected_ip_http": {"status": "ok"}},
            "tls": {"certificate": {"status": certificate}, "key_pair": {"status": "ok"}},
            "record": {"config_file": "custom.yaml"},
        }

    def test_next_steps_separate_server_remote_models_and_stages(self):
        from server.diagnostics import next_steps

        text = "\n".join(next_steps(self.steps_report(), Publication(ServerConfig(http_port=18081, https_port=18444))))
        assert "http://127.0.0.1:18081/healthz" in text
        assert "同PCと別端末で http://192.168.5.25:18081/healthz を比較" in text
        assert "/ready の503はモデル未準備" in text
        assert "https://192.168.5.25:18444/healthz" in text
        assert "最終URL" in text
        assert "WS参加" in text
        assert "AP分離と断定しません" in text
        assert "参加コード" in text and "秘密鍵" in text
        assert ":8000" not in text and ":8443" not in text
        assert "certificate-recovery" not in text

    def test_certificate_failure_points_to_recovery_not_remote_trust(self):
        from server.diagnostics import next_steps

        text = "\n".join(next_steps(self.steps_report(certificate="failed"), Publication(ServerConfig(http_port=18081, https_port=18444))))
        assert "docs/certificate-recovery.md" in text
        assert r'.venv\Scripts\python scripts\make_cert.py --config "custom.yaml" --advertise-ip 192.168.5.25' in text
        assert "certificate-recovery" not in "\n".join(next_steps(self.steps_report(certificate="unknown"), Publication(ServerConfig(http_port=18081, https_port=18444))))

    def test_record_templates_share_one_field_list(self, monkeypatch):
        import re
        from html import escape
        from pathlib import Path

        from server.diagnostics import RECORD_FIELDS, diagnose, record_template

        template = record_template()
        for label in ("時刻", "端末・OSの版", "ブラウザの版", "入力したURL（参加コードを伏せる）",
                      "最終URL（参加コードを伏せる）", "サーバーPCのHTTP: 未確認", "別端末のHTTP: 未確認",
                      "別端末のTLS: 未確認", "別端末のページ取得: 未確認", "別端末のWS参加: 未確認",
                      "実際のエラー（参加コードを伏せる）", "対応ログ（参加コードを伏せる",
                      "最後に成功した段階:", "次に試す段階・担当者:"):
            assert label in template
        guide = (Path(__file__).resolve().parents[2] / "docs" / "connection-diagnostics.md").read_text(encoding="utf-8")
        assert re.search(r"```text\n(.*?)\n```", guide, re.S).group(1) == template
        config = make_ws_test_config()
        app = create_app(config, Publication(config.server), asr_engine=FakeASREngine(),
                         mt_engine=FakeTranslationEngine(["en", "zh"]), join_code=JOIN_CODE)
        with TestClient(app) as client:
            assert f"<pre>{escape(template)}</pre>" in client.get("/diagnostics-help").text
        monkeypatch.setattr("server.network.list_addresses", lambda: [])
        monkeypatch.setattr("server.diagnostics.probe_http", lambda *a: {"status": "unknown", "detail": ""})
        monkeypatch.setattr("server.diagnostics.inspect_windows", lambda config: {
            name: {"status": "unknown", "detail": ""} for name in ("interfaces", "listeners", "firewall")
        })
        record = diagnose(make_ws_test_config(), config_file="custom.yaml")["record"]
        assert list(record) == [key for key, _, _ in RECORD_FIELDS]
        assert record["config_file"] == "custom.yaml"
        assert record["remote_ws_join"] == "未確認" and record["next_stage"] == ""

    def test_help_without_selected_ip_keeps_guidance_but_hides_remote_urls(self, monkeypatch):
        config = make_ws_test_config()
        config.server.http_port = 18081
        app = create_app(config, Publication(config.server), asr_engine=FakeASREngine(),
                         mt_engine=FakeTranslationEngine(["en", "zh"]), join_code=JOIN_CODE)
        monkeypatch.setattr("server.network.list_addresses", lambda: [])
        with TestClient(app) as client:
            response = client.get("/diagnostics-help")
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert "先生から案内されたURLを開き直してください" in response.text
        assert "サーバーを再起動し、接続先を再選択してください" in response.text
        assert "http://127.0.0.1:18081/healthz" in response.text
        assert "start.bat --diagnose" in response.text
        assert "connection-report.json" not in response.text
        assert "server.diagnostics" not in response.text
        assert "別端末のWS参加: 未確認" in response.text
        assert "{{" not in response.text
        assert "https://" not in response.text
        assert "上記HTTPS" not in response.text and "同じHTTPS URL" not in response.text
        assert JOIN_CODE not in response.text


class TestWebProductName:
    @pytest.mark.parametrize(("path", "page_name"), [
        ("/", "授業字幕"),
        ("/teacher", "先生ページ"),
        ("/connection-help", "接続に困ったとき"),
    ])
    def test_pages_use_public_product_name(self, path, page_name):
        import re

        with TestClient(make_app()) as client:
            response = client.get(path)
        assert response.status_code == 200
        assert f"<title>Live Translation - {page_name}</title>" in response.text
        assert re.search(r"<h1[^>]*>Live Translation(?:[^<]*)</h1>", response.text)
        assert "LinguaBridge" not in response.text

    def test_diagnostics_recognize_served_pages_and_reject_other_names(self, launcher):
        import asyncio

        from starlette.responses import HTMLResponse

        from server.diagnostics import probe_http
        from tests.listeners import run_in_worker

        @launcher.app.get("/old-name")
        async def old_name():
            return HTMLResponse("<title>LinguaBridge</title>")

        @launcher.app.get("/other-app")
        async def other_app():
            return HTMLResponse("<title>Another application</title>")

        async def scenario():
            async with launcher.serving() as ports:
                for path in ("/", "/teacher", "/connection-help"):
                    result = await asyncio.to_thread(probe_http, "127.0.0.1", ports[0], path)
                    assert result["status"] == "ok", result
                for path in ("/old-name", "/other-app"):
                    result = await asyncio.to_thread(probe_http, "127.0.0.1", ports[0], path)
                    assert result["http_status"] == 200
                    assert result["status"] == "failed", result
                    assert "期待するアプリ応答ではありません" in result["detail"]

        run_in_worker(scenario, timeout=15)
