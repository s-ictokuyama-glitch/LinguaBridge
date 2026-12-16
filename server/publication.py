"""起動時に確定する公開接続先と証明書の状態。"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
import logging
from pathlib import Path
import threading
import time
from urllib.parse import urlencode

from server import network
from server.certificates import (
    DEFAULT_CERT_WARN_DAYS,
    certificate_ready,
    certificate_warning,
    ensure_self_signed_certificate,
    inspect_certificate,
)
from server.config import ServerConfig

logger = logging.getLogger(__name__)

_CACHE_TTL_S = 2.0
_NETWORK_CHANGED_ERROR = (
    "ネットワークが変更されました。サーバーを再起動し、接続先を再選択してください。"
)


@dataclass(frozen=True, init=False)
class Publication:
    selected: network.InterfaceAddress
    http_port: int
    https_port: int
    cert_path: Path
    key_path: Path
    https_available: bool
    _config: ServerConfig = field(repr=False, compare=False)
    _auto_cert: bool = field(repr=False, compare=False)
    _warn_days: int = field(repr=False, compare=False)
    _tls: dict = field(repr=False, compare=False)
    _lock: threading.Lock = field(repr=False, compare=False)
    _runtime_warning: str | None = field(default=None, repr=False, compare=False)
    _cache_ttl_s: float = field(default=_CACHE_TTL_S, repr=False, compare=False)
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False, compare=False)
    _verified_at: float | None = field(default=None, repr=False, compare=False)

    def __init__(
        self,
        config: ServerConfig,
        *,
        requested_ip: str | None = None,
        interactive: bool = False,
        cache_ttl_s: float = _CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        auto_cert: bool | None = None,
        warn_days: int = DEFAULT_CERT_WARN_DAYS,
    ):
        selected = network.choose_address(
            requested_ip if requested_ip is not None else config.advertise_ip,
            interactive=interactive,
        )
        config_snapshot = config.model_copy(deep=True)
        use_auto_cert = config_snapshot.auto_cert if auto_cert is None else auto_cert
        if use_auto_cert:
            try:
                ensure_self_signed_certificate(
                    config_snapshot, selected.ip, warn_days=warn_days,
                )
            except (OSError, ImportError, ValueError) as exc:
                logger.warning("自己署名証明書の自動生成をスキップしました: %s", exc)
        tls = inspect_certificate(config_snapshot, selected.ip, warn_days=warn_days)
        for name, value in (
            ("selected", selected), ("http_port", config_snapshot.http_port),
            ("https_port", config_snapshot.https_port), ("cert_path", config_snapshot.cert_path()),
            ("key_path", config_snapshot.key_path()), ("_config", config_snapshot),
            ("_auto_cert", use_auto_cert), ("_warn_days", warn_days),
            ("_tls", deepcopy(tls)), ("_runtime_warning", None),
            ("https_available", certificate_ready(tls)),
            ("_lock", threading.Lock()), ("_cache_ttl_s", cache_ttl_s),
            ("_clock", clock), ("_verified_at", None),
        ):
            object.__setattr__(self, name, value)

    @property
    def ip(self) -> str:
        return self.selected.ip

    @property
    def tls(self) -> dict:
        return deepcopy(self._tls)

    @property
    def cert_warning(self) -> str | None:
        return self._runtime_warning or certificate_warning(
            self._tls, warn_days=self._warn_days,
        )

    @staticmethod
    def loopback_url(port: int, path: str = "/") -> str:
        return f"http://127.0.0.1:{port}{path}"

    def http_url(self, path: str = "/", *, loopback: bool = False) -> str:
        return f"http://{'127.0.0.1' if loopback else self.ip}:{self.http_port}{path}"

    def https_url(self, path: str = "/") -> str:
        return f"https://{self.ip}:{self.https_port}{path}"

    @property
    def teacher_url(self) -> str:
        return (self.https_url("/teacher") if self.https_available else
                self.http_url("/teacher", loopback=True))

    def join_url(self, code: str) -> str:
        return self.http_url("/?" + urlencode({"code": code}))

    def _find_replacement_address(
        self, addresses: list[network.InterfaceAddress],
    ) -> network.InterfaceAddress | None:
        same_iface = [item for item in addresses if item.usable and item.name == self.selected.name]
        if len(same_iface) == 1:
            return same_iface[0]
        if self._config.advertise_ip is None:
            physical = [item for item in addresses if item.usable and item.role == "physical"]
            if len(physical) == 1:
                return physical[0]
        return None

    def current(self) -> Publication:
        with self._lock:
            now = self._clock()
            if self._verified_at is not None and now - self._verified_at < self._cache_ttl_s:
                return self
            addresses = network.list_runtime_addresses()
            if any(item.usable and (item.name, item.ip) ==
                   (self.selected.name, self.ip) for item in addresses):
                object.__setattr__(self, "_verified_at", now)
                return self
            if self._auto_cert:
                replacement = self._find_replacement_address(addresses)
                if replacement is not None and replacement.ip != self.ip:
                    old_ip = self.ip
                    regenerated = False
                    try:
                        cert_result = ensure_self_signed_certificate(
                            self._config, replacement.ip, warn_days=self._warn_days,
                        )
                        regenerated = bool(cert_result.get("regenerated"))
                    except (OSError, ImportError, ValueError) as exc:
                        logger.warning("IP変更後の証明書再生成に失敗しました: %s", exc)
                    new_tls = inspect_certificate(
                        self._config, replacement.ip, warn_days=self._warn_days,
                    )
                    warning: str | None = (
                        f"IPアドレスの変更（{old_ip} → {replacement.ip}）を検知し、"
                        "証明書を自動再生成しました。HTTPSへ反映するにはサーバーを再起動してください。"
                        if regenerated
                        else None
                    )
                    object.__setattr__(self, "selected", replacement)
                    object.__setattr__(self, "_tls", deepcopy(new_tls))
                    object.__setattr__(self, "https_available", certificate_ready(new_tls))
                    object.__setattr__(self, "_runtime_warning", warning)
                    object.__setattr__(self, "_verified_at", now)
                    return self
            object.__setattr__(self, "_verified_at", None)
            raise ValueError(_NETWORK_CHANGED_ERROR)
