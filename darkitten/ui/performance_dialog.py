"""优化前后性能对比报告。

数据来自 game_perf 记录的真实进程采样：启动耗时、Java 峰值内存、
平均 CPU 与卡顿警告。服务端 TPS/MSPT 只在服务端自带命令可用时显示。
FPS、1% Low、GC 停顿、进入世界耗时没有可信来源，界面统一显示
“不可用”，不从日志推断。
"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QVBoxLayout

from .. import game_perf
from .dialogs import StyledDialog
from .widgets import colors


def _format_value(row: dict, value) -> str:
    if value is None:
        return "不可用"
    unit = str(row.get("unit") or "")
    if row.get("key") == "peak_ram_mb":
        return f"{int(round(value))} MB"
    if row.get("key") in ("fps", "fps_low", "lag_events"):
        return f"{value:.0f} {unit}".strip()
    return f"{value:.1f} {unit}".strip()


def _format_delta(row: dict) -> str:
    before = row.get("before")
    after = row.get("after")
    if before is None or after is None:
        return "—"
    diff = float(after) - float(before)
    unit = str(row.get("unit") or "")
    if abs(diff) < 0.05:
        return "基本持平"
    lower_better = bool(row.get("lower_better", True))
    improved = diff < 0 if lower_better else diff > 0
    sign = "+" if diff > 0 else "−"
    text = f"{sign}{abs(diff):.1f} {unit}".strip()
    return f"{text} · {'改善' if improved else '变差'}"


class PerformanceCompareDialog(StyledDialog):
    def __init__(self, main, version_id: str) -> None:
        super().__init__(
            main,
            "优化前后对比",
            "sparkles",
            icon_color="#C98A4B",
            width=620,
        )
        self.main = main
        self.version_id = version_id
        self.body.setSpacing(8)
        data = game_perf.comparison(version_id)
        self._build(data)

    def _build(self, data: dict) -> None:
        mark = data.get("mark") or {}
        if not mark:
            text = QLabel(
                "还没有应用过一键优化，缺少对比起点。\n"
                "在游戏优化里执行一次性能优化，启动游戏并正常退出后，"
                "再打开这里就能看到优化前后数据。"
            )
            text.setObjectName("DialogText")
            text.setWordWrap(True)
            self.body.addWidget(text)
            self.add_button("关闭", "Secondary", self.reject)
            return

        title = QLabel(f"版本：{self.version_id}")
        title.setStyleSheet("font-weight: 600;")
        self.body.addWidget(title)
        when = time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(float(mark.get("at") or 0))
        )
        kind = {
            "performance": "一键性能优化",
            "graphics": "画面方案",
        }.get(str(mark.get("kind") or ""), "优化")
        info = QLabel(
            f"对比起点：{when} · {kind} · "
            f"优化前 {data.get('before_count', 0)} 次会话 · "
            f"优化后 {data.get('after_count', 0)} 次会话"
        )
        info.setObjectName("Tiny")
        info.setWordWrap(True)
        self.body.addWidget(info)
        if data.get("reason"):
            reason = QLabel(str(data["reason"]))
            reason.setObjectName("Tiny")
            reason.setWordWrap(True)
            reason.setStyleSheet(f"color: {colors()['orange']};")
            self.body.addWidget(reason)

        card = QFrame()
        card.setObjectName("SoftCard")
        card.setAttribute(Qt.WA_StyledBackground, True)
        grid = QGridLayout(card)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(8)
        headers = ("指标", "优化前", "优化后", "变化")
        for column, text in enumerate(headers):
            label = QLabel(text)
            label.setObjectName("Tiny")
            label.setStyleSheet("font-weight: 600;")
            grid.addWidget(label, 0, column)
        for index, row in enumerate(data.get("rows") or [], start=1):
            name = QLabel(str(row.get("label") or row.get("key") or ""))
            grid.addWidget(name, index, 0)
            before = _format_value(row, row.get("before"))
            after = _format_value(row, row.get("after"))
            delta = _format_delta(row) if row.get("available") else "—"
            grid.addWidget(QLabel(before), index, 1)
            grid.addWidget(QLabel(after), index, 2)
            delta_label = QLabel(delta)
            if "改善" in delta:
                delta_label.setStyleSheet(f"color: {colors()['green']};")
            elif "变差" in delta:
                delta_label.setStyleSheet(f"color: {colors()['orange']};")
            grid.addWidget(delta_label, index, 3)
        self.body.addWidget(card)

        note = QLabel(
            "FPS、1% Low、GC 停顿与进入世界耗时需要游戏内采集，当前版本"
            "没有可信数据源，统一显示为不可用。服务端 TPS/MSPT 只在服务端"
            "支持 tick query/tps 命令时显示，不支持时标记不可用。"
            "对比应使用相同版本、场景、画质与加载器；缺少数据的指标不做推断。"
        )
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        self.body.addWidget(note)
        self.add_button("关闭", "Secondary", self.reject)
