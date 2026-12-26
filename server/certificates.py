"""接続先確定後に行う証明書の読み取り検証と、自己署名証明書の自動生成・更新。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from server.config import ServerConfig

DEFAULT_CERT_VALIDITY_DAYS = 365
DEFAULT_CERT_WARN_DAYS = 30


def sanitize_local_hostname(hostname: str | None = None) -> str:
    """mDNS `.local` SAN 向けに安全なホスト名ラベルへ正規化する。"""
    raw = (hostname if hostname is not None else socket.gethostname()).strip().lower()
    if raw.endswith("."):
        raw = raw.rstrip(".")
    if raw.endswith(".local"):
        raw = raw[:-6]
    cleaned = re.sub(r"[^a-z0-9-]+", "-", raw).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:63].strip("-")
    return cleaned or "live-translation"


def build_san_entries(ip: str, *, hostname: str | None = None) -> list:
    """自己署名証明書へ埋め込む SAN（IPv4 + 127.0.0.1 + localhost + <host>.local）を組み立てる。"""
    from cryptography import x509

    safe_host = sanitize_local_hostname(hostname)
    names: list = [x509.DNSName("localhost"), x509.DNSName(f"{safe_host}.local")]

    loopback = ipaddress.ip_address("127.0.0.1")
    names.append(x509.IPAddress(loopback))
    try:
        lan_ip = ipaddress.ip_address(ip)
        if lan_ip != loopback:
            names.append(x509.IPAddress(lan_ip))
    except ValueError:
        pass
    return names


def inspect_certificate(
    config: ServerConfig,
    ip: str | None,
    *,
    warn_days: int = DEFAULT_CERT_WARN_DAYS,
) -> dict:
    result: dict = {
        "certificate": {"status": "unknown", "detail": "接続先未確定のため証明書未確認"},
        "key_pair": {"status": "unknown", "detail": "接続先未確定のため鍵未確認"},
        "remote_trust": {"status": "unknown", "detail": "別端末の信頼・マイク・字幕は未確認"},
    }
    if ip is None:
        return result
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        cert = x509.load_pem_x509_certificate(config.cert_path().read_bytes())
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            addresses = [str(value) for value in san.get_values_for_type(x509.IPAddress)]
            dns_names = list(san.get_values_for_type(x509.DNSName))
        except x509.ExtensionNotFound:
            addresses = []
            dns_names = []
        now = datetime.now(timezone.utc)
        issues = []
        if ip not in addresses:
            issues.append(f"SAN不一致（採用IP {ip}）")
        if now < cert.not_valid_before_utc:
            issues.append("有効期間前")
        if now >= cert.not_valid_after_utc:
            issues.append("期限切れ")
        days_remaining = (cert.not_valid_after_utc - now).days
        expiring_soon = now < cert.not_valid_after_utc and 0 <= days_remaining <= warn_days
        result["certificate"] = {
            "status": "failed" if issues else "ok",
            "detail": " / ".join(issues) if issues else "採用IPとSAN一致・有効期間内",
            "ip_addresses": addresses,
            "dns_names": dns_names,
            "not_before": cert.not_valid_before_utc.isoformat(),
            "expires": cert.not_valid_after_utc.isoformat(),
            "days_remaining": days_remaining,
            "expiring_soon": expiring_soon,
            "sha256": cert.fingerprint(hashes.SHA256()).hex(),
            "checked_at": now.isoformat(),
        }
    except FileNotFoundError:
        result["certificate"] = {"status": "failed", "detail": "証明書なし"}
    except ValueError:
        result["certificate"] = {"status": "failed", "detail": "証明書の形式を確認できません"}
    except (OSError, ImportError) as exc:
        result["certificate"] = {"status": "unknown", "detail": f"証明書未確認: {type(exc).__name__}"}
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(config.cert_path()), str(config.key_path()), password="")
        result["key_pair"] = {"status": "ok", "detail": "証明書と秘密鍵が一致"}
    except FileNotFoundError:
        result["key_pair"] = {"status": "failed", "detail": "証明書または秘密鍵なし"}
    except ssl.SSLError:
        result["key_pair"] = {"status": "failed", "detail": "鍵不整合または証明書・鍵の形式不正"}
    except OSError as exc:
        result["key_pair"] = {"status": "unknown", "detail": f"鍵未確認: {type(exc).__name__}"}
    return result


def certificate_ready(report: dict) -> bool:
    return all(report[name]["status"] == "ok" for name in ("certificate", "key_pair"))


def certificate_warning(
    report: dict,
    *,
    warn_days: int = DEFAULT_CERT_WARN_DAYS,
) -> str | None:
    """証明書の状態から先生画面へ出す簡潔な日本語警告文を返す。正常なら None。"""
    cert = report.get("certificate", {})
    key_pair = report.get("key_pair", {})
    if cert.get("status") == "failed":
        detail = str(cert.get("detail") or "要確認")
        if "期限切れ" in detail:
            return "証明書の有効期限が切れています。サーバーを再起動して証明書を再生成してください。"
        return f"証明書に問題があります（{detail}）。サーバーを再起動して再確認してください。"
    if key_pair.get("status") == "failed":
        detail = str(key_pair.get("detail") or "要確認")
        return f"証明書の秘密鍵に問題があります（{detail}）。サーバーを再起動して再確認してください。"
    days = cert.get("days_remaining")
    if isinstance(days, int) and 0 <= days <= warn_days:
        return f"証明書の有効期限が近づいています（残り{days}日）。必要に応じてサーバーを再起動して証明書を更新してください。"
    return None


def read_certificate_pair(paths: tuple[Path, Path]) -> list[bytes | None]:
    values: list[bytes | None] = []
    for path in paths:
        try:
            values.append(path.read_bytes())
        except FileNotFoundError:
            values.append(None)
    return values


def backup_certificate_pair(paths: tuple[Path, Path], values: list[bytes | None]) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = paths[0].parent / "backups" / f"{stamp}-{uuid.uuid4().hex[:8]}"
    backup.mkdir(parents=True, mode=0o700)
    entries = []
    with ExitStack() as cleanup:
        for name, path, value in zip(("cert.pem", "key.pem"), paths, values):
            if value is not None:
                _write_new_file(backup / name, value, path, cleanup, verify=True)
            entries.append({
                "target": str(path.resolve()),
                "sha256": hashlib.sha256(value).hexdigest() if value is not None else None,
            })
        # 一組を同期して内容を照合した後に、復元に必要な目録を確定する。
        manifest = json.dumps(entries)
        record = backup / "manifest.json"
        with record.open("x+", encoding="utf-8") as stream:
            cleanup.callback(record.unlink, missing_ok=True)
            stream.write(manifest)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if stream.read() != manifest:
                raise OSError("証明書と鍵の退避記録を確認できません")
        cleanup.pop_all()
    return backup


def write_certificate_pair(
    paths: tuple[Path, Path],
    values: list[bytes | None],
    *,
    sources: tuple[Path, Path] | None = None,
) -> None:
    """更新時は現用ファイル、退避時や消えた鍵の復元時はコピー元の権限で作成する。"""
    with ExitStack() as cleanup:
        staged: list[Path | None] = []
        for path, value, source in zip(paths, values, sources or paths):
            if value is None:
                staged.append(None)
                continue
            if not path.parent.is_dir():
                path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.parent / f".cert-{uuid.uuid4().hex}"
            _write_new_file(temporary, value, path if path.exists() else source, cleanup)
            staged.append(temporary)
        for path, replacement in zip(paths, staged):
            if replacement is None:
                path.unlink(missing_ok=True)
            else:
                os.replace(replacement, path)
        cleanup.pop_all()


def _write_new_file(
    destination: Path, value: bytes, source: Path, cleanup: ExitStack, *, verify: bool = False,
) -> None:
    def created(stage: Path) -> None:
        cleanup.callback(stage.unlink, missing_ok=True)

    protected = False
    if sys.platform == "win32":
        from server.recording_windows import create_protected, supports_file_permissions

        if source.exists() and supports_file_permissions(source):
            create_protected(source, destination, created)
            protected = True
    if not protected:
        destination.touch(mode=0o600, exist_ok=False)
        created(destination)
    with destination.open("r+b" if verify else "wb") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
        if verify:
            stream.seek(0)
            if stream.read() != value:
                raise OSError("退避した証明書と鍵の組が元の内容と一致しません")


def ensure_self_signed_certificate(
    config: ServerConfig,
    ip: str,
    *,
    hostname: str | None = None,
    validity_days: int = DEFAULT_CERT_VALIDITY_DAYS,
    warn_days: int = DEFAULT_CERT_WARN_DAYS,
) -> dict:
    """完全オフラインで自己署名証明書を検証し、欠損・期限切れ・不整合・SAN不一致なら自動生成する。"""
    report = inspect_certificate(config, ip, warn_days=warn_days)
    if certificate_ready(report):
        return {**report, "regenerated": False, "backup_path": None}

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    cert_path = config.cert_path()
    key_path = config.key_path()
    if cert_path.resolve() == key_path.resolve():
        raise ValueError("証明書と鍵には別のファイルを指定してください")
    cert_path.parent.mkdir(parents=True, exist_ok=True)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Live Translation")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=validity_days))
        .add_extension(x509.SubjectAlternativeName(build_san_entries(ip, hostname=hostname)), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    key_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )

    paths = (cert_path, key_path)
    original = read_certificate_pair(paths)
    backup = backup_certificate_pair(paths, original) if any(v is not None for v in original) else None
    try:
        write_certificate_pair(paths, [cert_bytes, key_bytes])
    except BaseException:
        try:
            write_certificate_pair(paths, original)
        except OSError as exc:
            raise OSError(f"証明書と鍵を元に戻せません。退避先を確認してください: {backup}") from exc
        raise

    updated = inspect_certificate(config, ip, warn_days=warn_days)
    return {
        **updated,
        "regenerated": True,
        "backup_path": str(backup) if backup is not None else None,
    }


def print_certificate_report(report: dict) -> None:
    for label, name in (("証明書", "certificate"), ("鍵", "key_pair")):
        item = report[name]
        print(f"  TLS {label}: {item['status']} / {item['detail']}")
    cert = report["certificate"]
    if "sha256" in cert:
        print(f"  SAN IP: {', '.join(cert['ip_addresses'])}")
        if cert.get("dns_names"):
            print(f"  SAN DNS: {', '.join(cert['dns_names'])}")
        print(f"  有効期間: {cert['not_before']} ～ {cert['expires']}")
        print(f"  検証時刻: {cert['checked_at']} / SHA256: {cert['sha256']}")
    print(f"  {report['remote_trust']['detail']}（警告承認と授業機能の成功は別判定）")
