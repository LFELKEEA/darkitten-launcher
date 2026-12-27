"""轻量阶段计时：把一次导入或下载的耗时拆开写进日志。

只读 ``time.perf_counter()``，不参与调度、不联网、不上报任何数据。
"""

from __future__ import annotations

import time
from typing import Callable

LogCallback = Callable[[str], None]


def format_duration(seconds: float) -> str:
    value = max(0.0, float(seconds))
    if value < 1.0:
        return f"{value * 1000:.0f} ms"
    if value < 60.0:
        return f"{value:.1f} s"
    minutes, rest = divmod(value, 60.0)
    if minutes < 60:
        return f"{int(minutes)}m{rest:.0f}s"
    hours, minutes = divmod(int(minutes), 60)
    return f"{hours}h{minutes}m"


class StageTimer:
    """记录各阶段耗时，结束时输出一行汇总。"""

    def __init__(self, log: LogCallback | None = None, label: str = "任务") -> None:
        self._log = log or (lambda _message: None)
        self._label = str(label or "任务")
        self._started = time.perf_counter()
        self._last = self._started
        self._marks: list[tuple[str, float]] = []

    def mark(self, name: str, log_line: bool = False) -> float:
        now = time.perf_counter()
        elapsed = max(0.0, now - self._last)
        self._last = now
        self._marks.append((str(name), elapsed))
        if log_line:
            self._log(f"{name}完成，用时 {format_duration(elapsed)}")
        return elapsed

    def add(self, name: str, seconds: float) -> None:
        """记录一段并行阶段的耗时（与主计时线重叠）。"""
        self._marks.append((str(name), max(0.0, float(seconds))))

    def total(self) -> float:
        return max(0.0, time.perf_counter() - self._started)

    def summary(self) -> str:
        return " · ".join(
            f"{name} {format_duration(value)}" for name, value in self._marks
        )

    def log_summary(self, extra: str = "") -> None:
        parts = self.summary()
        if not parts:
            return
        line = f"{self._label}阶段耗时：{parts}"
        if extra:
            line += f" · {extra}"
        self._log(line)
