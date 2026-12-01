"""先生へ配信する Stats の遅延標本。"""

from collections import deque
from statistics import median


class LatencySamples:
    """直近20件の処理時間をミリ秒で保持する。"""

    def __init__(self) -> None:
        self._samples: deque[int] = deque(maxlen=20)

    def append(self, elapsed_ms: int) -> None:
        self._samples.append(elapsed_ms)

    def clear(self) -> None:
        self._samples.clear()

    def median_ms(self) -> int:
        return int(median(self._samples)) if self._samples else 0
