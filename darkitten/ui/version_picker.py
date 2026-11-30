"""可搜索的 Minecraft 版本选择窗口。

比直接在小下拉框里上下滚动更直观：支持搜索、显示已安装标记，也可以
手动输入清单里没有的版本或快照。

已安装版本和 Mojang 官方清单严格分开成两组：官方清单只放 Mojang 发布
过的版本，玩家自建的整合包、加载器实例、改名实例一律归到「本机已安装」。
两者混在一个列表里排序时会互相插入，既看不清官方版本序列，也容易把
自制版本误当成官方版本选走。
"""

from __future__ import annotations

import re
from typing import Iterable

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
)

from ..mc_versions import release_versions
from .dialogs import StyledDialog


class _ManifestSignals(QObject):
    done = Signal()
    failed = Signal(str)


class _ManifestTask(QRunnable):
    """后台向 Mojang 同步一次版本清单，新版本发布后不用等启动器更新。"""

    def __init__(self) -> None:
        super().__init__()
        self.signals = _ManifestSignals()

    def run(self) -> None:
        try:
            from ..installer import get_manifest

            get_manifest(force=True)
        except Exception as error:
            self.signals.failed.emit(str(error))
            return
        self.signals.done.emit()


class VersionPickerDialog(StyledDialog):
    def __init__(
        self,
        parent,
        current: str = "",
        installed: Iterable[str] = (),
        title: str = "选择 Minecraft 版本",
        local_label: str = "本机已安装",
    ) -> None:
        super().__init__(parent, title, "package", width=520)
        self._result = str(current or "").strip()
        self._local_label = str(local_label or "本机已安装")
        self._installed = [
            str(item or "").strip()
            for item in installed
            if str(item or "").strip()
        ]

        tip = QLabel(
            f"「{self._local_label}」是本机版本目录里实际存在的版本，"
            "「官方正式版」是 Mojang 发布的清单，两者分开排列。"
            "也可以直接在下面输入快照、预发布版或清单里没有的版本。"
        )
        tip.setObjectName("Tiny")
        tip.setWordWrap(True)
        self.body.addWidget(tip)

        self.status = QLabel("正在向 Mojang 同步最新版本清单…")
        self.status.setObjectName("Tiny")
        self.status.setWordWrap(True)
        self.body.addWidget(self.status)

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索版本，例如 1.21、1.20.1")
        self.search.setClearButtonEnabled(True)
        self.body.addWidget(self.search)

        self.list = QListWidget()
        self.list.setAlternatingRowColors(True)
        self.list.setFixedHeight(330)
        self.body.addWidget(self.list)

        self.manual = QLineEdit(self._result)
        self.manual.setPlaceholderText("也可以手动输入版本，例如 1.21.11-pre1")
        self.body.addWidget(self.manual)

        self.detail = QLabel("")
        self.detail.setObjectName("Tiny")
        self.detail.setWordWrap(True)
        self.body.addWidget(self.detail)

        self.search.textChanged.connect(self._refresh)
        self.list.currentItemChanged.connect(self._on_select)
        self.list.itemDoubleClicked.connect(self._on_double_click)
        self.manual.returnPressed.connect(self._accept)

        self.add_button("取消", "Secondary", self.reject)
        self.add_button("使用这个版本", "Primary", self._accept)
        self._refresh()
        self._preselect(self._result)

        task = _ManifestTask()
        task.signals.done.connect(self._on_manifest_done)
        task.signals.failed.connect(self._on_manifest_failed)
        self._task = task
        QThreadPool.globalInstance().start(task)

    def _on_manifest_done(self) -> None:
        self._task = None
        self.status.setText("已同步 Mojang 最新版本清单。")
        current = self.manual.text().strip()
        self._refresh()
        self._preselect(current)

    def _on_manifest_failed(self, message: str) -> None:
        self._task = None
        self.status.setText(
            f"在线同步失败，先使用本机缓存的版本清单（{len(self._official())} 个）。"
        )

    def _official(self) -> list[str]:
        return release_versions()

    def _refresh(self) -> None:
        keyword = self.search.text().strip().lower()
        official = self._official()
        official_set = set(official)
        installed_set = set(self._installed)
        local_only = sorted(
            (value for value in installed_set if value not in official_set),
            key=self._sort_key,
        )

        def keep(values: list[str]) -> list[str]:
            return [
                value for value in values if not keyword or keyword in value.lower()
            ]

        shown_local = keep(local_only)
        shown_official = keep(official)

        self.list.blockSignals(True)
        self.list.clear()
        if shown_local:
            self._add_header(f"{self._local_label} · {len(shown_local)}")
            for version in shown_local:
                self._add_version(version, installed=True)
        if shown_official:
            self._add_header(f"官方正式版 · {len(shown_official)}")
            for version in shown_official:
                self._add_version(version, installed=version in installed_set)
        self.list.blockSignals(False)

        parts = []
        if shown_local:
            parts.append(f"{self._local_label} {len(shown_local)} 个")
        if shown_official:
            parts.append(f"官方正式版 {len(shown_official)} 个")
        self.detail.setText("，".join(parts) or "没有匹配的版本")
        if not self.manual.text().strip():
            self._select_first_version()

    def _select_first_version(self) -> None:
        for row in range(self.list.count()):
            if str(self.list.item(row).data(Qt.UserRole) or ""):
                self.list.setCurrentRow(row)
                return

    def _add_header(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFlags(Qt.NoItemFlags)
        item.setData(Qt.UserRole, "")
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.list.addItem(item)

    def _add_version(self, version: str, installed: bool) -> None:
        item = QListWidgetItem(version)
        item.setData(Qt.UserRole, version)
        if installed:
            item.setToolTip(f"属于「{self._local_label}」")
        self.list.addItem(item)

    @staticmethod
    def _sort_key(value: str) -> tuple:
        """已安装条目按版本号从新到旧排，非数字版本名排在最后。"""
        match = re.match(r"(\d+(?:\.\d+)*)", str(value or ""))
        if not match:
            return (1, (), str(value))
        numbers = tuple(int(part) for part in match.group(1).split("."))
        return (0, tuple(-n for n in numbers), str(value))

    def _preselect(self, current: str) -> None:
        text = str(current or "").strip()
        if not text:
            return
        self.manual.setText(text)
        for row in range(self.list.count()):
            item = self.list.item(row)
            if str(item.data(Qt.UserRole) or "") == text:
                self.list.setCurrentRow(row)
                break

    def _on_double_click(self, item: QListWidgetItem | None) -> None:
        if item is not None and str(item.data(Qt.UserRole) or ""):
            self._accept()

    def _on_select(self, current: QListWidgetItem | None, _previous=None) -> None:
        if current is None:
            return
        version = str(current.data(Qt.UserRole) or "")
        if version:
            self.manual.setText(version)

    def _accept(self) -> None:
        version = self.manual.text().strip()
        if not version:
            self.detail.setText("请先选择一个版本，或手动输入版本号。")
            return
        self._result = version
        self.accept()

    def value(self) -> str:
        return self._result
