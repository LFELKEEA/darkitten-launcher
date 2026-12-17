from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from ..local_import import ContainerImportResult, LocalImportInfo
from ..workers import ContainerImportWorker
from .dialogs import StyledDialog
from .download_center import TASK_SUCCESS, DownloadTask
from .widgets import colors


class ContainerImportDialog(StyledDialog):
    """一个文件夹里识别到多个版本时，逐个解压 / 复制进 versions。"""

    def __init__(self, main, info: LocalImportInfo) -> None:
        super().__init__(main, "导入多个版本", "package", colors()["accent"], width=660)
        self.main = main
        self.info = info
        self._task: DownloadTask | None = None
        self._download_bound = False
        self._mode = "idle"
        self.imported_version = ""

        intro = QLabel(
            f"「{info.title}」里识别到 {len(info.container_items)} 个版本。"
            "每个版本会直接解压 / 复制到 versions 下自己的文件夹，"
            "重名会自动加序号，不会覆盖已有版本。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        lines = [
            f"· {item.title}  （{item.detail or item.kind}）"
            for item in info.container_items[:20]
        ]
        if len(info.container_items) > 20:
            lines.append(f"… 另有 {len(info.container_items) - 20} 个")
        listing = QLabel("\n".join(lines))
        listing.setObjectName("Tiny")
        listing.setWordWrap(True)
        self.body.addWidget(listing)

        self.complete = QCheckBox(
            "包内缺少依赖库或资源文件时联网补齐（完整包不会联网）"
        )
        self.complete.setChecked(bool(self.main.config.auto_complete))
        self.body.addWidget(self.complete)

        self.progress_box = QWidget()
        progress_layout = QVBoxLayout(self.progress_box)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(5)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        self.progress_text = QLabel("")
        self.progress_text.setObjectName("Tiny")
        self.progress_text.setWordWrap(True)
        progress_layout.addWidget(self.progress)
        progress_layout.addWidget(self.progress_text)
        self.progress_box.setVisible(False)
        self.body.addWidget(self.progress_box)

        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet(f"color: {colors()['red']}; font-size: 11px;")
        self.error.setVisible(False)
        self.body.addWidget(self.error)

        self.cancel_btn = self.add_button("取消", "Secondary", self._on_cancel)
        self.import_btn = self.add_button("全部导入", "Primary", self._start_import)
        self.import_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setCursor(Qt.PointingHandCursor)

        self.finished.connect(self._detach_download_center)

    # ------------------------------------------------------------------
    @staticmethod
    def _result_adapter(success: bool, message: str, result) -> tuple[bool, str, str]:
        last = ""
        if isinstance(result, ContainerImportResult) and result.imported:
            last = result.imported[-1]
        return bool(success), str(message), last

    def _bind_download_center(self) -> None:
        if self._download_bound:
            return
        center = self.main.download_center
        center.task_progress.connect(self._on_task_progress)
        center.task_finished.connect(self._on_task_finished)
        self._download_bound = True

    def _detach_download_center(self, _result: int = 0) -> None:
        if not self._download_bound:
            return
        center = self.main.download_center
        try:
            center.task_progress.disconnect(self._on_task_progress)
            center.task_finished.disconnect(self._on_task_finished)
        except (RuntimeError, TypeError):
            pass
        self._download_bound = False

    def _on_task_progress(self, task_id: int, percent: int, message: str) -> None:
        if self._task is None or int(task_id) != self._task.id:
            return
        self.progress.setValue(percent)
        self.progress_text.setText(message)

    def _on_task_finished(self, task: DownloadTask) -> None:
        if self._task is None or task.id != self._task.id:
            return
        self._task = None
        self._mode = "idle"
        if task.status == TASK_SUCCESS:
            self.progress.setValue(100)
            self.progress_text.setText(task.message)
            self.imported_version = task.filename
            self.accept()
            if task.message:
                self.main.toast(task.message, "success")
            return
        self._mode = "idle"
        self.cancel_btn.setText("取消")
        self.cancel_btn.setEnabled(True)
        self.import_btn.setEnabled(True)
        self.progress_box.setVisible(False)
        self._show_error(task.error or task.message or "导入失败")

    def _start_import(self) -> None:
        if self._mode != "idle":
            return
        self._hide_error()
        self._mode = "import"
        self.progress.setValue(0)
        self.progress_text.setText("准备导入…")
        self.progress_box.setVisible(True)
        self.cancel_btn.setText("取消导入")
        self.import_btn.setEnabled(False)
        self.complete.setEnabled(False)
        worker = ContainerImportWorker(
            self.info.container_items,
            self.main.config.game_path,
            complete=self.complete.isChecked(),
            isolated=self.main.config.version_isolation,
            source=self.main.config.download_source,
            threads=self.main.config.download_threads,
            parent=self,
        )
        self._bind_download_center()
        self._task = self.main.download_center.start_worker(
            worker,
            title=f"批量导入版本 · {self.info.title}",
            content_type="version-import",
            source=self.main.config.download_source,
            target=self.main.config.game_path / "versions",
            finished_adapter=self._result_adapter,
        )

    def _on_cancel(self) -> None:
        if self._mode == "import" and self._task is not None:
            self.main.download_center.cancel(self._task.id)
            self.cancel_btn.setText("正在取消…")
            self.cancel_btn.setEnabled(False)
            return
        self.reject()

    def reject(self) -> None:
        if self._task is not None and self._mode == "import":
            self._detach_download_center()
            self.main.toast(
                "任务已转到顶栏继续，可以继续操作启动器；点击顶栏进度查看任务",
                "info",
            )
        super().reject()

    def _show_error(self, message: str) -> None:
        self.error.setText(str(message))
        self.error.setVisible(True)

    def _hide_error(self) -> None:
        self.error.setVisible(False)
