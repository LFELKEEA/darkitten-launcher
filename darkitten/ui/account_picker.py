from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..accounts import Account, account_key, create_offline_account
from ..skins import account_face_pixmap
from . import icons
from .dialogs import StyledDialog, TextInputDialog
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

    account_created = Signal(object)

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
        config=None,
    ) -> None:
        super().__init__(parent, title, "users", None, width=480)
        self.selected: Account | None = None
        self._config = config
        self._accounts = list(accounts or [])
        self._primary_key = account_key(primary)
        self._conflict_keys = conflict_keys or set()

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

        self._rows_host = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_host)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(10)
        self.body.addWidget(self._rows_host)
        for account in self._accounts:
            self._append_row(account)

        self._hint = QLabel("")
        self._hint.setWordWrap(True)
        self._hint.setVisible(False)
        self.body.addWidget(self._hint)

        create_btn = QPushButton("创建离线账号")
        create_btn.setObjectName("Soft")
        create_btn.setCursor(Qt.PointingHandCursor)
        create_btn.setIcon(icons.icon("user", colors()["accent"], 15))
        create_btn.setToolTip("创建一个新的离线账户，创建后可以直接用它启动游戏")
        create_btn.clicked.connect(self._create_offline)
        self.footer.insertWidget(0, create_btn)

        self.add_button("取消", "Secondary", self.reject)
        if continue_with is not None:
            self.add_button(
                f"仍然使用 {continue_with.name} 启动",
                "Primary",
                lambda: self._choose(continue_with),
            )

    def _append_row(self, account: Account) -> None:
        key = account_key(account)
        row = AccountChoiceRow(
            account,
            is_primary=key == self._primary_key,
            conflict=key in self._conflict_keys,
        )
        row.picked.connect(self._choose)
        self._rows_layout.addWidget(row)

    def _show_hint(self, text: str, *, error: bool = False) -> None:
        color = colors()["red"] if error else colors()["green"]
        self._hint.setText(text)
        self._hint.setStyleSheet(f"color: {color}; font-size: 11px;")
        self._hint.setVisible(True)
        self.adjustSize()

    def _add_offline_account(self, name: str) -> Account | None:
        if self._config is not None:
            try:
                account = create_offline_account(self._config, name)
            except ValueError as exc:
                self._show_hint(str(exc), error=True)
                return None
        else:
            account = Account.offline(name)
            if any(
                account_key(item) == account_key(account)
                for item in self._accounts
            ):
                self._show_hint("账号列表里已经有这个离线账户", error=True)
                return None
        self._accounts.append(account)
        self._append_row(account)
        self._show_hint(
            f"已创建离线账号：{account.name}，点击它即可用这个账号启动。"
        )
        self.account_created.emit(account)
        return account

    def _create_offline(self) -> None:
        dialog = TextInputDialog(
            self,
            "创建离线账号",
            "离线账号使用 3-16 位字母、数字或下划线作为游戏名称，"
            "创建后可以直接选择它启动游戏。",
            "",
        )
        if not dialog.exec():
            return
        self._add_offline_account(dialog.value())

    def _choose(self, account: Account) -> None:
        self.selected = account
        self.accept()
