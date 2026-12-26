"""Issue #273: 自己署名証明書自動管理・期限警告・役割別レート制限とTTL掃除のユニットテスト。"""

from __future__ import annotations

import os
import socket
from threading import Lock
from pathlib import Path

import pytest

from cryptography import x509

from server.certificates import (
    certificate_ready,
    certificate_warning,
    ensure_self_signed_certificate,
    inspect_certificate,
    sanitize_local_hostname,
    write_certificate_pair,
)
from server.config import ServerConfig
from server.network import InterfaceAddress
from server.publication import Publication
from server.rate_limit import JoinRateLimiter
from tests.certificates import write_pair
from tests.file_access import file_access, restrict_file
from tests.net_guard import guard_network


class FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


def test_ensure_self_signed_certificate_generates_offline_with_ip_and_local_dns_san(tmp_path):
    config = ServerConfig(cert_dir=str(tmp_path))
    with guard_network() as guard:
        result = ensure_self_signed_certificate(config, "192.168.50.10", hostname="Classroom PC 01")
    guard.assert_no_external_traffic()
    assert not guard.external_lookups

    assert result["regenerated"] is True
    assert result["backup_path"] is None
    assert certificate_ready(result)
    assert "192.168.50.10" in result["certificate"]["ip_addresses"]
    assert "127.0.0.1" in result["certificate"]["ip_addresses"]
    assert "localhost" in result["certificate"]["dns_names"]
    assert "classroom-pc-01.local" in result["certificate"]["dns_names"]
    assert result["certificate"]["expiring_soon"] is False
    assert certificate_warning(result) is None

    # Idempotent: second call does not overwrite valid cert
    before_bytes = (config.cert_path().read_bytes(), config.key_path().read_bytes())
    second = ensure_self_signed_certificate(config, "192.168.50.10", hostname="Classroom PC 01")
    assert second["regenerated"] is False
    assert (config.cert_path().read_bytes(), config.key_path().read_bytes()) == before_bytes


def test_ensure_self_signed_certificate_backs_up_and_regenerates_on_ip_change_or_expiry(tmp_path):
    config = ServerConfig(cert_dir=str(tmp_path))
    first = ensure_self_signed_certificate(config, "192.168.50.10", hostname="school-host")
    first_sha = first["certificate"]["sha256"]
    first_cert_bytes = config.cert_path().read_bytes()

    # Active LAN IP changed -> regenerates and backs up previous pair
    updated = ensure_self_signed_certificate(config, "192.168.50.20", hostname="school-host")
    assert updated["regenerated"] is True
    assert updated["backup_path"] is not None
    assert updated["certificate"]["sha256"] != first_sha
    assert "192.168.50.20" in updated["certificate"]["ip_addresses"]
    backup_cert = tmp_path / "backups"
    assert backup_cert.is_dir()
    assert any((entry / "cert.pem").read_bytes() == first_cert_bytes for entry in backup_cert.iterdir())

    # Expired cert -> regenerates
    write_pair(tmp_path, ip="192.168.50.20", days=-1, starts=-100)
    expired_report = inspect_certificate(config, "192.168.50.20")
    assert expired_report["certificate"]["status"] == "failed"
    assert "有効期限が切れています" in (certificate_warning(expired_report) or "")

    healed = ensure_self_signed_certificate(config, "192.168.50.20")
    assert healed["regenerated"] is True
    assert certificate_ready(healed)
    expected_local = f"{sanitize_local_hostname(socket.gethostname())}.local"
    assert expected_local in healed["certificate"]["dns_names"]


def test_both_files_must_be_synced_before_changing_the_certificate_pair(tmp_path, monkeypatch):
    paths = tmp_path / "cert.pem", tmp_path / "key.pem"
    original = [b"current certificate", b"current key"]
    for path, value in zip(paths, original):
        path.write_bytes(value)
    restrict_file(paths[1])
    access = [file_access(path) for path in paths]
    sync = os.fsync
    lock = Lock()
    count = 0

    def fail_second_sync(fd):
        nonlocal count
        with lock:
            count += 1
            if count == 2:
                raise OSError("同期失敗")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_second_sync)
    with pytest.raises(OSError, match="同期失敗"):
        write_certificate_pair(paths, [b"new certificate", b"new key"])

    assert [path.read_bytes() for path in paths] == original
    assert [file_access(path) for path in paths] == access
    assert not list(tmp_path.glob(".cert-*"))


@pytest.mark.parametrize("damaged", [1, 2, 3], ids=["certificate", "key", "manifest"])
def test_auto_renewal_keeps_pair_if_backup_is_incomplete(tmp_path, monkeypatch, damaged):
    config = ServerConfig(cert_dir=str(tmp_path))
    write_pair(tmp_path, ip="192.168.50.10")
    paths = config.cert_path(), config.key_path()
    original = [path.read_bytes() for path in paths]
    sync = os.fsync
    count = 0

    def truncate_on_sync(fd):
        nonlocal count
        count += 1
        if count == damaged:
            os.ftruncate(fd, 0)
        sync(fd)

    monkeypatch.setattr(os, "fsync", truncate_on_sync)
    with pytest.raises(OSError, match="退避"):
        ensure_self_signed_certificate(config, "192.168.50.20")

    assert [path.read_bytes() for path in paths] == original
    assert not list((tmp_path / "backups").rglob("manifest.json"))


@pytest.mark.parametrize("operation", ["auto", "manual", "restore"])
@pytest.mark.parametrize("check_backup", [False, True])
def test_certificate_renewal_preserves_individual_key_access(tmp_path, operation, check_backup):
    from scripts.make_cert import replace_pair

    config = ServerConfig(cert_dir=str(tmp_path))
    ensure_self_signed_certificate(config, "192.168.50.10")
    key = config.key_path()
    restrict_file(key)
    access = file_access(key)
    old = key.read_bytes()
    if operation == "manual":
        replace_pair(config.cert_path(), key, ip="192.168.50.20", restore=None)
        backup, = (tmp_path / "backups").iterdir()
    else:
        updated = ensure_self_signed_certificate(config, "192.168.50.20")
        backup = Path(updated["backup_path"])
    assert (backup / "key.pem").read_bytes() == old
    assert key.read_bytes() != old
    assert certificate_ready(inspect_certificate(config, "192.168.50.20"))
    if operation == "restore":
        key.unlink()
        replace_pair(config.cert_path(), key, ip="192.168.50.10", restore=backup)
        assert key.read_bytes() == old
        assert certificate_ready(inspect_certificate(config, "192.168.50.10"))
    assert file_access(backup / "key.pem" if check_backup else key) == access


def test_renewal_key_install_failure_keeps_previous_pair_and_access(tmp_path, monkeypatch):
    import os

    config = ServerConfig(cert_dir=str(tmp_path))
    ensure_self_signed_certificate(config, "192.168.50.10")
    paths = config.cert_path(), config.key_path()
    restrict_file(config.key_path())
    original = [(p.read_bytes(), file_access(p)) for p in paths]
    replace = os.replace
    failed = False

    def deny_once(source, target):
        nonlocal failed
        if target == config.key_path() and not failed:
            failed = True
            raise PermissionError("key unavailable")
        return replace(source, target)

    monkeypatch.setattr(os, "replace", deny_once)
    with pytest.raises(PermissionError, match="key unavailable"):
        ensure_self_signed_certificate(config, "192.168.50.20")
    assert failed
    assert [(p.read_bytes(), file_access(p)) for p in paths] == original
    assert not list(tmp_path.rglob(".cert-*"))


def test_inspect_certificate_flags_expiring_soon_and_builds_warning(tmp_path):
    config = ServerConfig(cert_dir=str(tmp_path))
    write_pair(tmp_path, ip="192.168.5.25", days=10, starts=-1)
    report = inspect_certificate(config, "192.168.5.25", warn_days=30)
    assert certificate_ready(report)
    assert report["certificate"]["expiring_soon"] is True
    warning = certificate_warning(report, warn_days=30)
    assert warning is not None
    assert "有効期限が近づいています" in warning

    # Beyond warn_days -> not expiring soon
    write_pair(tmp_path, ip="192.168.5.25", days=90, starts=-1)
    healthy = inspect_certificate(config, "192.168.5.25", warn_days=30)
    assert healthy["certificate"]["expiring_soon"] is False
    assert certificate_warning(healthy, warn_days=30) is None


def test_publication_auto_cert_generates_on_startup_and_tracks_runtime_ip_change(tmp_path, monkeypatch):
    addresses = [InterfaceAddress("Wi-Fi", "10.20.30.40", True, "physical")]
    monkeypatch.setattr("server.network.list_addresses", lambda: list(addresses))
    clock = FakeClock(10.0)
    config = ServerConfig(cert_dir=str(tmp_path), auto_cert=True)

    publication = Publication(config, cache_ttl_s=1.0, clock=clock)
    assert publication.https_available is True
    assert "10.20.30.40" in publication.tls["certificate"]["ip_addresses"]
    assert publication.cert_warning is None

    # Simulate DHCP IP change on Wi-Fi
    addresses[:] = [InterfaceAddress("Wi-Fi", "10.20.30.99", True, "physical")]
    clock.now = 12.0
    updated = publication.current()
    assert updated.ip == "10.20.30.99"
    assert "10.20.30.99" in updated.tls["certificate"]["ip_addresses"]
    assert updated.cert_warning is not None
    assert "10.20.30.40" in updated.cert_warning and "10.20.30.99" in updated.cert_warning

    cert = x509.load_pem_x509_certificate((tmp_path / "cert.pem").read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "10.20.30.99" in {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert any(name.endswith(".local") for name in san.get_values_for_type(x509.DNSName))


def test_rate_limiter_isolates_student_and_teacher_roles_and_prunes_expired_entries():
    clock = FakeClock(0.0)
    limiter = JoinRateLimiter(
        max_failures=5,
        block_seconds=60.0,
        failure_ttl_seconds=120.0,
        clock=clock,
    )

    # 5 student failures block student on ip1, NOT teacher on ip1
    for _ in range(5):
        limiter.record_failure("10.0.0.5", role="student")
    assert limiter.is_blocked("10.0.0.5", role="student") is True
    assert limiter.is_blocked("10.0.0.5") is True  # backward-compatible default role="student"
    assert limiter.is_blocked("10.0.0.5", role="teacher") is False

    # Teacher failures on ip1 are counted independently
    for _ in range(4):
        limiter.record_failure("10.0.0.5", role="teacher")
    assert limiter.is_blocked("10.0.0.5", role="teacher") is False
    limiter.record_success("10.0.0.5", role="teacher")
    assert ("10.0.0.5", "teacher") not in limiter._failures

    # Another IP accumulates non-blocking failures that become stale
    limiter.record_failure("10.0.0.6", role="student")
    limiter.record_failure("10.0.0.7", role="teacher")
    assert len(limiter._failures) == 2

    # Advance past block_seconds: student block is automatically pruned
    clock.now = 60.0
    assert limiter.is_blocked("10.0.0.5", role="student") is False
    assert limiter._blocked_until == {}
    assert len(limiter._failures) == 2

    # Advance past failure_ttl_seconds: stale failures are automatically pruned
    clock.now = 120.0
    assert limiter.is_blocked("10.0.0.9", role="student") is False
    assert limiter._failures == {}
    assert limiter._blocked_until == {}


def test_diagnostics_and_make_cert_do_not_auto_generate_when_config_has_auto_cert(
    tmp_path, monkeypatch
):
    from pathlib import Path
    from scripts import make_cert
    from server import diagnostics
    from server.config import load_config

    addr = [InterfaceAddress("Wi-Fi", "192.168.5.25", True, "physical")]
    monkeypatch.setattr("server.network.list_addresses", lambda: list(addr))
    monkeypatch.setattr("server.network.list_runtime_addresses", lambda: list(addr))
    cfg = load_config(Path("config.yaml"), data_root=tmp_path)
    assert cfg.server.auto_cert is True
    assert not cfg.server.cert_path().exists()

    # 1. Read-only diagnostics must NOT create certificate files
    diagnostics._inspect_network(cfg.server, None)
    assert not cfg.server.cert_path().exists()
    assert not cfg.server.key_path().exists()

    # 2. make_cert without --force must NOT overwrite broken existing cert/key
    cfg.server.cert_path().parent.mkdir(parents=True, exist_ok=True)
    cfg.server.cert_path().write_text("broken-cert", encoding="utf-8")
    cfg.server.key_path().write_text("broken-key", encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["make_cert.py", "--config", "config.yaml", "--data-root", str(tmp_path)]
    )
    rc = make_cert.main()
    assert rc == make_cert.EXIT_UNCHANGED_NOT_READY
    assert cfg.server.cert_path().read_text(encoding="utf-8") == "broken-cert"
    assert cfg.server.key_path().read_text(encoding="utf-8") == "broken-key"


def test_publication_ip_change_regen_failure_does_not_claim_success(tmp_path, monkeypatch):
    from server import publication as pub_mod

    state = {"ip": "192.168.5.25"}
    get_addrs = lambda: [InterfaceAddress("Wi-Fi", state["ip"], True, "physical")]
    monkeypatch.setattr("server.network.list_addresses", get_addrs)
    monkeypatch.setattr("server.network.list_runtime_addresses", get_addrs)
    clock = FakeClock(10.0)
    server_cfg = ServerConfig(
        cert_dir=str(tmp_path),
        auto_cert=True,
    )
    pub = pub_mod.Publication(server_cfg, cache_ttl_s=1.0, clock=clock)
    assert pub.https_available is True

    # Simulate LAN IP change where cert regeneration fails with OSError
    state["ip"] = "192.168.5.99"
    clock.now = 12.0
    monkeypatch.setattr(
        pub_mod,
        "ensure_self_signed_certificate",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("read-only disk")),
    )
    pub.current()
    assert pub.ip == "192.168.5.99"
    assert pub.https_available is False
    assert pub.cert_warning is not None
    assert "自動再生成しました" not in pub.cert_warning
