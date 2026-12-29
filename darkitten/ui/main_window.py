from __future__ import annotations

import copy
import ctypes
import os
import sys
import time
import urllib.parse
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from shiboken6 import isValid
from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QCursor,
    QDesktopServices,
    QKeySequence,
    QMouseEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import content_cache, lan_cache, scheduler
from ..accounts import (
    Account,
    account_key,
    load_accounts,
    ordered_accounts,
    primary_account,
    remove_account,
    upsert_account,
)
from ..config import (
    APP_DIR,
    APP_NAME,
    APP_SHORT_NAME,
    APP_TAGLINE,
    APP_VERSION,
    DEFAULT_UPDATE_URL,
    LOG_DIR,
    Config,
)
from ..developer import developer_mode, feedback_table_url, set_developer_mode
from ..feedback import FeedbackListWorker
from ..updater import restart_executable, schedule_apply
from ..java import pick_java
from .. import game_guard, game_perf
from ..mod_repair import mark_repair_finished, mark_repair_launched
from ..launch import (
    GameProcess,
    MissingFilesError,
    redacted_command_line,
)
from ..safe_mode import (
    enable_safe_mode,
    is_safe_mode,
    restore_pending,
    restore_safe_mode,
)
from ..social import load_store
from ..versions import (
    check_installation,
    dependent_versions,
    game_versions as list_game_versions,
    loader_profiles as list_loader_profiles,
    resolve_version,
    scan_versions,
    version_json_path,
)
from ..workers import (
    DeleteWorker,
    InstallWorker,
    JavaDetectWorker,
    LaunchWorker,
    UpdateCheckWorker,
)
from . import icons, theme, wallpaper
from .account_picker import AccountPickerDialog
from .animations import GameLoadingOverlay
from .command_palette import CommandPalette
from .dialogs import CloseChoiceDialog, ConfirmDialog, NoticeDialog
from .download_center import (
    IMPORT_TYPES,
    DownloadCenter,
    DownloadTasksDialog,
    TopDownloadChip,
)
from .feedback_dialog import FeedbackDialog
from .update_dialog import UpdateDialog
from .pages.assistant import AssistantPage
from .pages.download import DownloadPage
from .pages.home import HomePage
from .pages.loaders import LoaderPage
from .pages.mods import ModsPage
from .pages.room import RoomPage
from .pages.server import ServerPage
from .pages.settings import SettingsPage
from .pages.skin import SkinPage
from .widgets import (
    Avatar,
    GrassLogo,
    LogPanel,
    NavButton,
    Toast,
    colors,
    icon_button,
    local_transfer_paths,
    refresh_themed_icons,
    transparent_children,
)

@dataclass
class GameSession:
    """一次游戏进程；启动器可以同时持有多份，实现多开。"""

    key: str
    version: str
    profile_id: str
    instance_id: str
    process: GameProcess | None = None
    pid: int = 0
    started_at: float = 0.0
    log_file: object | None = None
    log_path: str = ""
    closing: bool = False
    account_key: str = ""
    account_name: str = ""
    account_kind: str = ""


PAGE_INDEX = {
    "home": 0,
    "download": 1,
    "loaders": 2,
    "mods": 3,
    "skin": 4,
    "room": 5,
    "server": 6,
    "assistant": 7,
    "settings": 8,
}


class TitleBar(QFrame):
    def __init__(self, window: "MainWindow") -> None:
        super().__init__(window)
        self._window = window
        self.setObjectName("TitleBar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(56)
        self._drag_offset: QPoint | None = None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton and not self._window.isMaximized():
            self._drag_offset = event.globalPosition().toPoint() - self._window.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            if self._window.isMaximized():
                return
            self._window.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._window.toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class AccountChip(QFrame):
    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AccountChip")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(40)
        self._compact = False
        self._developer = False
        self._display_name = "Steve"
        self._mode_text = "离线"
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 3, 11, 3)
        layout.setSpacing(7)
        self.avatar = Avatar(30)
        self.name = QLabel("Steve")
        self.name.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.name.setMinimumWidth(74)
        self.mode = QLabel("离线")
        self.mode.setObjectName("Tiny")
        self.dev_badge = QLabel("DEV")
        self.dev_badge.setStyleSheet(
            "background: rgba(226,58,94,40); color: #E23A5E;"
            " border-radius: 6px; padding: 1px 5px;"
            " font-size: 9px; font-weight: 800;"
        )
        self.dev_badge.setToolTip("开发者模式：可查看其他人提交的反馈")
        self.dev_badge.setVisible(False)
        layout.addWidget(self.avatar)
        layout.addWidget(self.name)
        layout.addWidget(self.dev_badge)
        layout.addWidget(self.mode)
        transparent_children(self)

    def set_developer(self, enabled: bool) -> None:
        self._developer = bool(enabled)
        self.dev_badge.setVisible(self._developer and not self._compact)
        self._sync_tooltip()

    def set_account(self, name: str, mode: str, online: bool = False) -> None:
        self._display_name = name
        self._mode_text = mode
        self.name.setText(name)
        self.name.setToolTip(name)
        self.mode.setText(mode)
        self.mode.setStyleSheet(
            f"color: {colors()['green']}; font-weight: 700;" if online else ""
        )
        self._sync_tooltip()

    def set_compact(self, compact: bool) -> None:
        """窄窗口只保留头像，避免账户胶囊挤压导航与窗口按钮。"""
        compact = bool(compact)
        if compact == self._compact:
            return
        self._compact = compact
        self.name.setVisible(not compact)
        self.mode.setVisible(not compact)
        self.dev_badge.setVisible(self._developer and not compact)
        if compact:
            self.setFixedWidth(47)
        else:
            self.setMinimumWidth(0)
            self.setMaximumWidth(16777215)
        self._sync_tooltip()
        self.updateGeometry()

    def full_width(self) -> int:
        """完整展开时需要的宽度；紧凑态下也能算，供顶栏挑选密度用。"""
        if not self._compact:
            return self.sizeHint().width()
        self.name.ensurePolished()
        self.mode.ensurePolished()
        name_w = max(
            self.name.minimumWidth(),
            self.name.fontMetrics().horizontalAdvance(self._display_name),
        )
        mode_w = self.mode.fontMetrics().horizontalAdvance(self._mode_text)
        width = 6 + 11 + self.avatar.width() + 7 * 2 + name_w + mode_w
        if self._developer:
            width += 7 + self.dev_badge.sizeHint().width()
        return width

    def _sync_tooltip(self) -> None:
        lines = [f"{self._display_name} · {self._mode_text}"]
        if self._developer:
            # 窄窗口收起 DEV 徽章时，仍要在提示里说明开发者身份。
            lines.append("开发者模式：可查看其他人提交的反馈")
        lines.append("点击管理账户与好友")
        self.setToolTip("\n".join(lines))

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class MainWindow(QWidget):
    versions_changed = Signal()
    selection_changed = Signal(str)
    java_installs_changed = Signal(object)
    account_changed = Signal()
    install_started = Signal(str)
    install_progress = Signal(int, str)
    install_finished = Signal(bool, str, str)
    task_log = Signal(str)
    game_state_changed = Signal(bool)

    def __init__(self, config: Config | None = None) -> None:
        super().__init__()
        self.config = config or Config.load()
        scheduler.configure(
            self.config.download_mode, self.config.download_connection_cap
        )
        content_cache.configure(
            enabled=self.config.content_cache_enabled,
            limit_mb=self.config.content_cache_limit_mb,
        )
        lan_cache.configure(
            enabled=self.config.lan_cache_enabled,
            port=self.config.lan_cache_port,
            peers=self.config.lan_cache_peers,
        )
        if self.config.lan_cache_enabled:
            lan_cache.start()
        account = primary_account(self.config)
        self.social_store = load_store()
        self.social_store.ensure_profile(account.display_name or "Steve")
        self.versions = scan_versions(self.config.game_path)
        # 启动时就迁移版本改名后遗留的设置，不能等到下次刷新版本才处理。
        if self.config.migrate_version_keys({item.id for item in self.versions}):
            self.config.save()
        self._repair_loader_bindings()
        self.selected_version = ""
        games = list_game_versions(self.versions)
        if games:
            ids = {v.id for v in games}
            self.selected_version = (
                self.config.last_version
                if self.config.last_version in ids
                else games[0].id
            )

        self.java_installs = []
        self._java_worker: JavaDetectWorker | None = None
        self._java_busy = False
        self.install_worker: InstallWorker | None = None
        self._install_task = None
        self.install_active = False
        self._install_version = ""
        self._install_success_callback = None
        self._install_cancelling = False
        self._install_last_percent = 0
        self._install_last_message = ""
        self._import_status_active = False
        self.launch_worker: LaunchWorker | None = None
        self.launch_active = False
        self._launch_cancel_requested = False
        self._launch_closing = False
        self._launch_connect_address = ""
        self._launch_quick_world = ""
        self._launch_auto_retry = True
        self._launch_profile_id = ""
        self._launch_instance_id = ""
        self._launch_version = ""
        self._launch_session_key = ""
        self._launch_account: Account | None = None
        self._session_seq = 0
        self.game_sessions: dict[str, GameSession] = {}
        self._running_version = ""
        self._running_profile_id = ""
        self._game_started_at = 0.0
        self._safe_mode_mods_dir: Path | None = None
        self.game_process: GameProcess | None = None
        self.game_running = False
        self._delete_worker: DeleteWorker | None = None
        self.current_page = "home"
        self._update_check_worker: UpdateCheckWorker | None = None
        self._update_busy = False
        self._update_dialog: UpdateDialog | None = None
        self.last_update_release = None
        self.update_state_text = "尚未检查更新"
        self.update_state_kind = "idle"
        self.download_center = DownloadCenter(self)
        # 上次退出时没下完的单文件 Mod 任务恢复为暂停，等用户点继续。
        self.download_center.restore_resume_tasks()
        self._download_tasks_dialog: DownloadTasksDialog | None = None
        self._migration_dialog = None
        self._feedback_reminder_worker: FeedbackListWorker | None = None
        self._feedback_checked = False
        self._tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._force_quit = False
        self._quit_requested = False
        self._close_choice_dialog: CloseChoiceDialog | None = None

        self.setObjectName("Root")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(icons.app_icon())
        self.setMinimumSize(980, 640)
        self.setAcceptDrops(True)

        self._build_ui()
        self._bg_image = None
        self._bg_hint = ""
        self.apply_background()
        self._setup_tray()
        self._restore_safe_mode_on_startup()
        self.command_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self.command_shortcut.activated.connect(self.show_command_palette)
        QTimer.singleShot(6000, self._check_feedback_reminder)
        QApplication.instance().installEventFilter(self)
        self._restore_geometry()
        self._apply_titlebar_mode()
        self.ensure_java_detected()
        self._update_account()
        self._update_status_version()
        QTimer.singleShot(300, self._apply_dwm)
        if self._should_auto_check_updates():
            QTimer.singleShot(2800, lambda: self.check_for_updates(manual=False))

    # ------------------------------------------------------------------
    # 构建界面

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.titlebar = TitleBar(self)
        self._build_titlebar()
        root.addWidget(self.titlebar)

        self.stack = QStackedWidget()
        self.stack.setObjectName("Pages")
        self.home_page = HomePage(self)
        self.download_page = DownloadPage(self)
        self.loader_page = LoaderPage(self)
        self.mods_page = ModsPage(self)
        self.skin_page = SkinPage(self)
        self.room_page = RoomPage(self)
        self.server_page = ServerPage(self)
        self.assistant_page = AssistantPage(self)
        self.settings_page = SettingsPage(self)
        self.stack.addWidget(self.home_page)
        self.stack.addWidget(self.download_page)
        self.stack.addWidget(self.loader_page)
        self.stack.addWidget(self.mods_page)
        self.stack.addWidget(self.skin_page)
        self.stack.addWidget(self.room_page)
        self.stack.addWidget(self.server_page)
        self.stack.addWidget(self.assistant_page)
        self.stack.addWidget(self.settings_page)
        root.addWidget(self.stack, 1)

        self.log_panel = LogPanel()
        self.log_panel.closed.connect(lambda: self.log_btn.setText("运行日志"))
        root.addWidget(self.log_panel)
        root.addWidget(self._build_statusbar())

        self.loading_overlay = GameLoadingOverlay(self)
        self.loading_overlay.cancel_requested.connect(self.cancel_launch)
        self.loading_overlay.hide()

        self.toast_widget = Toast(self)
        self.drop_hint = QLabel(
            "松开猫爪，把文件放进猫窝\n"
            "版本 ZIP / 版本文件夹 · 整合包 · 服务端\n"
            "Mod .jar · 材质 / 光影 ZIP（可多选）", self
        )
        self.drop_hint.setAlignment(Qt.AlignCenter)
        self.drop_hint.setWordWrap(True)
        self.drop_hint.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.drop_hint.setFixedSize(420, 108)
        self.drop_hint.setStyleSheet(
            "background: rgba(20, 12, 18, 238);"
            f" border: 2px dashed {colors()['accent']};"
            " border-radius: 16px; color: #F8E9EF;"
            " font-size: 14px; font-weight: 700;"
        )
        self.drop_hint.hide()
        self.account_changed.connect(self._update_account)
        self.account_changed.connect(self.home_page._refresh_status)
        self.download_center.tasks_changed.connect(self._refresh_download_chip)
        self.download_center.task_progress.connect(self._on_task_progress)
        self.download_center.tasks_changed.connect(self._sync_import_status)
        self.download_center.task_finished.connect(self._on_download_task_finished)

        self.speed_timer = QTimer(self)
        self.speed_timer.setInterval(600)
        self.speed_timer.timeout.connect(self._tick_speed)

        self._update_nav("home")
        self._update_window_icons()

    def _build_titlebar(self) -> None:
        layout = QHBoxLayout(self.titlebar)
        layout.setContentsMargins(14, 0, 10, 0)
        layout.setSpacing(0)

        logo = GrassLogo(32)
        layout.addWidget(logo)
        layout.addSpacing(7)

        brand = QVBoxLayout()
        brand.setSpacing(0)
        name = QLabel(APP_NAME)
        name.setObjectName("AppName")
        name.ensurePolished()
        # 13px / 800 的全名约 136px，固定 128 会把最后一个字母裁掉。
        name.setMinimumWidth(name.fontMetrics().horizontalAdvance(APP_NAME) + 6)
        name.setToolTip(f"{APP_NAME} · {APP_TAGLINE}")
        tag = QLabel(f"LAUNCHER · {APP_SHORT_NAME}")
        tag.setObjectName("AppTag")
        brand.addWidget(name)
        brand.addWidget(tag)
        layout.addLayout(brand)
        # 品牌隐藏时这块间距要一起收起，否则窄窗口白白浪费 18px。
        self._brand_gap = QSpacerItem(18, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        layout.addItem(self._brand_gap)
        self.brand_name = name
        self.brand_tag = tag

        self.nav_buttons: dict[str, NavButton] = {}
        self._nav_gaps: list[QSpacerItem] = []
        nav_specs = [
            ("home", "启动", "play", "#E23A5E"),
            ("download", "游戏版本", "download", "#E8683F"),
            ("loaders", "加载器", "package", "#D99A3D"),
            ("mods", "模组", "cube", "#B15BE0"),
            ("skin", "皮肤", "shirt", "#F06292"),
            ("room", "联机", "users", "#3FB3AA"),
            ("server", "服务端", "server", "#3FB3AA"),
            ("assistant", "助手", "sparkles", "#7C6BE8"),
            ("settings", "设置", "settings", "#C98A4B"),
        ]
        for key, text, icon_name, accent in nav_specs:
            button = NavButton(text, icon_name, accent)
            button.clicked.connect(lambda _=False, k=key: self.switch_page(k))
            self.nav_buttons[key] = button
            layout.addWidget(button)
            gap = QSpacerItem(2, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
            layout.addItem(gap)
            self._nav_gaps.append(gap)

        layout.addStretch(1)
        self.command_btn = icon_button(
            "search", "快捷命令 (Ctrl+K)", colors()["text2"], 32, 17
        )
        self.command_btn.clicked.connect(self.show_command_palette)
        layout.addWidget(self.command_btn)
        layout.addSpacing(4)
        self.feedback_btn = icon_button(
            "message", "Bug 反馈 / 改进建议", colors()["text2"], 32, 17
        )
        self.feedback_btn.clicked.connect(lambda: self.open_feedback_dialog("bug"))
        layout.addWidget(self.feedback_btn)
        self.feedback_dot = QLabel(self.feedback_btn)
        self.feedback_dot.setFixedSize(8, 8)
        self.feedback_dot.setStyleSheet(
            "background: #E5484D; border-radius: 4px;"
        )
        self.feedback_dot.move(23, 4)
        self.feedback_dot.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.feedback_dot.hide()
        layout.addSpacing(4)
        self.download_chip = TopDownloadChip()
        self.download_chip.clicked.connect(self.open_download_tasks)
        layout.addWidget(self.download_chip)
        self.download_chip.sync(self.download_center)
        layout.addSpacing(8)
        self.account_chip = AccountChip()
        self.account_chip.clicked.connect(self.open_social_dialog)
        layout.addWidget(self.account_chip)
        layout.addSpacing(10)

        self.min_btn = QPushButton()
        self.max_btn = QPushButton()
        self.close_btn = QPushButton()
        for button, obj, tip, callback in (
            (self.min_btn, "WinBtn", "最小化", self.showMinimized),
            (self.max_btn, "WinBtn", "最大化", self.toggle_maximize),
            (self.close_btn, "CloseBtn", "关闭", self.close),
        ):
            button.setObjectName(obj)
            button.setFixedSize(34, 30)
            button.setCursor(Qt.PointingHandCursor)
            button.setToolTip(tip)
            button.setIconSize(QSize(14, 14))
            button.clicked.connect(callback)
            layout.addWidget(button)

        account = self.current_account()
        self.account_chip.set_account(
            account.display_name,
            "正版" if account.is_msa else ("LittleSkin" if account.is_littleskin else "离线"),
            account.is_online,
        )

    def _build_statusbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("StatusBar")
        bar.setAttribute(Qt.WA_StyledBackground, True)
        bar.setFixedHeight(34)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 10, 0)
        layout.setSpacing(8)

        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet(f"color: {colors()['green']}; font-size: 9px;")
        self.status_text = QLabel("就绪")
        self.status_text.setObjectName("StatusText")
        # 状态点颜色只随状态类型和主题变化，缓存住避免每次状态文案
        # 更新都重设样式表（会触发整条底栏重新 polish）。
        self._status_style_key: tuple[str, str] = ("", "")
        self._tray_tip: str = ""
        layout.addWidget(self.status_dot)
        layout.addWidget(self.status_text)
        layout.addSpacing(8)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedSize(150, 6)
        self.progress_bar.setVisible(False)
        self.speed_label = QLabel("")
        self.speed_label.setObjectName("Tiny")
        self.speed_label.setVisible(False)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.speed_label)
        self.action_cancel_btn = QPushButton("")
        self.action_cancel_btn.setObjectName("Ghost")
        self.action_cancel_btn.setCursor(Qt.PointingHandCursor)
        self.action_cancel_btn.setFixedHeight(24)
        self.action_cancel_btn.setVisible(False)
        self.action_cancel_btn.clicked.connect(self.cancel_current_action)
        layout.addWidget(self.action_cancel_btn)
        layout.addStretch(1)

        self.mc_label = QLabel("")
        self.mc_label.setObjectName("Tiny")
        self.java_label = QLabel("Java 未检测")
        self.java_label.setObjectName("Tiny")
        layout.addWidget(self.mc_label)
        layout.addWidget(self._status_separator())
        layout.addWidget(self.java_label)
        layout.addSpacing(6)

        self.log_btn = QPushButton("运行日志")
        self.log_btn.setObjectName("Ghost")
        self.log_btn.setCursor(Qt.PointingHandCursor)
        self.log_btn.clicked.connect(self.toggle_log)
        layout.addWidget(self.log_btn)
        return bar

    @staticmethod
    def _status_separator() -> QLabel:
        label = QLabel("|")
        label.setObjectName("Tiny")
        return label

    def _restore_geometry(self) -> None:
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        width = max(980, int(self.config.window_width or 1180))
        height = max(640, int(self.config.window_height or 760))
        if available:
            width = min(width, available.width() - 40)
            height = min(height, available.height() - 40)
        self.resize(width, height)
        if available:
            self.move(
                available.x() + (available.width() - width) // 2,
                available.y() + (available.height() - height) // 2,
            )

    # ------------------------------------------------------------------
    # 主题 / 窗口

    def _custom_theme_colors(self) -> dict[str, str]:
        """读取用户自定义的底色 / 卡片 / 文字；关闭时返回空覆盖。"""
        if not bool(getattr(self.config, "custom_theme_enabled", False)):
            return {}
        return {
            "bg": str(getattr(self.config, "custom_bg", "") or ""),
            "card": str(getattr(self.config, "custom_card", "") or ""),
            "text": str(getattr(self.config, "custom_text", "") or ""),
        }

    def apply_theme(self, theme_name: str, palette: str | None = None) -> None:
        accent = str(getattr(self.config, "theme_accent", "") or "")
        surface = int(getattr(self.config, "surface_opacity", 100) or 100)
        custom = self._custom_theme_colors()
        name = "dark" if theme_name == "dark" else "light"
        palette_id = palette or self.config.theme_palette
        key = (
            name,
            palette_id,
            accent.lower(),
            surface,
            tuple(sorted(custom.items())),
        )
        previous = getattr(self, "_applied_theme_key", None)
        if previous == key:
            # 设置页拖动时可能连续请求同一个外观；直接跳过整轮重建。
            return
        # 只有面板不透明度变化时不需要重建图标、重扫 Mod 或刷新所有页面，
        # 换一份 QSS 再重绘当前窗口就够了。
        style_only = (
            previous is not None
            and previous[:3] == key[:3]
            and previous[4] == key[4]
        )
        theme.set_current(name, palette_id, accent, custom)
        app = QApplication.instance()
        if app:
            app.setStyleSheet(
                theme.stylesheet(name, palette_id, accent, surface, custom)
            )
        self._applied_theme_key = key
        # 字体可能随主题变化，导航宽度要重新量。
        self._nav_need_cache = None
        if style_only:
            # 只改面板不透明度时 QSS 已经重新应用，行控件不用重建。
            self.update()
            return
        # 主题版本号给模组列表之类的重型页面用：没变就不用重建行控件。
        self._theme_revision = int(getattr(self, "_theme_revision", 0)) + 1
        refresh_themed_icons()
        self._update_nav(self.current_page)
        self._update_window_icons()
        self._apply_titlebar_mode()
        if hasattr(self, "home_page"):
            self.home_page.refresh_versions()
        if hasattr(self, "download_page"):
            self.download_page.refresh_theme()
        if hasattr(self, "loader_page"):
            self.loader_page.refresh_theme()
        # 模组页有上百行控件，启动阶段和后台换主题时不必为隐藏页面重建；
        # 等真正切过去时 on_show 会按新的主题版本号刷新。
        if hasattr(self, "mods_page") and self.current_page == "mods":
            self.mods_page.refresh_mods()
        if hasattr(self, "skin_page"):
            self.skin_page.refresh_theme()
        if hasattr(self, "room_page"):
            self.room_page.refresh_theme()
        if hasattr(self, "server_page"):
            self.server_page.refresh_theme()
        if hasattr(self, "assistant_page"):
            self.assistant_page.refresh_theme()
        if hasattr(self, "settings_page") and hasattr(
            self.settings_page, "refresh_theme"
        ):
            self.settings_page.refresh_theme()
        if hasattr(self, "account_chip"):
            self.account_chip.avatar.refresh()
        if hasattr(self, "download_chip"):
            self.download_chip.sync(self.download_center)
        self.update()
        self._apply_dwm()

    def _update_nav(self, current: str) -> None:
        self.current_page = current
        for key, button in self.nav_buttons.items():
            button.set_active(key == current)

    def _update_window_icons(self) -> None:
        c = colors()["text2"]
        self.min_btn.setIcon(icons.icon("minimize", c, 14))
        self.max_btn.setIcon(
            icons.icon("restore" if self.isMaximized() else "maximize", c, 13)
        )
        self.close_btn.setIcon(icons.icon("close", c, 14))

    def _apply_dwm(self) -> None:
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            dark = ctypes.c_int(1 if self.config.theme == "dark" else 0)
            dwm.DwmSetWindowAttribute(
                hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark)
            )
            corner = ctypes.c_int(2)
            dwm.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner)
            )
        except Exception:
            pass

    def toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        QTimer.singleShot(0, self._update_window_icons)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "max_btn"):
            self._update_window_icons()

    def _nav_need(self, level: int) -> int:
        """指定内边距档位下，全部导航按钮加间距需要的总宽度。"""
        cached = getattr(self, "_nav_need_cache", None)
        if cached is None:
            needs = []
            for density in (0, 1, 2):
                total = 0
                for button in self.nav_buttons.values():
                    button.set_density(density)
                    total += button.sizeHint().width()
                total += (2 if density < 2 else 0) * len(self.nav_buttons)
                needs.append(total)
            cached = tuple(needs)
            self._nav_need_cache = cached
        return cached[level]

    def _apply_titlebar_mode(self) -> None:
        """按实测宽度挑选最宽松且能完整显示标签的顶栏组合。

        窗口最窄（980px 逻辑宽）时，常规内边距装不下 9 个导航标签，
        过去 Qt 会把按钮压到文字之外、标签被硬裁（如“游戏版本”只剩
        “游戏版”）。这里逐级收起品牌、账户文字、下载胶囊和导航内边距，
        每一级都先用实际 sizeHint 验证装得下，保证标签完整显示。
        """
        if not hasattr(self, "nav_buttons") or not self.nav_buttons:
            return
        width = self.width()
        brand_w = self.brand_name.minimumWidth()
        left_base = 14 + 10 + 32 + 7
        right_fixed = 32 + 4 + 32 + 4 + 8 + 10 + 3 * 34

        def need(
            brand: bool, full_account: bool, full_download: bool, level: int
        ) -> int:
            left = left_base + ((18 + brand_w) if brand else 0)
            account = self.account_chip.full_width() if full_account else 47
            download = 196 if full_download else 48
            return left + right_fixed + download + account + self._nav_need(level)

        # 从最宽松到最紧凑；下载胶囊展开按最大 196px 预留，任务进行中也不挤导航。
        combos = (
            (True, True, True, 0),
            (True, True, False, 0),
            (True, False, False, 0),
            (True, False, False, 1),
            (False, False, False, 1),
            (False, False, False, 2),
        )
        chosen = combos[-1]
        for combo in combos:
            if width >= need(*combo):
                chosen = combo
                break
        brand, full_account, full_download, level = chosen

        self.brand_name.setVisible(brand)
        self.brand_tag.setVisible(brand)
        self._brand_gap.changeSize(18 if brand else 0, 0)
        gap_size = 2 if level < 2 else 0
        for gap in self._nav_gaps:
            gap.changeSize(gap_size, 0)
        for button in self.nav_buttons.values():
            button.set_density(level)
        self.account_chip.set_compact(not full_account)
        self.download_chip.set_compact(not full_download)
        self.titlebar.layout().invalidate()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        image = getattr(self, "_bg_image", None)
        if image is None:
            return
        config = self.config
        wallpaper.paint_background(
            self,
            image,
            str(getattr(config, "background_mode", "cover")),
            int(getattr(config, "background_opacity", 28)),
            QColor(colors()["bg"]),
            zoom=int(getattr(config, "background_zoom", 100) or 100),
            offset_x=int(getattr(config, "background_x", 50)),
            offset_y=int(getattr(config, "background_y", 50)),
            fast=bool(getattr(self, "_bg_preview_fast", False)),
        )

    def apply_background(self) -> None:
        """重新读取配置里的背景图并重绘；路径失效时自动退回纯色。"""
        path = str(getattr(self.config, "background_image", "") or "").strip()
        image = wallpaper.load_image(path) if path else None
        self._bg_image = image
        if path and image is None:
            self._bg_hint = "背景图无法读取，可能已被移动或删除"
        else:
            self._bg_hint = ""
        self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_titlebar_mode()
        if hasattr(self, "loading_overlay") and self.loading_overlay.isVisible():
            self.loading_overlay.setGeometry(self.rect())
        if hasattr(self, "drop_hint") and self.drop_hint.isVisible():
            self._position_drop_hint()
        if hasattr(self, "toast_widget") and self.toast_widget.isVisible():
            parent = self.toast_widget.parentWidget()
            if parent:
                self.toast_widget.move(
                    (parent.width() - self.toast_widget.width()) // 2,
                    parent.height() - self.toast_widget.height() - 58,
                )

    # ------------------------------------------------------------------
    # 拖拽导入

    @staticmethod
    def _archive_paths(mime) -> list[Path]:
        return local_transfer_paths(mime)

    @staticmethod
    def _is_addon_drop_target(widget) -> bool:
        """服务端插件列表自己处理拖入时，把事件让给它。"""
        node = widget
        while isinstance(node, QWidget):
            if node.property("dklAddonDrop"):
                return True
            node = node.parentWidget()
        return False

    def _position_drop_hint(self) -> None:
        self.drop_hint.move(
            (self.width() - self.drop_hint.width()) // 2,
            max(80, int(self.height() * 0.38)),
        )

    def _show_drop_hint(self) -> None:
        if not hasattr(self, "drop_hint"):
            return
        self._position_drop_hint()
        self.drop_hint.show()
        self.drop_hint.raise_()

    def _hide_drop_hint(self) -> None:
        if hasattr(self, "drop_hint"):
            self.drop_hint.hide()

    def eventFilter(self, obj, event) -> bool:
        try:
            etype = event.type()
        except (RuntimeError, AttributeError):
            return False
        if etype in (
            QEvent.DragEnter,
            QEvent.DragMove,
            QEvent.DragLeave,
            QEvent.Drop,
        ):
            if (
                isinstance(obj, QWidget)
                and isValid(obj)
                and obj.window() is self
                and isValid(self)
                and QApplication.activeModalWidget() is None
            ):
                if self._is_addon_drop_target(obj):
                    # 服务端插件列表有独立拖放区，交给控件自己处理。
                    self._hide_drop_hint()
                    return False
                if etype == QEvent.DragLeave:
                    self._hide_drop_hint()
                    return False
                try:
                    paths = self._archive_paths(event.mimeData())
                except RuntimeError:
                    return False
                if paths:
                    if etype == QEvent.Drop:
                        self._hide_drop_hint()
                        event.setDropAction(Qt.CopyAction)
                        event.accept()
                        self._handle_dropped_archives(paths)
                    else:
                        event.setDropAction(Qt.CopyAction)
                        event.accept()
                        self._show_drop_hint()
                    return True
        return False

    def _handle_dropped_archives(self, paths: list[Path]) -> None:
        if not paths:
            return
        if self.install_active or self.launch_active:
            self.toast("有任务正在进行，稍等一下喵", "info")
            return
        self.open_local_import(paths)

    def nativeEvent(self, eventType, message):
        if sys.platform == "win32" and eventType == b"windows_generic_MSG":
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == 0x0084 and not self.isMaximized():
                    hwnd = msg.hwnd
                    rect = wintypes.RECT()
                    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
                    border = max(5, int(6 * self.devicePixelRatioF()))
                    x = ctypes.c_short(msg.lParam & 0xFFFF).value
                    y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                    left = x < rect.left + border
                    right = x >= rect.right - border
                    top = y < rect.top + border
                    bottom = y >= rect.bottom - border
                    if top and left:
                        return True, 13
                    if top and right:
                        return True, 14
                    if bottom and left:
                        return True, 16
                    if bottom and right:
                        return True, 17
                    if left:
                        return True, 10
                    if right:
                        return True, 11
                    if top:
                        return True, 12
                    if bottom:
                        return True, 15
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    # ------------------------------------------------------------------
    # 启动器更新

    def _should_auto_check_updates(self) -> bool:
        if not self.config.update_auto_check:
            return False
        if "--no-update-check" in sys.argv or "--screenshot" in sys.argv:
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return False
        return bool(str(self.config.update_url or "").strip())

    def check_for_updates(self, manual: bool = False) -> None:
        if self._update_busy:
            if manual:
                self.toast("正在检查更新，稍等一下喵", "info")
            return
        url = str(self.config.update_url or DEFAULT_UPDATE_URL).strip()
        if not url:
            if manual:
                self.toast("请先在设置里填写更新源地址", "error")
            return
        self._update_busy = True
        self.update_state_text = "正在检查更新…"
        self.update_state_kind = "busy"
        self.refresh_update_state()
        if manual:
            self.set_status("正在检查启动器更新…", "busy")
        worker = UpdateCheckWorker(APP_VERSION, url, self)
        self._update_check_worker = worker
        worker.ready.connect(
            lambda release, error: self._update_check_ready(
                release, error, manual
            )
        )
        worker.start()

    def _update_check_ready(self, release, error: str, manual: bool) -> None:
        self._update_busy = False
        self._update_check_worker = None
        self.config.update_last_check = datetime.now().strftime("%Y-%m-%d %H:%M")
        self.config.save()
        if error:
            self.update_state_text = "检查更新失败"
            self.update_state_kind = "error"
            self.refresh_update_state()
            self.log(f"检查更新失败：{error}")
            if manual:
                self.set_status("检查更新失败", "error")
                NoticeDialog(
                    self,
                    "检查更新失败",
                    "暂时无法读取更新清单。下载站可能没有启动，或者更新源地址不可用。"
                    f"\n\n{error}\n更新源：{self.config.update_url}",
                    icon_name="warning",
                ).exec()
            return

        if release is None:
            self.last_update_release = None
            self.update_state_text = f"v{APP_VERSION} 已是最新版本"
            self.update_state_kind = "success"
            self.refresh_update_state()
            self.set_status(f"已是最新版本 v{APP_VERSION}", "success")
            self.log(f"检查更新：当前 v{APP_VERSION} 已是最新版本")
            if manual:
                self.toast("已经是最新版本啦喵", "success")
            return

        self.last_update_release = release
        self.update_state_text = f"发现新版本 v{release.version}"
        self.update_state_kind = "accent"
        self.refresh_update_state()
        self.set_status(f"发现新版本 v{release.version}", "success")
        self.log(
            f"检查更新：发现 v{release.version}（当前 v{APP_VERSION}）"
        )
        if not manual:
            skipped = str(self.config.update_skipped_version or "").strip()
            if release.version == skipped and not release.mandatory:
                self.log(f"已跳过 v{release.version}，等待用户手动检查")
                return
        self.open_update_dialog(release)

    def refresh_update_state(self) -> None:
        if hasattr(self, "settings_page"):
            self.settings_page.refresh_update_state()

    def open_update_dialog(self, release) -> None:
        if self._update_dialog is not None:
            try:
                self._update_dialog.raise_()
                self._update_dialog.activateWindow()
            except Exception:
                pass
            return
        dialog = UpdateDialog(self, release)
        self._update_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._update_dialog = None
            self.refresh_update_state()
            self.raise_()
            self.activateWindow()

    def apply_update(self, payload: str, version: str = "") -> bool:
        if self.install_active or self.launch_active:
            self.toast("还有任务正在进行，完成或取消后再更新", "info")
            return False
        if self.game_running:
            self.toast("游戏还在运行，先关掉游戏再更新", "info")
            return False
        if hasattr(self, "server_page"):
            running = self.server_page.running_server_names()
            if running:
                self.toast("服务端还在运行，先停止服务端再更新", "info")
                return False
        try:
            schedule_apply(
                Path(payload),
                APP_DIR,
                python_exe=restart_executable(),
                restart=True,
            )
        except Exception as exc:
            self.toast(f"无法安排更新：{exc}", "error")
            return False
        self.config.update_skipped_version = ""
        self.config.save()
        self.log(
            f"准备更新到 v{version or '新版本'}，启动器即将退出并自动替换代码"
        )
        self.update_state_text = f"正在更新到 v{version}"
        self.update_state_kind = "busy"
        self.set_status("正在应用更新，启动器即将重启…", "busy")
        self.refresh_update_state()
        # 更新器要等当前进程退出才会替换代码，这里不能再走“关闭到托盘”。
        self._force_quit = True
        QTimer.singleShot(250, self.close)
        return True

    def open_update_site(self) -> None:
        url = ""
        release = self.last_update_release
        if release is not None and getattr(release, "page_url", ""):
            url = str(release.page_url)
        else:
            url = self._site_url_from_update_url(
                str(self.config.update_url or DEFAULT_UPDATE_URL)
            )
        if not url:
            self.toast("这个更新源没有提供下载站地址", "info")
            return
        QDesktopServices.openUrl(QUrl(url))

    @staticmethod
    def _site_url_from_update_url(update_url: str) -> str:
        """更新源未提供 page_url 时，从清单地址推导站点根地址。

        不能只取 scheme + netloc：GitHub Pages 项目站部署在
        /darkitten-launcher/ 子路径下，丢掉路径会打开用户站根目录（404）。
        """
        parsed = urllib.parse.urlsplit(str(update_url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        path = parsed.path or "/"
        if not path.endswith("/"):
            path = path.rsplit("/", 1)[0] + "/"
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, path, "", "")
        )

    # ------------------------------------------------------------------
    # 后台运行 / 系统托盘

    def background_active(self) -> bool:
        return self._tray is not None

    def _setup_tray(self) -> None:
        if self._tray is not None:
            return
        if not bool(getattr(self.config, "background_enabled", True)):
            return
        app = QApplication.instance()
        if app is None or not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(icons.app_icon(), self)
        tray.setToolTip(f"{APP_NAME} v{APP_VERSION}")
        menu = QMenu(self)
        menu.addAction("显示主界面", self.show_from_tray)
        menu.addAction("下载中心", self._show_downloads_from_tray)
        menu.addSeparator()
        menu.addAction("退出启动器", self.quit_from_tray)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.messageClicked.connect(self.show_from_tray)
        self.download_center.task_finished.connect(self._on_tray_task_finished)
        tray.show()
        self._tray = tray
        self._tray_menu = menu
        # 隐藏到托盘后最后一个窗口关闭不能再触发退出。
        app.setQuitOnLastWindowClosed(False)

    def _teardown_tray(self) -> None:
        tray = self._tray
        menu = self._tray_menu
        self._tray = None
        self._tray_menu = None
        if tray is not None:
            try:
                self.download_center.task_finished.disconnect(
                    self._on_tray_task_finished
                )
            except (RuntimeError, TypeError):
                pass
            tray.hide()
            tray.setContextMenu(None)
            tray.deleteLater()
        if menu is not None:
            menu.deleteLater()
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(True)

    def apply_background_setting(self) -> None:
        if bool(getattr(self.config, "background_enabled", True)):
            self._setup_tray()
        else:
            self._teardown_tray()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_from_tray()

    def show_from_tray(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _show_downloads_from_tray(self) -> None:
        self.show_from_tray()
        self.open_download_tasks()

    def quit_from_tray(self) -> None:
        self._force_quit = True
        self.close()

    def _show_close_choice(self) -> None:
        dialog = CloseChoiceDialog(self)
        self._close_choice_dialog = dialog
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        dialog.finished.connect(
            lambda _result, current=dialog: self._on_close_choice(current)
        )
        dialog.open()

    def _on_close_choice(self, dialog: CloseChoiceDialog) -> None:
        if self._close_choice_dialog is dialog:
            self._close_choice_dialog = None
        choice = str(getattr(dialog, "choice", ""))
        if choice == CloseChoiceDialog.BACKGROUND:
            self.hide()
            self._show_tray_hint()
        elif choice == CloseChoiceDialog.EXIT:
            self._force_quit = True
            self.close()

    def _quit_application(self) -> None:
        if self._quit_requested:
            return
        self._quit_requested = True
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _on_tray_task_finished(self, task) -> None:
        if self._tray is None:
            return
        if self.isVisible() and not self.isMinimized():
            return
        success = str(getattr(task, "status", "")) == "success"
        title = "下载完成" if success else "下载结束"
        message = str(getattr(task, "message", "") or getattr(task, "title", ""))
        icon = (
            QSystemTrayIcon.Information
            if success
            else QSystemTrayIcon.Warning
        )
        self._tray.showMessage(title, message, icon, 4000)

    def _show_tray_hint(self) -> None:
        if self._tray is None:
            return
        self._tray.setToolTip(f"{APP_NAME} v{APP_VERSION} · 正在后台运行")
        if bool(getattr(self.config, "tray_hint_shown", False)):
            return
        self.config.tray_hint_shown = True
        self.config.save()
        self._tray.showMessage(
            APP_NAME,
            "启动器已最小化到系统托盘，下载和服务端会继续运行。右键托盘图标可以退出。",
            QSystemTrayIcon.Information,
            4200,
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        app = QApplication.instance()
        if app is not None and bool(app.property("dkl_force_quit")):
            # app.quit() 由重启/截图等程序化路径发起时，关闭事件是退出流程的
            # 一部分，不能再弹“关闭到托盘”的选择框把退出拦住。
            self._force_quit = True
        if self._force_quit:
            # 托盘菜单或更新器发起的退出，继续走下面的安全确认流程。
            if self._close_choice_dialog is not None:
                dialog = self._close_choice_dialog
                self._close_choice_dialog = None
                dialog.reject()
        elif self.background_active() and bool(
            getattr(self.config, "background_enabled", True)
        ):
            if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
                # 无界面 QA 沿用直接隐藏，不弹出需要人工选择的对话框。
                self.hide()
                event.ignore()
                self._show_tray_hint()
                return
            if self._close_choice_dialog is not None:
                self._close_choice_dialog.raise_()
                self._close_choice_dialog.activateWindow()
                event.ignore()
                return
            self._show_close_choice()
            event.ignore()
            return
        if hasattr(self, "loading_overlay"):
            self.loading_overlay.abort()
        if self.install_active and self.install_worker:
            dialog = ConfirmDialog(
                self,
                "安装仍在进行",
                "现在退出会中断下载，已经下载完成的文件会保留。确定要退出吗？",
                primary_text="退出",
                secondary_text="继续安装",
                icon_name="warning",
            )
            if not dialog.exec():
                self._force_quit = False
                event.ignore()
                return
            self.install_worker.cancel()
        if self.download_center.has_running():
            dialog = ConfirmDialog(
                self,
                "下载仍在进行",
                "现在退出会中断正在下载的文件，已经完成的部分会保留。确定要退出吗？",
                primary_text="退出",
                secondary_text="继续下载",
                icon_name="download",
                icon_color=colors()["orange"],
            )
            if not dialog.exec():
                self._force_quit = False
                event.ignore()
                return
            for task in self.download_center.active_tasks():
                self.download_center.cancel(task.id)
        migration = self._migration_dialog
        if migration is not None and migration.is_busy():
            dialog = ConfirmDialog(
                self,
                "迁移仍在进行",
                "现在退出会中断版本迁移，已经复制完成的文件会保留。确定要退出吗？",
                primary_text="退出",
                secondary_text="继续迁移",
                icon_name="warning",
            )
            if not dialog.exec():
                self._force_quit = False
                event.ignore()
                return
            migration.cancel_for_exit()
        if hasattr(self, "server_page"):
            running = self.server_page.running_server_names()
            if running:
                dialog = ConfirmDialog(
                    self,
                    "服务端仍在运行",
                    "以下服务端仍在运行，退出启动器会先尝试安全关闭它们：",
                    primary_text="停止并退出",
                    secondary_text="取消",
                    icon_name="server",
                    icon_color=colors()["red"],
                    details="、".join(running),
                )
                if not dialog.exec():
                    self._force_quit = False
                    event.ignore()
                    return
            self.server_page.shutdown()
        if hasattr(self, "room_page"):
            self.room_page.shutdown()
        if not self.isMaximized():
            self.config.window_width = self.width()
            self.config.window_height = self.height()
        self.config.save()
        for session in self.game_sessions.values():
            if session.log_file is not None:
                try:
                    session.log_file.close()
                except Exception:
                    pass
                session.log_file = None
        if self._force_quit:
            self._teardown_tray()
            lan_cache.stop()
            # 窗口可能本来就隐藏着，不能依赖“最后一个窗口关闭”来结束进程。
            QTimer.singleShot(0, self._quit_application)
        event.accept()

    # ------------------------------------------------------------------
    # 导航 / 日志

    def switch_page(self, name: str) -> None:
        index = PAGE_INDEX.get(name, 0)
        self.stack.setCurrentIndex(index)
        self._update_nav(name)
        page = self.stack.widget(index)
        if hasattr(page, "on_show"):
            page.on_show()

    def open_skin_for_account(self, account: Account) -> None:
        """从账号管理跳到皮肤页，并预先选中要设置的账户。"""
        self.skin_page.set_target_account(account)
        self.switch_page("skin")

    def log(self, text: str) -> None:
        if not text:
            return
        self.log_panel.append(text)

    def toggle_log(self) -> None:
        if self.log_panel.isVisible() and self.log_panel.maximumHeight() > 0:
            self.log_panel.close_panel()
            self.log_btn.setText("运行日志")
        else:
            self.log_panel.open_panel()
            self.log_btn.setText("收起日志")

    def toast(self, text: str, kind: str = "info") -> None:
        if hasattr(self, "toast_widget"):
            self.toast_widget.show_message(text, kind)

    def set_status(self, text: str, kind: str = "idle") -> None:
        # 导入期间底栏由导入任务独占，避免更新检查等后台状态覆盖导入文案，
        # 却留下仍可点击的“取消导入”按钮。
        if self._active_import_task() is not None:
            return
        self._set_status_now(text, kind)

    def _set_status_now(self, text: str, kind: str = "idle") -> None:
        palette = {
            "idle": colors()["muted"],
            "busy": colors()["accent"],
            "success": colors()["green"],
            "error": colors()["red"],
        }
        color = palette.get(kind, palette["idle"])
        key = (kind, color)
        if key != self._status_style_key:
            self._status_style_key = key
            self.status_dot.setStyleSheet(f"color: {color}; font-size: 9px;")
        self.status_text.setText(text)
        if self._tray is not None:
            tip = f"{APP_NAME} v{APP_VERSION}\n{text}"
            if tip != self._tray_tip:
                self._tray_tip = tip
                self._tray.setToolTip(tip)

    def open_path(self, path: Path | str) -> None:
        try:
            p = Path(path)
            if p.suffix == "":
                p.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        except Exception as exc:
            self.toast(f"无法打开路径：{exc}", "error")

    def open_game_dir(self) -> None:
        try:
            self.config.game_path.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.toast(f"无法创建游戏目录：{exc}", "error")
            return
        self.open_path(self.config.game_path)

    # ------------------------------------------------------------------
    # 版本 / Java

    def refresh_versions(self) -> None:
        self.versions = scan_versions(self.config.game_path)
        # 版本目录被重命名后，把还能认出来的自定义名称、内存等设置迁移过去。
        if self.config.migrate_version_keys({item.id for item in self.versions}):
            self.config.save()
        self._repair_loader_bindings()
        games = list_game_versions(self.versions)
        ids = {v.id for v in games}
        if self.selected_version not in ids:
            if self.config.last_version in ids:
                self.selected_version = self.config.last_version
            elif games:
                self.selected_version = games[0].id
            else:
                self.selected_version = ""
        self.versions_changed.emit()
        self.selection_changed.emit(self.selected_version)
        self._update_status_version()

    # ------------------------------------------------------------------
    # 加载器 / 游戏版本绑定

    def loader_profiles(self):
        return list_loader_profiles(self.versions)

    def game_version_summaries(self):
        return list_game_versions(self.versions)

    def version_display(self, version_id: str) -> str:
        """自定义名称优先，没设置过就退回内部版本 ID。"""
        version_id = str(version_id or "")
        if not version_id:
            return ""
        return self.config.version_name(version_id) or version_id

    def version_label(self, summary) -> str:
        """下拉框统一标签：自定义名称 + 实际生效的加载器（含配置里的绑定）。"""
        display = self.version_display(summary.id)
        profile = self.loader_profile_for(summary.id)
        kind = ""
        if profile:
            kind = profile.loader or ""
        else:
            kind = summary.loader or summary.type_name or ""
        label = f"{display} · {kind}" if kind else display
        if display != summary.id:
            label += f"（{summary.id}）"
        if summary.error:
            label += "（文件异常）"
        return label

    def loader_profile_for(self, version_id: str):
        """返回游戏版本当前绑定的纯加载器配置；无效时返回 None。"""
        summary = next((v for v in self.versions if v.id == version_id), None)
        if not summary or summary.is_loader_profile or summary.loader:
            return None
        profile_id = self.config.loader_for(version_id)
        if not profile_id:
            return None
        profile = next(
            (
                v
                for v in self.versions
                if v.id == profile_id and v.is_loader_profile
            ),
            None,
        )
        if not profile or profile.base_id != summary.base_id:
            return None
        return profile

    def compatible_loader_profiles(self, version_id: str):
        summary = next((v for v in self.versions if v.id == version_id), None)
        if not summary or summary.is_loader_profile or summary.loader:
            return []
        return [
            profile
            for profile in self.loader_profiles()
            if profile.base_id == summary.base_id
        ]

    def compatible_game_versions(self, loader_id: str):
        profile = next(
            (v for v in self.versions if v.id == loader_id),
            None,
        )
        if not profile or not profile.is_loader_profile:
            return []
        return [
            game
            for game in self.game_version_summaries()
            if not game.loader and game.base_id == profile.base_id
        ]

    def bind_loader(self, version_id: str, loader_id: str) -> None:
        self.config.bind_loader(version_id, loader_id)
        self.config.save()
        self.versions_changed.emit()
        self.selection_changed.emit(self.selected_version)
        self._update_status_version()

    def launch_profile(self, version_id: str) -> tuple[str, str]:
        """返回（启动配置 ID，游戏实例 ID）。"""
        summary = next((v for v in self.versions if v.id == version_id), None)
        if not summary:
            return version_id, version_id
        if summary.is_loader_profile:
            return summary.id, summary.base_id or summary.id
        profile = self.loader_profile_for(version_id)
        if profile:
            return profile.id, version_id
        return version_id, version_id

    def _launch_mode_note(self, profile_id: str, instance_id: str) -> str:
        summary = next(
            (v for v in self.versions if v.id == instance_id), None
        )
        if profile_id and profile_id != instance_id:
            return f" · 加载器 {profile_id}"
        if summary and summary.loader:
            return f" · {summary.loader}"
        return " · 原版"

    # ------------------------------------------------------------------
    # 多游戏会话

    def game_session(self, key: str) -> GameSession | None:
        return self.game_sessions.get(str(key or ""))

    def session_process(self, key: str) -> GameProcess | None:
        session = self.game_session(key)
        return session.process if session else None

    def find_game_session(self, version_id: str) -> GameSession | None:
        """按显示版本、启动配置或实例 ID 查找正在运行的游戏。"""
        target = str(version_id or "")
        if not target:
            return None
        for session in self.game_sessions.values():
            if target in (
                session.version,
                session.profile_id,
                session.instance_id,
            ):
                return session
        return None

    def _latest_session(self) -> GameSession | None:
        latest: GameSession | None = None
        for session in self.game_sessions.values():
            # 尚未拿到 PID 时 started_at 都是 0，按插入顺序让后启动的优先。
            if latest is None or session.started_at >= latest.started_at:
                latest = session
        return latest

    def _sync_game_state(self) -> None:
        self.game_running = bool(self.game_sessions)
        latest = self._latest_session()
        if latest is not None:
            self.game_process = latest.process
            self._running_version = latest.version
            self._running_profile_id = latest.profile_id
            self._game_started_at = latest.started_at
        else:
            self.game_process = None
            self._running_version = ""
            self._running_profile_id = ""
            self._game_started_at = 0.0
        self._launch_closing = any(
            item.closing for item in self.game_sessions.values()
        )

    def _repair_loader_bindings(self) -> None:
        profiles = {
            item.id: item
            for item in self.versions
            if item.is_loader_profile
        }
        games = [
            item
            for item in self.versions
            if not item.is_loader_profile
        ]
        game_ids = {item.id for item in games}
        valid: dict[str, str] = {}
        changed = False
        for game in games:
            if game.loader:
                continue
            profile = profiles.get(self.config.loader_for(game.id))
            if profile and profile.base_id == game.base_id:
                valid[game.id] = profile.id

        # 旧版本里用户是直接选中加载器版本启动的。升级后把这类选择迁移到
        # 它继承的原版游戏版本上，避免打开首页时选中项凭空消失。
        last = next(
            (item for item in self.versions if item.id == self.config.last_version),
            None,
        )
        if last and last.is_loader_profile and last.base_id in game_ids:
            valid[last.base_id] = last.id
            self.config.last_version = last.base_id
            changed = True

        # 只有一个加载器候选时，升级后首次运行给它的基础版本补上绑定；
        # 其他同基础版本仍保持原版，等用户在加载器页面明确勾选。
        # 迁移完成后不再自动绑定，避免用户手动选择原版后被改回去。
        if not self.config.loaders_migrated:
            for game in games:
                if game.loader or game.id in valid:
                    continue
                candidates = [
                    item
                    for item in profiles.values()
                    if item.base_id == game.base_id
                ]
                if len(candidates) == 1 and game.id == candidates[0].base_id:
                    valid[game.id] = candidates[0].id

        # 旧绑定指向已删除或已不兼容的版本时一并清理。
        self.config.version_loaders = {
            key: value
            for key, value in self.config.version_loaders.items()
            if key in game_ids
        }
        if self.config.version_loaders != valid:
            self.config.version_loaders = valid
            changed = True
        if not self.config.loaders_migrated:
            self.config.loaders_migrated = True
            changed = True
        if changed:
            self.config.save()

    def _update_status_version(self) -> None:
        if hasattr(self, "mc_label"):
            version_id = self.selected_version
            text = (
                f"MC: {self.version_display(version_id)}" if version_id else "MC: —"
            )
            self.mc_label.setText(text)
            self.mc_label.setToolTip(version_id)
        self._update_java_label()

    def ensure_java_detected(self, force: bool = False) -> None:
        if self._java_busy:
            return
        if self.java_installs and not force:
            return
        self._java_busy = True
        worker = JavaDetectWorker(self.config.java_path)
        self._java_worker = worker
        worker.ready.connect(self._java_ready)
        worker.start()

    def _java_ready(self, installs) -> None:
        self._java_busy = False
        self.java_installs = list(installs or [])
        self.java_installs_changed.emit(self.java_installs)
        self._update_java_label()

    def _update_java_label(self) -> None:
        if not hasattr(self, "java_label"):
            return
        required = 0
        profile_id, _instance_id = self.launch_profile(self.selected_version)
        summary = next(
            (v for v in self.versions if v.id == profile_id), None
        )
        if summary:
            required = summary.java_major
        chosen = pick_java(self.java_installs, required, self.config.java_path)
        if chosen:
            self.java_label.setText(f"Java {chosen.major or '?'}")
            self.java_label.setToolTip(chosen.path)
        else:
            self.java_label.setText("Java 未检测")
            self.java_label.setToolTip("")

    def current_account(self) -> Account:
        return primary_account(self.config)

    def apply_littleskin_account(self, account, make_primary: bool = True) -> None:
        """加入或更新一个 LittleSkin 角色；登录时顺便设为主账号。"""
        from ..littleskin import load_account, save_account

        profile = load_account(self.config)
        same_account = str(getattr(account, "uuid", "") or "") == str(
            getattr(profile, "uuid", "") or ""
        )
        if make_primary or same_account or not profile.is_logged_in:
            for field in ("username", "name", "uuid", "access_token", "client_token"):
                value = str(getattr(account, field, "") or "")
                if value:
                    setattr(profile, field, value)
            for field in ("variant", "skin_url"):
                value = str(getattr(account, field, "") or "")
                if value:
                    setattr(profile, field, value)
            last_sync = float(getattr(account, "last_sync", 0) or 0)
            if last_sync:
                profile.last_sync = last_sync
            profiles = getattr(account, "profiles", None)
            if isinstance(profiles, list) and profiles:
                profile.profiles = profiles
            save_account(self.config, profile)

        if isinstance(account, Account):
            target = account
        elif str(getattr(account, "name", "") or "").strip():
            target = Account.from_littleskin(account)
        else:
            target = Account.from_littleskin(profile)
        if not target.name:
            return
        upsert_account(self.config, target, make_primary=make_primary)
        self.config.save()
        self.account_changed.emit()

    def display_name(self) -> str:
        return self.current_account().display_name

    def _update_account(self) -> None:
        account = self.current_account()
        dev_mode = bool(self.config.developer_unlocked)
        set_developer_mode(dev_mode)
        if hasattr(self, "account_chip"):
            self.account_chip.set_account(
                account.display_name,
                "正版" if account.is_msa else ("LittleSkin" if account.is_littleskin else "离线"),
                account.is_online,
            )
            self.account_chip.set_developer(dev_mode)
            self.account_chip.avatar.refresh()
        if hasattr(self, "feedback_btn"):
            self.feedback_btn.setToolTip(
                "开发者反馈表 · 提交反馈 / 查看反馈"
                if dev_mode
                else "Bug 反馈 / 改进建议"
            )
        if hasattr(self, "home_page"):
            self.home_page._refresh_status()
        if hasattr(self, "settings_page"):
            self.settings_page.refresh_account()
            if hasattr(self.settings_page, "refresh_developer_state"):
                self.settings_page.refresh_developer_state()

    # ------------------------------------------------------------------
    # 安装

    def begin_install(
        self,
        version_id: str,
        version_url: str = "",
        verify: bool = False,
        success_callback=None,
    ) -> None:
        if self.install_active:
            self.toast("已有安装任务正在进行", "info")
            return
        if self.launch_active:
            self.toast("游戏正在启动，请稍候", "info")
            return
        if not version_id:
            self.toast("请先选择一个版本", "error")
            return

        worker = InstallWorker(
            self.config.game_path,
            version_id,
            version_url=version_url,
            source=self.config.download_source,
            verify=verify,
            threads=self.config.download_threads,
        )
        self.install_worker = worker
        self.install_active = True
        self._install_cancelling = False
        self._install_version = version_id
        self._install_success_callback = success_callback
        worker.progress.connect(self.install_progress.emit)
        worker.progress.connect(self._on_install_progress)
        worker.log_line.connect(self._on_task_log)
        worker.finished.connect(self._on_install_finished)
        self._install_last_percent = 0
        self._install_last_message = ""
        self.install_started.emit(version_id)
        if self._active_import_task() is None:
            self.set_status(f"正在安装 {version_id}…", "busy")
            self.progress_bar.setValue(0)
            self.progress_bar.setVisible(True)
            self.speed_label.setText("")
            self.speed_label.setVisible(True)
            self._update_action_button()
        else:
            self._sync_import_status()
        self.speed_timer.start()
        self.log(f"开始安装 {version_id}（{self.config.download_source}）")
        self._install_task = self.download_center.start_worker(
            worker,
            title=f"安装游戏版本 · {version_id}",
            content_type="version-install",
            target=self.config.version_game_path(version_id),
            source=self.config.download_source,
            metadata={"version_id": version_id},
            cancel_cb=self.cancel_install,
            forward_log=False,
        )

    def _on_install_progress(self, percent: int, message: str) -> None:
        self._install_last_percent = int(percent)
        self._install_last_message = str(message)
        if self._active_import_task() is not None:
            # 导入优先占用底栏，安装进度只记录，等导入结束后再恢复显示。
            return
        self.progress_bar.setValue(percent)
        self.set_status(f"{self._install_version} · {message}", "busy")

    def _on_task_log(self, line: str) -> None:
        self.log(line)
        self.task_log.emit(line)

    def _tick_speed(self) -> None:
        worker = self.install_worker
        if worker and worker.installer:
            self.speed_label.setText(worker.installer.speed_text)

    def _on_install_finished(self, success: bool, message: str) -> None:
        version_id = self._install_version
        was_cancelling = self._install_cancelling
        cancelled = (not success) and (
            was_cancelling or "取消" in str(message)
        )
        import_active = self._active_import_task() is not None
        self.install_active = False
        self._install_cancelling = False
        if import_active:
            # 导入仍在进行，底栏继续显示导入任务，不让安装结果覆盖。
            self._sync_import_status()
        else:
            self.speed_timer.stop()
            self.speed_label.setText("")
            self.speed_label.setVisible(False)
            self.progress_bar.setVisible(False)
            self.progress_bar.setValue(100 if success else 0)
        if success:
            if not import_active:
                self.set_status(f"{version_id} 安装完成", "success")
            self.log(f"{version_id} 安装完成")
            self.toast(f"{version_id} 已准备就绪", "success")
        elif cancelled:
            if not import_active:
                self.set_status(f"已取消安装 {version_id}", "idle")
            self.log(f"已取消安装 {version_id}")
            self.toast("安装已取消，临时下载文件已清理", "info")
        else:
            if not import_active:
                self.set_status(f"安装失败：{message}", "error")
            self.log(f"安装失败：{message}")
            self.toast(f"安装失败：{message}", "error")

        self.refresh_versions()
        self._update_action_button()
        self.install_finished.emit(success, message, version_id)
        callback = self._install_success_callback
        self._install_success_callback = None
        if success and callback:
            QTimer.singleShot(150, callback)

    def cancel_install(self) -> None:
        if not self.install_active or not self.install_worker:
            return
        if self._install_cancelling:
            return
        self._install_cancelling = True
        self.install_worker.cancel()
        self.set_status("正在取消安装…", "busy")
        self.log("正在取消安装…")
        self.action_cancel_btn.setText("正在取消…")
        self.action_cancel_btn.setEnabled(False)

    def _active_import_task(self):
        if not hasattr(self, "download_center"):
            return None
        for task in reversed(self.download_center.active_tasks()):
            if task.content_type in IMPORT_TYPES:
                return task
        return None

    def _on_task_progress(self, task_id: int, _percent: int, _message: str) -> None:
        task = self.download_center.task(task_id)
        if task is not None and task.content_type in IMPORT_TYPES:
            self._sync_import_status()

    def _sync_import_status(self) -> None:
        task = self._active_import_task()
        if task is not None:
            self._import_status_active = True
            label = task.target.name or task.title
            prefix = {
                "modpack": "导入整合包",
                "version-import": "导入版本",
                "local-import": "导入内容",
            }.get(task.content_type, "导入")
            message = str(task.message or "").strip()
            if not message or message == "准备下载…":
                message = "准备导入…"
            self._set_status_now(f"{prefix} {label} · {message}", "busy")
            self.progress_bar.setValue(task.progress)
            self.progress_bar.setVisible(True)
            self.speed_label.setText("")
            self.speed_label.setVisible(False)
            pending = message.startswith("正在取消")
            self.action_cancel_btn.setText("正在取消…" if pending else "取消导入")
            self.action_cancel_btn.setEnabled(not pending)
            self.action_cancel_btn.setVisible(True)
            return
        if not self._import_status_active:
            return
        self._import_status_active = False
        self.progress_bar.setVisible(False)
        self.speed_label.setText("")
        self.speed_label.setVisible(False)
        self.action_cancel_btn.setVisible(False)
        if self.install_active:
            self._restore_install_status()
        else:
            self.speed_timer.stop()

    def _restore_install_status(self) -> None:
        if not self.install_active:
            return
        if self._install_last_message:
            self.set_status(
                f"{self._install_version} · {self._install_last_message}", "busy"
            )
        else:
            self.set_status(f"正在安装 {self._install_version}…", "busy")
        self.progress_bar.setValue(self._install_last_percent)
        self.progress_bar.setVisible(True)
        self.speed_label.setVisible(True)
        self.speed_timer.start()
        self._update_action_button()

    def _update_action_button(self) -> None:
        if not hasattr(self, "action_cancel_btn"):
            return
        self.action_cancel_btn.setEnabled(True)
        import_task = self._active_import_task()
        if import_task is not None:
            pending = str(import_task.message or "").startswith("正在取消")
            self.action_cancel_btn.setText("正在取消…" if pending else "取消导入")
            self.action_cancel_btn.setEnabled(not pending)
            self.action_cancel_btn.setVisible(True)
            return
        if self.install_active:
            self.action_cancel_btn.setText(
                "正在取消…" if self._install_cancelling else "取消安装"
            )
            self.action_cancel_btn.setEnabled(not self._install_cancelling)
            self.action_cancel_btn.setVisible(True)
        elif self.launch_active:
            self.action_cancel_btn.setText(
                "正在取消…" if self._launch_cancel_requested else "取消启动"
            )
            self.action_cancel_btn.setEnabled(not self._launch_cancel_requested)
            self.action_cancel_btn.setVisible(True)
        elif self.game_sessions:
            closing = any(
                item.closing for item in self.game_sessions.values()
            )
            if closing:
                text = "正在关闭…"
            elif len(self.game_sessions) > 1:
                text = f"关闭全部游戏（{len(self.game_sessions)}）"
            else:
                text = "关闭游戏"
            self.action_cancel_btn.setText(text)
            self.action_cancel_btn.setEnabled(not closing)
            self.action_cancel_btn.setVisible(True)
        else:
            self.action_cancel_btn.setVisible(False)

    def cancel_current_action(self) -> None:
        import_task = self._active_import_task()
        if import_task is not None:
            self.download_center.cancel(import_task.id)
            self.action_cancel_btn.setText("正在取消…")
            self.action_cancel_btn.setEnabled(False)
            return
        if self.install_active:
            self.cancel_install()
        elif self.launch_active:
            self.cancel_launch()
        elif self.game_sessions:
            self.close_game()

    def complete_selected(self) -> None:
        if not self.selected_version:
            self.toast("请先选择一个版本", "info")
            return
        profile_id, _instance_id = self.launch_profile(self.selected_version)
        try:
            resolved = resolve_version(self.config.game_path, profile_id)
            missing = check_installation(self.config.game_path, resolved, check_assets=False)
        except Exception as exc:
            self.toast(f"无法读取版本：{exc}", "error")
            return
        if not missing:
            self.toast("当前版本文件已完整", "success")
            return
        self.begin_install(profile_id, verify=True)
        self.log_panel.open_panel()
        self.log_btn.setText("收起日志")

    def begin_prefetch(self, version_id: str = "") -> None:
        """把缺失的版本文件加入后台预下载，空闲时才占用带宽。"""
        version_id = version_id or self.selected_version
        if not version_id:
            self.toast("请先选择一个版本", "info")
            return
        if self.install_active:
            self.toast("已有安装任务正在进行，请稍候", "info")
            return
        if self.launch_active:
            self.toast("游戏正在启动，请稍候", "info")
            return
        if self.game_sessions:
            self.toast("游戏正在运行，退出后再预下载", "info")
            return
        profile_id, _instance_id = self.launch_profile(version_id)
        try:
            resolve_version(self.config.game_path, profile_id)
        except Exception as exc:
            self.toast(f"无法读取版本：{exc}", "error")
            return

        def make_worker() -> InstallWorker:
            return InstallWorker(
                self.config.game_path,
                profile_id,
                source=self.config.download_source,
                verify=True,
                threads=self.config.download_threads,
            )

        worker = make_worker()
        self.download_center.start_worker(
            worker,
            title=f"后台预下载 · {version_id}",
            content_type="version-prefetch",
            target=self.config.version_game_path(version_id),
            source=self.config.download_source,
            metadata={"version_id": version_id},
            cancel_cb=worker.cancel,
            restart=make_worker,
            background=True,
        )
        self.log(f"已加入后台预下载：{version_id}（前台任务优先）")
        self.toast(
            "已加入后台预下载，前台下载或安装结束后空闲时开始", "info"
        )

    def open_version_settings(self, version_id: str = "") -> None:
        version_id = version_id or self.selected_version
        if not version_id:
            self.toast("先选一个游戏版本，再打开版本设置", "info")
            return
        from .version_settings_dialog import VersionSettingsDialog

        VersionSettingsDialog(self, version_id).exec()
        self.refresh_versions()

    def open_world_manager(self, version_id: str = "") -> None:
        version_id = version_id or self.selected_version
        if not version_id:
            self.toast("先选一个游戏版本，再查看存档与服务器", "info")
            return
        from .world_manager_dialog import WorldManagerDialog

        WorldManagerDialog(self, version_id).exec()
        self.refresh_versions()

    def open_optimize_dialog(self, version_id: str = "") -> None:
        version_id = version_id or self.selected_version
        if not version_id:
            self.toast("先选一个游戏版本，再进行优化", "info")
            return
        from .optimize_dialog import OptimizeDialog

        OptimizeDialog(self, version_id).exec()
        if hasattr(self, "mods_page"):
            self.mods_page.refresh_mods()

    def open_loader_dialog(self) -> None:
        if self.install_active:
            self.toast("已有安装任务正在进行，请稍候", "info")
            return
        from .loader_dialog import LoaderDialog

        self.ensure_java_detected()
        LoaderDialog(self).exec()

    def open_mod_download(self) -> None:
        from .mod_dialog import ModBrowserDialog

        ModBrowserDialog(self).exec()
        self._refresh_download_chip()

    def open_mod_info(self, info) -> None:
        """从已安装列表打开内容介绍；有项目 ID 就复用下载页的详情视图。"""
        from .mod_dialog import ModBrowserDialog

        project_id = str(getattr(info, "project_id", "") or "")
        if not project_id:
            from .dialogs import NoticeDialog

            name = str(getattr(info, "name", "") or "Mod 介绍")
            intro = str(getattr(info, "intro", "") or "").strip()
            description = str(getattr(info, "description", "") or "").strip()
            parts = [intro]
            if description and description != intro:
                parts.append("原版简介：\n" + description)
            if not any(parts):
                parts.append("这个文件没有保存介绍信息。")
            NoticeDialog(self, name, "\n\n".join(parts), icon_name="cube").exec()
            return
        hit = {
            "project_id": project_id,
            "title": str(getattr(info, "name", "") or ""),
            "slug": "",
            "description": str(getattr(info, "description", "") or ""),
            "project_url": str(getattr(info, "project_url", "") or ""),
            "source": str(getattr(info, "source", "") or "modrinth"),
            "source_label": str(getattr(info, "source_label", "") or ""),
            "content_type": "mod",
            "categories": [],
            "downloads": 0,
            "icon_url": "",
        }
        ModBrowserDialog(self, hit).exec()
        self._refresh_download_chip()

    def open_mod_learn(self) -> None:
        from .learn_dialog import LearnDialog

        LearnDialog(self).exec()

    def _refresh_download_chip(self) -> None:
        if hasattr(self, "download_chip"):
            self.download_chip.sync(self.download_center)

    def _on_download_task_finished(self, task) -> None:
        filename = str(getattr(task, "filename", "") or task.title)
        content_type = str(getattr(task, "content_type", ""))
        status = str(getattr(task, "status", ""))
        import_types = ("modpack", "version-import", "local-import")
        if content_type == "version-install":
            # 安装流程自己的 _on_install_finished 已经负责提示、刷新和回调，
            # 这里只让任务留在下载中心，避免重复弹出提示。
            return
        if content_type == "version-prefetch":
            version_id = str(
                getattr(task, "metadata", {}).get("version_id")
                or getattr(task, "title", "")
            )
            if status == "success":
                self.refresh_versions()
                self.log(f"后台预下载完成：{version_id}")
                self.toast(f"后台预下载完成：{version_id}", "success")
            elif status == "cancelled":
                self.log(f"后台预下载已取消：{version_id}")
            else:
                message = str(
                    getattr(task, "error", "") or getattr(task, "message", "")
                )
                self.toast(f"后台预下载失败：{message}", "error")
            return
        if content_type == "loader-install":
            if bool(getattr(task, "metadata", {}).get("ui_handled")):
                return
            meta = getattr(task, "metadata", {}) or {}
            version_id = str(
                getattr(task, "filename", "")
                or meta.get("loader_version", "")
            )
            base_id = str(meta.get("base_id", ""))
            if status == "success":
                self.refresh_versions()
                profile = next(
                    (v for v in self.versions if v.id == version_id), None
                )
                if profile and profile.is_loader_profile and base_id:
                    self.config.bind_loader(base_id, version_id)
                    self.config.last_version = base_id
                    self.config.save()
                    self.select_version(base_id)
                self.set_status(f"加载器安装完成：{version_id}", "success")
                self.toast(f"{version_id} 加载器已安装", "success")
            elif status == "cancelled":
                self.set_status("加载器安装已取消", "idle")
                self.toast("加载器安装已取消", "info")
            else:
                message = str(
                    getattr(task, "error", "") or getattr(task, "message", "")
                )
                self.set_status(f"加载器安装失败：{message}", "error")
                self.toast(f"加载器安装失败：{message}", "error")
            return
        if content_type == "server-install":
            if bool(getattr(task, "metadata", {}).get("ui_handled")):
                return
            meta = getattr(task, "metadata", {}) or {}
            name = str(meta.get("name", "") or "服务端")
            folder = str(meta.get("folder", ""))
            if status == "success":
                if hasattr(self, "server_page"):
                    self.server_page.refresh_servers(folder)
                self.set_status(f"服务端安装完成：{name}", "success")
                self.toast(f"{name} 服务端已就绪", "success")
            elif status == "cancelled":
                self.set_status("服务端安装已取消", "idle")
                self.toast("服务端安装已取消", "info")
            else:
                message = str(
                    getattr(task, "error", "") or getattr(task, "message", "")
                )
                self.set_status(f"服务端安装失败：{message}", "error")
                self.toast(f"服务端安装失败：{message}", "error")
            return
        if status == "success":
            if content_type in ("mod", "local-import") and hasattr(self, "mods_page"):
                self.mods_page.refresh_mods()
            if content_type in ("modpack", "version-import"):
                self.refresh_versions()
                if getattr(task, "filename", ""):
                    self.select_version(str(task.filename))
            if content_type == "pack-fetch":
                self.set_status("压缩包下载完成", "success")
                self.toast("压缩包下载完成，可在下载任务中点击导入", "success")
            elif content_type == "modpack":
                self.set_status(f"整合包导入完成：{filename}", "success")
                self.log(f"整合包导入完成：{filename}")
                self.toast(f"整合包导入完成：{filename}", "success")
            elif content_type == "version-import":
                self.set_status(f"版本导入完成：{filename}", "success")
                self.log(f"版本导入完成：{filename}")
                self.toast(f"版本导入完成：{filename}", "success")
            elif content_type == "local-import":
                self.set_status("本地内容导入完成", "success")
                self.toast("本地内容已经放进对应文件夹", "success")
            elif content_type == "mod":
                self.set_status(f"下载完成：{filename}", "success")
                self.toast(f"已下载 {filename}", "success")
            else:
                self.set_status(f"任务完成：{filename}", "success")
                self.toast(f"已完成 {filename}", "success")
        elif status == "cancelled":
            self.set_status("任务已取消", "idle")
            self.toast("任务已取消，临时文件已清理", "info")
        else:
            message = str(getattr(task, "error", "") or getattr(task, "message", ""))
            label = "导入" if content_type in import_types else "下载"
            self.set_status(f"{label}失败：{message}", "error")
            self.toast(f"{label}失败：{message}", "error")

    def open_download_tasks(self) -> None:
        if self._download_tasks_dialog is not None:
            self._download_tasks_dialog.refresh()
            self._download_tasks_dialog.raise_()
            self._download_tasks_dialog.activateWindow()
            return
        dialog = DownloadTasksDialog(self)
        self._download_tasks_dialog = dialog
        dialog.finished.connect(self._on_download_tasks_closed)
        dialog.show()

    def _on_download_tasks_closed(self, _result: int = 0) -> None:
        dialog = self._download_tasks_dialog
        self._download_tasks_dialog = None
        if dialog is not None:
            dialog.deleteLater()

    def open_migration_dialog(self, source_id: str = "") -> None:
        if self.install_active or self.launch_active:
            self.toast("有安装或启动任务正在进行，请稍候", "info")
            return
        if self.game_running:
            self.toast("游戏正在运行，先关掉游戏再迁移更安全", "info")
            return
        existing = self._migration_dialog
        if existing is not None:
            if existing.is_busy():
                existing.reveal()
                self.toast("迁移仍在后台进行，已切回迁移窗口", "info")
                return
            self._migration_dialog = None
            existing.deleteLater()
        from .migration_dialog import MigrationDialog

        self.ensure_java_detected()
        dialog = MigrationDialog(self, source_id or self.selected_version)
        self._migration_dialog = dialog
        dialog.finished.connect(
            lambda _result=0, d=dialog: self._on_migration_dialog_closed(d)
        )
        dialog.exec()

    def _on_migration_dialog_closed(self, dialog) -> None:
        if dialog is not self._migration_dialog:
            return
        # 转入后台时 finished 也会触发，但迁移还在跑，窗口要留着。
        if dialog.is_busy():
            return
        self._migration_dialog = None
        dialog.deleteLater()

    def open_social_dialog(self) -> None:
        from .social_dialog import SocialDialog

        dialog = SocialDialog(self)
        dialog.join_requested.connect(self.join_friend_room)
        dialog.exec()

    def open_pet_dialog(self) -> None:
        from .pet_dialog import PetDialog

        PetDialog(self).exec()

    def open_mod_agent_dialog(self) -> None:
        from .mod_agent_dialog import ModAgentDialog

        ModAgentDialog(self).exec()

    # ------------------------------------------------------------------
    # OC：右键菜单、审判战与对话

    def open_oc_menu(self, global_pos=None) -> None:
        from .. import companion as companion_mod
        from .. import judgement, oc

        state = judgement.load_state()
        reward = judgement.active_persona(state)
        menu = QMenu(self)
        title = menu.addAction("LFELKEEA")
        title.setEnabled(False)
        if reward:
            status = menu.addAction(judgement.REWARDS[reward]["name"])
            status.setEnabled(False)
        # 好感度在这里也给一行，不用打开对话窗才看得到。
        affinity = max(0, min(oc.MAX_AFFINITY, int(oc.load_memory().get("affinity") or 0)))
        affinity_action = menu.addAction(f"好感度：{affinity} / {oc.MAX_AFFINITY}")
        affinity_action.setEnabled(False)
        menu.addSeparator()
        battle = menu.addAction("进入审判战")
        battle.triggered.connect(self.open_judgement_dialog)
        chat = menu.addAction("和她说话")
        chat.setEnabled(judgement.has_any(state))
        chat.triggered.connect(self.open_oc_chat)
        if not judgement.has_any(state):
            chat.setToolTip("先在困难模式的审判战里带回一件信物")
        menu.addSeparator()
        # 好感度没到 MIN_AFFINITY 且没开开发者模式时，菜单里不出现下载
        # 入口；开发者模式下保留，方便调试。
        if companion_mod.unlocked(affinity, bool(self.config.developer_unlocked)):
            companion = menu.addAction("下载伴侣模组")
            companion.setToolTip("把 LFELKEEA 装进 1.21.11 的 Fabric 版本")
            companion.triggered.connect(self.open_companion_dialog)
            menu.addSeparator()
        config = menu.addAction("AI 接口设置")
        config.triggered.connect(self.open_oc_config)
        menu.exec(global_pos if global_pos is not None else QCursor.pos())

    def open_judgement_dialog(self) -> None:
        from .oc_dialog import JudgementDialog

        dialog = getattr(self, "_judgement_dialog", None)
        if dialog is not None:
            try:
                if dialog.isVisible():
                    dialog.raise_()
                    dialog.activateWindow()
                    return
            except RuntimeError:
                pass
        dialog = JudgementDialog(self, self)
        dialog.setAttribute(Qt.WA_DeleteOnClose, False)
        self._judgement_dialog = dialog
        dialog.show()
        dialog.raise_()

    def open_oc_chat(self) -> None:
        from .. import judgement
        from .oc_dialog import OCChatDialog

        state = judgement.load_state()
        if not judgement.has_any(state):
            notice = NoticeDialog(
                self,
                "她还没有醒来",
                "在困难模式的审判战里通关屠杀线或饶恕线，带回一件信物之后，"
                "她才会在启动器里和你说话。",
                "去审判战",
                "heart",
                secondary_text="以后再说",
            )
            if notice.exec() and notice.action_clicked:
                self.open_judgement_dialog()
            return
        OCChatDialog(self, self).exec()

    def open_oc_config(self) -> None:
        from .oc_dialog import OCConfigDialog

        OCConfigDialog(self).exec()

    def open_companion_dialog(self) -> None:
        from .companion_dialog import CompanionDialog

        CompanionDialog(self, self).exec()

    # ------------------------------------------------------------------
    # 快捷命令 / 开发者反馈提醒

    def _palette_commands(self) -> list[dict]:
        commands = [
            {
                "id": "page-home",
                "title": "打开首页",
                "subtitle": "启动游戏与版本选择",
                "keywords": "home start 启动 首页",
            },
            {
                "id": "launch",
                "title": "启动游戏",
                "subtitle": "使用当前选中的版本",
                "keywords": "launch play start 启动 运行",
            },
            {
                "id": "launch-safe",
                "title": "安全模式启动",
                "subtitle": "临时禁用 Mod，退出后自动恢复",
                "keywords": "safe mode 安全模式 排查 闪退",
            },
            {
                "id": "close-game",
                "title": "关闭游戏",
                "subtitle": "请求游戏正常退出",
                "keywords": "close stop 关闭 退出游戏",
            },
            {
                "id": "page-download",
                "title": "下载游戏版本",
                "subtitle": "原版版本清单与安装",
                "keywords": "download version 下载 版本 安装",
            },
            {
                "id": "page-loaders",
                "title": "管理加载器",
                "subtitle": "Fabric / Forge / NeoForge / Quilt",
                "keywords": "loader fabric forge neoforge quilt 加载器",
            },
            {
                "id": "page-mods",
                "title": "打开 Mod 管理",
                "subtitle": "已安装 Mod、更新与环境检查",
                "keywords": "mod 模组 管理 更新 冲突",
            },
            {
                "id": "mod-download",
                "title": "下载 Mod / 整合包 / 材质 / 光影",
                "subtitle": "Modrinth 与 CurseForge",
                "keywords": "mod modrinth curseforge 下载 整合包 材质 光影",
            },
            {
                "id": "game-optimize",
                "title": "游戏优化",
                "subtitle": "内存、JVM、画面与优化 Mod",
                "keywords": "optimize performance fps graphics 优化 性能 画面 内存",
            },
            {
                "id": "import-local",
                "title": "导入本地内容",
                "subtitle": "版本 ZIP、整合包、Mod、材质、光影",
                "keywords": "import local 导入 本地 zip",
            },
            {
                "id": "page-skin",
                "title": "皮肤与 3D 预览",
                "subtitle": "上传皮肤、查看角色模型",
                "keywords": "skin 皮肤 3d 预览",
            },
            {
                "id": "page-room",
                "title": "联机房间",
                "subtitle": "樱花穿透与好友房间",
                "keywords": "room lan sakura 联机 房间",
            },
            {
                "id": "page-server",
                "title": "服务端",
                "subtitle": "安装、启动与打包服务端",
                "keywords": "server 服务端 开服",
            },
            {
                "id": "page-assistant",
                "title": "游戏助手",
                "subtitle": "种子、指令、附魔预测与 MC百科",
                "keywords": "assistant game seed command enchant 助手 种子 指令 附魔 百科",
            },
            {
                "id": "page-settings",
                "title": "打开设置",
                "subtitle": "Java、内存、下载源与账户",
                "keywords": "settings config 设置 配置",
            },
            {
                "id": "download-center",
                "title": "打开下载中心",
                "subtitle": "查看进行中的下载任务",
                "keywords": "download center task 下载中心 任务",
            },
            {
                "id": "snapshot",
                "title": "创建世界与配置快照",
                "subtitle": "备份当前版本的世界和配置",
                "keywords": "snapshot backup save 快照 备份 世界",
            },
            {
                "id": "diagnostics-bundle",
                "title": "生成诊断包",
                "subtitle": "收集日志、系统和 Mod 信息",
                "keywords": "diagnostics bug report 诊断 日志 反馈",
            },
            {
                "id": "diagnostics-copy",
                "title": "复制诊断信息",
                "subtitle": "把摘要复制到剪贴板",
                "keywords": "diagnostics copy 诊断 复制",
            },
            {
                "id": "check-update",
                "title": "检查启动器更新",
                "subtitle": "从 GitHub Pages 获取最新版本",
                "keywords": "update 更新 升级",
            },
            {
                "id": "toggle-theme",
                "title": "切换界面主题",
                "subtitle": "浅色 / 深色",
                "keywords": "theme dark light 主题 深色 浅色",
            },
            {
                "id": "open-game-dir",
                "title": "打开游戏目录",
                "subtitle": "在资源管理器中查看",
                "keywords": "folder game 目录 文件夹 打开",
            },
            {
                "id": "toggle-log",
                "title": "显示 / 收起运行日志",
                "subtitle": "排查启动问题",
                "keywords": "log 日志 运行",
            },
            {
                "id": "feedback-bug",
                "title": "提交 Bug 反馈",
                "subtitle": "反馈启动失败、闪退或异常",
                "keywords": "feedback bug report 反馈 bug 报错",
            },
            {
                "id": "feedback-suggestion",
                "title": "提交改进建议",
                "subtitle": "告诉开发者想要什么功能",
                "keywords": "feedback suggestion idea 建议 改进",
            },
        ]
        if developer_mode():
            commands.append(
                {
                    "id": "feedback-inbox",
                    "title": "开发者反馈表",
                    "subtitle": "在下载站查看所有反馈",
                    "keywords": "developer inbox feedback 开发者 收件箱 反馈表 网站",
                }
            )
        return commands

    def show_command_palette(self) -> None:
        if QApplication.activeModalWidget() is not None:
            return
        dialog = CommandPalette(self, self._palette_commands())
        if dialog.exec() and dialog.chosen:
            self._run_palette_command(dialog.chosen)

    def _run_palette_command(self, command_id: str) -> None:
        pages = {
            "page-home": "home",
            "page-download": "download",
            "page-loaders": "loaders",
            "page-mods": "mods",
            "page-skin": "skin",
            "page-room": "room",
            "page-server": "server",
            "page-assistant": "assistant",
            "page-settings": "settings",
        }
        if command_id in pages:
            self.switch_page(pages[command_id])
            return
        if command_id == "launch":
            self.launch_selected()
        elif command_id == "launch-safe":
            self.launch_safe_mode()
        elif command_id == "close-game":
            self.close_game()
        elif command_id == "mod-download":
            self.open_mod_download()
        elif command_id == "game-optimize":
            self.open_optimize_dialog()
        elif command_id == "import-local":
            self.open_local_import()
        elif command_id == "download-center":
            self.open_download_tasks()
        elif command_id == "snapshot":
            self.switch_page("settings")
            self.settings_page.show_section("game")
            self.settings_page._create_snapshot()
        elif command_id == "diagnostics-bundle":
            self.switch_page("settings")
            self.settings_page.show_section("launcher")
            self.settings_page._create_diagnostics()
        elif command_id == "diagnostics-copy":
            self.switch_page("settings")
            self.settings_page.show_section("launcher")
            self.settings_page._copy_diagnostics()
        elif command_id == "check-update":
            self.check_for_updates(manual=True)
        elif command_id == "toggle-theme":
            self.toggle_theme()
        elif command_id == "open-game-dir":
            self.open_game_folder()
        elif command_id == "toggle-log":
            self.toggle_log()
        elif command_id == "feedback-bug":
            self.open_feedback_dialog("bug")
        elif command_id == "feedback-suggestion":
            self.open_feedback_dialog("suggestion")
        elif command_id == "feedback-inbox":
            self.open_feedback_inbox()

    def toggle_theme(self) -> None:
        target = "light" if self.config.theme == "dark" else "dark"
        self.config.theme = target
        self.config.save()
        self.apply_theme(target)
        if hasattr(self, "settings_page") and hasattr(
            self.settings_page, "theme_seg"
        ):
            self.settings_page.theme_seg.set_value(target)

    def open_game_folder(self) -> None:
        path = self.config.game_path
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.toast(f"无法打开游戏目录：{exc}", "error")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    @staticmethod
    def _utc_now_text() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _check_feedback_reminder(self) -> None:
        if self._feedback_checked or not developer_mode():
            return
        self._feedback_checked = True
        worker = FeedbackListWorker(parent=self)
        self._feedback_reminder_worker = worker
        worker.finished.connect(self._on_feedback_reminder)
        worker.start()

    def _on_feedback_reminder(
        self, items, _account, _source: str, _warning: str
    ) -> None:
        self._feedback_reminder_worker = None
        if not isinstance(items, list):
            return
        last_seen = str(self.config.feedback_last_seen or "").strip()
        if not last_seen:
            self.config.feedback_last_seen = self._utc_now_text()
            self.config.save()
            return
        unread = [
            item
            for item in items
            if str(item.get("status") or "open") == "open"
            and str(item.get("created_at") or "") > last_seen
        ]
        if not unread:
            return
        if hasattr(self, "feedback_dot"):
            self.feedback_dot.show()
            self.feedback_dot.raise_()
        self.feedback_btn.setToolTip(
            f"开发者反馈表 · {len(unread)} 条新反馈 / 建议"
        )

    def _mark_feedback_seen(self) -> None:
        self.config.feedback_last_seen = self._utc_now_text()
        self.config.save()
        if hasattr(self, "feedback_dot"):
            self.feedback_dot.hide()
        if hasattr(self, "feedback_btn"):
            self.feedback_btn.setToolTip("开发者反馈表 · 提交反馈 / 查看反馈")

    def open_feedback_dialog(self, kind: str = "bug") -> None:
        """打开 Bug 反馈 / 改进建议；开发者会额外看到反馈表入口。"""
        dialog = FeedbackDialog(self, kind=kind)
        dialog.exec()
        self._update_account()

    def open_feedback_inbox(self) -> None:
        """开发者快捷入口：在下载站打开反馈表。"""
        if not developer_mode():
            return
        self._mark_feedback_seen()
        QDesktopServices.openUrl(QUrl(feedback_table_url(self.config)))
        self.toast("已在浏览器打开开发者反馈表", "info")

    def offer_shortcut_once(self) -> None:
        """第一次启动时询问是否创建桌面快捷方式，之后不再打扰。"""
        if bool(self.config.shortcut_offered):
            return
        from ..shortcut import shortcut_exists

        if shortcut_exists():
            self.config.shortcut_offered = True
            self.config.save()
            if hasattr(self, "settings_page"):
                self.settings_page.refresh_shortcut_state()
            return
        dialog = ConfirmDialog(
            self,
            "创建桌面快捷方式",
            "要把 Darkitten Launcher 放到桌面吗？以后双击桌面上的猫猫图标就能启动，"
            "不用每次翻文件夹。",
            primary_text="创建快捷方式",
            secondary_text="暂不创建",
            icon_name="desktop",
            icon_color=colors()["accent"],
            details="之后也可以在“设置 → 启动器设置”里重新创建，快捷方式只保存在本机。",
        )
        create = dialog.exec()
        self.config.shortcut_offered = True
        self.config.save()
        if create:
            self.create_desktop_shortcut()

    def create_desktop_shortcut(self) -> bool:
        from ..shortcut import ShortcutError
        from ..shortcut import create_desktop_shortcut as build_shortcut

        try:
            path = build_shortcut()
        except ShortcutError as exc:
            self.toast(f"创建快捷方式失败：{exc}", "error")
            return False
        self.toast(f"桌面快捷方式已创建：{path.name}", "success")
        if hasattr(self, "settings_page"):
            self.settings_page.refresh_shortcut_state()
        return True

    def join_friend_room(self, room_code: str, room_version: str = "") -> None:
        if not room_code:
            self.toast("好友还没有分享房间号", "info")
            return
        if self.game_running:
            self.toast("游戏已经在运行，先把当前游戏关掉", "info")
            return
        if self.launch_active or self.install_active:
            self.toast("有任务正在进行，请稍候", "info")
            return
        self.switch_page("room")
        if str(room_code).strip().upper().startswith("U/"):
            QTimer.singleShot(
                0,
                lambda: self.room_page.open_p2p_room(room_code, room_version),
            )
            return
        QTimer.singleShot(
            0, lambda: self.room_page.join_friend_room(room_code, room_version)
        )

    def export_version(self, version_id: str = "") -> None:
        version_id = version_id or self.selected_version
        if not version_id:
            self.toast("先选一个版本，猫猫才有东西可打包", "info")
            return
        if self.install_active and self._install_version == version_id:
            self.toast("这个版本还在安装，等装完再打包", "info")
            return
        from .pack_dialog import PackExportDialog

        PackExportDialog(self, version_id).exec()

    def open_pack_import(self, path: str | Path | None = None) -> None:
        if self.install_active or self.launch_active:
            self.toast("有任务正在进行，稍等一下喵", "info")
            return
        from .pack_dialog import PackImportDialog

        dialog = PackImportDialog(self, initial_path=path)
        dialog.exec()
        if dialog.imported_version:
            self.select_version(dialog.imported_version)

    def open_local_import(
        self,
        path: str | Path | list[str | Path] | None = None,
        *,
        initial_paths: list[str | Path] | None = None,
    ) -> None:
        """统一识别本地文件，再转到版本、整合包、服务端或内容导入。"""
        if self.install_active or self.launch_active:
            self.toast("有任务正在进行，稍等一下喵", "info")
            return
        from ..local_import import LocalImportError, detect_local_import
        from .local_import_dialog import LocalImportDialog

        raw: list[str | Path] = []
        if isinstance(path, (list, tuple)):
            raw.extend(path)
        elif path is not None:
            raw.append(path)
        if initial_paths:
            raw.extend(initial_paths)
        sources = [Path(item) for item in raw if str(item or "").strip()]
        if not sources:
            dialog = LocalImportDialog(self)
            dialog.exec()
            return
        try:
            infos = [detect_local_import(item) for item in sources]
        except LocalImportError as exc:
            self.toast(str(exc), "error")
            return

        if len(infos) == 1:
            info = infos[0]
            if info.kind == "server":
                self.open_server_import(info.path)
                return
            if info.kind == "modpack":
                self.open_pack_import(info.path)
                return
            if info.kind == "container":
                from .container_import_dialog import ContainerImportDialog

                dialog = ContainerImportDialog(self, info)
                dialog.exec()
                if dialog.imported_version:
                    self.select_version(dialog.imported_version)
                return
            if info.kind == "version_zip":
                self.open_version_import(info.path)
                return
        elif any(info.kind != "content" for info in infos):
            self.toast("一次可以导入多个 Mod / 材质 / 光影，但版本包和服务端要单独导入", "info")
            return

        dialog = LocalImportDialog(self, initial_paths=sources)
        dialog.exec()
        if dialog.imported_version:
            self.select_version(dialog.imported_version)

    def open_version_import(self, path: str | Path | None = None) -> None:
        if self.install_active or self.launch_active:
            self.toast("有任务正在进行，稍等一下喵", "info")
            return
        from ..curseforge_pack import (
            inspect_curseforge_pack,
            looks_like_curseforge_pack,
        )
        from ..modrinth_pack import inspect_modrinth_pack, looks_like_modrinth_pack
        from ..packs import inspect_pack
        from ..version_zip import inspect_version_zip
        from .version_zip_dialog import VersionZipDialog

        if path:
            source = Path(path)
            if not source.is_file():
                self.toast(f"找不到文件：{source.name}", "error")
                return
            suffix = source.suffix.lower()
            if suffix not in (".zip", ".dklpack", ".mrpack"):
                self.toast(
                    "只认识 .zip、.dklpack 和 .mrpack 三种压缩包",
                    "error",
                )
                return
            try:
                inspect_pack(source)
            except Exception:
                pass
            else:
                self.open_pack_import(source)
                return
            if looks_like_modrinth_pack(source):
                try:
                    inspect_modrinth_pack(source)
                except Exception as exc:
                    self.toast(f"这个 Modrinth 整合包不能导入：{exc}", "error")
                    return
                self.open_pack_import(source)
                return
            if looks_like_curseforge_pack(source):
                try:
                    inspect_curseforge_pack(source)
                except Exception as exc:
                    self.toast(f"这个 CurseForge 整合包不能导入：{exc}", "error")
                    return
                self.open_pack_import(source)
                return
            from ..local_import import find_embedded_mrpack

            if find_embedded_mrpack(source):
                self.open_pack_import(source)
                return
            try:
                inspect_version_zip(source)
            except Exception as exc:
                self.toast(f"这个压缩包不能当版本用：{exc}", "error")
                return

        dialog = VersionZipDialog(self, initial_path=path)
        dialog.exec()
        if dialog.imported_version:
            self.select_version(dialog.imported_version)

    def open_server_import(self, path: str | Path | None = None) -> None:
        self.switch_page("server")
        self.server_page.open_import_dialog(path)

    def select_version(self, version_id: str) -> None:
        if not version_id:
            return
        if hasattr(self, "home_page"):
            self.home_page.select_version(version_id)
        self.selected_version = version_id
        self._update_status_version()

    def launch_version(self, version_id: str) -> None:
        """工坊通过联动桥请求启动某个版本。"""
        if not version_id:
            return
        self.select_version(version_id)
        self.show_from_tray()
        self.switch_page("home")
        QTimer.singleShot(250, self.launch_selected)

    # ------------------------------------------------------------------
    # 删除版本

    def delete_version(self, version_id: str) -> None:
        if not version_id:
            return
        if self.install_active and self._install_version == version_id:
            self.toast("该版本正在安装，请先取消安装", "info")
            return
        if self.game_running and (
            self._running_version == version_id
            or self._running_profile_id == version_id
        ):
            self.toast("该版本正在运行，请先关闭游戏", "error")
            return
        if self._delete_worker is not None:
            self.toast("已有删除任务正在进行", "info")
            return

        summary = next((v for v in self.versions if v.id == version_id), None)
        is_profile = bool(summary and summary.is_loader_profile)

        dependents = dependent_versions(self.config.game_path, version_id)
        if dependents:
            NoticeDialog(
                self,
                "无法删除此版本",
                "以下已安装版本依赖它，直接删除会导致这些版本无法启动。"
                "请先删除依赖它的版本。",
                button_text="知道了",
                icon_name="warning",
                secondary_text="",
            ).exec()
            self.toast(
                "存在依赖版本：" + "、".join(dependents[:4]), "error"
            )
            return

        version_dir = version_json_path(
            self.config.game_path, version_id
        ).parent
        if not version_dir.exists():
            self.toast("版本目录不存在，已刷新列表", "info")
            self.refresh_versions()
            return

        if is_profile:
            bound_games = sorted(
                gid
                for gid, pid in self.config.version_loaders.items()
                if pid == version_id
            )
            note = f"目录：{version_dir}\n"
            if bound_games:
                note += (
                    "以下游戏版本会切回原版启动："
                    + "、".join(bound_games)
                    + "。存档、Mod、材质和光影不会被删除。"
                )
            else:
                note += "当前没有游戏版本使用这个加载器。"
            dialog = ConfirmDialog(
                self,
                "删除加载器配置",
                f"确定删除加载器 {version_id} 吗？配置文件会移入系统回收站。",
                primary_text="移入回收站",
                secondary_text="取消",
                icon_name="trash",
                icon_color=colors()["red"],
                details=note,
            )
        elif self.config.version_isolation:
            note = (
                f"目录：{version_dir}\n"
                "版本隔离已开启，此目录内的 mods、saves 和 config 也会一并移入回收站。"
            )
            dialog = ConfirmDialog(
                self,
                "删除游戏版本",
                f"确定删除版本 {version_id} 吗？文件会移入系统回收站，可在回收站恢复。",
                primary_text="移入回收站",
                secondary_text="取消",
                icon_name="trash",
                icon_color=colors()["red"],
                details=note,
            )
        else:
            note = (
                f"目录：{version_dir}\n"
                "版本隔离已关闭，只会删除版本文件，公共 mods 和存档不受影响。"
            )
            dialog = ConfirmDialog(
                self,
                "删除游戏版本",
                f"确定删除版本 {version_id} 吗？文件会移入系统回收站，可在回收站恢复。",
                primary_text="移入回收站",
                secondary_text="取消",
                icon_name="trash",
                icon_color=colors()["red"],
                details=note,
            )
        if not dialog.exec():
            return

        self.set_status(f"正在删除 {version_id}…", "busy")
        worker = DeleteWorker(version_dir, self)
        self._delete_worker = worker
        worker.finished.connect(
            lambda ok, message, vid=version_id: self._on_version_deleted(
                vid, ok, message
            )
        )
        worker.start()

    def _on_version_deleted(
        self, version_id: str, success: bool, message: str
    ) -> None:
        self._delete_worker = None
        if not success:
            self.set_status(f"删除失败：{message}", "error")
            self.toast(f"删除失败：{message}", "error")
            return
        changed = False
        if self.config.last_version == version_id:
            self.config.last_version = ""
            changed = True
        if self.config.version_loaders.pop(version_id, None) is not None:
            changed = True
        for game_id in list(self.config.version_loaders):
            if self.config.version_loaders[game_id] == version_id:
                del self.config.version_loaders[game_id]
                changed = True
        if changed:
            self.config.save()
        self.refresh_versions()
        self.set_status(f"已删除版本 {version_id}", "success")
        self.toast(f"{version_id} 已移入回收站", "success")

    # ------------------------------------------------------------------
    # 启动

    def _restore_safe_mode_on_startup(self) -> None:
        try:
            handled = restore_pending(self.config.game_path)
        except Exception as exc:
            self.log(f"安全模式恢复检查失败：{exc}")
            return
        if handled:
            self.log(f"已恢复上次安全模式临时禁用的 Mod（{len(handled)} 个目录）")

    def launch_safe_mode(self) -> None:
        """临时禁用当前版本的 Mod 后启动，游戏结束时自动恢复。"""
        if self.game_running:
            self.toast("游戏已经在运行了", "info")
            return
        if self.launch_active:
            self.toast("游戏正在启动，请稍候", "info")
            return
        if self.install_active:
            self.toast("文件仍在安装中，请稍候", "info")
            return
        if not self.selected_version:
            self.toast("请先安装一个游戏版本", "info")
            return
        mods_dir = self.config.mods_path(self.selected_version)
        if not self._activate_safe_mode(mods_dir):
            return
        self.launch_selected()

    def _activate_safe_mode(self, mods_dir: Path, reason: str = "") -> bool:
        """临时禁用指定目录的 Mod；游戏退出后由 _restore_safe_mode_mods 恢复。"""
        try:
            moved = enable_safe_mode(mods_dir)
        except Exception as exc:
            self.toast(f"无法进入安全模式：{exc}", "error")
            return False
        self._safe_mode_mods_dir = mods_dir
        if hasattr(self, "mods_page"):
            self.mods_page.refresh_mods()
        prefix = f"{reason} · " if reason else ""
        if moved:
            self.log(
                f"{prefix}安全模式：临时禁用 {len(moved)} 个 Mod，游戏退出后自动恢复"
            )
            self.toast(
                f"{prefix}安全模式 · 已临时禁用 {len(moved)} 个 Mod", "info"
            )
        else:
            self.log(f"{prefix}安全模式：当前版本没有可禁用的 Mod")
            self.toast(f"{prefix}安全模式 · 当前版本没有可禁用的 Mod", "info")
        return True

    def _restore_safe_mode_mods(self) -> None:
        mods_dir = self._safe_mode_mods_dir
        if not mods_dir:
            return
        self._safe_mode_mods_dir = None
        try:
            count = restore_safe_mode(mods_dir)
        except Exception as exc:
            self.log(f"安全模式恢复失败：{exc}")
            return
        if count:
            self.log(f"安全模式结束，已恢复 {count} 个 Mod")
            self.toast(f"已恢复 {count} 个被安全模式禁用的 Mod", "info")
        if hasattr(self, "mods_page"):
            self.mods_page.refresh_mods()

    def _conflict_account_keys(self, instance_id: str) -> set[str]:
        """同一个游戏实例里已经用哪些账户在运行。"""
        return {
            item.account_key
            for item in self.game_sessions.values()
            if item.instance_id == instance_id
            and item.account_key
            and not item.closing
        }

    def open_account_picker(self) -> None:
        """首页状态旁的小图标：选择任意账户启动当前版本。"""
        if self.launch_active:
            self.toast("游戏正在启动，请稍候", "info")
            return
        if not self.selected_version:
            self.toast("请先安装一个游戏版本", "info")
            return
        version = self.selected_version
        _profile_id, instance_id = self.launch_profile(version)
        primary = self.current_account()
        conflict_keys = self._conflict_account_keys(instance_id)
        dialog = AccountPickerDialog(
            self,
            ordered_accounts(self.config),
            primary,
            version=version,
            subtitle=(
                f"选择用哪个账户启动「{version}」。主账号是 {primary.display_name}；"
                "带有「同版本运行中」标记的账户可能无法正常进入同一存档。"
            ),
            conflict_keys=conflict_keys,
            config=self.config,
        )
        dialog.account_created.connect(lambda _account: self.account_changed.emit())
        if not dialog.exec() or dialog.selected is None:
            return
        account = dialog.selected
        if account_key(account) in conflict_keys:
            confirm = ConfirmDialog(
                self,
                "同一存档可能无法正常运行",
                f"「{version}」已经用 {account.display_name} 在运行。",
                primary_text="仍然启动",
                secondary_text="取消",
                icon_name="warning",
                details=(
                    "同一账号再次进入同一版本时，两份游戏会争用同一份存档和角色数据，"
                    "可能无法正常保存，甚至损坏存档。建议改用其他账户启动。"
                ),
            )
            if not confirm.exec():
                return
        self.launch_selected(account=account, skip_conflict_check=True)

    def launch_selected(
        self,
        checked: bool = False,
        auto_retry: bool = True,
        connect_address: str = "",
        quick_world: str = "",
        account: Account | None = None,
        skip_conflict_check: bool = False,
    ) -> str:
        """启动一个游戏实例，返回会话键；未启动时返回空字符串。

        默认使用主账号；account 参数可以指定其他账户。允许多个实例同时运行，
        但同一时刻只处理一次启动流程，避免两条启动线程同时写入配置。
        """
        if self.launch_active:
            self.toast("游戏正在启动，请稍候", "info")
            return ""
        if self.install_active:
            self.toast("文件仍在安装中，请稍候", "info")
            return ""
        if not self.selected_version:
            self.toast("请先安装一个游戏版本", "info")
            return ""

        version = self.selected_version
        profile_id, instance_id = self.launch_profile(version)
        chosen = account or self.current_account()
        conflict_keys = self._conflict_account_keys(instance_id)
        if account_key(chosen) in conflict_keys and not skip_conflict_check:
            if account is None:
                # 默认启动撞上同一账号：给一个换账号的入口，同时保留继续启动。
                dialog = AccountPickerDialog(
                    self,
                    ordered_accounts(self.config),
                    chosen,
                    title="选择启动账号",
                    subtitle=(
                        f"「{version}」已经用 {chosen.display_name} 在运行。"
                        "继续使用同一账号通常无法正常进入同一存档；"
                        "可以换一个账号，也可以仍然用主账号继续。"
                    ),
                    version=version,
                    conflict_keys=conflict_keys,
                    conflict_note=(
                        "同一账号再次进入同一版本会争用同一份存档，"
                        "可能无法正常保存，甚至损坏存档。"
                    ),
                    continue_with=chosen,
                    config=self.config,
                )
                dialog.account_created.connect(
                    lambda _account: self.account_changed.emit()
                )
                if not dialog.exec() or dialog.selected is None:
                    return ""
                chosen = dialog.selected
            else:
                confirm = ConfirmDialog(
                    self,
                    "同一存档可能无法正常运行",
                    f"「{version}」已经用 {chosen.display_name} 在运行。",
                    primary_text="仍然启动",
                    secondary_text="取消",
                    icon_name="warning",
                    details=(
                        "同一账号再次进入同一版本时，两份游戏会争用同一份存档和角色数据，"
                        "可能无法正常保存，甚至损坏存档。"
                    ),
                )
                if not confirm.exec():
                    return ""
            if account_key(chosen) in conflict_keys:
                self.log(
                    f"警告：{version} 已用 {chosen.display_name} 运行，用户选择继续启动"
                )

        mods_dir = self.config.mods_path(version)
        # 连续异常退出：这一次直接按安全模式启动，先让用户能进游戏；
        # 退出后仍由原有逻辑恢复被临时禁用的 Mod。
        try:
            need_safe = (
                game_guard.should_use_safe_mode(version)
                and not is_safe_mode(mods_dir)
            )
        except Exception:
            need_safe = False
        if need_safe and not self._activate_safe_mode(
            mods_dir, "连续崩溃自动修复"
        ):
            return ""
        warning = game_guard.disk_warning(
            self.config.version_game_path(version)
        )
        if warning:
            self.toast(warning, "warning")

        self.launch_active = True
        self._launch_cancel_requested = False
        self._launch_connect_address = connect_address
        self._launch_quick_world = quick_world
        self._launch_auto_retry = auto_retry
        self._launch_version = version
        self._launch_profile_id = profile_id
        self._launch_instance_id = instance_id
        self._launch_account = chosen
        self._session_seq += 1
        self._launch_session_key = f"game-{self._session_seq}"
        # 非主账号启动时使用该账户自己的皮肤；没有绑定皮肤就不再借用主账号
        # 的预览副本，避免不同角色串皮肤。
        launch_cfg = self.config
        if account_key(chosen) != account_key(self.current_account()):
            launch_cfg = copy.copy(self.config)
            launch_cfg.skin_path = chosen.skin_path
            launch_cfg.skin_variant = chosen.skin_variant
            launch_cfg.skin_path_exact = True
        worker = LaunchWorker(
            self.config.game_path,
            profile_id,
            launch_cfg,
            self.java_installs,
            chosen,
            server_address=connect_address,
            quick_world=quick_world,
            parent=self,
            instance_id=instance_id,
        )
        self.launch_worker = worker
        worker.status.connect(self._on_launch_status)
        worker.ready.connect(self._on_launch_ready)
        worker.missing.connect(self._on_launch_missing)
        worker.failed.connect(self._on_launch_failed)
        worker.cancelled.connect(self._on_launch_cancelled)
        self.home_page.set_launching(True)
        self._update_action_button()
        self.set_status("正在准备启动…", "busy")
        self.log(
            f"准备启动 {version}"
            f"{self._launch_mode_note(profile_id, instance_id)}"
            f" · 账户 {chosen.display_name}（{chosen.kind_label}）"
            + (f" · 联机 {connect_address}" if connect_address else "")
            + (f" · 存档 {quick_world}" if quick_world else "")
        )
        self.loading_overlay.show_loading(self.selected_version)
        worker.start()
        return self._launch_session_key

    def _on_launch_status(self, message: str) -> None:
        if self.launch_active:
            self.set_status(message, "busy")
            if hasattr(self, "loading_overlay"):
                self.loading_overlay.set_status(message)

    def _on_launch_ready(self, plan, account) -> None:
        if self.sender() is not self.launch_worker or not self.launch_active:
            return
        if self._launch_cancel_requested:
            self.launch_active = False
            self.launch_worker = None
            self._launch_cancel_requested = False
            close_plan = getattr(plan, "close", None)
            if callable(close_plan):
                close_plan()
            self.home_page.set_launching(False)
            self._update_action_button()
            self.loading_overlay.abort()
            self._restore_safe_mode_mods()
            self.set_status("已取消启动", "idle")
            self.log("已取消启动")
            self.toast("已取消启动", "info")
            return
        self.launch_active = False
        self.launch_worker = None
        self.loading_overlay.set_status("正在注入猫猫能量…")
        if account.is_littleskin:
            # 启动前刷新过的令牌写回对应账户；只有主账号才顺带更新皮肤账户。
            self.apply_littleskin_account(
                account,
                make_primary=(
                    account_key(account) == account_key(self.current_account())
                ),
            )
        elif account.is_online:
            upsert_account(self.config, account)
            self.config.save()
            self.account_changed.emit()

        for warning in plan.warnings:
            self.log(warning)

        # 启动过程中如果自动下载了 Java，把它加入已检测列表，
        # 设置页和之后的启动都能直接复用。
        try:
            java = getattr(plan, "java", None)
            if java is not None and not any(
                item.path == java.path for item in self.java_installs
            ):
                self.java_installs.append(java)
                self.java_installs_changed.emit(self.java_installs)
        except Exception:
            pass

        version = self._launch_version or self.selected_version
        profile_id = self._launch_profile_id or version
        instance_id = self._launch_instance_id or version
        key = self._launch_session_key or f"game-{self._session_seq}"
        self.config.last_version = version
        self.config.save()
        log_file, log_path = self._open_game_log(key)
        try:
            from .. import oc

            oc.sync_bridge_if_possible(str(getattr(account, "name", "") or ""))
        except Exception:
            pass
        process = GameProcess(plan, self)
        self.game_sessions[key] = GameSession(
            key=key,
            version=version,
            profile_id=profile_id,
            instance_id=instance_id,
            process=process,
            log_file=log_file,
            log_path=log_path,
            account_key=account_key(account),
            account_name=account.display_name,
            account_kind=account.kind_label,
        )
        self._sync_game_state()
        self.home_page.set_game_running(True, len(self.game_sessions))
        self.set_status("正在启动游戏…", "busy")
        self._update_action_button()
        self.log(
            f"启动 {version}"
            f"{self._launch_mode_note(profile_id, instance_id)}"
            f" · 账户 {account.display_name}（{account.kind_label}）"
            + f" · Java {plan.java.version or plan.java.major}"
            f" · 内存 {self.config.memory_mb} MB"
            + (f" · 联机 {self._launch_connect_address}" if self._launch_connect_address else "")
            + (f" · 存档 {self._launch_quick_world}" if self._launch_quick_world else "")
        )
        try:
            from ..config import append_log

            append_log("命令：" + redacted_command_line(plan.command))
        except Exception:
            pass

        process.started_ok.connect(
            lambda pid, k=key: self._game_started(k, pid)
        )
        process.output.connect(lambda line, k=key: self._game_output(k, line))
        process.game_finished.connect(
            lambda code, k=key: self._game_finished(k, code)
        )
        process.start()

    def _on_launch_missing(self, missing) -> None:
        self.launch_active = False
        self.launch_worker = None
        self.home_page.set_launching(False)
        self._update_action_button()
        self.loading_overlay.abort()
        self._restore_safe_mode_mods()
        exc = MissingFilesError(list(missing or []))
        self._handle_missing_files(
            exc,
            self._launch_auto_retry,
            self._launch_connect_address,
        )

    def _on_launch_failed(self, message: str) -> None:
        self.launch_active = False
        self.launch_worker = None
        self.home_page.set_launching(False)
        self._update_action_button()
        self.loading_overlay.abort()
        self._restore_safe_mode_mods()
        self._handle_launch_error(message)

    def _on_launch_cancelled(self) -> None:
        if self.sender() is not self.launch_worker or not self.launch_active:
            return
        self.launch_active = False
        self.launch_worker = None
        self._launch_cancel_requested = False
        self.home_page.set_launching(False)
        self._update_action_button()
        self.loading_overlay.abort()
        self._restore_safe_mode_mods()
        self.set_status("已取消启动", "idle")
        self.log("已取消启动")
        self.toast("已取消启动", "info")

    def cancel_launch(self) -> None:
        if not self.launch_active or not self.launch_worker:
            return
        if self._launch_cancel_requested:
            return
        self._launch_cancel_requested = True
        self.launch_worker.cancel()
        self.set_status("正在取消启动…", "busy")
        self.log("正在取消启动…")
        self.action_cancel_btn.setText("正在取消…")
        self.action_cancel_btn.setEnabled(False)

    def close_game(self) -> None:
        if self.launch_active:
            self.cancel_launch()
            return
        sessions = list(self.game_sessions.values())
        if not sessions:
            self.toast("游戏没有在运行", "info")
            return
        if any(item.closing for item in sessions):
            return
        multiple = len(sessions) > 1
        details = "\n".join(
            f"· {item.version}"
            + (f"（PID {item.pid}）" if item.pid else "（正在启动）")
            for item in sessions
        )
        dialog = ConfirmDialog(
            self,
            "关闭全部游戏" if multiple else "关闭游戏",
            "将请求游戏窗口正常关闭；如果游戏没有响应，会在等待后强制结束进程。",
            primary_text="全部关闭" if multiple else "关闭游戏",
            secondary_text="取消",
            icon_name="stop",
            icon_color=colors()["red"],
            details=f"正在运行 {len(sessions)} 个游戏：\n{details}",
        )
        if not dialog.exec():
            return
        self.home_page.set_game_closing()
        self.set_status(
            f"正在关闭 {len(sessions)} 个游戏…" if multiple else "正在关闭游戏…",
            "busy",
        )
        for session in sessions:
            session.closing = True
            if session.process is not None:
                session.process.stop(graceful=True)
        self._sync_game_state()
        self._update_action_button()

    def _handle_missing_files(
        self,
        exc: MissingFilesError,
        auto_retry: bool,
        connect_address: str = "",
    ) -> None:
        missing = exc.missing
        detail = "、".join(missing[:5])
        if len(missing) > 5:
            detail += f" 等 {len(missing)} 项"
        install_id = self._launch_profile_id or self.selected_version
        if self.config.auto_complete and auto_retry:
            self.toast("正在自动补全缺失文件，完成后启动", "info")
            self.begin_install(
                install_id,
                success_callback=lambda: self.launch_selected(
                    auto_retry=False, connect_address=connect_address
                ),
            )
            self.toggle_log_if_closed()
            return

        dialog = ConfirmDialog(
            self,
            "游戏文件不完整",
            "启动前需要补全以下文件，补全完成后可以继续启动。",
            primary_text="自动补全",
            secondary_text="取消",
            icon_name="download",
            icon_color=colors()["accent"],
            details=detail,
        )
        if dialog.exec():
            self.begin_install(
                self._launch_profile_id or self.selected_version,
                success_callback=lambda: self.launch_selected(
                    auto_retry=False, connect_address=connect_address
                ),
            )
            self.toggle_log_if_closed()

    def toggle_log_if_closed(self) -> None:
        if not (self.log_panel.isVisible() and self.log_panel.maximumHeight() > 0):
            self.log_panel.open_panel()
            self.log_btn.setText("收起日志")

    def _handle_launch_error(self, message: str) -> None:
        self.set_status(message, "error")
        self.toast(message, "error")
        if "Java" in message:
            dialog = NoticeDialog(
                self,
                "无法启动游戏",
                message,
                button_text="打开设置",
                icon_name="warning",
                secondary_text="取消",
            )
            if dialog.exec() and dialog.action_clicked:
                self.switch_page("settings")
        else:
            NoticeDialog(
                self, "无法启动游戏", message, button_text="知道了", icon_name="warning"
            ).exec()

    def _open_game_log(self, key: str = ""):
        """为本次游戏单独打开一份日志，返回（文件对象，路径）。"""
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            suffix = f"-{key}" if key else ""
            path = LOG_DIR / f"game-{stamp}{suffix}.log"
            handle = path.open("w", encoding="utf-8")
            self._current_game_log = str(path)
            return handle, str(path)
        except Exception:
            return None, ""

    def _game_started(self, key: str, pid: int) -> None:
        session = self.game_session(key)
        if session is None:
            return
        session.pid = pid
        session.started_at = time.monotonic()
        try:
            mark_repair_launched(self.config.mods_path(session.instance_id))
        except Exception:
            pass
        if hasattr(self, "mods_page"):
            self.mods_page.refresh_mods()
        self._sync_game_state()
        self.set_status(
            f"游戏运行中 · {session.version} · PID {pid}", "success"
        )
        self.toast(f"{session.version} 已启动", "success")
        self.game_state_changed.emit(True)
        self.home_page.set_game_running(True, len(self.game_sessions))
        self._update_action_button()
        self.loading_overlay.finish("世界已加载，去玩吧喵。", 700)
        self.log(f"游戏进程已启动（{session.version} · PID {pid}）")

    def _game_output(self, key: str, line: str) -> None:
        session = self.game_session(key)
        prefix = f"[{session.version}] " if session and len(self.game_sessions) > 1 else ""
        self.log_panel.append(prefix + line)
        if session is not None and session.log_file is not None:
            try:
                session.log_file.write(line + "\n")
                session.log_file.flush()
            except Exception:
                pass

    def _game_finished(self, key: str, code: int) -> None:
        session = self.game_sessions.pop(key, None)
        if session is None:
            return
        was_closing = session.closing
        runtime = 0.0
        if session.started_at > 0:
            runtime = max(0.0, time.monotonic() - session.started_at)
            try:
                mark_repair_finished(
                    self.config.mods_path(session.instance_id), code, runtime
                )
            except Exception:
                pass
        perf = dict(getattr(session.process, "perf", None) or {})
        if perf:
            try:
                game_perf.record_session(
                    session.instance_id,
                    runtime=runtime,
                    exit_code=code,
                    peak_ram_mb=int(perf.get("peak_ram_mb") or 0),
                    avg_cpu_percent=float(
                        perf.get("avg_cpu_percent") or 0
                    ),
                    window_seconds=float(perf.get("window_seconds") or 0),
                    samples=int(perf.get("samples") or 0),
                )
            except Exception:
                pass
            try:
                detail = game_perf.format_perf(perf)
            except Exception:
                detail = ""
            if detail:
                self.log(f"{session.version} 本次性能：{detail}")
            try:
                line = game_perf.stats_line(session.instance_id)
                if line:
                    self.log(line)
            except Exception:
                pass
        crash_count = 0
        if code == 0:
            try:
                game_guard.clear_crashes(session.instance_id)
            except Exception:
                pass
        else:
            try:
                crash_count = game_guard.record_crash(
                    session.instance_id, code, runtime
                )
            except Exception:
                crash_count = 0
        self._restore_safe_mode_mods()
        if session.log_file is not None:
            try:
                session.log_file.close()
            except Exception:
                pass
            session.log_file = None
        self._sync_game_state()
        if any(item.closing for item in self.game_sessions.values()):
            self.home_page.set_game_closing()
        else:
            self.home_page.set_game_running(
                self.game_running, len(self.game_sessions)
            )
        self.game_state_changed.emit(self.game_running)
        self._update_action_button()
        others = len(self.game_sessions)
        if was_closing:
            self.set_status(
                f"{session.version} 已关闭"
                + (f"，还有 {others} 个游戏在运行" if others else ""),
                "success",
            )
            self.log(f"{session.version} 已按请求关闭")
            self.toast(f"{session.version} 已关闭", "info")
        else:
            self.set_status(
                f"{session.version} 已退出（代码 {code}）"
                if code
                else f"{session.version} 已正常退出",
                "success" if code == 0 else "error",
            )
            self.log(
                f"{session.version} 游戏进程结束，退出代码 {code}"
                + (f"，仍有 {others} 个游戏在运行" if others else "")
            )
            if code == 0:
                self.toast(f"{session.version} 已退出", "info")
            else:
                self.toast(
                    f"{session.version} 异常退出（代码 {code}），请查看日志",
                    "error",
                )
                if crash_count >= game_guard.SAFE_MODE_THRESHOLD:
                    self.toast(
                        "连续异常退出，下次启动会自动使用安全模式",
                        "warning",
                    )
                self.toggle_log_if_closed()
                if hasattr(self, "mods_page"):
                    self.mods_page.offer_crash_repair(
                        session.instance_id,
                        code,
                        runtime,
                        crash_count=crash_count,
                    )
        if hasattr(self, "mods_page"):
            self.mods_page.refresh_mods()
