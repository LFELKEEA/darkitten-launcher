from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QTimer, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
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
        scrollable: bool = False,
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
        self._scroll_height = -1
        self._refreshing = False
        self._settle_timer: QTimer | None = None
        self._settle_rounds = 0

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

        # 标题栏单独包一层：只有按住标题栏才能拖动窗口，正文和按钮区
        # 不参与拖动，避免操作表单时把窗口带跑。
        self._title_bar = QWidget()
        self._title_bar.setStyleSheet("background: transparent;")
        # 标题栏只占自身内容的高度。窗口若有富余空间，默认策略会把它
        # 垂直拉伸，标题下方就会出现一大块空白。
        self._title_bar.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        header = QHBoxLayout(self._title_bar)
        header.setContentsMargins(0, 0, 0, 0)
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
        self._title_bar.installEventFilter(self)
        layout.addWidget(self._title_bar)

        # 只有内容确实很长的窗口（例如版本迁移）才启用滚动区：高度跟随
        # 内容自然撑开，超出屏幕时才出现滚动条。普通弹窗保持原来的直接
        # 布局，避免滚动区把高度压成一条。
        self._body_scroll: QScrollArea | None = None
        self.body_host: QWidget | None = None
        if scrollable:
            # 窗口尺寸由 refresh_layout 显式控制。布局默认会把窗口
            # minimumSize 抬到内容的完整高度，内容一变 resize 就被旧
            # 值抬回去，窗口表现为卡在屏幕上限或突然跳动。
            outer.setSizeConstraint(QLayout.SetNoConstraint)
            scroll = QScrollArea()
            scroll.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            scroll.setStyleSheet(
                "QScrollArea { background: transparent; border: none; }"
            )
            self.body_host = QWidget()
            self.body_host.setStyleSheet("background: transparent;")
            scroll.setWidget(self.body_host)
            layout.addWidget(scroll, 1)
            self._body_scroll = scroll
            self.body = QVBoxLayout(self.body_host)
            self.body.setContentsMargins(0, 0, 0, 0)
        else:
            self.body = QVBoxLayout()
            layout.addLayout(self.body, 1)
        self.body.setSpacing(10)

        self.footer = QHBoxLayout()
        self.footer.setSpacing(8)
        self.footer.addStretch(1)
        layout.addLayout(self.footer)

        self.setFixedWidth(width)
        self._fit_to_screen()
        self.adjustSize()

    def _fit_to_screen(self) -> None:
        """滚动窗口限制最大高度，保证标题栏和底部按钮都留在屏幕内。"""
        if self._body_scroll is None:
            return
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self.setMaximumHeight(max(360, available.height() - 96))

    def _measure_scroll_height(self) -> int:
        """按当前宽度量出滚动区应有的内容高度。"""
        self._fit_to_screen()
        host = self.body_host
        assert host is not None
        host_layout = host.layout()
        if host_layout is not None:
            host_layout.activate()
        # 窗口还没显示时 viewport 宽度不可靠，按最终宽度估算，避免用很窄
        # 的宽度算出一大截换行高度，把窗口顶到屏幕上限。
        width = self._body_scroll.viewport().width() if self._body_scroll else 0
        if width <= 1:
            width = max(200, self._width - 96)
        hint = -1
        if host_layout is not None and host_layout.hasHeightForWidth():
            wrapped = host_layout.heightForWidth(width)
            if wrapped > 0:
                hint = wrapped
        # heightForWidth 按当前宽度算换行，比 sizeHint 准确得多；
        # sizeHint 只在拿不到换行高度时兜底，不能用它去压 heightForWidth，
        # 否则字体还没最终生效时会算矮一截，窗口底部内容被裁掉。
        if hint <= 0:
            hint = host.sizeHint().height()
        chrome = self._chrome_height()
        limit = max(80, self.maximumHeight() - chrome)
        return max(80, min(hint, limit))

    def refresh_layout(self, force: bool = False) -> None:
        """内容显示或隐藏后，重新按实际内容高度撑开窗口。

        滚动区默认的 sizeHint 很小，直接放进布局会把窗口压成一条；这里先
        量出标题栏、底栏、内外边距和间距占用的高度，剩余空间全部按内容
        高度分配，只有内容真的超过屏幕时才压缩滚动区出现滚动条。

        尺寸没有变化时直接跳过重排：窗口带模糊阴影，显示过程中反复
        重排会让整块卡片重绘，表现出来就是卡顿。
        """
        if self._body_scroll is None or self.body_host is None:
            self.adjustSize()
            return
        if self._refreshing:
            return
        self._refreshing = True
        try:
            target = self._measure_scroll_height()
            chrome = self._chrome_height()
            if target != self._scroll_height or force:
                self._scroll_height = target
                self._body_scroll.setFixedHeight(target)
                # 构造阶段还没显示，字体度量不稳定，算出来的高度可能偏大。
                # 这时只记下目标值，等 showEvent 里布局稳定后再统一设置
                # 窗口尺寸，避免隐藏时先撑大、显示时再缩回。
                if self.isVisible():
                    # 直接按 chrome + 内容高度设置窗口尺寸。adjustSize()
                    # 依赖布局的 sizeHint 缓存，内容变化后经常拿到旧值：
                    # 窗口会先显示成一条，再被撑到屏幕上限。
                    self.resize(
                        self.width(),
                        min(chrome + target, self.maximumHeight()),
                    )
        finally:
            self._refreshing = False
        self._clamp_to_screen()

    def refresh_layout_later(self) -> None:
        """内容刚变化时布局量值还是旧的，等事件循环跑完再量一次。

        切换模式、更新预览文字之后立刻调 heightForWidth，拿到的经常是
        上一轮的行数，窗口会矮一截、底部内容被裁掉并冒出滚动条；等一帧
        后再量就是最终值。连量两轮以覆盖“出现滚动条→宽度变窄→换行更多”
        这种二次变化。
        """
        if self._body_scroll is None or self.body_host is None:
            QTimer.singleShot(0, self.adjustSize)
            return
        if self._settle_timer is None:
            self._settle_timer = QTimer(self)
            self._settle_timer.setSingleShot(True)
            self._settle_timer.timeout.connect(self._settle_layout)
        self._settle_rounds = 0
        self._settle_timer.start(0)

    def _settle_layout(self) -> None:
        if self._body_scroll is None or self.body_host is None:
            return
        if not self.isVisible():
            return
        before = self._scroll_height
        self.refresh_layout(force=True)
        self._settle_rounds += 1
        if self._scroll_height != before and self._settle_rounds < 3:
            QTimer.singleShot(0, self._settle_layout)

    def _chrome_height(self) -> int:
        """标题栏、底栏、内外边距和布局间距的总高度（不含滚动区）。"""
        total = 0
        outer = self.layout()
        if outer is not None:
            margins = outer.contentsMargins()
            total += margins.top() + margins.bottom()
        card_layout = self.card.layout()
        if card_layout is not None:
            margins = card_layout.contentsMargins()
            total += margins.top() + margins.bottom()
            for index in range(card_layout.count()):
                item = card_layout.itemAt(index)
                if item is None or item.widget() is self._body_scroll:
                    continue
                total += item.sizeHint().height()
            total += card_layout.spacing() * max(0, card_layout.count() - 1)
        return total

    def _refresh_after_show(self) -> None:
        """首帧显示后再兜底校正一次高度。

        showEvent 里已经同步算过一次，这里主要处理显示后才生效的字体
        度量；尺寸没有变化时不会触发重排。
        """
        if self._body_scroll is None or not self.isVisible():
            return
        self.refresh_layout(force=True)
        self._center_window()

    def _center_window(self) -> None:
        parent = self.parentWidget()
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
        self._place_in_screen(x, y)

    def _clamp_to_screen(self) -> None:
        self._place_in_screen(self.x(), self.y())

    def _place_in_screen(self, x: int, y: int) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        x = min(max(available.left() + 8, x), available.right() - self.width() - 8)
        y = min(
            max(available.top() + 8, y),
            available.bottom() - self.height() - 8,
        )
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)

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
        if self._body_scroll is not None:
            # 显示时布局已经拿到最终宽度，先同步算一次，让窗口直接以
            # 正确高度出现；首帧后再兜底校正一次，防止个别主题下字体
            # 度量在显示后才生效。
            self.refresh_layout(force=True)
            QTimer.singleShot(0, self._refresh_after_show)
        elif parent is not None:
            # 普通弹窗和以前一样，显示前按内容重新算一次高度。
            self.adjustSize()
        self._center_window()

    # 无边框窗口没有系统标题栏，拖动只能自己实现；只响应标题栏上的拖拽，
    # 正文、输入框和按钮区域不移动窗口。
    def eventFilter(self, watched, event) -> bool:
        if watched is self._title_bar:
            event_type = event.type()
            if (
                event_type == QEvent.Type.MouseButtonPress
                and event.button() == Qt.LeftButton
            ):
                self._drag_offset = (
                    event.globalPosition().toPoint()
                    - self.frameGeometry().topLeft()
                )
                return True
            if (
                event_type == QEvent.Type.MouseMove
                and self._drag_offset is not None
                and event.buttons() & Qt.LeftButton
            ):
                self.move(event.globalPosition().toPoint() - self._drag_offset)
                return True
            if event_type == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
                return True
        return super().eventFilter(watched, event)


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
