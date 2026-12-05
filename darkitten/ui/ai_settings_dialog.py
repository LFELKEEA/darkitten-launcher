from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton

from .. import ai_service
from ..oc import OCConfig
from . import theme
from .dialogs import StyledDialog


class AISettingsDialog(StyledDialog):
    """诊断 / 搜索共用的 AI 接口设置，写入本机 ai_assistant.json。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, "AI 功能设置", "settings", width=540)
        self.saved = False
        self.config = ai_service.load_ai_config()

        intro = QLabel(
            "AI 诊断和 AI 搜索需要一个兼容 OpenAI Chat Completions 的接口。"
            "Key 只保存在本机的 ai_assistant.json，不会上传，也不会写进日志。"
            "留空时会自动复用已经配置好的 OC / 指令助手接口。"
        )
        intro.setObjectName("Tiny")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        self.base_edit = QLineEdit(self.config.base_url)
        self.base_edit.setPlaceholderText("https://api.openai.com/v1")
        self._field(
            "接口地址",
            self.base_edit,
            "填到 /v1 为止，也可以直接填完整的 /chat/completions。",
        )

        self.model_edit = QLineEdit(self.config.model)
        self.model_edit.setPlaceholderText("gpt-4o-mini")
        self._field(
            "模型",
            self.model_edit,
            "例如 gpt-4o-mini、deepseek-chat、moonshot-v1-8k。诊断建议使用指令跟随较好的模型。",
        )

        self.key_edit = QLineEdit(self.config.api_key)
        self.key_edit.setEchoMode(QLineEdit.Password)
        self.key_edit.setPlaceholderText("sk-...")
        key_row = QHBoxLayout()
        key_row.setSpacing(8)
        key_row.addWidget(self.key_edit, 1)
        self.show_key = QPushButton("显示")
        self.show_key.setObjectName("Ghost")
        self.show_key.setCheckable(True)
        self.show_key.setCursor(Qt.PointingHandCursor)
        self.show_key.toggled.connect(self._toggle_key)
        key_row.addWidget(self.show_key)
        self._field(
            "API Key",
            key_row,
            "只保存在本机；换电脑或重装前记得备份。",
        )

        self.error = QLabel("")
        self.error.setStyleSheet(
            f"color: {theme.colors()['red']}; font-size: 11px;"
        )
        self.error.setVisible(False)
        self.body.addWidget(self.error)

        self.add_button("取消", "Secondary", self.reject)
        self.add_button("保存", "Primary", self._save)
        self.adjustSize()

    def _field(self, title: str, widget, hint: str) -> None:
        label = QLabel(title)
        label.setObjectName("Tiny")
        self.body.addWidget(label)
        if isinstance(widget, QHBoxLayout):
            self.body.addLayout(widget)
        else:
            self.body.addWidget(widget)
        note = QLabel(hint)
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        self.body.addWidget(note)

    def _toggle_key(self, shown: bool) -> None:
        self.key_edit.setEchoMode(
            QLineEdit.Normal if shown else QLineEdit.Password
        )

    def _save(self) -> None:
        base_url = self.base_edit.text().strip()
        model = self.model_edit.text().strip()
        key = self.key_edit.text().strip()
        if not base_url or not model:
            self._fail("接口地址和模型不能为空。")
            return
        if not base_url.lower().startswith(("http://", "https://")):
            self._fail("接口地址需要以 http:// 或 https:// 开头。")
            return
        if not key:
            self._fail("请填写 API Key；如果只想复用已有配置，直接点取消。")
            return
        self.config = OCConfig(
            base_url=base_url,
            model=model,
            api_key=key,
            temperature=0.2,
            timeout=max(30, int(self.config.timeout or 120)),
        )
        try:
            ai_service.save_ai_config(self.config)
        except Exception as exc:
            self._fail(f"保存失败：{exc}")
            return
        self.saved = True
        self.accept()

    def _fail(self, message: str) -> None:
        self.error.setText(message)
        self.error.setVisible(True)
        self.adjustSize()
