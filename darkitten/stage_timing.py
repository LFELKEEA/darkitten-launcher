"""轻量阶段计时：把一次导入或下载的耗时拆开写进日志。

只读 ``time.perf_counter()``，不参与调度、不联网、不上报任何数据。
"""

from __future__ import annotations

import re
import time
from typing import Callable

LogCallback = Callable[[str], None]

# 阶段识别只依赖启动器自己生成的中文进度文案，不解析游戏日志。
# 顺序有意义：先判断校验/解压，再判断下载，避免“下载后校验”被算成下载。
STAGE_LABELS = {
    "verify": "校验",
    "extract": "解压",
    "write": "打包",
    "download": "下载",
    "install": "安装",
}
_STAGE_WORDS = (
    ("verify", ("校验", "检查文件", "核对文件", "检查版本依赖")),
    (
        "extract",
        (
            "解压",
            "解包",
            "放入",
            "从基础包",
            "复制",
            "导入",
            "缓存写入",
        ),
    ),
    ("write", ("打包", "写入压缩包", "写入整合包")),
    ("download", ("下载", "补齐", "剩余", "获取文件", "拉取")),
    ("install", ("安装", "配置", "就绪")),
)
_PERCENT_RE = re.compile(r"(\d{1,3})\s*%")
_FRACTION_RE = re.compile(r"(?<![\d.])(\d{1,7})\s*/\s*(\d{1,7})(?![\d.])")


def detect_stage(message: str) -> str:
    """从进度文案里判断当前阶段，判断不出返回空串。

    先只看第一个空格前的部分：进度文案的模板总是动词在前，文件名在后。
    文件名里出现“校验”“下载”等词时不能改变阶段判断，找不到再退回全文。
    """
    text = str(message or "")
    head = text.split(" ", 1)[0]
    for candidate in (head, text) if head != text else (head,):
        for stage, words in _STAGE_WORDS:
            if any(word in candidate for word in words):
                return stage
    return ""


def parse_stage_progress(message: str) -> float | None:
    """解析文案里的阶段百分比，支持 ``37%`` 与 ``12/40`` 两种写法。"""
    text = str(message or "")
    match = _PERCENT_RE.search(text)
    if match:
        return max(0.0, min(100.0, float(match.group(1))))
    match = _FRACTION_RE.search(text)
    if match:
        done = int(match.group(1))
        total = int(match.group(2))
        if total > 0:
            return max(0.0, min(100.0, 100.0 * done / total))
    return None


class StageEtaTracker:
    """按阶段采样进度，估算当前阶段剩余时间。

    下载器、整合包导入导出都会在文案里带 ``12/40`` 或 ``37%``，这里只
    用这些数字。阶段切换或进度回退时清空样本，宁可显示“正在计算”，
    也不把上一阶段的速率套到下一阶段。
    """

    def __init__(self) -> None:
        self._stage = ""
        self._samples: list[tuple[float, float]] = []

    @property
    def stage(self) -> str:
        return self._stage

    def reset(self) -> None:
        self._stage = ""
        self._samples.clear()

    def update(
        self, message: str, *, now: float | None = None
    ) -> tuple[str, tuple[float, float] | None]:
        stage = detect_stage(message)
        percent = parse_stage_progress(message)
        if stage and stage != self._stage:
            self._stage = stage
            self._samples.clear()
        if not stage or percent is None:
            return self._stage, None
        current = float(now if now is not None else time.monotonic())
        if self._samples:
            last_t, last_p = self._samples[-1]
            if percent + 0.01 < last_p:
                # 同一阶段从头开始（例如第二批文件），旧样本不再可用。
                self._samples.clear()
            elif current - last_t < 0.4 and percent <= last_p:
                return self._stage, estimate_remaining(
                    self._samples, now=current
                )
        self._samples.append((current, percent))
        cutoff = current - 60.0
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.pop(0)
        return self._stage, estimate_remaining(self._samples, now=current)

    def describe(self, message: str, *, now: float | None = None) -> str:
        """返回“校验剩余 约 12 秒”这类短句；数据不足时返回空串。"""
        stage, estimate = self.update(message, now=now)
        if not stage or estimate is None:
            return ""
        low, high = estimate
        label = STAGE_LABELS.get(stage, stage)
        if high > low * 1.6 and high - low >= 5:
            return f"{label}剩余 {format_eta(low)} – {format_eta(high)}"
        return f"{label}剩余 {format_eta((low + high) / 2)}"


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


def format_eta(seconds: float) -> str:
    """剩余时间的人类可读写法；短期用秒，长期用小时分钟。"""
    value = max(0.0, float(seconds))
    if value < 1.0:
        return "不到 1 秒"
    if value < 60.0:
        return f"约 {int(round(value))} 秒"
    if value < 3600.0:
        minutes = int(value // 60)
        rest = int(round(value - minutes * 60))
        if rest >= 60:
            minutes += 1
            rest = 0
        return f"约 {minutes} 分" + (f" {rest} 秒" if rest else "")
    hours = int(value // 3600)
    minutes = int(round((value - hours * 3600) / 60))
    if minutes >= 60:
        hours += 1
        minutes = 0
    return f"约 {hours} 小时" + (f" {minutes} 分" if minutes else "")


def estimate_remaining(
    samples: list[tuple[float, float]],
    *,
    now: float | None = None,
    window: float = 30.0,
    recent: float = 12.0,
) -> tuple[float, float] | None:
    """按进度采样估算剩余秒数区间。

    ``samples`` 是 ``(时间戳, 百分比)``，时间戳用 ``monotonic``。样本
    跨度不足 4 秒或进度没有前进时返回 None，界面显示“正在计算”而不
    编造一个数字。整体速度和最近速度差得多时返回区间。
    """
    if len(samples) < 2:
        return None
    current = float(now if now is not None else samples[-1][0])
    usable = [
        (float(t), float(p))
        for t, p in samples
        if current - float(t) <= max(window, recent)
    ]
    if len(usable) < 2:
        return None
    start_t, start_p = usable[0]
    end_t, end_p = usable[-1]
    span = end_t - start_t
    if span < 4.0 or end_p <= start_p or end_p >= 100.0:
        return None
    overall = (end_p - start_p) / span
    if overall <= 0:
        return None
    eta_overall = max(0.0, (100.0 - end_p) / overall)
    recent_points = [
        (t, p) for t, p in usable if current - t <= recent
    ]
    eta_recent = eta_overall
    if len(recent_points) >= 2:
        rt, rp = recent_points[0]
        rs = recent_points[-1][0] - rt
        if rs >= 2.0 and recent_points[-1][1] > rp:
            rate = (recent_points[-1][1] - rp) / rs
            if rate > 0:
                eta_recent = max(0.0, (100.0 - end_p) / rate)
    low = min(eta_overall, eta_recent)
    high = max(eta_overall, eta_recent)
    return low, high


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
