"""参加コードと先生コードの総当たり対策（plan.md E-09 / #273）。

同一 (IP, role) からの連続失敗が上限に達したら一定時間その役割の join を拒否する。
生徒の失敗が先生のログインをブロックしないよう役割別に独立管理し、期限切れ・古い記録を自動掃除する。
時計は注入可能（テストで待たずに検証するため）。
"""

from __future__ import annotations

import time
from typing import Callable, Literal


Role = Literal["student", "teacher"]
RateKey = tuple[str, Role]


class JoinRateLimiter:
    def __init__(
        self,
        max_failures: int = 5,
        block_seconds: float = 60.0,
        failure_ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_failures = max_failures
        self._block_seconds = block_seconds
        self._failure_ttl_seconds = failure_ttl_seconds
        self._clock = clock
        self._failures: dict[RateKey, tuple[int, float]] = {}
        self._blocked_until: dict[RateKey, float] = {}

    def prune(self) -> None:
        """期限切れのブロックと有効期限を超えた失敗記録を削除する。"""
        now = self._clock()
        expired_blocks = [key for key, until in self._blocked_until.items() if now >= until]
        for key in expired_blocks:
            del self._blocked_until[key]
        stale_failures = [
            key
            for key, (_, updated_at) in self._failures.items()
            if now - updated_at >= self._failure_ttl_seconds
        ]
        for key in stale_failures:
            del self._failures[key]

    def is_blocked(self, ip: str, *, role: Role = "student") -> bool:
        self.prune()
        return (ip, role) in self._blocked_until

    def record_failure(self, ip: str, *, role: Role = "student") -> None:
        self.prune()
        now = self._clock()
        key: RateKey = (ip, role)
        count, _ = self._failures.get(key, (0, now))
        count += 1
        if count >= self._max_failures:
            self._blocked_until[key] = now + self._block_seconds
            self._failures.pop(key, None)
        else:
            self._failures[key] = (count, now)

    def record_success(self, ip: str, *, role: Role = "student") -> None:
        self.prune()
        self._failures.pop((ip, role), None)
