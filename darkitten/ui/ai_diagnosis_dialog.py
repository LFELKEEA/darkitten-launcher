from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import ai_service
from ..ai_diagnosis import (
    Diagnosis,
    DiagnosisAction,
    DiagnosisContext,
    diagnosis_text,
)
from ..workers import AIDiagnosisApplyWorker, AIDiagnosisWorker
from .ai_settings_dialog import AISettingsDialog
from .dialogs import ConfirmDialog, NoticeDialog, StyledDialog
from .widgets import badge, colors


def _main_window(widget):
    node = widget
    for _ in range(5):
        if node is None:
            return None
        if hasattr(node, "config") and hasattr(node, "toast"):
            return node
        node = node.parent()
    return None


class _ActionRow(QFrame):
    changed = Signal()

    def __init__(self, action: DiagnosisAction, parent=None) -> None:
        super().__init__(parent)
        self.action = action
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 8, 11, 8)
        layout.setSpacing(9)

        self.check = QCheckBox()
        self.check.setChecked(action.executable)
        self.check.setEnabled(action.executable)
        self.check.stateChanged.connect(lambda _: self.changed.emit())
        layout.addWidget(self.check, 0, Qt.AlignTop)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        title = QLabel(action.title)
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        title.setWordWrap(True)
        title_row.addWidget(title, 1)
        title_row.addWidget(
            badge(action.action_label, "blue" if action.executable else "gray")
        )
        texts.addLayout(title_row)
        if action.detail:
            detail = QLabel(action.detail)
            detail.setObjectName("Tiny")
            detail.setWordWrap(True)
            detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
            texts.addWidget(detail)
        if action.target:
            target = QLabel(f"目标：{action.target}")
            target.setObjectName("Tiny")
            target.setStyleSheet(f"color: {colors()['muted']};")
            target.setWordWrap(True)
            texts.addWidget(target)
        layout.addLayout(texts, 1)

    def is_checked(self) -> bool:
        return self.check.isChecked()


class AIDiagnosisDialog(StyledDialog):
    applied = Signal()

    def __init__(
        self,
        parent,
        context_builder,
        *,
        title: str = "AI 诊断",
        intro: str = "",
        main_config=None,
    ) -> None:
        super().__init__(
            parent,
            title,
            "message",
            colors()["purple"],
            width=780,
        )
        self.context_builder = context_builder
        self.main_config = main_config
        self.context: DiagnosisContext | None = None
        self.diagnosis: Diagnosis | None = None
        self.action_rows: list[_ActionRow] = []
        self.worker: AIDiagnosisWorker | None = None
        self.apply_worker: AIDiagnosisApplyWorker | None = None
        self.applied_any = False

        text = QLabel(
            intro
            or "AI 会读取当前版本的 Mod/插件清单、最近日志和环境检查结果，"
            "给出原因与处理方案。方案不会自动执行，勾选并确认后才会改动文件；"
            "移出的文件一律进备份。"
        )
        text.setObjectName("Muted")
        text.setWordWrap(True)
        self.body.addWidget(text)

        self.status = QLabel("正在准备诊断…")
        self.status.setObjectName("Tiny")
        self.status.setStyleSheet(f"color: {colors()['text2']};")
        self.status.setWordWrap(True)
        self.body.addWidget(self.status)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(300)
        self.scroll.setMaximumHeight(470)
        self.result_host = QWidget()
        self.result_layout = QVBoxLayout(self.result_host)
        self.result_layout.setContentsMargins(0, 0, 4, 0)
        self.result_layout.setSpacing(6)
        self.result_layout.addStretch(1)
        self.scroll.setWidget(self.result_host)
        self.body.addWidget(self.scroll, 1)

        self.retry_btn = self.add_button("重新分析", "Secondary", self._start)
        self.copy_btn = self.add_button("复制诊断", "Secondary", self._copy)
        self.apply_btn = self.add_button(
            "执行所选", "Primary", self._apply
        )
        self.apply_btn.setVisible(False)
        self.add_button("关闭", "Secondary", self.reject)

        QTimer.singleShot(0, self._start)

    # ------------------------------------------------------------------

    def _clear_result(self) -> None:
        while self.result_layout.count():
            item = self.result_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.result_layout.addStretch(1)
        self.action_rows = []

    def _start(self) -> None:
        if self.worker is not None or self.apply_worker is not None:
            return
        config = ai_service.load_ai_config()
        if not config.ready:
            self.status.setText(
                "还没有配置 AI 接口。配置后即可把日志和 Mod 清单交给模型分析。"
            )
            self._clear_result()
            box = QFrame()
            box.setObjectName("SoftCard")
            box.setAttribute(Qt.WA_StyledBackground, True)
            layout = QHBoxLayout(box)
            layout.setContentsMargins(12, 10, 12, 10)
            layout.setSpacing(9)
            label = QLabel(
                "支持 OpenAI、DeepSeek、Moonshot 等兼容 Chat Completions 的接口。"
            )
            label.setObjectName("Tiny")
            label.setWordWrap(True)
            layout.addWidget(label, 1)
            config_btn = QPushButton("配置 AI")
            config_btn.setObjectName("Primary")
            config_btn.setCursor(Qt.PointingHandCursor)
            config_btn.clicked.connect(self._open_settings)
            layout.addWidget(config_btn)
            self.result_layout.insertWidget(0, box)
            self.apply_btn.setVisible(False)
            return

        self._clear_result()
        self.diagnosis = None
        self.apply_btn.setVisible(False)
        self.retry_btn.setEnabled(False)
        self.status.setText("正在收集版本信息与日志，并请求 AI 分析…")
        worker = AIDiagnosisWorker(config, self.context_builder, self)
        self.worker = worker
        worker.finished.connect(self._on_finished)
        worker.start()

    def _on_finished(self, diagnosis, context, error: str) -> None:
        self.worker = None
        self.retry_btn.setEnabled(True)
        self.context = context
        if diagnosis is None:
            self.status.setText(f"诊断失败：{error}")
            self.status.setStyleSheet(f"color: {colors()['red']};")
            if isinstance(error, str) and (
                "API" in error or "接口" in error or "Key" in error
            ):
                self._add_config_hint()
            return
        self.status.setStyleSheet(f"color: {colors()['text2']};")
        self.status.setText("诊断完成。勾选要执行的方案，确认后由启动器处理。")
        self.diagnosis = diagnosis
        self._render(diagnosis)

    def _add_config_hint(self) -> None:
        box = QFrame()
        box.setObjectName("SoftCard")
        box.setAttribute(Qt.WA_StyledBackground, True)
        layout = QHBoxLayout(box)
        layout.setContentsMargins(12, 10, 12, 10)
        hint = QLabel("检查接口地址、模型名和 API Key 是否正确。")
        hint.setObjectName("Tiny")
        hint.setWordWrap(True)
        layout.addWidget(hint, 1)
        button = QPushButton("打开 AI 设置")
        button.setObjectName("Secondary")
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(self._open_settings)
        layout.addWidget(button)
        self.result_layout.insertWidget(0, box)

    def _render(self, diagnosis: Diagnosis) -> None:
        self._clear_result()
        summary = QFrame()
        summary.setObjectName("SoftCard")
        summary.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(summary)
        layout.setContentsMargins(13, 10, 13, 10)
        layout.setSpacing(4)
        title = QLabel("诊断结论")
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        layout.addWidget(title)
        body = QLabel(diagnosis.summary)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(body)
        self.result_layout.insertWidget(0, summary)

        if diagnosis.causes:
            cause_title = QLabel("可能原因")
            cause_title.setStyleSheet("font-weight: 700; font-size: 12px;")
            self.result_layout.insertWidget(1, cause_title)
            for index, cause in enumerate(diagnosis.causes, start=2):
                label = QLabel("· " + cause)
                label.setObjectName("Tiny")
                label.setWordWrap(True)
                label.setTextInteractionFlags(Qt.TextSelectableByMouse)
                self.result_layout.insertWidget(index, label)

        offset = self.result_layout.count() - 1
        if diagnosis.actions:
            action_title = QLabel("处理方案（可勾选）")
            action_title.setStyleSheet("font-weight: 700; font-size: 12px;")
            self.result_layout.insertWidget(offset, action_title)
            offset += 1
            for action in diagnosis.actions:
                row = _ActionRow(action, self.result_host)
                row.changed.connect(self._sync_apply_button)
                self.action_rows.append(row)
                self.result_layout.insertWidget(offset, row)
                offset += 1

        if diagnosis.manual:
            manual_title = QLabel("需要你手动确认")
            manual_title.setStyleSheet("font-weight: 700; font-size: 12px;")
            self.result_layout.insertWidget(offset, manual_title)
            offset += 1
            for item in diagnosis.manual:
                label = QLabel("· " + item)
                label.setObjectName("Tiny")
                label.setWordWrap(True)
                label.setTextInteractionFlags(Qt.TextSelectableByMouse)
                self.result_layout.insertWidget(offset, label)
                offset += 1

        self._sync_apply_button()

    def _sync_apply_button(self) -> None:
        count = sum(
            1 for row in self.action_rows if row.is_checked()
        )
        self.apply_btn.setVisible(bool(self.action_rows))
        self.apply_btn.setEnabled(count > 0)
        self.apply_btn.setText(
            f"执行所选（{count}）" if count else "执行所选"
        )

    def _open_settings(self) -> None:
        dialog = AISettingsDialog(self)
        if dialog.exec() and dialog.saved:
            self.status.setStyleSheet(f"color: {colors()['text2']};")
            self.status.setText("AI 设置已保存，重新开始分析…")
            self._start()

    def _copy(self) -> None:
        if self.diagnosis is None:
            return
        QApplication.clipboard().setText(diagnosis_text(self.diagnosis))

    def _apply(self) -> None:
        if self.context is None or self.diagnosis is None:
            return
        actions = [
            row.action for row in self.action_rows if row.is_checked()
        ]
        if not actions:
            return
        details = "\n".join(
            f"· [{item.action_label}] {item.title}" for item in actions
        )
        confirm = ConfirmDialog(
            self,
            "确认执行 AI 方案",
            "只会执行上面列出的项目。被移出的文件会进入备份，不会直接删除；"
            "补装内容从 Modrinth 官方接口下载。建议先关闭正在运行的游戏或服务端。",
            primary_text="开始执行",
            icon_name="warning",
            details=details,
        )
        if not confirm.exec():
            return

        progress = QProgressDialog("正在执行方案…", "取消", 0, 100, self)
        progress.setWindowTitle("执行 AI 方案")
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        worker = AIDiagnosisApplyWorker(
            self.context, actions, self.main_config, self
        )
        self.apply_worker = worker
        progress.canceled.connect(worker.cancel)
        worker.progress.connect(
            lambda percent, message: (
                progress.setValue(max(0, min(100, int(percent)))),
                progress.setLabelText(message),
            )
        )
        worker.finished.connect(
            lambda results, error, p=progress: self._on_applied(
                results, error, p
            )
        )
        worker.start()

    def _on_applied(self, results, error: str, progress) -> None:
        progress.close()
        self.apply_worker = None
        if error:
            NoticeDialog(
                self,
                "执行失败",
                error,
                button_text="知道了",
                icon_name="warning",
            ).exec()
            return
        lines: list[str] = []
        done: list[_ActionRow] = []
        for result in results or []:
            mark = "完成" if result.ok else "失败"
            lines.append(f"· {result.action.title}：{mark}，{result.message}")
            if result.ok:
                done.append(result.action)
        if any(result.ok for result in results or []):
            self.applied_any = True
            self.applied.emit()
        for row in self.action_rows:
            if row.action in done:
                row.check.setChecked(False)
                row.check.setEnabled(False)
        NoticeDialog(
            self,
            "方案已执行",
            "\n".join(lines) or "没有执行任何动作。",
            button_text="知道了",
            icon_name="check" if all(r.ok for r in results or []) else "warning",
        ).exec()
        self._sync_apply_button()
