"""先生へ配信する Stats の遅延標本。"""

from __future__ import annotations

import math
from collections import deque
from statistics import median


class LatencySamples:
    """直近 maxlen 件の処理時間をミリ秒で保持する。"""

    def __init__(self, maxlen: int = 20) -> None:
        self._samples: deque[int] = deque(maxlen=maxlen)

    def append(self, elapsed_ms: int) -> None:
        self._samples.append(elapsed_ms)

    def clear(self) -> None:
        self._samples.clear()

    def __len__(self) -> int:
        return len(self._samples)

    def median_ms(self) -> int:
        return int(median(self._samples)) if self._samples else 0

    def p95_ms(self) -> int:
        if not self._samples:
            return 0
        ordered = sorted(self._samples)
        index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
        return ordered[index]

    def max_ms(self) -> int:
        return max(self._samples) if self._samples else 0

    def summary(self) -> dict[str, int]:
        return {
            "median_ms": self.median_ms(),
            "p95_ms": self.p95_ms(),
            "max_ms": self.max_ms(),
        }
