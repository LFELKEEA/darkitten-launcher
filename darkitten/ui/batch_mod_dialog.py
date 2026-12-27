from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..workers import ModBatchDownloadWorker
from . import icons
from .dialogs import StyledDialog
from .widgets import colors, hline, transparent_children

STATE_TEXT = {
    "resolving": "解析中",
    "queued": "排队中",
    "downloading": "下载中",
    "done": "完成",
    "skipped": "跳过",
    "failed": "失败",
    "cancelled": "已取消",
}
STATE_COLOR = {
    "resolving": "text2",
    "queued": "text2",
    "downloading": "accent",
    "done": "green",
    "skipped": "orange",
    "failed": "red",
    "cancelled": "muted",
}


class _BatchItemRow(QFrame):
    """批量下载清单中的单个条目。"""

    def __init__(self, project_id: str, title: str, parent=None) -> None:
        super().__init__(parent)
        self.project_id = str(project_id)
        self.setObjectName("SoftCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.title_label = QLabel(str(title or self.project_id))
        self.title_label.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.title_label.setToolTip(str(title or self.project_id))
        self.status_label = QLabel("等待")
        self.status_label.setObjectName("Tiny")
        self.status_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.status_label.setMinimumWidth(54)
        top.addWidget(self.title_label, 1)
        top.addWidget(self.status_label, 0)
        layout.addLayout(top)

        self.message_label = QLabel("等待开始…")
        self.message_label.setObjectName("Tiny")
        self.message_label.setWordWrap(False)
        layout.addWidget(self.message_label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

    def set_state(self, state: str, message: str, percent: int = 0) -> None:
        text = STATE_TEXT.get(state, state)
        color = colors().get(STATE_COLOR.get(state, "text2"), colors()["text2"])
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color};")
        self.message_label.setText(str(message or ""))
        self.message_label.setToolTip(str(message or ""))
        if state in ("resolving", "queued"):
            self.progress.setVisible(True)
            self.progress.setRange(0, 0)
        elif state == "downloading":
            self.progress.setVisible(True)
            self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, int(percent))))
        else:
            self.progress.setVisible(False)
            self.progress.setRange(0, 100)
            self.progress.setValue(100 if state == "done" else 0)


class BatchModDownloadDialog(StyledDialog):
    """批量下载勾选的 Mod，并显示每个条目的实时状态。"""

    def __init__(
        self,
        main,
        items: list[dict],
        target_dir: Path,
        *,
        loader: str = "",
        game_version: str = "",
        source: str = "modrinth",
        projects: dict[str, dict] | None = None,
    ) -> None:
        super().__init__(
            main, "批量下载 Mod", "download", icon_color="#7152E8", width=620
        )
        self.main = main
        self.items = [dict(item) for item in items if isinstance(item, dict)]
        self.target_dir = Path(target_dir)
        self.loader = str(loader or "")
        self.game_version = str(game_version or "")
        self.source = (
            "curseforge" if str(source).lower() == "curseforge" else "modrinth"
        )
        self.projects = dict(projects or {})
        self._rows: dict[str, _BatchItemRow] = {}
        self._states: dict[str, str] = {}
        self._failed: set[str] = set()
        self._task = None
        self._worker: ModBatchDownloadWorker | None = None

        self.body.setSpacing(8)
        hint = QLabel(
            "会按当前加载器与游戏版本自动选择最新文件；缺失的必需前置"
            "只会下载一次。已安装且文件哈希一致的项目直接跳过。"
        )
        hint.setObjectName("Tiny")
        hint.setWordWrap(True)
        self.body.addWidget(hint)
        self.dep_label = QLabel("正在检查前置…")
        self.dep_label.setObjectName("Tiny")
        self.dep_label.setWordWrap(True)
        self.body.addWidget(self.dep_label)
        self.summary = QLabel("")
        self.summary.setObjectName("Tiny")
        self.body.addWidget(self.summary)
        self.body.addWidget(hline())

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setMinimumHeight(260)
        scroll.setMaximumHeight(420)
        holder = QWidget()
        rows_layout = QVBoxLayout(holder)
        rows_layout.setContentsMargins(0, 0, 3, 0)
        rows_layout.setSpacing(4)
        for item in self.items:
            project_id = str(item.get("project_id") or "")
            if not project_id:
                continue
            row = _BatchItemRow(
                project_id,
                str(item.get("title") or item.get("slug") or project_id),
            )
            transparent_children(row)
            rows_layout.addWidget(row)
            self._rows[project_id] = row
        rows_layout.addStretch(1)
        scroll.setWidget(holder)
        self.body.addWidget(scroll, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.cancel_btn = QPushButton("取消下载")
        self.cancel_btn.setObjectName("Secondary")
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setIcon(icons.icon("stop", colors()["text2"], 13))
        self.cancel_btn.clicked.connect(self._cancel)
        self.retry_btn = QPushButton("重试失败")
        self.retry_btn.setObjectName("Primary")
        self.retry_btn.setCursor(Qt.PointingHandCursor)
        self.retry_btn.setIcon(icons.icon("refresh", "#FFFFFF", 13))
        self.retry_btn.setEnabled(False)
        self.retry_btn.clicked.connect(self._retry_failed)
        self.close_btn = QPushButton("关闭")
        self.close_btn.setObjectName("Ghost")
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.clicked.connect(self.reject)
        footer.addStretch(1)
        footer.addWidget(self.cancel_btn)
        footer.addWidget(self.retry_btn)
        footer.addWidget(self.close_btn)
        self.body.addLayout(footer)

        self._sync_summary()
        QTimer.singleShot(0, lambda: self._start(self.items))

    # ------------------------------------------------------------------

    def _start(self, items: list[dict]) -> None:
        if not items:
            return
        items_copy = [dict(item) for item in items]
        target_dir = self.target_dir
        loader = self.loader
        game_version = self.game_version
        source = self.source
        threads = self.main.config.download_threads
        projects = dict(self.projects)

        def make_worker() -> ModBatchDownloadWorker:
            # 暂停后继续时重新建 worker，已完成的文件会按哈希跳过。
            return ModBatchDownloadWorker(
                items_copy,
                target_dir,
                loader=loader,
                game_version=game_version,
                source=source,
                threads=threads,
                projects=projects,
            )

        worker = make_worker()
        self._worker = worker
        worker.item_changed.connect(self._on_item)
        worker.dependencies_checked.connect(self._on_dependencies)
        worker.finished.connect(self._on_finished)
        self._failed.clear()
        self.dep_label.setText("正在检查前置…")
        self.dep_label.setStyleSheet("")
        self.dep_label.setToolTip("")
        for item in items:
            project_id = str(item.get("project_id") or "")
            row = self._rows.get(project_id)
            if row is not None:
                row.set_state("resolving", "等待解析…")
            self._states[project_id] = "resolving"
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("取消下载")
        self.retry_btn.setEnabled(False)
        self.close_btn.setText("后台运行")
        self._sync_summary()
        self._task = self.main.download_center.start_worker(
            worker,
            title=f"批量下载 Mod（{len(items)}）",
            content_type="mod",
            target=target_dir,
            source=source,
            restart=make_worker,
        )

    def _cancel(self) -> None:
        task = self._task
        if task is None or not task.running:
            return
        self.main.download_center.cancel(task.id)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("正在取消…")

    def _retry_failed(self) -> None:
        if not self._failed:
            return
        items = [
            dict(item)
            for item in self.items
            if str(item.get("project_id") or "") in self._failed
        ]
        self._start(items)

    def _on_item(
        self, project_id: str, state: str, message: str, percent: int
    ) -> None:
        project_id = str(project_id)
        self._states[project_id] = str(state)
        if state == "failed":
            self._failed.add(project_id)
        elif state in ("done", "skipped"):
            self._failed.discard(project_id)
        row = self._rows.get(project_id)
        if row is not None:
            row.set_state(state, message, percent)
        self._sync_summary()

    def _on_dependencies(self, summary: str, detail: str) -> None:
        text = str(summary or "").strip()
        self.dep_label.setText(text or "前置检查完成")
        self.dep_label.setToolTip(str(detail or ""))
        if "缺失" in text or "已禁用" in text:
            self.dep_label.setStyleSheet(
                f"color: {colors()['orange']};"
            )
        else:
            self.dep_label.setStyleSheet("")

    def _on_finished(self, success: bool, message: str, _filename: str) -> None:
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("已结束")
        self.close_btn.setText("关闭")
        self.retry_btn.setEnabled(bool(self._failed))
        if self.dep_label.text() == "正在检查前置…":
            self.dep_label.setText("前置检查未完成，可重试")
        self._sync_summary()
        if hasattr(self.main, "mods_page"):
            self.main.mods_page.refresh_mods()
        text = str(message or "").strip()
        if text:
            self.summary.setText(text)
            self.summary.setToolTip(text)

    def _sync_summary(self) -> None:
        done = sum(1 for state in self._states.values() if state == "done")
        skipped = sum(1 for state in self._states.values() if state == "skipped")
        failed = sum(1 for state in self._states.values() if state == "failed")
        running = sum(
            1
            for state in self._states.values()
            if state in ("resolving", "queued", "downloading")
        )
        parts = [f"共 {len(self._rows)} 个"]
        if done:
            parts.append(f"完成 {done}")
        if skipped:
            parts.append(f"跳过 {skipped}")
        if failed:
            parts.append(f"失败 {failed}")
        if running:
            parts.append(f"进行中 {running}")
        self.summary.setText(" · ".join(parts))

    def reject(self) -> None:
        task = self._task
        if task is not None and task.running:
            self.main.toast(
                "批量下载已转到顶栏继续，关闭窗口不会中断", "info"
            )
        super().reject()
