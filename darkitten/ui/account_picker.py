from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from ..accounts import Account
from ..skins import account_face_pixmap
from . import icons
from .dialogs import StyledDialog
from .widgets import badge, colors


class AccountChoiceRow(QFrame):
    """账号选择器里的一行：点整行即可用该账户启动。"""

    picked = Signal(object)

    def __init__(
        self,
        account: Account,
        *,
        is_primary: bool = False,
        conflict: bool = False,
        note: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.account = account
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(58)
        tip = [f"{account.name} · {account.kind_label}"]
        if is_primary:
            tip.append("当前主账号")
        if conflict:
            tip.append("这个版本已经用该账号在运行，继续可能无法正常使用同一存档")
        if note:
            tip.append(note)
        self.setToolTip("\n".join(tip))

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(10)

        face = QLabel()
        face.setFixedSize(38, 38)
        face.setPixmap(account_face_pixmap(account, 38))
        layout.addWidget(face)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        name = QLabel(account.name or "未命名账户")
        name.setStyleSheet("font-weight: 700; font-size: 13px;")
        texts.addWidget(name)
        meta_text = account.kind_label
        if note:
            meta_text += f" · {note}"
        meta = QLabel(meta_text)
        meta.setObjectName("Tiny")
        meta.setWordWrap(True)
        texts.addWidget(meta)
        layout.addLayout(texts, 1)

        if is_primary:
            layout.addWidget(badge("主账号", "green"))
        if conflict:
            layout.addWidget(badge("同版本运行中", "orange"))

        arrow = QLabel()
        arrow.setPixmap(icons.pixmap("chevron-right", colors()["muted"], 15))
        layout.addWidget(arrow)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.picked.emit(self.account)
        super().mouseReleaseEvent(event)


class AccountPickerDialog(StyledDialog):
    """启动前选择账户；也可以用来处理同版本同账号的启动冲突。"""

    def __init__(
        self,
        parent: QWidget | None,
        accounts: list[Account],
        primary: Account,
        *,
        title: str = "选择启动账号",
        subtitle: str = "",
        version: str = "",
        conflict_keys: set[str] | None = None,
        conflict_note: str = "",
        continue_with: Account | None = None,
    ) -> None:
        super().__init__(parent, title, "users", None, width=480)
        self.selected: Account | None = None
        self._accounts = list(accounts or [])
        conflict_keys = conflict_keys or set()

        text = subtitle or (
            f"默认使用主账号启动「{version}」。" if version else "选择一个账户启动游戏。"
        )
        label = QLabel(text)
        label.setObjectName("DialogText")
        label.setWordWrap(True)
        self.body.addWidget(label)

        if conflict_note:
            warning_box = QFrame()
            warning_box.setObjectName("SoftCard")
            warning_box.setAttribute(Qt.WA_StyledBackground, True)
            box_layout = QVBoxLayout(warning_box)
            box_layout.setContentsMargins(12, 10, 12, 10)
            warning = QLabel(conflict_note)
            warning.setWordWrap(True)
            warning.setStyleSheet(
                f"color: {colors()['orange']}; font-size: 11px; font-weight: 600;"
            )
            box_layout.addWidget(warning)
            self.body.addWidget(warning_box)

        from ..accounts import account_key

        primary_key = account_key(primary)
        for account in self._accounts:
            key = account_key(account)
            row = AccountChoiceRow(
                account,
                is_primary=key == primary_key,
                conflict=key in conflict_keys,
            )
            row.picked.connect(self._choose)
            self.body.addWidget(row)

        self.add_button("取消", "Secondary", self.reject)
        if continue_with is not None:
            self.add_button(
                f"仍然使用 {continue_with.name} 启动",
                "Primary",
                lambda: self._choose(continue_with),
            )

    def _choose(self, account: Account) -> None:
        self.selected = account
        self.accept()
