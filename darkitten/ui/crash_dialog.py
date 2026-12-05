"""启动器自身崩溃时的兜底窗口。

这个窗口不依赖主题系统（崩溃可能发生在主题初始化之前），只用最普通的
Qt 控件，保证还能正常显示、复制和重启。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)


class LauncherCrashDialog(QDialog):
    def __init__(
        self,
        parent=None,
        *,
        summary: str = "启动器遇到了一个未处理的问题。",
        detail: str = "",
        log_path: Path | None = None,
        restart=None,
        open_logs=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Darkitten Launcher · 出错了")
        self.setMinimumWidth(620)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self._restart = restart
        self._open_logs = open_logs
        self._log_path = Path(log_path) if log_path else None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)

        title = QLabel("启动器遇到问题")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(title)

        message = QLabel(summary)
        message.setWordWrap(True)
        message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(message)

        hint = QLabel(
            "错误已经写入日志。可以先重启启动器；如果反复出现，把日志文件"
            "发给开发者，或点“复制详情”粘贴到反馈里。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #666;")
        layout.addWidget(hint)

        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlainText(detail[-12000:])
        self.detail.setMinimumHeight(220)
        self.detail.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 11px;"
        )
        layout.addWidget(self.detail, 1)

        if self._log_path is not None:
            path_label = QLabel(f"日志：{self._log_path}")
            path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            path_label.setWordWrap(True)
            path_label.setStyleSheet("color: #888; font-size: 11px;")
            layout.addWidget(path_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)

        copy_btn = QPushButton("复制详情")
        copy_btn.clicked.connect(self._copy)
        buttons.addWidget(copy_btn)

        if self._open_logs is not None:
            logs_btn = QPushButton("打开日志文件夹")
            logs_btn.clicked.connect(self._open_logs)
            buttons.addWidget(logs_btn)

        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.reject)
        buttons.addWidget(close_btn)

        if self._restart is not None:
            restart_btn = QPushButton("重启启动器")
            restart_btn.setDefault(True)
            restart_btn.clicked.connect(self._do_restart)
            buttons.addWidget(restart_btn)

        layout.addLayout(buttons)

    def _copy(self) -> None:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.detail.toPlainText())

    def _do_restart(self) -> None:
        if self._restart is None:
            return
        self.accept()
        try:
            self._restart()
        except Exception:
            pass
