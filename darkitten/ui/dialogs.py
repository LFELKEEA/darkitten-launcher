from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..accounts import valid_player_name
from . import icons, theme
from .widgets import icon_button


class StyledDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        icon_name: str = "bolt",
        icon_color: str | None = None,
        width: int = 440,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        # 只挡住父窗口，不接管整个应用；这样弹窗打开时仍然可以切到
        # 资源管理器等其它程序，窗口也不会被强行压在最上层。
        self.setWindowModality(
            Qt.WindowModal if parent is not None else Qt.ApplicationModal
        )
        self._width = width
        self._drag_offset: QPoint | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setSpacing(0)

        self.card = QFrame()
        self.card.setObjectName("DialogCard")
        self.card.setAttribute(Qt.WA_StyledBackground, True)
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(38)
        shadow.setOffset(0, 10)
        shadow.setColor(QColor(10, 20, 40, 80))
        self.card.setGraphicsEffect(shadow)
        outer.addWidget(self.card)

        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        header = QHBoxLayout()
        header.setSpacing(10)
        icon_badge = QLabel()
        icon_badge.setFixedSize(36, 36)
        icon_badge.setAlignment(Qt.AlignCenter)
        color = icon_color or theme.colors()["accent"]
        icon_badge.setPixmap(icons.pixmap(icon_name, color, 22))
        icon_badge.setStyleSheet(
            f"background: {theme.colors()['accent_soft']}; border-radius: 10px;"
        )
        self.title_label = QLabel(title)
        self.title_label.setObjectName("DialogTitle")
        close_btn = icon_button("close", "关闭", size=28, icon_size=15)
        close_btn.clicked.connect(self.reject)
        header.addWidget(icon_badge)
        header.addWidget(self.title_label, 1)
        header.addWidget(close_btn, 0, Qt.AlignTop)
        layout.addLayout(header)

        # 内容放进滚动区：串口/迁移这类长表单在小屏或低分辨率下不会再
        # 把底部的操作按钮顶出屏幕。短内容时滚动条不会出现。
        self._body_scroll = QScrollArea()
        self._body_scroll.setWidgetResizable(True)
        self._body_scroll.setFrameShape(QFrame.NoFrame)
        self._body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._body_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._body_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
        )
        self.body_host = QWidget()
        self.body_host.setStyleSheet("background: transparent;")
        self._body_scroll.setWidget(self.body_host)
        layout.addWidget(self._body_scroll, 1)

        self.body = QVBoxLayout(self.body_host)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(10)

        self.footer = QHBoxLayout()
        self.footer.setSpacing(8)
        self.footer.addStretch(1)
        layout.addLayout(self.footer)

        self.setFixedWidth(width)
        self._fit_to_screen()
        self.adjustSize()

    def _fit_to_screen(self) -> None:
        """限制最大高度，保证标题栏和底部按钮都留在屏幕内。"""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self.setMaximumHeight(max(360, available.height() - 96))

    def add_button(
        self, text: str, style: str = "Secondary", callback=None
    ) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(style)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumWidth(78)
        if callback:
            button.clicked.connect(callback)
        self.footer.addWidget(button)
        return button

    def showEvent(self, event) -> None:
        super().showEvent(event)
        parent = self.parentWidget()
        self._fit_to_screen()
        self.adjustSize()
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        if parent:
            geo = parent.window().frameGeometry()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + (geo.height() - self.height()) // 2
        elif available is not None:
            x = available.x() + (available.width() - self.width()) // 2
            y = available.y() + (available.height() - self.height()) // 2
        else:
            return
        if available is not None:
            # 高 DPI 或小屏时居中可能算出负坐标，这里把标题栏和底栏都拉回屏幕。
            x = min(max(available.left() + 8, x), available.right() - self.width() - 8)
            y = min(max(available.top() + 8, y), available.bottom() - self.height() - 8)
        self.move(x, y)

    # 无边框窗口没有系统标题栏，拖动只能自己实现。子控件（按钮、输入框）
    # 会先吃掉鼠标事件，只有卡片、标签和空白处产生的拖拽才移动窗口。
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class ConfirmDialog(StyledDialog):
    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        message: str,
        primary_text: str = "确定",
        secondary_text: str = "取消",
        icon_name: str = "warning",
        icon_color: str | None = None,
        details: str = "",
    ) -> None:
        super().__init__(parent, title, icon_name, icon_color, width=460)
        text = QLabel(message)
        text.setObjectName("DialogText")
        text.setWordWrap(True)
        self.body.addWidget(text)
        if details:
            detail_box = QFrame()
            detail_box.setObjectName("SoftCard")
            detail_box.setAttribute(Qt.WA_StyledBackground, True)
            box_layout = QVBoxLayout(detail_box)
            box_layout.setContentsMargins(12, 10, 12, 10)
            detail_label = QLabel(details)
            detail_label.setObjectName("Tiny")
            detail_label.setWordWrap(True)
            box_layout.addWidget(detail_label)
            self.body.addWidget(detail_box)

        self.add_button(secondary_text, "Secondary", self.reject)
        self.add_button(primary_text, "Primary", self.accept)


class CloseChoiceDialog(StyledDialog):
    """关闭主窗口时选择后台运行、退出程序或取消。"""

    BACKGROUND = "background"
    EXIT = "exit"

    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent, "关闭启动器", "close", width=480)
        text = QLabel(
            "要退出程序，还是只关闭界面，让下载、服务端和联机继续在后台运行？"
        )
        text.setObjectName("DialogText")
        text.setWordWrap(True)
        self.body.addWidget(text)
        hint = QLabel("选择「后台运行」后，可以从系统托盘图标重新打开主界面。")
        hint.setObjectName("Tiny")
        hint.setWordWrap(True)
        self.body.addWidget(hint)
        self._choice = ""
        self.add_button("取消", "Secondary", self.reject)
        self.add_button("退出程序", "Secondary", lambda: self._choose(self.EXIT))
        self.add_button(
            "后台运行", "Primary", lambda: self._choose(self.BACKGROUND)
        )

    def _choose(self, choice: str) -> None:
        self._choice = choice
        self.accept()

    @property
    def choice(self) -> str:
        return self._choice


class NoticeDialog(StyledDialog):
    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        message: str,
        button_text: str = "知道了",
        icon_name: str = "bolt",
        secondary_text: str = "",
    ) -> None:
        super().__init__(parent, title, icon_name, width=440)
        self._action = False
        text = QLabel(message)
        text.setObjectName("DialogText")
        text.setWordWrap(True)
        text.setMinimumWidth(380)
        self.body.addWidget(text)

        if secondary_text:
            self.add_button(secondary_text, "Secondary", self.reject)

        def primary() -> None:
            self._action = True
            self.accept()

        self.add_button(button_text, "Primary", primary)

    @property
    def action_clicked(self) -> bool:
        return self._action


class TextInputDialog(StyledDialog):
    def __init__(
        self,
        parent: QWidget | None,
        title: str,
        message: str,
        value: str,
        button_text: str = "保存",
        max_length: int = 16,
        placeholder: str = "3-16 位字母、数字或下划线",
        player_name: bool = True,
    ) -> None:
        super().__init__(parent, title, "user", width=440)
        self._result = value
        self._player_name = player_name

        text = QLabel(message)
        text.setObjectName("DialogText")
        text.setWordWrap(True)
        self.body.addWidget(text)

        self.edit = QLineEdit(value)
        self.edit.setMaxLength(max(1, int(max_length)))
        self.edit.setPlaceholderText(placeholder)
        self.edit.returnPressed.connect(self._save)
        self.body.addWidget(self.edit)

        self.error = QLabel("")
        self.error.setStyleSheet(f"color: {theme.colors()['red']}; font-size: 11px;")
        self.error.setVisible(False)
        self.body.addWidget(self.error)

        self.add_button("取消", "Secondary", self.reject)
        self.add_button(button_text, "Primary", self._save)
        self.edit.setFocus()

    def _save(self) -> None:
        value = self.edit.text().strip()
        if not value:
            self.error.setText("名称不能为空。")
            self.error.setVisible(True)
            return
        if self._player_name and not valid_player_name(value):
            self.error.setText("名称需为 3-16 位字母、数字或下划线。")
            self.error.setVisible(True)
            return
        self._result = value
        self.accept()

    def value(self) -> str:
        return self._result
