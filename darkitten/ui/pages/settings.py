from __future__ import annotations

import ctypes
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...accounts import (
    Account,
    account_key,
    load_accounts,
    ordered_accounts,
    primary_account,
    remove_account,
    set_primary_account,
    upsert_account,
    valid_player_name,
)
from ...littleskin import clear_account as clear_littleskin_account
from ...developer import (
    feedback_table_url,
    lock_developer,
    unlock_developer,
    verify_developer_key,
)
from ...config import (
    APP_AUTHOR,
    APP_DIR,
    APP_EMAIL,
    APP_NAME,
    APP_VERSION,
    DEFAULT_UPDATE_URL,
)
from ... import (
    chat_privacy,
    content_cache,
    disk_tune,
    judgement,
    lan_cache,
    oc,
    scheduler,
)
from ...java import JavaInfo, probe_java
from ...microsoft_auth import is_legacy_client_id
from ...skins import account_face_pixmap
from ...snapshots import list_snapshots, snapshot_dir
from ...workers import (
    ChatAgentDownloadWorker,
    ChatAgentManifestWorker,
    CleanupWorker,
    DiagnosticsWorker,
    RouteDiagnosisWorker,
    SnapshotCreateWorker,
    SnapshotRestoreWorker,
)
from .. import icons, theme, wallpaper
from ..account_dialog import BrowserLoginDialog, MicrosoftLoginDialog
from ..backup_dialog import BackupManagerDialog
from ..dialogs import ConfirmDialog
from ..littleskin_dialog import LittleSkinLoginDialog
from ..snapshot_dialog import SnapshotDialog
from ..widgets import (
    Card,
    ChibiCompanion,
    SegmentedControl,
    Switch,
    badge,
    colors,
    hline,
    icon_button,
    repolish,
)


def _total_ram_mb() -> int:
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullTotalPhys / 1024 / 1024)
    except Exception:
        pass
    return 16384


def _account_face(account: Account, size: int = 38):
    """按账户绑定的皮肤渲染小头像；没有皮肤时使用默认皮肤。"""
    return account_face_pixmap(account, size)


class SettingsPage(QWidget):
    def __init__(self, main, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.main = main
        self._cleanup_worker: CleanupWorker | None = None
        self._snapshot_create_worker: SnapshotCreateWorker | None = None
        self._snapshot_restore_worker: SnapshotRestoreWorker | None = None
        self._diagnostics_worker: DiagnosticsWorker | None = None
        self._route_worker: RouteDiagnosisWorker | None = None
        self._route_suggestion = ""
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self.main.config.save)
        # 面板不透明度要重建整份 QSS，逐格拖会明显掉帧；拖动期间只更新数字，
        # 松开滑块后才落盘并应用一次。背景参数同理，拖动期间只重绘主窗口，
        # 不写磁盘、不重载图片。定时器只服务键盘和点击滑槽这类非拖动操作，
        # 拖动中一律不启动，避免手停一下就被当成“松手”触发全局重建。
        self._surface_timer = QTimer(self)
        self._surface_timer.setSingleShot(True)
        self._surface_timer.timeout.connect(self._commit_surface_opacity)
        self._bg_save_timer = QTimer(self)
        self._bg_save_timer.setSingleShot(True)
        self._bg_save_timer.timeout.connect(self.main.config.save)
        self._wallpaper_save_timer = QTimer(self)
        self._wallpaper_save_timer.setSingleShot(True)
        self._wallpaper_save_timer.timeout.connect(self.main.config.save)
        self._slider_labels: dict[QSlider, tuple[QLabel, str]] = {}
        self._build()
        self.main.account_changed.connect(self.refresh_account)
        self.main.java_installs_changed.connect(self._populate_java)
        self.main.versions_changed.connect(self._update_java_requirement)
        self._populate_java(self.main.java_installs)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 16)
        outer.setSpacing(12)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel("猫猫的窝")
        title.setObjectName("PageTitle")
        sub = QLabel(
            "账户、游戏设置、外观和启动器分四个标签，改完自动保存，不用按保存键。"
        )
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        titles.addWidget(title)
        titles.addWidget(sub)
        header.addLayout(titles, 1)
        header.addWidget(ChibiCompanion(60, "settings"), 0, Qt.AlignTop)
        outer.addLayout(header)

        # 八类合并成四类：行为优化并进「游戏与存档」，诊断并进「启动器」，
        # 下载更新和关于也归到「启动器」。沿用助手页的顶部标签切换，
        # 内容占满整行宽度，每页都有两张以上的卡，不再出现空荡荡的分区。
        groups = (
            (
                "account",
                "账户",
                [
                    self._build_primary_card(),
                    self._build_accounts_card(),
                    self._build_login_card(),
                ],
            ),
            (
                "game",
                "游戏设置",
                [
                    self._build_game_card(),
                    self._build_snapshot_card(),
                    self._build_behavior_card(),
                    self._build_chat_privacy_card(),
                ],
            ),
            (
                "appearance",
                "外观与背景",
                [self._build_appearance_card()],
            ),
            (
                "launcher",
                "启动器",
                [
                    self._build_launcher_card(),
                    self._build_diagnostics_card(),
                    self._build_about_card(),
                    self._build_developer_card(),
                ],
            ),
        )

        self.tabs = SegmentedControl()
        self.section_stack = QStackedWidget()
        self._sections: dict[str, QScrollArea] = {}
        for key, label, cards in groups:
            self.tabs.add_item(label, key)
            page = self._make_page(cards)
            self.section_stack.addWidget(page)
            self._sections[key] = page
        self.tabs.changed.connect(self.show_section)
        outer.addWidget(self.tabs, 0, Qt.AlignLeft)
        outer.addWidget(self.section_stack, 1)

        self.show_section("account")
        self.refresh_account()
        self.refresh_shortcut_state()
        self.refresh_update_state()

    def _make_page(self, cards: list[QWidget]) -> QScrollArea:
        """每个分类一个滚动区，切换标签时各自的滚动位置互不影响。"""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        container = QWidget()
        scroll.setWidget(container)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 2, 4, 10)
        layout.setSpacing(12)
        for card in cards:
            layout.addWidget(card)
        layout.addStretch(1)
        return scroll

    _SECTION_ALIASES = {
        "download": "launcher",
        "behavior": "game",
        "support": "launcher",
        "about": "launcher",
        "data": "game",
    }

    def show_section(self, key: str) -> None:
        """切到指定分类；供顶部标签和外部快捷动作调用。"""
        key = self._SECTION_ALIASES.get(key, key)
        page = self._sections.get(key)
        if page is None:
            return
        self._current_section = key
        self.tabs.set_value(key)
        self.section_stack.setCurrentWidget(page)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        now = time.monotonic()
        if now - float(getattr(self, "_cache_usage_at", 0.0)) < 30.0:
            return
        self._cache_usage_at = now
        QTimer.singleShot(0, self._check_cache_usage)

    def refresh_theme(self) -> None:
        """换主题后重新选中当前分类，标签的选中态跟随新配色。"""
        self.show_section(getattr(self, "_current_section", "account"))

    def _card_header(self, title: str, subtitle: str = "") -> QVBoxLayout:
        layout = QVBoxLayout()
        layout.setSpacing(2)
        title_label = QLabel(title)
        title_label.setObjectName("H2")
        layout.addWidget(title_label)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setObjectName("Tiny")
            sub.setWordWrap(True)
            layout.addWidget(sub)
        return layout

    @staticmethod
    def _row(
        title: str, subtitle: str, control: QWidget, wide: bool = False
    ) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 10, 0, 10)
        layout.setSpacing(18)

        text = QVBoxLayout()
        text.setSpacing(2)
        name = QLabel(title)
        name.setStyleSheet("font-weight: 600;")
        text.addWidget(name)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setObjectName("Tiny")
            sub.setWordWrap(True)
            text.addWidget(sub)

        if wide:
            # 滑块这类需要长行程的控件，右侧留白不够就用整行宽度铺开，
            # 标题和说明放上面。
            layout.setSpacing(0)
            column = QVBoxLayout()
            column.setSpacing(6)
            column.addLayout(text)
            column.addWidget(control)
            layout.addLayout(column, 1)
            return row

        layout.addLayout(text, 1)
        layout.addWidget(control, 0, Qt.AlignRight | Qt.AlignVCenter)
        return row

    def _build_primary_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(0)

        header = QHBoxLayout()
        header.addLayout(
            self._card_header(
                "主账号",
                "启动游戏时默认使用主账号，顶部头像和皮肤都会跟随它。"
                "在下方账号管理里可以添加多个正版、LittleSkin 或离线账户，随时切换。",
            ),
            1,
        )
        self.account_badge = badge("离线模式", "gray")
        header.addWidget(self.account_badge, 0, Qt.AlignTop)
        layout.addLayout(header)
        layout.addSpacing(8)

        info = QWidget()
        info_layout = QHBoxLayout(info)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(11)
        self.primary_face = QLabel()
        self.primary_face.setFixedSize(48, 48)
        self.primary_face.setPixmap(_account_face(Account.offline("Steve"), 48))
        info_layout.addWidget(self.primary_face)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.account_name = QLabel("离线账户")
        self.account_name.setStyleSheet("font-size: 15px; font-weight: 700;")
        self.account_uuid = QLabel("")
        self.account_uuid.setObjectName("Tiny")
        self.account_uuid.setWordWrap(True)
        texts.addWidget(self.account_name)
        texts.addWidget(self.account_uuid)
        info_layout.addLayout(texts, 1)
        layout.addWidget(info)
        layout.addWidget(hline())

        buttons = QWidget()
        button_layout = QHBoxLayout(buttons)
        button_layout.setContentsMargins(0, 0, 0, 0)
        button_layout.setSpacing(8)
        self.login_btn = QPushButton("登录 Microsoft 账户")
        self.login_btn.setObjectName("Primary")
        self.login_btn.setCursor(Qt.PointingHandCursor)
        self.login_btn.setIcon(icons.icon("user", "#FFFFFF", 15))
        self.login_btn.setToolTip(
            "打开系统浏览器登录 Microsoft 账户，授权完成后自动加入账号列表"
        )
        self.login_btn.clicked.connect(self._login_microsoft)
        self.verify_btn = QPushButton("验证码登录")
        self.verify_btn.setObjectName("Ghost")
        self.verify_btn.setCursor(Qt.PointingHandCursor)
        self.verify_btn.setToolTip("浏览器无法跳回启动器时，可改用设备验证码登录")
        self.verify_btn.clicked.connect(self._login_device_code)
        self.logout_btn = QPushButton("退出主账号")
        self.logout_btn.setObjectName("Ghost")
        self.logout_btn.setCursor(Qt.PointingHandCursor)
        self.logout_btn.clicked.connect(self._logout_account)
        self.littleskin_btn = QPushButton("登录 LittleSkin")
        self.littleskin_btn.setObjectName("Ghost")
        self.littleskin_btn.setCursor(Qt.PointingHandCursor)
        self.littleskin_btn.setIcon(icons.icon("globe", colors()["text2"], 15))
        self.littleskin_btn.setToolTip(
            "使用 LittleSkin 账号登录，加入账号列表并设为主账号"
        )
        self.littleskin_btn.clicked.connect(self._login_littleskin)
        skin_btn = QPushButton("管理主账号皮肤")
        skin_btn.setObjectName("Ghost")
        skin_btn.setCursor(Qt.PointingHandCursor)
        skin_btn.setIcon(icons.icon("shirt", colors()["text2"], 15))
        skin_btn.clicked.connect(
            lambda: self._open_skin_for(primary_account(self.main.config))
        )
        button_layout.addWidget(self.login_btn)
        button_layout.addWidget(self.verify_btn)
        button_layout.addWidget(self.logout_btn)
        button_layout.addWidget(self.littleskin_btn)
        button_layout.addWidget(skin_btn)
        layout.addWidget(
            self._row(
                "主账号操作",
                "Microsoft 登录会在系统浏览器中完成；登录成功后自动加入账号列表"
                "并设为主账号。退出主账号会移除该账户并回到离线账户。",
                buttons,
            )
        )
        return card

    def _build_accounts_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(0)

        header = QHBoxLayout()
        header.addLayout(
            self._card_header(
                "账号管理",
                "这里列出所有可启动游戏的账户。每个账户都有独立的游戏名称和皮肤，"
                "可以随时切换主账号，也可以指定其他账户启动。",
            ),
            1,
        )
        self.accounts_count = badge("0 个账户", "gray")
        header.addWidget(self.accounts_count, 0, Qt.AlignTop)
        layout.addLayout(header)
        layout.addSpacing(8)

        self.accounts_host = QWidget()
        self.accounts_layout = QVBoxLayout(self.accounts_host)
        self.accounts_layout.setContentsMargins(0, 0, 0, 0)
        self.accounts_layout.setSpacing(2)
        layout.addWidget(self.accounts_host)
        layout.addWidget(hline())

        add_box = QWidget()
        add_layout = QHBoxLayout(add_box)
        add_layout.setContentsMargins(0, 0, 0, 0)
        add_layout.setSpacing(7)
        self.offline_name_edit = QLineEdit()
        self.offline_name_edit.setFixedWidth(220)
        self.offline_name_edit.setMaxLength(16)
        self.offline_name_edit.setPlaceholderText("新离线账户名称，如 Alex")
        self.offline_name_edit.returnPressed.connect(self._add_offline_account)
        add_btn = QPushButton("添加离线账户")
        add_btn.setObjectName("Soft")
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.setIcon(icons.icon("user", colors()["accent"], 15))
        add_btn.clicked.connect(self._add_offline_account)
        add_layout.addWidget(self.offline_name_edit)
        add_layout.addWidget(add_btn)
        add_layout.addStretch(1)
        layout.addWidget(
            self._row(
                "添加离线账户",
                "离线账户使用 3-16 位字母、数字或下划线作为游戏名称；"
                "正版和 LittleSkin 账户请用上方按钮登录添加。",
                add_box,
            )
        )
        return card

    def _account_row(self, account: Account, is_primary: bool) -> QWidget:
        row = QFrame()
        row.setObjectName("AccountListItem")
        row.setAttribute(Qt.WA_StyledBackground, True)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        face = QLabel()
        face.setFixedSize(38, 38)
        face.setPixmap(_account_face(account, 38))
        layout.addWidget(face)

        texts = QVBoxLayout()
        texts.setSpacing(1)
        name = QLabel(account.name or "未命名账户")
        name.setStyleSheet("font-weight: 700; font-size: 13px;")
        texts.addWidget(name)
        uid = account.uuid or ""
        short_uid = f"UUID {uid[:8]}…{uid[-4:]}" if uid else "无 UUID"
        meta = QLabel(f"{account.kind_label} · {short_uid}")
        meta.setObjectName("Tiny")
        meta.setWordWrap(True)
        texts.addWidget(meta)
        layout.addLayout(texts, 1)

        if is_primary:
            layout.addWidget(badge("主账号", "green"))

        if not is_primary:
            primary_btn = QPushButton("设为主账号")
            primary_btn.setObjectName("Soft")
            primary_btn.setCursor(Qt.PointingHandCursor)
            primary_btn.clicked.connect(
                lambda _=False, item=account: self._set_primary_ui(item)
            )
            layout.addWidget(primary_btn)

        skin_btn = QPushButton("皮肤")
        skin_btn.setObjectName("Ghost")
        skin_btn.setCursor(Qt.PointingHandCursor)
        skin_btn.setToolTip("在皮肤页管理这个账户的皮肤")
        skin_btn.clicked.connect(
            lambda _=False, item=account: self._open_skin_for(item)
        )
        layout.addWidget(skin_btn)

        remove_btn = icon_button(
            "trash", "从账号列表移除", colors()["red"], 30, 16
        )
        remove_btn.clicked.connect(
            lambda _=False, item=account: self._remove_account_ui(item)
        )
        layout.addWidget(remove_btn)
        return row

    def refresh_accounts(self) -> None:
        if not hasattr(self, "accounts_layout"):
            return
        while self.accounts_layout.count():
            item = self.accounts_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        accounts = ordered_accounts(self.main.config)
        primary = primary_account(self.main.config)
        primary_key = account_key(primary)
        for account in accounts:
            self.accounts_layout.addWidget(
                self._account_row(account, account_key(account) == primary_key)
            )
        self.accounts_count.setText(f"{len(accounts)} 个账户")

    def _add_offline_account(self) -> None:
        name = self.offline_name_edit.text().strip()
        if not valid_player_name(name):
            self.main.toast("名称需为 3-16 位字母、数字或下划线", "error")
            return
        account = Account.offline(name)
        exists = any(
            account_key(item) == account_key(account)
            for item in load_accounts(self.main.config)
        )
        if exists:
            self.main.toast("账号列表里已经有这个离线账户", "info")
            return
        upsert_account(self.main.config, account)
        self.main.config.save()
        self.offline_name_edit.clear()
        self.main.account_changed.emit()
        self.main.toast(f"已添加离线账户：{name}", "success")

    def _set_primary_ui(self, account: Account) -> None:
        target = set_primary_account(self.main.config, account)
        if target is None:
            self.main.toast("账户不存在，列表已刷新", "info")
            self.refresh_accounts()
            return
        self.main.config.save()
        self.main.account_changed.emit()
        self.main.toast(f"主账号已切换为：{target.name}", "success")

    def _open_skin_for(self, account: Account) -> None:
        opener = getattr(self.main, "open_skin_for_account", None)
        if callable(opener):
            opener(account)
        else:
            self.main.switch_page("skin")

    def _remove_account_ui(self, account: Account) -> None:
        accounts = load_accounts(self.main.config)
        if len(accounts) <= 1:
            self.main.toast("至少需要保留一个账户", "info")
            return
        was_primary = account_key(account) == str(
            self.main.config.primary_account or ""
        )
        dialog = ConfirmDialog(
            self.main,
            "移除账户",
            f"将从账号列表移除「{account.name}」。",
            primary_text="移除",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["red"],
            details=(
                "不会删除游戏存档或皮肤库图片。"
                + (" 这是当前主账号，移除后会自动切换到其他账户。" if was_primary else "")
            ),
        )
        if not dialog.exec():
            return
        if account.is_littleskin:
            try:
                from ...littleskin import load_account as load_littleskin_profile

                profile = load_littleskin_profile(self.main.config)
                if str(profile.uuid or "") == str(account.uuid or ""):
                    clear_littleskin_account(self.main.config)
            except Exception:
                pass
        remove_account(self.main.config, account)
        self.main.config.save()
        self.main.account_changed.emit()
        self.main.toast(f"已移除账户：{account.name}", "info")

    def _build_login_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 12)
        layout.setSpacing(0)
        layout.addLayout(
            self._card_header(
                "Microsoft 登录参数",
                "邮箱用来预填官方登录页，客户端 ID 决定正版登录还是旧版验证码登录；"
                "两项都只保存在本机。",
            )
        )
        layout.addSpacing(4)

        self.email_edit = QLineEdit(self.main.config.microsoft_email)
        self.email_edit.setMinimumWidth(300)
        self.email_edit.setPlaceholderText("name@example.com（可选）")
        self.email_edit.editingFinished.connect(self._save_email)
        layout.addWidget(
            self._row(
                "Microsoft 邮箱",
                "填写后会自动预填到 Microsoft 官方登录页，密码只在浏览器中输入。",
                self.email_edit,
            )
        )
        layout.addWidget(hline())

        client_box = QWidget()
        client_layout = QHBoxLayout(client_box)
        client_layout.setContentsMargins(0, 0, 0, 0)
        client_layout.setSpacing(6)
        self.client_edit = QLineEdit(self.main.config.microsoft_client_id)
        self.client_edit.setMinimumWidth(300)
        self.client_edit.setPlaceholderText(
            "客户端 ID（GUID 或 16 位应用 ID）"
        )
        self.client_edit.editingFinished.connect(self._save_client_id)
        portal_btn = QPushButton("Azure 门户")
        portal_btn.setObjectName("Ghost")
        portal_btn.setCursor(Qt.PointingHandCursor)
        portal_btn.clicked.connect(self._open_azure_portal)
        client_layout.addWidget(self.client_edit)
        client_layout.addWidget(portal_btn)
        layout.addWidget(
            self._row(
                "客户端 ID",
                "正版登录和令牌刷新需要应用客户端 ID；GUID 使用 Azure 应用，"
                "16 位应用 ID 使用旧版验证码登录。登录窗口中也可以临时改。",
                client_box,
            )
        )
        self.client_note = QLabel("")
        self.client_note.setObjectName("Tiny")
        self.client_note.setWordWrap(True)
        self.client_note.setContentsMargins(0, 0, 0, 8)
        self.client_note.setVisible(False)
        layout.addWidget(self.client_note)
        self.legacy_note = QLabel(
            "你选择的是 16 位旧版应用 ID。是否使用由你自行决定，"
            "启动器不对该应用 ID 的可用性、稳定性与安全性负责。"
        )
        self.legacy_note.setObjectName("Tiny")
        self.legacy_note.setWordWrap(True)
        self.legacy_note.setContentsMargins(0, 0, 0, 8)
        self.legacy_note.setVisible(False)
        layout.addWidget(self.legacy_note)

        help_label = QLabel(
            "首次使用：在 Azure 门户免费注册一个应用，添加平台“移动和桌面应用程序”，"
            "重定向 URI 填写 http://localhost，并启用“允许公共客户端流”，"
            "然后把“应用程序(客户端) ID”填到上方。客户端 ID 和邮箱只保存在本机，"
            "密码不会经过启动器，登录令牌使用 Windows DPAPI 加密。"
            "如果你填写 16 位旧版应用 ID，启动器会改用旧版验证码登录；"
            "该方式由你自行选择并承担风险，启动器不对其可用性与安全性负责。"
        )
        help_label.setObjectName("Tiny")
        help_label.setWordWrap(True)
        help_label.setContentsMargins(0, 8, 0, 4)
        layout.addWidget(help_label)
        return card

    def _build_game_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 10)
        layout.setSpacing(0)
        layout.addLayout(
            self._card_header("游戏设置", "这些设置会应用到下一次启动。")
        )
        layout.addSpacing(4)

        game_dir_box = QWidget()
        game_dir_layout = QHBoxLayout(game_dir_box)
        game_dir_layout.setContentsMargins(0, 0, 0, 0)
        game_dir_layout.setSpacing(6)
        self.game_dir = QLineEdit(str(self.main.config.game_path))
        self.game_dir.setReadOnly(True)
        self.game_dir.setMinimumWidth(320)
        browse_dir = icon_button("folder", "选择游戏目录")
        browse_dir.clicked.connect(self._browse_game_dir)
        open_dir = icon_button("chevron-right", "打开游戏目录")
        open_dir.clicked.connect(self.main.open_game_dir)
        game_dir_layout.addWidget(self.game_dir)
        game_dir_layout.addWidget(browse_dir)
        game_dir_layout.addWidget(open_dir)
        layout.addWidget(
            self._row(
                "游戏目录",
                "存放 versions、libraries 和 assets；默认在启动器目录下的 minecraft 文件夹。",
                game_dir_box,
            )
        )
        layout.addWidget(hline())

        isolation_box = QWidget()
        isolation_layout = QHBoxLayout(isolation_box)
        isolation_layout.setContentsMargins(0, 0, 0, 0)
        self.isolation_switch = Switch()
        self.isolation_switch.setChecked(bool(self.main.config.version_isolation))
        self.isolation_switch.toggled.connect(self._save_isolation)
        isolation_layout.addWidget(self.isolation_switch)
        layout.addWidget(
            self._row(
                "版本隔离",
                "每个版本以 versions/<版本名> 为独立游戏目录，Mod、存档和配置互不影响。"
                "切换后已有的公共 mods 不会被自动移动。",
                isolation_box,
            )
        )
        layout.addWidget(hline())

        memory_box = QWidget()
        memory_layout = QHBoxLayout(memory_box)
        memory_layout.setContentsMargins(0, 0, 0, 0)
        memory_layout.setSpacing(12)
        self.memory_slider = QSlider(Qt.Horizontal)
        self.memory_slider.setFixedWidth(250)
        self.memory_slider.setSingleStep(512)
        self.memory_slider.setPageStep(1024)
        max_mem = max(4096, min(32768, _total_ram_mb() - 2048))
        self._memory_max = max_mem
        self.memory_slider.setRange(512, max_mem)
        value = max(512, min(max_mem, int(self.main.config.memory_mb)))
        self.memory_slider.setValue(value)
        self.memory_slider.valueChanged.connect(self._on_memory_slider)
        self.memory_spin = QSpinBox()
        self.memory_spin.setRange(512, max_mem)
        self.memory_spin.setSingleStep(512)
        self.memory_spin.setSuffix(" MB")
        self.memory_spin.setKeyboardTracking(False)
        self.memory_spin.setFixedWidth(112)
        self.memory_spin.setValue(value)
        self.memory_spin.setToolTip(
            "可以直接输入精确内存，例如 6144；留出 2 GB 给系统更稳。"
        )
        self.memory_spin.valueChanged.connect(self._on_memory_spin)
        self.memory_value = QLabel("")
        self.memory_value.setFixedWidth(132)
        self.memory_value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.memory_value.setStyleSheet("font-weight: 700;")
        memory_layout.addWidget(self.memory_slider)
        memory_layout.addWidget(self.memory_spin)
        memory_layout.addWidget(self.memory_value)
        self._apply_memory(value)
        layout.addWidget(
            self._row(
                "游戏内存",
                "分配过多内存反而可能增加回收停顿，推荐 4-8 GB；"
                "也可以直接输入精确值。内存不足异常退出后会自动上调一档。",
                memory_box,
            )
        )
        layout.addWidget(hline())

        java_box = QWidget()
        java_layout = QHBoxLayout(java_box)
        java_layout.setContentsMargins(0, 0, 0, 0)
        java_layout.setSpacing(6)
        self.java_combo = QComboBox()
        self.java_combo.setMinimumWidth(360)
        self.java_combo.currentIndexChanged.connect(self._on_java_changed)
        browse_java = icon_button("folder", "手动选择 java.exe")
        browse_java.clicked.connect(self._browse_java)
        refresh_java = icon_button("refresh", "重新检测 Java")
        refresh_java.clicked.connect(self._rescan_java)
        java_layout.addWidget(self.java_combo)
        java_layout.addWidget(browse_java)
        java_layout.addWidget(refresh_java)
        self.java_row = self._row(
            "Java 运行环境",
            "自动选择会匹配版本所需的最低 Java 版本。",
            java_box,
        )
        layout.addWidget(self.java_row)
        self.java_hint = QLabel("尚未检测 Java。")
        self.java_hint.setObjectName("Tiny")
        self.java_hint.setWordWrap(True)
        self.java_hint.setContentsMargins(0, 0, 0, 8)
        layout.addWidget(self.java_hint)

        layout.addWidget(hline())
        self.jvm_edit = QLineEdit(self.main.config.jvm_args)
        self.jvm_edit.setFixedWidth(360)
        self.jvm_edit.setPlaceholderText("留空即可，例如 -XX:+UseG1GC")
        self.jvm_edit.editingFinished.connect(self._save_jvm_args)
        layout.addWidget(
            self._row("额外 JVM 参数", "启动游戏时附加到 Java 命令行的参数。", self.jvm_edit)
        )
        return card

    def _build_chat_privacy_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 10)
        layout.setSpacing(0)
        layout.addLayout(
            self._card_header(
                "实验功能 · 聊天隐私与账号限制",
                "组件独立发布，默认关闭；开启后由启动器下载并校验，不随安装包分发。",
            )
        )
        layout.addSpacing(4)

        control = QWidget()
        control_layout = QHBoxLayout(control)
        control_layout.setContentsMargins(0, 0, 0, 0)
        control_layout.setSpacing(6)
        self.chat_privacy_switch = Switch()
        self.chat_privacy_switch.setChecked(
            bool(getattr(self.main.config, "chat_privacy_enabled", False))
        )
        self.chat_privacy_switch.toggled.connect(self._on_chat_privacy_toggled)
        self.chat_privacy_refresh = icon_button("refresh", "重新检查并下载组件")
        self.chat_privacy_refresh.clicked.connect(self._refresh_chat_privacy)
        control_layout.addWidget(self.chat_privacy_switch)
        control_layout.addWidget(self.chat_privacy_refresh)
        layout.addWidget(
            self._row(
                "发送不带签名的聊天消息",
                "适用于 1.19.1 及以后的原版、Fabric、Quilt、Forge、NeoForge 客户端。",
                control,
            )
        )

        unlock_control = QWidget()
        unlock_layout = QHBoxLayout(unlock_control)
        unlock_layout.setContentsMargins(0, 0, 0, 0)
        unlock_layout.setSpacing(6)
        self.account_unlock_switch = Switch()
        self.account_unlock_switch.setChecked(
            bool(getattr(self.main.config, "account_unlock_enabled", False))
        )
        self.account_unlock_switch.toggled.connect(self._on_account_unlock_toggled)
        unlock_layout.addWidget(self.account_unlock_switch)
        layout.addWidget(
            self._row(
                "解锁账号级聊天/多人限制",
                "忽略账号属性里的限制标记和封禁详情，只影响客户端判断。",
                unlock_control,
            )
        )

        self.chat_privacy_hint = QLabel("")
        self.chat_privacy_hint.setObjectName("Tiny")
        self.chat_privacy_hint.setWordWrap(True)
        self.chat_privacy_hint.setContentsMargins(0, 2, 0, 8)
        layout.addWidget(self.chat_privacy_hint)

        note = QLabel(
            "聊天隐私：消息不附带 Mojang 签名后，服务器无法凭聊天记录生成可上报的举报凭据。\n"
            "账号限制：忽略账号属性里的聊天、多人、Realms 限制标记与封禁详情，"
            "客户端不再显示账号受限界面。\n"
            "限制：只改客户端判断。服务器仍可按 UUID、名称或 IP 拒绝登录或封禁；"
            "登录封禁、Realms 服务端校验、白名单/黑名单都不受影响；"
            "不能解封账号，也不能绕过正版验证。服务器开启 enforce-secure-profile=true 时，"
            "1.19.1/1.19.2 会拒绝登录，1.19.3 及以后会禁用聊天；组件不会绕过。\n"
            "风险：实验功能，可能违反 Mojang 服务条款；游戏或认证库更新后可能失效，"
            "失效时游戏仍会正常启动。组件不读取聊天内容，也不会上传任何数据。"
        )
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        note.setContentsMargins(0, 0, 0, 12)
        layout.addWidget(note)

        self._chat_release: chat_privacy.ChatAgentRelease | None = None
        self._chat_manifest_worker: ChatAgentManifestWorker | None = None
        self._chat_download_worker: ChatAgentDownloadWorker | None = None
        self._chat_enable_after = False
        self._unlock_enable_after = False
        self._chat_prev_enabled = False
        self._unlock_prev_enabled = False
        self._chat_force_download = False
        self._update_chat_privacy_hint()
        return card

    def _build_launcher_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 10)
        layout.setSpacing(0)
        layout.addLayout(
            self._card_header("下载与更新", "下载源、线程和启动器自身的更新。")
        )
        layout.addSpacing(4)

        self.source_combo = QComboBox()
        self.source_combo.setFixedWidth(280)
        self.source_combo.addItem("智能加速（自动测速，失败熔断）", "auto")
        self.source_combo.addItem("Mojang 官方源", "official")
        self.source_combo.addItem("BMCLAPI 镜像（国内加速）", "bmclapi")
        index = self.source_combo.findData(self.main.config.download_source)
        self.source_combo.setCurrentIndex(max(0, index))
        self.source_combo.currentIndexChanged.connect(self._save_source)
        layout.addWidget(
            self._row(
                "下载源",
                "智能加速会自动测速选择更快的线路；连续失败会熔断 5 分钟并切换另一条，恢复后自动重新启用。",
                self.source_combo,
            )
        )
        layout.addWidget(hline())

        self.thread_combo = QComboBox()
        self.thread_combo.setFixedWidth(150)
        thread_values = [4, 8, 12, 16, 24, 32, 48, 64]
        current_threads = int(self.main.config.download_threads)
        if current_threads not in thread_values:
            thread_values.append(current_threads)
            thread_values.sort()
        for value in thread_values:
            self.thread_combo.addItem(f"{value} 线程", value)
        thread_index = self.thread_combo.findData(current_threads)
        self.thread_combo.setCurrentIndex(max(0, thread_index))
        self.thread_combo.currentIndexChanged.connect(self._save_threads)
        layout.addWidget(
            self._row(
                "下载线程",
                "单个文件最多使用的分段连接数（上限 64）；"
                "同时下载多个文件时会按任务数自动分摊。",
                self.thread_combo,
            )
        )
        layout.addWidget(hline())

        self.download_mode_combo = QComboBox()
        self.download_mode_combo.setFixedWidth(280)
        for mode in scheduler.MODES:
            self.download_mode_combo.addItem(
                scheduler.MODE_LABELS.get(mode, mode), mode
            )
        mode_index = self.download_mode_combo.findData(
            self.main.config.download_mode
        )
        self.download_mode_combo.setCurrentIndex(max(0, mode_index))
        self.download_mode_combo.currentIndexChanged.connect(
            self._save_download_mode
        )
        layout.addWidget(
            self._row(
                "下载调度",
                "自动模式跟随网络档位调整总连接数；省流、均衡、高速为固定档位，"
                "多个下载任务共用同一份连接预算，避免互相拖慢。",
                self.download_mode_combo,
            )
        )
        layout.addWidget(hline())

        self.connection_cap_spin = QSpinBox()
        self.connection_cap_spin.setFixedWidth(150)
        self.connection_cap_spin.setRange(4, 128)
        self.connection_cap_spin.setSingleStep(4)
        self.connection_cap_spin.setSuffix(" 条")
        cap_value = int(self.main.config.download_connection_cap or 0) or 32
        self.connection_cap_spin.setValue(max(4, min(128, cap_value)))
        self.connection_cap_spin.setEnabled(
            self.main.config.download_mode == "custom"
        )
        self.connection_cap_spin.valueChanged.connect(
            self._save_connection_cap
        )
        layout.addWidget(
            self._row(
                "连接上限（高级）",
                "仅在“自定义”调度下生效：限制启动器所有下载任务合计的"
                "并发连接数，改完立即生效。",
                self.connection_cap_spin,
            )
        )
        layout.addWidget(hline())

        route_box = QWidget()
        route_layout = QVBoxLayout(route_box)
        route_layout.setContentsMargins(0, 0, 0, 0)
        route_layout.setSpacing(6)
        route_buttons = QHBoxLayout()
        route_buttons.setContentsMargins(0, 0, 0, 0)
        route_buttons.setSpacing(8)
        self.route_btn = QPushButton("一键线路诊断")
        self.route_btn.setObjectName("Secondary")
        self.route_btn.setCursor(Qt.PointingHandCursor)
        self.route_btn.setIcon(icons.icon("globe", colors()["accent"], 14))
        self.route_btn.clicked.connect(self._diagnose_routes)
        self.route_apply_btn = QPushButton("应用建议")
        self.route_apply_btn.setObjectName("Ghost")
        self.route_apply_btn.setCursor(Qt.PointingHandCursor)
        self.route_apply_btn.setVisible(False)
        self.route_apply_btn.clicked.connect(self._apply_route_suggestion)
        route_buttons.addWidget(self.route_btn)
        route_buttons.addWidget(self.route_apply_btn)
        route_buttons.addStretch(1)
        route_layout.addLayout(route_buttons)
        self.route_hint = QLabel("")
        self.route_hint.setObjectName("Tiny")
        self.route_hint.setWordWrap(True)
        self.route_hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.route_hint.setVisible(False)
        route_layout.addWidget(self.route_hint)
        layout.addWidget(
            self._row(
                "线路诊断",
                "本机依次测试 Mojang、BMCLAPI、Modrinth、CurseForge、Maven、"
                "Paper 的可达性、首字节、实测吞吐和限流情况，给出下载源建议。"
                "只发公开探测请求，不含令牌、账户信息和完整 URL；换网络或下载"
                "变慢时可以跑一次。",
                route_box,
                wide=True,
            )
        )
        layout.addWidget(hline())

        cache_box = QWidget()
        cache_layout = QVBoxLayout(cache_box)
        cache_layout.setContentsMargins(0, 0, 0, 0)
        cache_layout.setSpacing(6)
        cache_top = QHBoxLayout()
        cache_top.setSpacing(8)
        self.content_cache_switch = Switch()
        self.content_cache_switch.setChecked(
            bool(self.main.config.content_cache_enabled)
        )
        self.content_cache_switch.toggled.connect(self._save_content_cache)
        self.cache_size_combo = QComboBox()
        self.cache_size_combo.setFixedWidth(120)
        size_values = [2048, 4096, 8192, 16384, 32768, 65536]
        current_limit = int(self.main.config.content_cache_limit_mb or 0) or 8192
        if current_limit not in size_values:
            size_values.append(current_limit)
            size_values.sort()
        for value in size_values:
            self.cache_size_combo.addItem(f"{value // 1024} GB", value)
        limit_index = self.cache_size_combo.findData(current_limit)
        self.cache_size_combo.setCurrentIndex(max(0, limit_index))
        self.cache_size_combo.setEnabled(
            self.main.config.content_cache_enabled
        )
        self.cache_size_combo.currentIndexChanged.connect(
            self._save_cache_limit
        )
        cache_top.addWidget(self.content_cache_switch)
        cache_top.addWidget(self.cache_size_combo)
        cache_top.addStretch(1)
        cache_layout.addLayout(cache_top)
        cache_bottom = QHBoxLayout()
        cache_bottom.setSpacing(8)
        self.cache_usage = QLabel("点击检查查看当前占用")
        self.cache_usage.setObjectName("Tiny")
        self.cache_usage.setWordWrap(True)
        self.cache_check_btn = QPushButton("检查")
        self.cache_check_btn.setObjectName("Secondary")
        self.cache_check_btn.setCursor(Qt.PointingHandCursor)
        self.cache_check_btn.setIcon(
            icons.icon("refresh", colors()["text2"], 14)
        )
        self.cache_check_btn.clicked.connect(self._check_cache_usage)
        self.cache_clear_btn = QPushButton("清理")
        self.cache_clear_btn.setObjectName("Secondary")
        self.cache_clear_btn.setCursor(Qt.PointingHandCursor)
        self.cache_clear_btn.setIcon(
            icons.icon("trash", colors()["text2"], 14)
        )
        self.cache_clear_btn.clicked.connect(self._clear_cache_usage)
        cache_bottom.addWidget(self.cache_usage, 1)
        cache_bottom.addWidget(self.cache_check_btn)
        cache_bottom.addWidget(self.cache_clear_btn)
        cache_layout.addLayout(cache_bottom)
        layout.addWidget(
            self._row(
                "内容缓存",
                "按 SHA-1 保存下载过的 jar 与资源文件，重复安装、切换版本或"
                "导入整合包时直接复用，不再联网。缓存位于 cache/content，"
                "超出上限会自动清理最久未用的文件。",
                cache_box,
                wide=True,
            )
        )
        layout.addWidget(hline())

        lan_box = QWidget()
        lan_layout = QVBoxLayout(lan_box)
        lan_layout.setContentsMargins(0, 0, 0, 0)
        lan_layout.setSpacing(6)
        lan_top = QHBoxLayout()
        lan_top.setSpacing(8)
        self.lan_switch = Switch()
        self.lan_switch.setChecked(bool(self.main.config.lan_cache_enabled))
        self.lan_switch.toggled.connect(self._save_lan_cache)
        lan_top.addWidget(self.lan_switch)
        lan_top.addWidget(QLabel("端口"))
        self.lan_port = QSpinBox()
        self.lan_port.setRange(1024, 65535)
        self.lan_port.setValue(int(self.main.config.lan_cache_port or 39271))
        self.lan_port.setFixedWidth(96)
        self.lan_port.setEnabled(bool(self.main.config.lan_cache_enabled))
        self.lan_port.editingFinished.connect(self._save_lan_port)
        lan_top.addWidget(self.lan_port)
        lan_top.addStretch(1)
        lan_layout.addLayout(lan_top)
        self.lan_peers = QLineEdit(str(self.main.config.lan_cache_peers or ""))
        self.lan_peers.setPlaceholderText(
            "邻居地址，可选，例如 http://192.168.1.10:39271,http://192.168.1.11:39271"
        )
        self.lan_peers.setEnabled(bool(self.main.config.lan_cache_enabled))
        self.lan_peers.editingFinished.connect(self._save_lan_peers)
        lan_layout.addWidget(self.lan_peers)
        layout.addWidget(
            self._row(
                "局域网缓存",
                "开启后把本机 cache/content 中已校验的文件通过局域网分享，"
                "并在联网前先按 SHA-1 询问邻居，命中就直接复用。默认关闭，"
                "只建议在信任的家庭/宿舍局域网开启；分享 Mod 文件仍需遵守"
                "对应第三方许可证，不包含账户令牌和下载链接。",
                lan_box,
                wide=True,
            )
        )
        layout.addWidget(hline())

        self.cleanup_btn = QPushButton("清理下载残留")
        self.cleanup_btn.setObjectName("Secondary")
        self.cleanup_btn.setCursor(Qt.PointingHandCursor)
        self.cleanup_btn.setIcon(icons.icon("trash", colors()["text2"], 14))
        self.cleanup_btn.clicked.connect(self._cleanup_partials)
        layout.addWidget(
            self._row(
                "下载残留",
                "安装或 Mod 下载被取消后，可能会留下 .part 等临时分片文件。",
                self.cleanup_btn,
            )
        )
        layout.addWidget(hline())

        update_box = QWidget()
        update_layout = QHBoxLayout(update_box)
        update_layout.setContentsMargins(0, 0, 0, 0)
        update_layout.setSpacing(8)
        self.update_status = QLabel(self.main.update_state_text)
        self.update_status.setObjectName("Tiny")
        self.update_status.setMinimumWidth(150)
        self.update_status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.update_btn = QPushButton("检查更新")
        self.update_btn.setObjectName("Secondary")
        self.update_btn.setCursor(Qt.PointingHandCursor)
        self.update_btn.setIcon(icons.icon("refresh", colors()["text2"], 14))
        self.update_btn.clicked.connect(self._check_updates)
        self.site_btn = QPushButton("下载站")
        self.site_btn.setObjectName("Ghost")
        self.site_btn.setCursor(Qt.PointingHandCursor)
        self.site_btn.setIcon(icons.icon("download", colors()["text2"], 14))
        self.site_btn.clicked.connect(self._open_update_site)
        update_layout.addWidget(self.update_status)
        update_layout.addWidget(self.update_btn)
        update_layout.addWidget(self.site_btn)
        layout.addWidget(
            self._row(
                "启动器更新",
                f"当前 v{APP_VERSION}。更新只替换启动器代码，游戏版本、Mod、"
                "账户、好友和设置都会原样保留。",
                update_box,
            )
        )
        layout.addWidget(hline())

        auto_update_box = QWidget()
        auto_update_layout = QHBoxLayout(auto_update_box)
        auto_update_layout.setContentsMargins(0, 0, 0, 0)
        self.update_auto_switch = Switch()
        self.update_auto_switch.setChecked(
            bool(self.main.config.update_auto_check)
        )
        self.update_auto_switch.toggled.connect(self._save_update_auto)
        auto_update_layout.addWidget(self.update_auto_switch)
        layout.addWidget(
            self._row(
                "启动时检查更新",
                "打开启动器后自动读取一次更新清单，有新版时再询问你。",
                auto_update_box,
            )
        )
        layout.addWidget(hline())

        update_url_box = QWidget()
        update_url_layout = QHBoxLayout(update_url_box)
        update_url_layout.setContentsMargins(0, 0, 0, 0)
        update_url_layout.setSpacing(6)
        self.update_url_edit = QLineEdit(DEFAULT_UPDATE_URL)
        self.update_url_edit.setMinimumWidth(330)
        self.update_url_edit.setReadOnly(True)
        self.update_url_edit.setToolTip("更新源固定为 Darkitten Launcher 官方 GitHub Pages 地址")
        update_url_layout.addWidget(self.update_url_edit)
        layout.addWidget(
            self._row(
                "更新源",
                "固定使用 GitHub Pages 官方更新清单，不再请求旧的本机或临时托管地址。",
                update_url_box,
            )
        )
        layout.addWidget(hline())

        feedback_box = QWidget()
        feedback_layout = QHBoxLayout(feedback_box)
        feedback_layout.setContentsMargins(0, 0, 0, 0)
        feedback_layout.setSpacing(8)
        bug_btn = QPushButton("Bug 反馈")
        bug_btn.setObjectName("Secondary")
        bug_btn.setCursor(Qt.PointingHandCursor)
        bug_btn.setIcon(icons.icon("message", colors()["text2"], 14))
        bug_btn.clicked.connect(lambda: self.main.open_feedback_dialog("bug"))
        idea_btn = QPushButton("改进建议")
        idea_btn.setObjectName("Ghost")
        idea_btn.setCursor(Qt.PointingHandCursor)
        idea_btn.setIcon(icons.icon("message", colors()["text2"], 14))
        idea_btn.clicked.connect(
            lambda: self.main.open_feedback_dialog("suggestion")
        )
        feedback_layout.addWidget(bug_btn)
        feedback_layout.addWidget(idea_btn)
        layout.addWidget(
            self._row(
                "猫猫意见箱",
                "反馈会进入启动器收件箱和网站反馈中心；反馈中心离线时可改用 GitHub 或邮件。",
                feedback_box,
            )
        )
        layout.addWidget(hline())
        return card

    def _build_appearance_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 10)
        layout.setSpacing(0)
        layout.addLayout(
            self._card_header("外观与背景", "主题、配色和背景图，改完立即生效。")
        )
        layout.addSpacing(4)

        theme_box = QWidget()
        theme_layout = QHBoxLayout(theme_box)
        theme_layout.setContentsMargins(0, 0, 0, 0)
        self.theme_seg = SegmentedControl()
        self.theme_seg.add_item("浅色", "light")
        self.theme_seg.add_item("深色", "dark")
        self.theme_seg.set_value(self.main.config.theme)
        self.theme_seg.changed.connect(self._save_theme)
        theme_layout.addWidget(self.theme_seg)
        layout.addWidget(
            self._row("界面主题", "切换启动器的浅色或深色外观。", theme_box)
        )
        layout.addWidget(hline())

        palette_box = QWidget()
        palette_layout = QHBoxLayout(palette_box)
        palette_layout.setContentsMargins(0, 0, 0, 0)
        palette_layout.setSpacing(6)
        self.palette_group = []
        for palette_id in theme.palette_ids():
            button = QPushButton(theme.palette_name(palette_id))
            button.setObjectName("Ghost")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setChecked(palette_id == self.main.config.theme_palette)
            swatch = theme.colors(self.main.config.theme, palette_id)["accent"]
            button.setStyleSheet(
                f"QPushButton {{ border: 1px solid {swatch}; }}"
                f"QPushButton:checked {{ background: {swatch}; color: #FFFFFF; }}"
            )
            button.clicked.connect(
                lambda _checked=False, name=palette_id: self._save_palette(name)
            )
            self.palette_group.append((palette_id, button))
            palette_layout.addWidget(button)
        palette_layout.addStretch(1)
        layout.addWidget(
            self._row(
                "主题配色",
                "每套配色带自己的底色、卡片和强调色，切过去整个界面都会换；"
                "再点一次当前配色不会做任何改动。",
                palette_box,
            )
        )
        layout.addWidget(hline())

        accent_box = QWidget()
        accent_layout = QHBoxLayout(accent_box)
        accent_layout.setContentsMargins(0, 0, 0, 0)
        accent_layout.setSpacing(6)
        self.accent_btn = QPushButton(self._accent_text())
        self.accent_btn.setObjectName("Secondary")
        self.accent_btn.setCursor(Qt.PointingHandCursor)
        self.accent_btn.setMinimumWidth(132)
        self.accent_btn.clicked.connect(self._pick_accent)
        self.accent_swatch = QLabel()
        self.accent_swatch.setFixedSize(18, 18)
        self._paint_accent_swatch(str(getattr(self.main.config, "theme_accent", "") or ""))
        accent_layout.addWidget(self.accent_swatch)
        accent_layout.addWidget(self.accent_btn)
        layout.addWidget(
            self._row(
                "自定义强调色",
                "挑一个颜色，按钮、进度条、选中态和主视觉渐变会一起跟着变；"
                "之后点上方任意一套配色就会切回那套配色的颜色。",
                accent_box,
            )
        )
        layout.addWidget(hline())

        custom_box = QWidget()
        custom_layout = QHBoxLayout(custom_box)
        custom_layout.setContentsMargins(0, 0, 0, 0)
        custom_layout.setSpacing(6)
        self.custom_color_buttons: dict[str, QPushButton] = {}
        for color_key, color_label in (
            ("bg", "底色"),
            ("card", "卡片"),
            ("text", "文字"),
        ):
            button = QPushButton(color_label)
            button.setObjectName("Secondary")
            button.setCursor(Qt.PointingHandCursor)
            button.setMinimumWidth(96)
            button.clicked.connect(
                lambda _checked=False, key=color_key: self._pick_custom_color(key)
            )
            self.custom_color_buttons[color_key] = button
            custom_layout.addWidget(button)
        reset_colors_btn = QPushButton("恢复默认")
        reset_colors_btn.setObjectName("Ghost")
        reset_colors_btn.setCursor(Qt.PointingHandCursor)
        reset_colors_btn.clicked.connect(self._reset_custom_colors)
        custom_layout.addWidget(reset_colors_btn)
        custom_layout.addStretch(1)
        layout.addWidget(
            self._row(
                "自定义界面配色",
                "除了强调色，还能单独改窗口底色、卡片和文字颜色；"
                "其余边框、悬停和输入框颜色会按明暗关系自动推导，"
                "不会出现字看不清的情况。点上方任意内置配色即可整体恢复。",
                custom_box,
            )
        )
        layout.addWidget(hline())

        recommended_box = QWidget()
        recommended_layout = QHBoxLayout(recommended_box)
        recommended_layout.setContentsMargins(0, 0, 0, 0)
        recommended_layout.setSpacing(8)
        self.recommended_btn = QPushButton("使用推荐设置")
        self.recommended_btn.setObjectName("Soft")
        self.recommended_btn.setCursor(Qt.PointingHandCursor)
        self.recommended_btn.setIcon(icons.icon("check", colors()["accent"], 14))
        self.recommended_btn.clicked.connect(self._apply_recommended_settings)
        recommended_layout.addWidget(self.recommended_btn)
        recommended_layout.addStretch(1)
        layout.addWidget(
            self._row(
                "推荐个性化",
                "套用作者现在使用的深色樱花方案：面板 88%、背景可见度 62%、"
                "封面显示并居中取景，同时开启游戏自动优化。"
                "不会替换你已选的背景图片。",
                recommended_box,
            )
        )
        layout.addWidget(hline())

        surface_box = QWidget()
        surface_layout = QVBoxLayout(surface_box)
        surface_layout.setContentsMargins(0, 0, 0, 0)
        surface_layout.setSpacing(6)
        self.surface_slider = QSlider(Qt.Horizontal)
        self.surface_slider.setRange(40, 100)
        self.surface_slider.setValue(
            int(getattr(self.main.config, "surface_opacity", 100) or 100)
        )
        self.surface_slider.setMinimumWidth(160)
        self.surface_slider.setSingleStep(1)
        self.surface_slider.setPageStep(5)
        self.surface_slider.valueChanged.connect(self._save_surface_opacity)
        self.surface_slider.sliderReleased.connect(self._commit_surface_opacity)
        self.surface_label = QLabel(f"{self.surface_slider.value()}%")
        self.surface_label.setObjectName("Tiny")
        self.surface_label.setMinimumWidth(38)
        surface_slider_row = QHBoxLayout()
        surface_slider_row.setContentsMargins(0, 0, 0, 0)
        surface_slider_row.setSpacing(10)
        surface_slider_row.addWidget(self.surface_slider, 1)
        surface_slider_row.addWidget(self.surface_label)
        surface_layout.addLayout(surface_slider_row)
        layout.addWidget(
            self._row(
                "面板不透明度",
                "调低后卡片和输入框会透出背景图，窗口底色保持不透明。"
                "没有设置背景图时几乎看不出差别。",
                surface_box,
                wide=True,
            )
        )
        layout.addWidget(hline())

        wallpaper_box = QWidget()
        wallpaper_layout = QVBoxLayout(wallpaper_box)
        wallpaper_layout.setContentsMargins(0, 0, 0, 0)
        wallpaper_layout.setSpacing(6)
        self.wallpaper_label = QLabel(self._wallpaper_text())
        self.wallpaper_label.setObjectName("Tiny")
        self.wallpaper_label.setMinimumWidth(140)
        pick_btn = QPushButton("选择图片")
        pick_btn.setObjectName("Secondary")
        pick_btn.setCursor(Qt.PointingHandCursor)
        pick_btn.clicked.connect(self._pick_wallpaper)
        clear_btn = QPushButton("清除")
        clear_btn.setObjectName("Ghost")
        clear_btn.setCursor(Qt.PointingHandCursor)
        clear_btn.clicked.connect(self._clear_wallpaper)
        self.wallpaper_mode_combo = QComboBox()
        for key, label in wallpaper.MODES.items():
            self.wallpaper_mode_combo.addItem(label, key)
        index = self.wallpaper_mode_combo.findData(
            getattr(self.main.config, "background_mode", "cover")
        )
        self.wallpaper_mode_combo.setCurrentIndex(max(0, index))
        self.wallpaper_mode_combo.currentIndexChanged.connect(self._save_wallpaper_mode)
        self.wallpaper_opacity = QSlider(Qt.Horizontal)
        self.wallpaper_opacity.setRange(0, 100)
        self.wallpaper_opacity.setValue(
            int(getattr(self.main.config, "background_opacity", 28))
        )
        self.wallpaper_opacity.setMinimumWidth(160)
        self.wallpaper_opacity.setSingleStep(1)
        self.wallpaper_opacity.setPageStep(5)
        self.wallpaper_opacity.valueChanged.connect(self._save_wallpaper_opacity)
        self.wallpaper_opacity.sliderReleased.connect(
            self._commit_wallpaper_opacity
        )
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        head.addWidget(pick_btn)
        head.addWidget(clear_btn)
        head.addWidget(self.wallpaper_mode_combo)
        head.addWidget(self.wallpaper_label, 1)
        wallpaper_layout.addLayout(head)
        wallpaper_layout.addLayout(
            self._slider_row("可见度", self.wallpaper_opacity, "%")
        )
        layout.addWidget(
            self._row(
                "自定义背景",
                "上传自己的图片当启动器背景（PNG / JPG / WebP）；"
                "滑块控制原图可见度，显示方式决定要不要裁切。",
                wallpaper_box,
                wide=True,
            )
        )
        layout.addWidget(hline())

        bg_tune_box = QWidget()
        bg_tune_layout = QVBoxLayout(bg_tune_box)
        bg_tune_layout.setContentsMargins(0, 0, 0, 0)
        bg_tune_layout.setSpacing(6)
        self.bg_zoom_slider = self._tune_slider(
            "background_zoom", 50, 200, 100, self._save_bg_zoom, "%"
        )
        self.bg_x_slider = self._tune_slider(
            "background_x", 0, 100, 50, self._save_bg_x, None
        )
        self.bg_y_slider = self._tune_slider(
            "background_y", 0, 100, 50, self._save_bg_y, None
        )
        reset_btn = QPushButton("复位")
        reset_btn.setObjectName("Ghost")
        reset_btn.setCursor(Qt.PointingHandCursor)
        reset_btn.clicked.connect(self._reset_bg_tune)
        for label, slider, unit in (
            ("缩放", self.bg_zoom_slider, "%"),
            ("左右", self.bg_x_slider, ""),
            ("上下", self.bg_y_slider, ""),
        ):
            bg_tune_layout.addLayout(self._slider_row(label, slider, unit))
        reset_layout = QHBoxLayout()
        reset_layout.setContentsMargins(0, 0, 0, 0)
        reset_layout.addStretch(1)
        reset_layout.addWidget(reset_btn)
        bg_tune_layout.addLayout(reset_layout)
        layout.addWidget(
            self._row(
                "背景调整",
                "缩放控制原图放多大（50%–200%）；左右、上下用来挪动取景位置，"
                "50 是居中。",
                bg_tune_box,
                wide=True,
            )
        )
        layout.addWidget(hline())
        return card

    def _build_behavior_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 10)
        layout.setSpacing(0)
        layout.addLayout(
            self._card_header("行为与优化", "关窗方式、托盘和游戏进程调整。")
        )
        layout.addSpacing(4)

        game_bg_box = QWidget()
        game_bg_layout = QHBoxLayout(game_bg_box)
        game_bg_layout.setContentsMargins(0, 0, 0, 0)
        self.launch_bg_switch = Switch()
        self.launch_bg_switch.setChecked(
            bool(getattr(self.main.config, "launch_background", True))
        )
        self.launch_bg_switch.toggled.connect(self._save_launch_background)
        game_bg_layout.addWidget(self.launch_bg_switch)
        layout.addWidget(
            self._row(
                "游戏后台优化",
                "游戏切到后台时自动让出 CPU 与磁盘优先级，切回前台立刻恢复正常，"
                "不会清理游戏内存。开启后对前台帧率没有影响；下次启动生效。",
                game_bg_box,
            )
        )
        layout.addWidget(hline())

        auto_optimize_box = QWidget()
        auto_optimize_layout = QHBoxLayout(auto_optimize_box)
        auto_optimize_layout.setContentsMargins(0, 0, 0, 0)
        self.auto_optimize_switch = Switch()
        self.auto_optimize_switch.setChecked(
            bool(getattr(self.main.config, "game_auto_optimize", True))
        )
        self.auto_optimize_switch.toggled.connect(self._save_auto_optimize)
        auto_optimize_layout.addWidget(self.auto_optimize_switch)
        layout.addWidget(
            self._row(
                "游戏自动优化",
                "游戏一启动就自动把进程优先级提到“高于正常”；运行中检测到窗口"
                "卡住或未响应时临时再提高一档，恢复后自动还原。不会清理内存、"
                "不注入游戏，关掉后完全不做进程调整；下次启动生效。",
                auto_optimize_box,
            )
        )
        layout.addWidget(hline())

        background_box = QWidget()
        background_layout = QHBoxLayout(background_box)
        background_layout.setContentsMargins(0, 0, 0, 0)
        self.background_switch = Switch()
        self.background_switch.setChecked(
            bool(getattr(self.main.config, "background_enabled", True))
        )
        self.background_switch.toggled.connect(self._save_background)
        background_layout.addWidget(self.background_switch)
        layout.addWidget(
            self._row(
                "后台运行",
                "关闭窗口时留在系统托盘，下载、安装和服务端继续运行；"
                "从托盘菜单可以真正退出。",
                background_box,
            )
        )
        layout.addWidget(hline())

        self.shortcut_btn = QPushButton("创建桌面快捷方式")
        self.shortcut_btn.setObjectName("Secondary")
        self.shortcut_btn.setCursor(Qt.PointingHandCursor)
        self.shortcut_btn.setIcon(icons.icon("desktop", colors()["text2"], 14))
        self.shortcut_btn.clicked.connect(self._create_shortcut)
        layout.addWidget(
            self._row(
                "桌面快捷方式",
                "在桌面放一个带 DKL 图标的启动入口；第一次启动时也会询问一次。",
                self.shortcut_btn,
            )
        )
        layout.addWidget(hline())

        auto_box = QWidget()
        auto_layout = QHBoxLayout(auto_box)
        auto_layout.setContentsMargins(0, 0, 0, 0)
        self.auto_switch = Switch()
        self.auto_switch.setChecked(bool(self.main.config.auto_complete))
        self.auto_switch.toggled.connect(self._save_auto)
        auto_layout.addWidget(self.auto_switch)
        layout.addWidget(
            self._row(
                "启动前自动补全",
                "文件缺失时自动下载，完成后继续启动，不再弹窗询问。",
                auto_box,
            )
        )
        return card

    def _build_snapshot_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(10)
        layout.addLayout(
            self._card_header(
                "世界与配置快照",
                "把当前版本的世界、Mod 配置和选项打包备份，改崩了可以一键回到之前的状态。"
                "所有版本的备份都能在「备份管理」里还原或清理。",
            )
        )

        buttons = QWidget()
        row = QHBoxLayout(buttons)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.snapshot_create_btn = QPushButton("创建快照")
        self.snapshot_create_btn.setObjectName("Primary")
        self.snapshot_create_btn.setCursor(Qt.PointingHandCursor)
        self.snapshot_create_btn.clicked.connect(self._create_snapshot)
        self.snapshot_manage_btn = QPushButton("当前版本快照")
        self.snapshot_manage_btn.setObjectName("Secondary")
        self.snapshot_manage_btn.setCursor(Qt.PointingHandCursor)
        self.snapshot_manage_btn.clicked.connect(self._open_snapshot_dialog)
        self.snapshot_open_btn = QPushButton("打开备份目录")
        self.snapshot_open_btn.setObjectName("Ghost")
        self.snapshot_open_btn.setCursor(Qt.PointingHandCursor)
        self.snapshot_open_btn.clicked.connect(self._open_snapshot_folder)
        self.backup_manage_btn = QPushButton("备份管理")
        self.backup_manage_btn.setObjectName("Secondary")
        self.backup_manage_btn.setCursor(Qt.PointingHandCursor)
        self.backup_manage_btn.setIcon(icons.icon("restore", colors()["text2"], 14))
        self.backup_manage_btn.clicked.connect(self._open_backup_manager)
        row.addWidget(self.snapshot_create_btn)
        row.addWidget(self.snapshot_manage_btn)
        row.addWidget(self.snapshot_open_btn)
        row.addWidget(self.backup_manage_btn)
        row.addStretch(1)
        layout.addWidget(buttons)

        self.snapshot_hint = QLabel("")
        self.snapshot_hint.setObjectName("Tiny")
        self.snapshot_hint.setWordWrap(True)
        layout.addWidget(self.snapshot_hint)
        self._refresh_snapshot_hint()
        return card

    def _snapshot_target(self, notify: bool = False) -> tuple[str, Path] | None:
        version = str(
            getattr(self.main, "selected_version", "")
            or self.main.config.last_version
            or ""
        )
        if not version:
            if notify:
                self.main.toast("请先选择一个游戏版本", "info")
            return None
        game_path = Path(self.main.config.version_game_path(version))
        if not game_path.is_dir():
            if notify:
                self.main.toast(f"版本目录不存在：{version}", "error")
            return None
        return version, game_path

    def _refresh_snapshot_hint(self) -> None:
        if not hasattr(self, "snapshot_hint"):
            return
        target = self._snapshot_target()
        if target is None:
            self.snapshot_hint.setText("选择游戏版本后即可创建快照。")
            return
        version, game_path = target
        snapshots = list_snapshots(game_path)
        if not snapshots:
            self.snapshot_hint.setText(
                f"{version} · 还没有快照。安装新 Mod 或改配置前建议先备份一次。"
            )
            return
        latest = snapshots[0]
        self.snapshot_hint.setText(
            f"{version} · 共 {len(snapshots)} 个快照 · 最近 {latest.created_text}"
            f" · {latest.size_text}"
        )

    def _create_snapshot(self) -> None:
        if self._snapshot_create_worker is not None:
            self.main.toast("快照正在创建，请稍候", "info")
            return
        target = self._snapshot_target(notify=True)
        if target is None:
            return
        version, game_path = target
        worker = SnapshotCreateWorker(game_path, version, parent=self)
        self._snapshot_create_worker = worker
        worker.finished.connect(self._on_snapshot_created)
        self.snapshot_create_btn.setEnabled(False)
        self.snapshot_create_btn.setText("正在打包…")
        self.main.set_status("正在创建世界与配置快照…", "busy")
        self.main.log(f"开始创建 {version} 的世界与配置快照")
        worker.start()

    def _on_snapshot_created(self, success: bool, message: str, info) -> None:
        self._snapshot_create_worker = None
        self.snapshot_create_btn.setEnabled(True)
        self.snapshot_create_btn.setText("创建快照")
        if not success:
            self.main.set_status(f"快照创建失败：{message}", "error")
            self.main.toast(f"快照创建失败：{message}", "error")
            return
        self.main.set_status("世界与配置快照已创建", "success")
        self.main.toast(f"快照已保存 · {info.size_text}", "success")
        self.main.log(
            f"快照已创建：{info.path.name}（{info.files} 个文件，"
            f"{info.size_text}）"
        )
        self._refresh_snapshot_hint()

    def _open_snapshot_dialog(self) -> None:
        target = self._snapshot_target(notify=True)
        if target is None:
            return
        version, game_path = target
        dialog = SnapshotDialog(self, game_path, version)
        dialog.restore_requested.connect(
            lambda path: self._restore_snapshot(Path(path), game_path, version)
        )
        dialog.exec()

    def _restore_snapshot(
        self, archive_path: Path, game_path: Path, version: str
    ) -> None:
        if self._snapshot_restore_worker is not None:
            self.main.toast("正在恢复快照，请稍候", "info")
            return
        worker = SnapshotRestoreWorker(archive_path, game_path, parent=self)
        self._snapshot_restore_worker = worker
        worker.finished.connect(self._on_snapshot_restored)
        self.snapshot_create_btn.setEnabled(False)
        self.snapshot_manage_btn.setEnabled(False)
        self.main.set_status("正在恢复世界与配置…", "busy")
        self.main.log(f"开始恢复 {version} 的快照：{archive_path.name}")
        worker.start()

    def _on_snapshot_restored(self, success: bool, message: str, count: int) -> None:
        self._snapshot_restore_worker = None
        self.snapshot_create_btn.setEnabled(True)
        self.snapshot_manage_btn.setEnabled(True)
        if not success:
            self.main.set_status(f"快照恢复失败：{message}", "error")
            self.main.toast(f"快照恢复失败：{message}", "error")
            return
        self.main.set_status(f"已恢复 {count} 个文件", "success")
        self.main.toast(f"快照已恢复 · {count} 个文件", "success")
        self.main.log(f"快照恢复完成，共 {count} 个文件")
        self._refresh_snapshot_hint()

    def _open_snapshot_folder(self) -> None:
        target = self._snapshot_target(notify=True)
        if target is None:
            return
        _version, game_path = target
        folder = snapshot_dir(game_path)
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _open_backup_manager(self) -> None:
        version_ids = [item.id for item in self.main.versions]
        dialog = BackupManagerDialog(self, self.main.config, version_ids)
        dialog.exec()
        self._refresh_snapshot_hint()

    def _build_diagnostics_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(10)
        layout.addLayout(
            self._card_header(
                "诊断与安全",
                "遇到启动失败、Mod 冲突或游戏闪退时，把诊断包发给开发者；"
                "安全模式会临时禁用当前版本的 Mod，退出游戏后自动恢复。",
            )
        )

        buttons = QWidget()
        row = QHBoxLayout(buttons)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.diagnostics_copy_btn = QPushButton("复制诊断信息")
        self.diagnostics_copy_btn.setObjectName("Secondary")
        self.diagnostics_copy_btn.setCursor(Qt.PointingHandCursor)
        self.diagnostics_copy_btn.clicked.connect(self._copy_diagnostics)
        self.diagnostics_bundle_btn = QPushButton("生成诊断包")
        self.diagnostics_bundle_btn.setObjectName("Primary")
        self.diagnostics_bundle_btn.setCursor(Qt.PointingHandCursor)
        self.diagnostics_bundle_btn.clicked.connect(self._create_diagnostics)
        self.safe_mode_btn = QPushButton("安全模式启动")
        self.safe_mode_btn.setObjectName("Ghost")
        self.safe_mode_btn.setCursor(Qt.PointingHandCursor)
        self.safe_mode_btn.clicked.connect(self._confirm_safe_mode)
        self.diagnostics_open_btn = QPushButton("打开诊断目录")
        self.diagnostics_open_btn.setObjectName("Ghost")
        self.diagnostics_open_btn.setCursor(Qt.PointingHandCursor)
        self.diagnostics_open_btn.clicked.connect(self._open_diagnostics_folder)
        row.addWidget(self.diagnostics_bundle_btn)
        row.addWidget(self.diagnostics_copy_btn)
        row.addWidget(self.safe_mode_btn)
        row.addWidget(self.diagnostics_open_btn)
        row.addStretch(1)
        layout.addWidget(buttons)

        self.diagnostics_hint = QLabel(
            "诊断包已隐藏访问令牌、刷新令牌和樱花 Token；"
            "不包含账户密码、世界存档、皮肤文件与 Mod 本体。"
        )
        self.diagnostics_hint.setObjectName("Tiny")
        self.diagnostics_hint.setWordWrap(True)
        layout.addWidget(self.diagnostics_hint)
        return card

    def _diagnostics_context(self) -> tuple[str, str]:
        version = str(
            getattr(self.main, "selected_version", "")
            or self.main.config.last_version
            or ""
        )
        loader = self.main.config.loader_for(version) if version else ""
        return version, loader

    def _start_diagnostics(self, bundle: bool) -> None:
        if self._diagnostics_worker is not None:
            self.main.toast("诊断任务正在进行，请稍候", "info")
            return
        version, loader = self._diagnostics_context()
        worker = DiagnosticsWorker(
            self.main.config,
            self.main.java_installs,
            version,
            loader,
            bundle=bundle,
            parent=self,
        )
        self._diagnostics_worker = worker
        worker.finished.connect(self._on_diagnostics_finished)
        self.diagnostics_copy_btn.setEnabled(False)
        self.diagnostics_bundle_btn.setEnabled(False)
        self.diagnostics_bundle_btn.setText("正在收集…" if bundle else "生成诊断包")
        self.main.set_status("正在收集诊断信息…", "busy")
        worker.start()

    def _copy_diagnostics(self) -> None:
        self._start_diagnostics(bundle=False)

    def _create_diagnostics(self) -> None:
        self._start_diagnostics(bundle=True)

    def _on_diagnostics_finished(
        self, success: bool, message: str, payload
    ) -> None:
        self._diagnostics_worker = None
        self.diagnostics_copy_btn.setEnabled(True)
        self.diagnostics_bundle_btn.setEnabled(True)
        self.diagnostics_bundle_btn.setText("生成诊断包")
        if not success or not isinstance(payload, dict):
            self.main.set_status(f"诊断信息生成失败：{message}", "error")
            self.main.toast(f"诊断信息生成失败：{message}", "error")
            return
        summary = str(payload.get("summary") or "")
        path = payload.get("path")
        if path is None:
            QApplication.clipboard().setText(summary)
            self.main.set_status("诊断信息已复制", "success")
            self.main.toast("诊断信息已复制到剪贴板", "success")
            self.main.log("诊断信息已复制到剪贴板")
            return
        self.main.set_status("诊断包已生成", "success")
        self.main.log(f"诊断包已生成：{path}")
        self.main.toast("诊断包已生成", "success")
        self.diagnostics_hint.setText(
            f"最近诊断包：{path}\n"
            "诊断包已隐藏访问令牌、刷新令牌和樱花 Token；"
            "不包含账户密码、世界存档、皮肤文件与 Mod 本体。"
        )

    def _open_diagnostics_folder(self) -> None:
        folder = APP_DIR / "diagnostics"
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _confirm_safe_mode(self) -> None:
        if self.main.game_running or self.main.launch_active:
            self.main.toast("游戏正在运行或启动中", "info")
            return
        target = self._snapshot_target(notify=True)
        if target is None:
            return
        version, _game_path = target
        dialog = ConfirmDialog(
            self,
            "安全模式启动",
            "将临时禁用当前版本的全部 Mod 后启动游戏，"
            "用来判断闪退是否由 Mod 引起。游戏退出或启动失败后会自动恢复。",
            primary_text="安全模式启动",
            secondary_text="取消",
            icon_name="warning",
            icon_color=colors()["orange"],
            details=f"版本：{version}\nMod 目录：{self.main.config.mods_path(version)}",
        )
        if dialog.exec():
            self.main.launch_safe_mode()

    def _build_about_card(self) -> QWidget:
        card = Card()
        layout = QHBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(14)

        logo = QLabel()
        logo.setPixmap(icons.chibi_face_pixmap(56))
        logo.setFixedSize(56, 56)
        logo.setStyleSheet("border-radius: 14px;")
        logo.setScaledContents(True)
        layout.addWidget(logo)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        name = QLabel(APP_NAME)
        name.setStyleSheet("font-size: 15px; font-weight: 700;")
        version = badge(f"v{APP_VERSION}", "blue")
        title_row.addWidget(name)
        title_row.addWidget(version)
        title_row.addStretch(1)
        texts.addLayout(title_row)
        desc = QLabel("恶魔小猫的秘密基地 · 叼回版本、藏好模组、顺手打包")
        desc.setObjectName("Tiny")
        desc.setWordWrap(True)
        texts.addWidget(desc)
        contact = QLabel(
            f"开发者：{APP_AUTHOR} · 邮箱：{APP_EMAIL} · 非 Mojang 或 Microsoft 官方产品。"
        )
        contact.setObjectName("Tiny")
        contact.setWordWrap(True)
        contact.setTextInteractionFlags(Qt.TextSelectableByMouse)
        texts.addWidget(contact)
        layout.addLayout(texts, 1)

        config_btn = QPushButton("打开配置目录")
        config_btn.setObjectName("Secondary")
        config_btn.setCursor(Qt.PointingHandCursor)
        config_btn.clicked.connect(lambda: self.main.open_path(APP_DIR))
        layout.addWidget(config_btn)

        log_btn = QPushButton("运行日志")
        log_btn.setObjectName("Ghost")
        log_btn.setCursor(Qt.PointingHandCursor)
        log_btn.clicked.connect(self.main.toggle_log)
        layout.addWidget(log_btn)
        return card

    def _build_developer_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("开发者模式")
        title.setStyleSheet("font-size: 15px; font-weight: 700;")
        self.developer_badge = badge("未解锁", "gray")
        header.addWidget(title)
        header.addWidget(self.developer_badge)
        header.addStretch(1)
        layout.addLayout(header)

        self.developer_hint = QLabel(
            "开发者模式会显示 DEV 标记、解锁开发者台词，并允许从启动器打开网站反馈表。"
            "输入开发者口令后开启，口令只在本机校验，不会上传。"
        )
        self.developer_hint.setObjectName("Tiny")
        self.developer_hint.setWordWrap(True)
        layout.addWidget(self.developer_hint)

        self.developer_unlock_row = QWidget()
        unlock_layout = QHBoxLayout(self.developer_unlock_row)
        unlock_layout.setContentsMargins(0, 0, 0, 0)
        unlock_layout.setSpacing(8)
        self.developer_key_edit = QLineEdit()
        self.developer_key_edit.setEchoMode(QLineEdit.Password)
        self.developer_key_edit.setPlaceholderText("输入开发者口令")
        self.developer_key_edit.setMaxLength(120)
        self.developer_key_edit.returnPressed.connect(self._unlock_developer)
        self.developer_unlock_btn = QPushButton("解锁")
        self.developer_unlock_btn.setObjectName("Primary")
        self.developer_unlock_btn.setCursor(Qt.PointingHandCursor)
        self.developer_unlock_btn.clicked.connect(self._unlock_developer)
        unlock_layout.addWidget(self.developer_key_edit, 1)
        unlock_layout.addWidget(self.developer_unlock_btn)
        layout.addWidget(self.developer_unlock_row)

        self.developer_actions = QWidget()
        action_layout = QHBoxLayout(self.developer_actions)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(8)
        self.developer_table_btn = QPushButton("打开网站反馈表")
        self.developer_table_btn.setObjectName("Primary")
        self.developer_table_btn.setCursor(Qt.PointingHandCursor)
        self.developer_table_btn.clicked.connect(self._open_feedback_table)
        self.developer_lock_btn = QPushButton("退出开发者模式")
        self.developer_lock_btn.setObjectName("Ghost")
        self.developer_lock_btn.setCursor(Qt.PointingHandCursor)
        self.developer_lock_btn.clicked.connect(self._lock_developer)
        action_layout.addWidget(self.developer_table_btn)
        action_layout.addWidget(self.developer_lock_btn)
        action_layout.addStretch(1)
        layout.addWidget(self.developer_actions)

        self.developer_tools = QWidget()
        tools_layout = QHBoxLayout(self.developer_tools)
        tools_layout.setContentsMargins(0, 0, 0, 0)
        tools_layout.setSpacing(8)
        self.developer_judge_btn = QPushButton("解锁审判站互动")
        self.developer_judge_btn.setObjectName("Secondary")
        self.developer_judge_btn.setCursor(Qt.PointingHandCursor)
        self.developer_judge_btn.setToolTip(
            "直接补上「破碎之躯」和「眷恋之心」，退出开发者模式后仍然保留。"
        )
        self.developer_judge_btn.clicked.connect(self._unlock_judgement)
        tools_layout.addWidget(self.developer_judge_btn)

        affinity_label = QLabel("OC 好感度")
        affinity_label.setObjectName("Tiny")
        tools_layout.addWidget(affinity_label)
        self.developer_affinity_spin = QSpinBox()
        self.developer_affinity_spin.setRange(0, oc.MAX_AFFINITY)
        self.developer_affinity_spin.setFixedWidth(72)
        tools_layout.addWidget(self.developer_affinity_spin)
        self.developer_affinity_btn = QPushButton("保存好感度")
        self.developer_affinity_btn.setObjectName("Ghost")
        self.developer_affinity_btn.setCursor(Qt.PointingHandCursor)
        self.developer_affinity_btn.setToolTip(
            f"好感度大于 {oc.COMPANION_AFFINITY} 时解锁游戏内的恶魔小猫伴侣。"
        )
        self.developer_affinity_btn.clicked.connect(self._save_affinity)
        tools_layout.addWidget(self.developer_affinity_btn)
        tools_layout.addStretch(1)
        layout.addWidget(self.developer_tools)

        self.developer_status = QLabel("")
        self.developer_status.setObjectName("Tiny")
        self.developer_status.setWordWrap(True)
        layout.addWidget(self.developer_status)

        self.refresh_developer_state()
        return card

    def refresh_developer_state(self) -> None:
        if not hasattr(self, "developer_badge"):
            return
        unlocked = bool(getattr(self.main.config, "developer_unlocked", False))
        self.developer_badge.setText("已解锁" if unlocked else "未解锁")
        self.developer_badge.setProperty("badge", "green" if unlocked else "gray")
        repolish(self.developer_badge)
        self.developer_unlock_row.setVisible(not unlocked)
        self.developer_actions.setVisible(unlocked)
        self.developer_tools.setVisible(unlocked)
        if unlocked:
            try:
                self.developer_affinity_spin.setValue(int(oc.load_memory().get("affinity") or 0))
            except Exception:
                self.developer_affinity_spin.setValue(0)
            self.developer_hint.setText(
                "开发者模式已开启。网站反馈表只能从启动器这里的入口打开；"
                "反馈内容由下载站读取 GitHub Issues 展示。"
            )
            self.developer_status.setText("")
        else:
            self.developer_hint.setText(
                "开发者模式会显示 DEV 标记、解锁开发者台词，并允许从启动器打开网站反馈表。"
                "输入开发者口令后开启，口令只在本机校验，不会上传。"
            )

    def _unlock_developer(self) -> None:
        key = self.developer_key_edit.text().strip()
        if not key:
            self.developer_status.setText("先输入开发者口令。")
            self.developer_status.setStyleSheet(f"color: {colors()['red']}; font-size: 11px;")
            return
        if not verify_developer_key(key):
            self.developer_status.setText("口令不正确，开发者模式没有开启。")
            self.developer_status.setStyleSheet(f"color: {colors()['red']}; font-size: 11px;")
            self.developer_key_edit.selectAll()
            self.developer_key_edit.setFocus()
            return
        unlock_developer(self.main.config, key)
        self.main.config.save()
        self.developer_key_edit.clear()
        self.refresh_developer_state()
        self.developer_status.setText("开发者模式已解锁。")
        self.developer_status.setStyleSheet(f"color: {colors()['green']}; font-size: 11px;")
        if hasattr(self.main, "_update_account"):
            self.main._update_account()
        try:
            self.main.toast("开发者模式已解锁", "success")
        except Exception:
            pass

    def _lock_developer(self) -> None:
        lock_developer(self.main.config)
        self.main.config.save()
        self.refresh_developer_state()
        self.developer_status.setText("已退出开发者模式。")
        self.developer_status.setStyleSheet(f"color: {colors()['muted']}; font-size: 11px;")
        if hasattr(self.main, "_update_account"):
            self.main._update_account()
        try:
            self.main.toast("已退出开发者模式", "info")
        except Exception:
            pass

    def _unlock_judgement(self) -> None:
        if not bool(getattr(self.main.config, "developer_unlocked", False)):
            return
        try:
            result = judgement.unlock_all_by_developer()
        except OSError as error:
            self.developer_status.setText(f"解锁失败：{error}")
            self.developer_status.setStyleSheet(
                f"color: {colors()['red']}; font-size: 11px;"
            )
            return
        added = result.get("added") or []
        if added:
            self.developer_status.setText(
                "已解锁「破碎之躯」与「眷恋之心」。退出开发者模式后仍然保留，"
                "可以在 OC 对话里切换人格。"
            )
            try:
                self.main.toast("审判站互动已解锁", "success")
            except Exception:
                pass
        else:
            self.developer_status.setText("两件信物之前就已经解锁了，不需要重复操作。")
        self.developer_status.setStyleSheet(
            f"color: {colors()['green']}; font-size: 11px;"
        )

    def _save_affinity(self) -> None:
        if not bool(getattr(self.main.config, "developer_unlocked", False)):
            return
        try:
            memory = oc.set_affinity(self.developer_affinity_spin.value())
        except OSError as error:
            self.developer_status.setText(f"保存失败：{error}")
            self.developer_status.setStyleSheet(
                f"color: {colors()['red']}; font-size: 11px;"
            )
            return
        value = int(memory.get("affinity") or 0)
        unlocked = value > oc.COMPANION_AFFINITY
        self.developer_status.setText(
            f"好感度已保存为 {value}，"
            + ("已解锁游戏内的恶魔小猫伴侣。" if unlocked else
               f"超过 {oc.COMPANION_AFFINITY} 后才会解锁游戏内的恶魔小猫伴侣。")
        )
        self.developer_status.setStyleSheet(
            f"color: {colors()['green']}; font-size: 11px;"
        )
        try:
            oc.sync_bridge_if_possible()
        except Exception:
            pass

    def _open_feedback_table(self) -> None:
        if not bool(getattr(self.main.config, "developer_unlocked", False)):
            return
        QDesktopServices.openUrl(QUrl(feedback_table_url(self.main.config)))

    # ------------------------------------------------------------------
    def refresh_account(self) -> None:
        account = primary_account(self.main.config)
        current_client_id = str(
            self.main.config.microsoft_client_id or ""
        ).strip()
        stored_client_id = (
            str(getattr(account, "client_id", "") or "").strip()
            if account.is_msa
            else ""
        )
        self.client_edit.setText(current_client_id)
        self.email_edit.setText(self.main.config.microsoft_email)
        if stored_client_id and stored_client_id != current_client_id:
            self.client_note.setText(
                f"当前账户登录时使用的是 {stored_client_id}，"
                "刷新令牌会继续用它；重新登录才会换成上方 ID。"
            )
            self.client_note.setVisible(True)
        else:
            self.client_note.setVisible(False)
        self._update_legacy_note()
        if account.is_msa:
            self.account_badge.setText("微软正版")
            self.account_badge.setProperty("badge", "green")
            self.account_name.setText(account.name or "正版账户")
            uid = account.uuid or ""
            self.account_uuid.setText(
                f"UUID {uid[:8]}…{uid[-4:]} · 启动时默认使用该正版账户"
                if uid
                else "已登录 Microsoft 账户"
            )
            self.login_btn.setText("登录 Microsoft 账户")
            self.verify_btn.setVisible(False)
            self.logout_btn.setVisible(True)
        elif account.is_littleskin:
            self.account_badge.setText("LittleSkin")
            self.account_badge.setProperty("badge", "blue")
            self.account_name.setText(account.name or "LittleSkin 角色")
            uid = account.uuid or ""
            self.account_uuid.setText(
                f"LittleSkin 角色 · UUID {uid[:8]}…{uid[-4:]}"
                if uid
                else "已登录 LittleSkin，启动时使用该角色"
            )
            self.login_btn.setText("登录 Microsoft 账户")
            self.verify_btn.setVisible(False)
            self.logout_btn.setVisible(True)
        else:
            self.account_badge.setText("离线模式")
            self.account_badge.setProperty("badge", "gray")
            self.account_name.setText(f"离线账户 · {account.name or 'Steve'}")
            uid = account.uuid or ""
            self.account_uuid.setText(
                f"UUID {uid[:8]}…{uid[-4:]} · 启动时使用该离线名称"
                if uid
                else "未登录游戏账户，启动时使用离线名称。"
            )
            self.login_btn.setText("登录 Microsoft 账户")
            self.verify_btn.setVisible(True)
            self.logout_btn.setVisible(False)
        self.littleskin_btn.setText("登录 LittleSkin")
        self.primary_face.setPixmap(_account_face(account, 48))
        repolish(self.account_badge)
        self.refresh_accounts()

    def _update_legacy_note(self) -> None:
        legacy = is_legacy_client_id(self.client_edit.text())
        self.legacy_note.setVisible(legacy)
        self.login_btn.setToolTip(
            "当前是 16 位旧版应用 ID，将使用验证码登录"
            if legacy
            else "打开系统浏览器，用 Microsoft 邮箱登录，授权完成后自动返回"
        )

    def _save_client_id(self) -> None:
        value = self.client_edit.text().strip()
        self._update_legacy_note()
        if value == self.main.config.microsoft_client_id:
            return
        self.main.config.microsoft_client_id = value
        self.main.config.save()

    def _save_email(self) -> None:
        value = self.email_edit.text().strip()
        if value == self.main.config.microsoft_email:
            return
        self.main.config.microsoft_email = value
        self.main.config.save()

    def _open_azure_portal(self) -> None:
        QDesktopServices.openUrl(
            QUrl(
                "https://portal.azure.com/#view/"
                "Microsoft_AAD_RegisteredApps/ApplicationsListBlade"
            )
        )

    def _login_microsoft(self) -> None:
        self._save_client_id()
        self._save_email()
        client_id = self.main.config.microsoft_client_id
        if is_legacy_client_id(client_id):
            # 16 位应用 ID 走不了浏览器回调，直接使用验证码流程。
            dialog = MicrosoftLoginDialog(self.main, client_id)
        else:
            dialog = BrowserLoginDialog(
                self.main,
                client_id,
                self.main.config.microsoft_email,
            )
        accepted = dialog.exec()
        # 登录窗口里可能改过客户端 ID，回到设置页时同步显示。
        self.client_edit.setText(self.main.config.microsoft_client_id)
        self._update_legacy_note()
        if accepted and dialog.account is not None:
            self._apply_account(dialog.account)

    def _login_device_code(self) -> None:
        self._save_client_id()
        dialog = MicrosoftLoginDialog(
            self.main, self.main.config.microsoft_client_id
        )
        accepted = dialog.exec()
        self.client_edit.setText(self.main.config.microsoft_client_id)
        self._update_legacy_note()
        if accepted and dialog.account is not None:
            self._apply_account(dialog.account)

    def _apply_account(self, account) -> None:
        upsert_account(self.main.config, account, make_primary=True)
        self.main.config.save()
        self.main.account_changed.emit()
        self.main.toast(
            f"已添加 Microsoft 账户并设为主账号：{account.name}", "success"
        )

    def _login_littleskin(self) -> None:
        dialog = LittleSkinLoginDialog(self.main)
        if not dialog.exec() or dialog.account is None:
            return
        account = dialog.account
        self.main.apply_littleskin_account(account)
        self.main.toast(
            f"已登录 LittleSkin：{account.name}，该角色将用于启动游戏",
            "success",
        )

    def _logout_account(self) -> None:
        account = primary_account(self.main.config)
        if account.is_littleskin:
            name = account.name or "LittleSkin 角色"
            dialog = ConfirmDialog(
                self.main,
                "退出 LittleSkin 账户",
                f"将从账号列表移除 LittleSkin 角色「{name}」，"
                "并改回离线账户启动游戏。",
                primary_text="退出登录",
                secondary_text="取消",
                icon_name="warning",
                details="皮肤库中已经同步的皮肤会保留，不会删除本地图片。",
            )
            if not dialog.exec():
                return
            clear_littleskin_account(self.main.config)
            remove_account(self.main.config, account)
            self._fallback_to_offline()
            self.main.config.save()
            self.main.account_changed.emit()
            self.main.toast("已退出 LittleSkin 账户", "info")
            return
        if not account.is_msa:
            return
        dialog = ConfirmDialog(
            self.main,
            "退出正版账户",
            f"将从账号列表移除正版账户「{account.name or 'Microsoft 账户'}」，"
            "并改回离线账户启动游戏。",
            primary_text="退出登录",
            secondary_text="取消",
            icon_name="warning",
            details="其他账户会保留，重新登录后可以再次加入。",
        )
        if not dialog.exec():
            return
        remove_account(self.main.config, account)
        self._fallback_to_offline()
        self.main.config.save()
        self.main.account_changed.emit()
        self.main.toast("已退出正版账户", "info")

    def _fallback_to_offline(self) -> None:
        """退出在线主账号后优先切回离线账户。"""
        offline = next(
            (
                item
                for item in load_accounts(self.main.config)
                if not item.is_online
            ),
            None,
        )
        if offline is None:
            offline = Account.offline(self.main.config.player_name or "Steve")
            upsert_account(self.main.config, offline)
        set_primary_account(self.main.config, offline)

    def _save_background(self, checked: bool) -> None:
        checked = bool(checked)
        if checked == bool(getattr(self.main.config, "background_enabled", True)):
            return
        self.main.config.background_enabled = checked
        self.main.config.save()
        self.main.apply_background_setting()
        if checked and not self.main.background_active():
            self.main.toast("系统托盘不可用，关闭窗口仍会退出", "info")
            return
        self.main.toast(
            "关闭窗口后将留在后台运行" if checked else "关闭窗口将直接退出",
            "success" if checked else "info",
        )

    @property
    def _chat_busy(self) -> bool:
        return (
            self._chat_manifest_worker is not None
            or self._chat_download_worker is not None
        )

    def _chat_privacy_text(self) -> str:
        cfg = self.main.config
        chat_enabled = bool(getattr(cfg, "chat_privacy_enabled", False))
        unlock_enabled = bool(getattr(cfg, "account_unlock_enabled", False))
        agent = chat_privacy.cached_agent()
        if self._chat_busy:
            return "正在准备聊天组件，请稍候…"
        if agent is None:
            if chat_enabled or unlock_enabled:
                return (
                    "已开启，但组件文件缺失或校验失败，启动时不会注入。"
                    "点右侧刷新按钮重新下载。"
                )
            return (
                "组件未下载。开启后会从发布清单下载并用 SHA-256 校验，"
                "不随启动器安装包分发。"
            )
        if agent.agent_api > chat_privacy.AGENT_API:
            return f"已下载 v{agent.version}，但需要更新版本的启动器才能使用。"
        unlock_ready = chat_privacy.feature_supported(
            agent.features, chat_privacy.FEATURE_ACCOUNT_UNLOCK
        )
        if unlock_enabled and not unlock_ready:
            return (
                f"已下载 v{agent.version}，但不支持账号限制解锁；"
                "点右侧刷新按钮更新组件。"
            )
        active: list[str] = []
        if chat_enabled:
            active.append("聊天隐私")
        if unlock_enabled:
            active.append("账号限制解锁")
        if not active:
            return f"组件已下载（v{agent.version}），当前未启用。"
        text = f"已启用（v{agent.version}）：{'、'.join(active)}。"
        if chat_enabled:
            text += "服务器强制安全聊天时原版会拒绝登录或禁用聊天。"
        if unlock_enabled:
            text += "账号限制只影响客户端判断，不能解除服务端或登录封禁。"
        return text

    def _update_chat_privacy_hint(self) -> None:
        if hasattr(self, "chat_privacy_hint"):
            self.chat_privacy_hint.setText(self._chat_privacy_text())

    def _sync_chat_privacy_switch(self) -> None:
        self.chat_privacy_switch.blockSignals(True)
        self.chat_privacy_switch.setChecked(
            bool(getattr(self.main.config, "chat_privacy_enabled", False))
        )
        self.chat_privacy_switch.blockSignals(False)
        self.account_unlock_switch.blockSignals(True)
        self.account_unlock_switch.setChecked(
            bool(getattr(self.main.config, "account_unlock_enabled", False))
        )
        self.account_unlock_switch.blockSignals(False)

    def _on_chat_privacy_toggled(self, checked: bool) -> None:
        cfg = self.main.config
        if not checked:
            if bool(cfg.chat_privacy_enabled):
                cfg.chat_privacy_enabled = False
                cfg.save()
                self.main.toast("聊天隐私已关闭", "info")
            self._update_chat_privacy_hint()
            return
        if self._chat_busy:
            return
        agent = chat_privacy.cached_agent_ready()
        if agent is not None:
            if not bool(cfg.chat_privacy_enabled):
                cfg.chat_privacy_enabled = True
                cfg.save()
            self.main.toast(f"聊天隐私已启用（v{agent.version}）", "success")
            self._update_chat_privacy_hint()
            return
        self._chat_enable_after = True
        self._unlock_enable_after = False
        self._chat_force_download = chat_privacy.cached_agent() is None
        self._start_chat_manifest()

    def _on_account_unlock_toggled(self, checked: bool) -> None:
        cfg = self.main.config
        if not checked:
            if bool(cfg.account_unlock_enabled):
                cfg.account_unlock_enabled = False
                cfg.save()
                self.main.toast("账号限制解锁已关闭", "info")
            self._update_chat_privacy_hint()
            return
        if self._chat_busy:
            return
        agent = chat_privacy.cached_agent_ready()
        if agent is not None and chat_privacy.feature_supported(
            agent.features, chat_privacy.FEATURE_ACCOUNT_UNLOCK
        ):
            if not bool(cfg.account_unlock_enabled):
                cfg.account_unlock_enabled = True
                cfg.save()
            self.main.toast(f"账号限制解锁已启用（v{agent.version}）", "success")
            self._update_chat_privacy_hint()
            return
        self._chat_enable_after = False
        self._unlock_enable_after = True
        self._chat_force_download = True
        self._start_chat_manifest()

    def _refresh_chat_privacy(self) -> None:
        if self._chat_busy:
            return
        cfg = self.main.config
        self._chat_enable_after = bool(getattr(cfg, "chat_privacy_enabled", False))
        self._unlock_enable_after = bool(
            getattr(cfg, "account_unlock_enabled", False)
        )
        cached = chat_privacy.cached_agent_ready()
        force = cached is None
        if cached is not None and self._unlock_enable_after:
            force = force or not chat_privacy.feature_supported(
                cached.features, chat_privacy.FEATURE_ACCOUNT_UNLOCK
            )
        self._chat_force_download = force
        self._start_chat_manifest()

    def _start_chat_manifest(self) -> None:
        cfg = self.main.config
        self._chat_prev_enabled = bool(
            getattr(cfg, "chat_privacy_enabled", False)
        )
        self._unlock_prev_enabled = bool(
            getattr(cfg, "account_unlock_enabled", False)
        )
        self.chat_privacy_switch.setEnabled(False)
        self.account_unlock_switch.setEnabled(False)
        self.chat_privacy_refresh.setEnabled(False)
        self.chat_privacy_hint.setText("正在读取组件发布清单…")
        self._chat_release = None
        worker = ChatAgentManifestWorker(
            str(self.main.config.update_url or DEFAULT_UPDATE_URL),
            self.main,
        )
        self._chat_manifest_worker = worker
        worker.ready.connect(self._on_chat_manifest)
        worker.start()

    def _wants_account_unlock(self) -> bool:
        return bool(
            self._unlock_enable_after
            or getattr(self.main.config, "account_unlock_enabled", False)
        )

    def _wants_chat_privacy(self) -> bool:
        return bool(
            self._chat_enable_after
            or getattr(self.main.config, "chat_privacy_enabled", False)
        )

    def _on_chat_manifest(self, release, error: str) -> None:
        self._chat_manifest_worker = None
        if error:
            self._finish_chat_privacy(False, f"读取组件发布清单失败：{error}")
            return
        problem = chat_privacy.release_problem(release)
        if problem:
            self._finish_chat_privacy(False, problem)
            return
        if self._wants_account_unlock() and not chat_privacy.feature_supported(
            release.features, chat_privacy.FEATURE_ACCOUNT_UNLOCK
        ):
            self._finish_chat_privacy(
                False, "发布清单里的组件还不支持账号限制解锁，请稍后再试。"
            )
            return
        self._chat_release = release
        cached = chat_privacy.cached_agent_ready()
        if (
            not self._chat_force_download
            and cached is not None
            and cached.version == release.version
            and (
                not self._wants_account_unlock()
                or chat_privacy.feature_supported(
                    cached.features, chat_privacy.FEATURE_ACCOUNT_UNLOCK
                )
            )
        ):
            self._finish_chat_privacy(
                True, f"聊天组件已是最新（v{release.version}）"
            )
            return
        self._start_chat_download(release)

    def _start_chat_download(self, release) -> None:
        self.chat_privacy_hint.setText(
            f"正在下载聊天组件 v{release.version}…"
        )
        worker = ChatAgentDownloadWorker(
            release,
            threads=int(self.main.config.download_threads or 4),
            parent=self.main,
        )
        self._chat_download_worker = worker
        worker.progress.connect(self._on_chat_download_progress)
        worker.finished.connect(self._on_chat_download_finished)
        worker.start()

    def _on_chat_download_progress(self, percent: int, message: str) -> None:
        self.chat_privacy_hint.setText(message or f"正在下载组件 {percent}%")

    def _on_chat_download_finished(self, ok: bool, message: str, path: str) -> None:
        self._chat_download_worker = None
        if ok:
            cfg = self.main.config
            changed = False
            if self._chat_enable_after and not bool(cfg.chat_privacy_enabled):
                cfg.chat_privacy_enabled = True
                changed = True
            if self._unlock_enable_after and not bool(cfg.account_unlock_enabled):
                cfg.account_unlock_enabled = True
                changed = True
            if changed:
                cfg.save()
        self._finish_chat_privacy(ok, message)

    def _finish_chat_privacy(self, ok: bool, message: str) -> None:
        cfg = self.main.config
        if not ok:
            # 失败时回到操作前的状态：开启失败就关回去，刷新失败保持原状。
            chat_previous = bool(getattr(self, "_chat_prev_enabled", False))
            unlock_previous = bool(getattr(self, "_unlock_prev_enabled", False))
            changed = False
            if bool(cfg.chat_privacy_enabled) != chat_previous:
                cfg.chat_privacy_enabled = chat_previous
                changed = True
            if bool(cfg.account_unlock_enabled) != unlock_previous:
                cfg.account_unlock_enabled = unlock_previous
                changed = True
            if changed:
                cfg.save()
        self._chat_enable_after = False
        self._unlock_enable_after = False
        self._chat_force_download = False
        self._sync_chat_privacy_switch()
        self.chat_privacy_switch.setEnabled(True)
        self.account_unlock_switch.setEnabled(True)
        self.chat_privacy_refresh.setEnabled(True)
        self._update_chat_privacy_hint()
        self.main.toast(message, "success" if ok else "error")

    def _save_isolation(self, checked: bool) -> None:
        checked = bool(checked)
        if checked == bool(self.main.config.version_isolation):
            return
        self.main.config.version_isolation = checked
        self.main.config.save()
        if hasattr(self.main, "mods_page"):
            self.main.mods_page.on_show()
        self.main.toast(
            "版本隔离已开启，新的 Mod 会进入版本目录"
            if checked
            else "版本隔离已关闭，将使用游戏目录下的公共 mods",
            "success",
        )

    def _browse_game_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择 .minecraft 文件夹", str(self.main.config.game_path)
        )
        if not folder:
            return
        self.main.config.game_dir = folder
        self.main.config.save()
        self.game_dir.setText(folder)
        self.main.refresh_versions()
        self.main.toast("游戏目录已更新", "success")

    def _on_memory_slider(self, value: int) -> None:
        # 滑块按 512 MB 一档；要精确到 MB 直接在右侧输入框里改。
        self._apply_memory(int(round(value / 512) * 512))

    def _on_memory_spin(self, value: int) -> None:
        self._apply_memory(int(value))

    def _apply_memory(self, value: int) -> None:
        value = max(512, min(int(getattr(self, "_memory_max", 32768)), int(value)))
        # 滑块只有 512 MB 一档，停在最近的一档；精确值由右侧输入框保留。
        snapped = max(512, min(self._memory_max, int(round(value / 512) * 512)))
        self.memory_slider.blockSignals(True)
        self.memory_slider.setValue(snapped)
        self.memory_slider.blockSignals(False)
        self.memory_spin.blockSignals(True)
        self.memory_spin.setValue(value)
        self.memory_spin.blockSignals(False)
        self.memory_value.setText(f"{value} MB · {value / 1024:.1f} GB")
        if value != self.main.config.memory_mb:
            self.main.config.memory_mb = value
            if hasattr(self, "_save_timer"):
                self._save_timer.start(350)

    def _populate_java(self, installs: list[JavaInfo]) -> None:
        self.java_combo.blockSignals(True)
        self.java_combo.clear()
        self.java_combo.addItem("自动选择（推荐）", "")
        paths: set[str] = set()
        for info in installs:
            self.java_combo.addItem(info.display, info.path)
            paths.add(info.path.lower())
        config_path = self.main.config.java_path
        if config_path and config_path.lower() not in paths:
            self.java_combo.addItem(
                f"手动指定 · {config_path}", config_path
            )
        if config_path:
            index = self.java_combo.findData(config_path)
            if index >= 0:
                self.java_combo.setCurrentIndex(index)
        self.java_combo.blockSignals(False)

        if installs:
            self.java_hint.setText(
                f"已检测到 {len(installs)} 个 Java。"
                "启动时会自动选择满足版本要求的最低版本。"
            )
        else:
            self.java_hint.setText(
                "未检测到 Java。请安装 Java 运行环境，或手动选择 java.exe。"
            )
        self._update_java_requirement()

    def _update_java_requirement(self) -> None:
        profile_id, _instance_id = self.main.launch_profile(
            self.main.selected_version
        )
        summary = next(
            (v for v in self.main.versions if v.id == profile_id),
            None,
        )
        if summary and summary.java_major and self.main.java_installs:
            self.java_hint.setText(
                f"当前版本 {self.main.selected_version or summary.id} 需要 Java "
                f"{summary.java_major}+，"
                f"已检测到 {len(self.main.java_installs)} 个 Java。"
            )

    def _on_java_changed(self, _index: int) -> None:
        path = self.java_combo.currentData() or ""
        if path == self.main.config.java_path:
            return
        self.main.config.java_path = path
        self.main.config.save()
        self.main.toast("Java 设置已保存", "success")

    def _browse_java(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 java.exe", "", "Java 可执行文件 (java.exe);;所有文件 (*)"
        )
        if not path:
            return
        info = probe_java(path)
        if info is None:
            self.main.toast("无法运行该 Java，请确认路径是否正确", "error")
            return
        self.main.config.java_path = path
        self.main.config.save()
        self._populate_java(self.main.java_installs)
        self.main.toast(f"已选择 Java {info.version}", "success")

    def _rescan_java(self) -> None:
        self.java_hint.setText("正在检测 Java…")
        self.main.ensure_java_detected(force=True)

    def _save_jvm_args(self) -> None:
        text = self.jvm_edit.text().strip()
        if text != self.main.config.jvm_args:
            self.main.config.jvm_args = text
            self.main.config.save()
            self.main.toast("JVM 参数已保存", "success")

    def _save_source(self, _index: int) -> None:
        source = self.source_combo.currentData() or "official"
        if source == self.main.config.download_source:
            return
        self.main.config.download_source = source
        self.main.config.save()
        self.main.toast("下载源已更新，下次安装生效", "success")

    def _save_threads(self, _index: int) -> None:
        value = int(self.thread_combo.currentData() or 8)
        value = max(1, min(64, value))
        if value == self.main.config.download_threads:
            return
        self.main.config.download_threads = value
        self.main.config.save()
        self.main.toast(f"下载线程已设为 {value}，下次下载生效", "success")

    def _save_download_mode(self, _index: int) -> None:
        mode = str(self.download_mode_combo.currentData() or "auto")
        if mode == self.main.config.download_mode:
            return
        self.main.config.download_mode = mode
        scheduler.configure(mode, self.main.config.download_connection_cap)
        self.connection_cap_spin.setEnabled(mode == "custom")
        self.main.config.save()
        label = scheduler.MODE_LABELS.get(mode, mode)
        self.main.toast(f"下载调度已切换为{label}，立即生效", "success")

    def _save_connection_cap(self, value: int) -> None:
        cap = max(0, min(128, int(value)))
        if cap == int(self.main.config.download_connection_cap or 0):
            return
        self.main.config.download_connection_cap = cap
        scheduler.configure(self.main.config.download_mode, cap)
        self.main.config.save()
        if self.main.config.download_mode == "custom":
            self.main.toast(f"连接上限已设为 {cap} 条，立即生效", "success")

    def _save_content_cache(self, checked: bool) -> None:
        enabled = bool(checked)
        if enabled == bool(self.main.config.content_cache_enabled):
            return
        self.main.config.content_cache_enabled = enabled
        content_cache.configure(enabled=enabled)
        self.cache_size_combo.setEnabled(enabled)
        self.main.config.save()
        self.main.toast(
            "内容缓存已开启，重复文件会直接复用" if enabled else "内容缓存已关闭",
            "success",
        )

    def _save_cache_limit(self, _index: int) -> None:
        value = int(self.cache_size_combo.currentData() or 8192)
        value = max(0, min(102400, value))
        if value == int(self.main.config.content_cache_limit_mb or 0):
            return
        self.main.config.content_cache_limit_mb = value
        content_cache.configure(limit_mb=value)
        self.main.config.save()
        content_cache.prune()
        self.main.toast(
            f"内容缓存上限已设为 {value // 1024} GB，多余缓存会尽快清理",
            "success",
        )

    def _check_cache_usage(self) -> dict:
        stats = content_cache.stats()
        self._cache_usage_at = time.monotonic()
        files = int(stats.get("files") or 0)
        used = disk_tune.human_bytes(int(stats.get("bytes") or 0))
        limit = int(stats.get("limit_bytes") or 0)
        if not files:
            self.cache_usage.setText("内容缓存为空")
        else:
            limit_text = (
                f" / {disk_tune.human_bytes(limit)}" if limit else ""
            )
            self.cache_usage.setText(
                f"已用 {used}{limit_text} · {files} 个文件"
            )
        return stats

    def _clear_cache_usage(self) -> None:
        stats = content_cache.stats()
        files = int(stats.get("files") or 0)
        used = disk_tune.human_bytes(int(stats.get("bytes") or 0))
        if not files:
            self.cache_usage.setText("内容缓存为空")
            self.main.toast("内容缓存已经是空的", "info")
            return
        dialog = ConfirmDialog(
            self,
            "清理内容缓存",
            f"将删除 cache/content 中的 {files} 个文件，释放约 {used}。"
            "之后重复的 Mod 和资源需要重新下载，确认清理吗？",
            primary_text="清理",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["orange"],
            details="只清理已经校验过的内容缓存，不会动游戏目录、存档和 Mod。",
        )
        if not dialog.exec():
            return
        removed, freed = content_cache.clear()
        self.cache_usage.setText(
            f"已清理 {removed} 个文件，释放 {disk_tune.human_bytes(freed)}"
        )
        self.main.toast(
            f"内容缓存已清理，释放 {disk_tune.human_bytes(freed)}", "success"
        )

    def _save_lan_cache(self, checked: bool) -> None:
        enabled = bool(checked)
        if enabled == bool(self.main.config.lan_cache_enabled):
            return
        if enabled:
            lan_cache.configure(
                enabled=True,
                port=int(self.lan_port.value()),
                peers=self.lan_peers.text(),
            )
            if not lan_cache.start():
                lan_cache.configure(enabled=False)
                self.lan_switch.blockSignals(True)
                self.lan_switch.setChecked(False)
                self.lan_switch.blockSignals(False)
                self.lan_port.setEnabled(False)
                self.lan_peers.setEnabled(False)
                self.main.toast(
                    "端口被占用，局域网缓存未能启动，换一个端口再试",
                    "error",
                )
                return
        else:
            lan_cache.stop()
            lan_cache.configure(enabled=False)
        self.main.config.lan_cache_enabled = enabled
        self.lan_port.setEnabled(enabled)
        self.lan_peers.setEnabled(enabled)
        self.main.config.save()
        self.main.toast(
            "局域网缓存已开启，邻居命中会先走局域网"
            if enabled
            else "局域网缓存已关闭",
            "success",
        )

    def _save_lan_port(self) -> None:
        value = max(1024, min(65535, int(self.lan_port.value())))
        if value == int(self.main.config.lan_cache_port or 39271):
            return
        self.main.config.lan_cache_port = value
        lan_cache.configure(port=value)
        self.main.config.save()
        if not self.main.config.lan_cache_enabled:
            return
        if lan_cache.restart():
            self.main.toast(
                f"局域网缓存已在端口 {value} 重新启动", "success"
            )
        else:
            self.main.toast(
                f"端口 {value} 被占用，局域网缓存暂时离线", "error"
            )

    def _save_lan_peers(self) -> None:
        text = self.lan_peers.text().strip()
        if text == str(self.main.config.lan_cache_peers or ""):
            return
        self.main.config.lan_cache_peers = text[:2000]
        lan_cache.configure(peers=text)
        self.main.config.save()
        count = len(lan_cache.peers())
        if count:
            self.main.toast(
                f"已记录 {count} 个局域网邻居，联网前会先问它们",
                "success",
            )
        else:
            self.main.toast("邻居列表为空，只分享本机缓存", "success")

    def refresh_shortcut_state(self) -> None:
        from ...shortcut import shortcut_exists

        exists = shortcut_exists()
        self.shortcut_btn.setText(
            "重新创建快捷方式" if exists else "创建桌面快捷方式"
        )
        self.shortcut_btn.setToolTip(
            "覆盖桌面上已有的同名快捷方式"
            if exists
            else "在桌面创建 Darkitten Launcher 快捷方式"
        )

    def _create_shortcut(self) -> None:
        self.main.create_desktop_shortcut()

    def _cleanup_partials(self) -> None:
        if self._cleanup_worker is not None:
            return
        if self.main.install_active:
            self.main.toast("有安装任务正在进行，请先完成或取消安装", "info")
            return
        root = self.main.config.game_path
        dialog = ConfirmDialog(
            self,
            "清理下载残留",
            "将扫描游戏目录，删除未完成的 .part 分片临时文件。"
            "已下载完成的文件不会受影响。",
            primary_text="开始清理",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["orange"],
            details=f"扫描目录：{root}",
        )
        if not dialog.exec():
            return
        self.cleanup_btn.setEnabled(False)
        self.cleanup_btn.setText("正在清理…")
        self.main.set_status("正在清理下载残留…", "busy")
        worker = CleanupWorker(root, self)
        self._cleanup_worker = worker
        worker.finished.connect(self._on_cleanup_finished)
        worker.start()

    def _on_cleanup_finished(self, removed: int, freed: int) -> None:
        self._cleanup_worker = None
        self.cleanup_btn.setEnabled(True)
        self.cleanup_btn.setText("清理下载残留")
        if removed:
            size = (
                f"{freed / 1024 / 1024:.1f} MB"
                if freed >= 1024 * 1024
                else f"{max(0, freed) / 1024:.0f} KB"
            )
            self.main.set_status(f"已清理 {removed} 个下载残留", "success")
            self.main.toast(f"已清理 {removed} 个临时文件（{size}）", "success")
        else:
            self.main.set_status("没有发现下载残留", "idle")
            self.main.toast("没有发现未完成的下载文件", "info")

    def _diagnose_routes(self) -> None:
        if self._route_worker is not None:
            return
        self.route_btn.setEnabled(False)
        self.route_btn.setText("诊断中…")
        self.route_apply_btn.setVisible(False)
        self.route_hint.setVisible(True)
        self.route_hint.setText("正在连接各下载线路，最多约 10 秒…")
        worker = RouteDiagnosisWorker(self)
        self._route_worker = worker
        worker.progress.connect(self._on_route_progress)
        worker.finished.connect(self._on_route_finished)
        worker.start()

    def _on_route_progress(self, percent: int, message: str) -> None:
        if self._route_worker is None:
            return
        self.route_hint.setText(f"{max(0, min(100, int(percent)))}% · {message}")

    def _on_route_finished(self, report, error: str) -> None:
        worker = self._route_worker
        self._route_worker = None
        if worker is not None:
            worker.deleteLater()
        self.route_btn.setEnabled(True)
        self.route_btn.setText("一键线路诊断")
        if report is None:
            self._route_suggestion = ""
            self.route_apply_btn.setVisible(False)
            self.route_hint.setVisible(True)
            self.route_hint.setText(f"诊断失败：{error or '未知错误'}")
            return
        self.route_hint.setVisible(True)
        self.route_hint.setText(report.as_text())
        suggestion = str(getattr(report, "source_suggestion", "auto") or "auto")
        self._route_suggestion = suggestion
        label = {
            "auto": "智能加速",
            "official": "Mojang 官方源",
            "bmclapi": "BMCLAPI 镜像",
        }.get(suggestion, suggestion)
        current = str(self.main.config.download_source or "auto")
        self.route_apply_btn.setText(f"改用{label}")
        self.route_apply_btn.setVisible(suggestion != current)
        reason = str(getattr(report, "source_reason", "") or "")
        self.main.log(f"线路诊断完成，建议：{label}{('（' + reason + '）') if reason else ''}")

    def _apply_route_suggestion(self) -> None:
        suggestion = self._route_suggestion
        if suggestion not in {"auto", "official", "bmclapi"}:
            return
        index = self.source_combo.findData(suggestion)
        if index < 0:
            return
        self.route_apply_btn.setVisible(False)
        if self.source_combo.currentIndex() == index:
            return
        self.source_combo.setCurrentIndex(index)
        label = {
            "auto": "智能加速",
            "official": "Mojang 官方源",
            "bmclapi": "BMCLAPI 镜像",
        }.get(suggestion, suggestion)
        self.main.toast(f"下载源已切换为{label}", "success")

    def _save_theme(self, theme_value: str) -> None:
        if theme_value == self.main.config.theme:
            return
        self.main.config.theme = theme_value
        self.main.config.save()
        self.main.apply_theme(theme_value, self.main.config.theme_palette)
        self._sync_palette_swatches()

    def _sync_palette_swatches(self) -> None:
        accent = str(getattr(self.main.config, "theme_accent", "") or "")
        for palette_id, button in getattr(self, "palette_group", []):
            swatch = theme.colors(
                self.main.config.theme, palette_id, accent
            )["accent"]
            button.setStyleSheet(
                f"QPushButton {{ border: 1px solid {swatch}; }}"
                f"QPushButton:checked {{ background: {swatch}; color: #FFFFFF; }}"
            )
            button.setChecked(palette_id == self.main.config.theme_palette)
        if hasattr(self, "accent_btn"):
            self.accent_btn.setText(self._accent_text())
            self._paint_accent_swatch(accent)
        self._paint_custom_buttons()

    def _save_palette(self, palette_id: str) -> None:
        accent = str(getattr(self.main.config, "theme_accent", "") or "").strip()
        custom = bool(
            getattr(self.main.config, "custom_theme_enabled", False)
        )
        if palette_id == self.main.config.theme_palette and not accent and not custom:
            self._sync_palette_swatches()
            return
        self.main.config.theme_palette = palette_id
        self.main.config.theme_accent = ""
        # 内置配色本身就是一套完整方案，切过去时清掉手动覆盖色。
        self.main.config.custom_theme_enabled = False
        self.main.config.custom_bg = ""
        self.main.config.custom_card = ""
        self.main.config.custom_text = ""
        self.main.config.save()
        self.main.apply_theme(self.main.config.theme, palette_id)
        self._sync_palette_swatches()
        if hasattr(self, "accent_btn"):
            self.accent_btn.setText(self._accent_text())
            self._paint_accent_swatch("")
        self.main.toast(f"已切换到「{theme.palette_name(palette_id)}」配色", "success")

    def _tune_slider(
        self,
        field: str,
        low: int,
        high: int,
        default: int,
        slot,
        suffix: str | None = None,
    ) -> QSlider:
        slider = QSlider(Qt.Horizontal)
        slider.setRange(low, high)
        slider.setValue(int(getattr(self.main.config, field, default) or default))
        slider.setMinimumWidth(160)
        slider.setToolTip(f"{slider.value()}{suffix or ''}")
        slider.setSingleStep(1)
        slider.setPageStep(5)
        slider.valueChanged.connect(
            lambda value, f=field, s=suffix, w=slider: self._save_bg_tuning(
                f, value, s, w
            )
        )
        slider.sliderReleased.connect(self._commit_bg_tuning)
        return slider

    def _slider_row(
        self, label: str, slider: QSlider, suffix: str = ""
    ) -> QHBoxLayout:
        """一行一个滑块：标签定宽，滑块吃掉整行剩下的宽度，右侧实时显示数值。

        以前三个滑块并排挤在一行，每个只分到一百来像素，拖一像素数值就跳一格，
        手感很差；改成竖排以后行程翻了几倍。
        """
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        name = QLabel(label)
        name.setObjectName("Tiny")
        name.setFixedWidth(40)
        value = QLabel()
        value.setObjectName("Tiny")
        value.setFixedWidth(44)
        value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(name)
        row.addWidget(slider, 1)
        row.addWidget(value)

        def refresh(number: int) -> None:
            value.setText(f"{int(number)}{suffix}")

        refresh(slider.value())
        slider.valueChanged.connect(refresh)
        # 同步配置到控件时会屏蔽信号，这里留一份引用，方便手动刷新数字。
        self._slider_labels[slider] = (value, suffix or "")
        return row

    def _save_bg_tuning(
        self, field: str, value: int, suffix: str | None, slider: QSlider
    ) -> None:
        slider.setToolTip(f"{int(value)}{suffix or ''}")
        value = int(value)
        if int(getattr(self.main.config, field, value)) == value:
            return
        setattr(self.main.config, field, value)
        # 拖动中只让主窗口按新参数重绘（paintEvent 直接读配置），
        # 不重新读图片、不写 config.json，避免每一格都卡一下。
        # 缩放预览用快速插值，松手后再做一次高质量重绘。
        preview = bool(slider.isSliderDown())
        self.main._bg_preview_fast = preview
        self.main.update()
        # 与面板不透明度相同：拖动期间不启动保存定时器，松手才落盘。
        if not preview and hasattr(self, "_bg_save_timer"):
            self._bg_save_timer.start(300)

    def _commit_bg_tuning(self) -> None:
        if hasattr(self, "_bg_save_timer"):
            self._bg_save_timer.stop()
        # 松手后按最高质量重绘一次，把拖动期间的快速插值替换掉。
        self.main._bg_preview_fast = False
        self.main.update()
        self.main.config.save()

    def _save_bg_zoom(self, value: int) -> None:
        self._save_bg_tuning("background_zoom", value, "%", self.bg_zoom_slider)

    def _save_bg_x(self, value: int) -> None:
        self._save_bg_tuning("background_x", value, None, self.bg_x_slider)

    def _save_bg_y(self, value: int) -> None:
        self._save_bg_tuning("background_y", value, None, self.bg_y_slider)

    def _reset_bg_tune(self) -> None:
        defaults = {
            "background_zoom": (100, self.bg_zoom_slider),
            "background_x": (50, self.bg_x_slider),
            "background_y": (50, self.bg_y_slider),
        }
        for field, (value, slider) in defaults.items():
            slider.blockSignals(True)
            slider.setValue(int(value))
            slider.blockSignals(False)
            setattr(self.main.config, field, int(value))
        self.main.config.save()
        self.main.apply_background()
        self.main.toast("背景位置已复位", "info")

    def _accent_text(self) -> str:
        accent = str(getattr(self.main.config, "theme_accent", "") or "").strip()
        return f"强调色 {accent.upper()}" if accent else "选择颜色"

    def _paint_accent_swatch(self, accent: str) -> None:
        if not hasattr(self, "accent_swatch"):
            return
        color = accent if theme.is_hex_color(accent) else colors()["accent"]
        self.accent_swatch.setStyleSheet(
            f"background: {color}; border-radius: 9px;"
            f" border: 1px solid {colors()['border_strong']};"
        )
        self.accent_swatch.setVisible(bool(accent))

    def _apply_accent(self, accent: str) -> None:
        self.main.config.theme_accent = accent
        self.main.config.save()
        self.main.apply_theme(self.main.config.theme, self.main.config.theme_palette)
        self._sync_palette_swatches()
        self.accent_btn.setText(self._accent_text())
        self._paint_accent_swatch(accent)

    def _pick_accent(self) -> None:
        current = str(getattr(self.main.config, "theme_accent", "") or "").strip()
        seed = current if theme.is_hex_color(current) else colors()["accent"]
        picked = QColorDialog.getColor(
            QColor(seed), self, "选择强调色", QColorDialog.DontUseNativeDialog
        )
        if not picked.isValid():
            return
        self._apply_accent(picked.name().upper())
        self.main.toast("强调色已应用", "success")

    # ------------------------------------------------------------------
    # 界面配色（底色 / 卡片 / 文字）与推荐设置

    _CUSTOM_LABELS = {"bg": "底色", "card": "卡片", "text": "文字"}

    def _effective_custom_color(self, key: str) -> str:
        config = self.main.config
        if bool(getattr(config, "custom_theme_enabled", False)):
            value = str(getattr(config, f"custom_{key}", "") or "")
            if theme.is_hex_color(value):
                return value.upper()
        return colors()[key].upper()

    def _paint_custom_buttons(self) -> None:
        if not hasattr(self, "custom_color_buttons"):
            return
        config = self.main.config
        enabled = bool(getattr(config, "custom_theme_enabled", False))
        for key, button in self.custom_color_buttons.items():
            label = self._CUSTOM_LABELS.get(key, key)
            value = str(getattr(config, f"custom_{key}", "") or "")
            active = enabled and theme.is_hex_color(value)
            button.setText(
                f"{label} · {value.upper()}" if active else f"{label}（跟随）"
            )
            button.setToolTip(
                f"当前{label}颜色 {self._effective_custom_color(key)}，点击修改"
            )

    def _pick_custom_color(self, key: str) -> None:
        label = self._CUSTOM_LABELS.get(key, key)
        seed = self._effective_custom_color(key)
        picked = QColorDialog.getColor(
            QColor(seed), self, f"选择{label}颜色", QColorDialog.DontUseNativeDialog
        )
        if not picked.isValid():
            return
        config = self.main.config
        config.custom_theme_enabled = True
        setattr(config, f"custom_{key}", picked.name().upper())
        config.save()
        self.main.apply_theme(config.theme, config.theme_palette)
        self._sync_palette_swatches()
        self.main.toast(f"{label}颜色已应用", "success")

    def _reset_custom_colors(self) -> None:
        config = self.main.config
        if not bool(getattr(config, "custom_theme_enabled", False)) and not any(
            str(getattr(config, f"custom_{key}", "") or "")
            for key in self._CUSTOM_LABELS
        ):
            return
        config.custom_theme_enabled = False
        for key in self._CUSTOM_LABELS:
            setattr(config, f"custom_{key}", "")
        config.save()
        self.main.apply_theme(config.theme, config.theme_palette)
        self._sync_palette_swatches()
        self.main.toast("已恢复主题自带的界面颜色", "info")

    def _apply_recommended_settings(self) -> None:
        """一键套用作者当前使用的个性化方案，不碰背景图片本身。"""
        config = self.main.config
        config.theme = "dark"
        config.theme_palette = "sakura"
        config.theme_accent = ""
        config.custom_theme_enabled = False
        config.custom_bg = ""
        config.custom_card = ""
        config.custom_text = ""
        config.surface_opacity = 88
        config.background_mode = "cover"
        config.background_opacity = 62
        config.background_zoom = 100
        config.background_x = 50
        config.background_y = 50
        config.launch_background = True
        config.game_auto_optimize = True
        config.save()
        if hasattr(self, "theme_seg"):
            self.theme_seg.set_value("dark")
        self.main.apply_theme("dark", "sakura")
        self.main.apply_background()
        self._sync_personalization()
        self._refresh_wallpaper_text()
        for switch in (
            getattr(self, "launch_bg_switch", None),
            getattr(self, "auto_optimize_switch", None),
        ):
            if switch is not None:
                switch.blockSignals(True)
                switch.setChecked(True)
                switch.blockSignals(False)
        self.main.toast("已套用推荐个性化设置", "success")

    def _save_surface_opacity(self, value: int) -> None:
        value = int(value)
        if hasattr(self, "surface_label"):
            self.surface_label.setText(f"{value}%")
        if int(getattr(self.main.config, "surface_opacity", 100) or 100) == value:
            return
        # 先记到配置里，真正重建 QSS 要等手停下来；拖动过程中只刷新数字。
        self.main.config.surface_opacity = value
        # 拖动中绝不能启动定时器：手速一慢就会触发全局 setStyleSheet，
        # 整个窗口重新算样式，表现为拖动一顿一顿的。只有点击滑槽或
        # 键盘改值（isSliderDown() 为 False）才走延迟提交。
        slider = getattr(self, "surface_slider", None)
        if slider is not None and slider.isSliderDown():
            return
        if hasattr(self, "_surface_timer"):
            self._surface_timer.start(200)

    def _commit_surface_opacity(self) -> None:
        if hasattr(self, "_surface_timer"):
            self._surface_timer.stop()
        value = int(getattr(self.main.config, "surface_opacity", 100) or 100)
        applied = getattr(self.main, "_applied_theme_key", None)
        # 拖了一圈又回到原值，或者界面已经应用了这个不透明度，就只补保存。
        if applied is not None and len(applied) > 3 and applied[3] == value:
            self.main.config.save()
            return
        self.main.config.save()
        self.main.apply_theme(self.main.config.theme, self.main.config.theme_palette)

    def _wallpaper_text(self) -> str:
        path = str(getattr(self.main.config, "background_image", "") or "").strip()
        if not path:
            return "未设置"
        hint = getattr(self.main, "_bg_hint", "")
        if hint:
            return hint
        return Path(path).name

    def _refresh_wallpaper_text(self) -> None:
        if hasattr(self, "wallpaper_label"):
            self.wallpaper_label.setText(self._wallpaper_text())
            self.wallpaper_label.setToolTip(
                str(getattr(self.main.config, "background_image", "") or "")
            )

    def _pick_wallpaper(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            "选择背景图",
            str(Path.home()),
            "图片 (*.png *.jpg *.jpeg *.webp *.bmp *.gif)",
        )
        if not path:
            return
        if not wallpaper.is_supported(path):
            self.main.toast("这个格式不支持，请选择 PNG / JPG / WebP 图片", "warning")
            return
        if wallpaper.load_image(path) is None:
            self.main.toast("这张图片无法读取，请换一张", "warning")
            return
        self.main.config.background_image = path
        softened = self._soften_surface_for_wallpaper()
        self.main.config.save()
        self.main.apply_background()
        if softened:
            self.main.apply_theme(self.main.config.theme, self.main.config.theme_palette)
            self._sync_personalization()
        self._refresh_wallpaper_text()
        self.main.toast("背景已更新", "success")

    def _soften_surface_for_wallpaper(self) -> bool:
        """面板不透明时新背景图几乎看不见，选图后自动降到能透出的程度。"""
        if int(getattr(self.main.config, "surface_opacity", 100) or 100) <= 88:
            return False
        self.main.config.surface_opacity = 88
        return True

    def _clear_wallpaper(self) -> None:
        if not str(getattr(self.main.config, "background_image", "") or "").strip():
            return
        self.main.config.background_image = ""
        self.main.config.save()
        self.main.apply_background()
        self._refresh_wallpaper_text()
        self.main.toast("已恢复纯色背景", "info")

    def _save_wallpaper_mode(self, _index: int = -1) -> None:
        mode = str(self.wallpaper_mode_combo.currentData() or "cover")
        if mode == getattr(self.main.config, "background_mode", "cover"):
            return
        self.main.config.background_mode = mode
        self.main.config.save()
        self.main.apply_background()

    def _save_wallpaper_opacity(self, value: int) -> None:
        value = int(value)
        if int(getattr(self.main.config, "background_opacity", 28)) == value:
            return
        self.main.config.background_opacity = value
        # 背景图已经加载在 MainWindow 里，改可见度只需重绘，不用重新读文件。
        if getattr(self.main, "_bg_image", None) is not None:
            self.main.update()
        slider = getattr(self, "wallpaper_opacity", None)
        if slider is not None and slider.isSliderDown():
            return
        if hasattr(self, "_wallpaper_save_timer"):
            self._wallpaper_save_timer.start(300)

    def _commit_wallpaper_opacity(self) -> None:
        if hasattr(self, "_wallpaper_save_timer"):
            self._wallpaper_save_timer.stop()
        self.main.config.save()

    def _save_launch_background(self, checked: bool) -> None:
        if bool(getattr(self.main.config, "launch_background", True)) == bool(checked):
            return
        self.main.config.launch_background = bool(checked)
        self.main.config.save()

    def _save_auto_optimize(self, checked: bool) -> None:
        if bool(getattr(self.main.config, "game_auto_optimize", True)) == bool(
            checked
        ):
            return
        self.main.config.game_auto_optimize = bool(checked)
        self.main.config.save()
        self.main.toast(
            "游戏启动后会自动优化，运行中卡顿也会自动调整"
            if checked
            else "已关闭游戏自动优化，不再调整游戏进程",
            "success" if checked else "info",
        )

    def _save_auto(self, checked: bool) -> None:
        if bool(self.main.config.auto_complete) == bool(checked):
            return
        self.main.config.auto_complete = bool(checked)
        self.main.config.save()

    def refresh_update_state(self) -> None:
        if not hasattr(self, "update_status"):
            return
        palette = {
            "idle": colors()["muted"],
            "busy": colors()["accent"],
            "accent": colors()["accent"],
            "success": colors()["green"],
            "error": colors()["red"],
        }
        color = palette.get(self.main.update_state_kind, colors()["muted"])
        self.update_status.setText(self.main.update_state_text)
        self.update_status.setStyleSheet(
            f"color: {color}; font-size: 11px; font-weight: 600;"
        )
        last = str(self.main.config.update_last_check or "").strip()
        self.update_status.setToolTip(
            f"上次检查：{last}" if last else "还没有检查过更新"
        )
        busy = bool(getattr(self.main, "_update_busy", False))
        self.update_btn.setEnabled(not busy)
        self.update_btn.setText("正在检查…" if busy else "检查更新")
        self.update_auto_switch.setChecked(
            bool(self.main.config.update_auto_check)
        )
        self.update_url_edit.setText(DEFAULT_UPDATE_URL)

    def _check_updates(self) -> None:
        self.main.check_for_updates(manual=True)

    def _open_update_site(self) -> None:
        self.main.open_update_site()

    def _save_update_auto(self, checked: bool) -> None:
        if bool(self.main.config.update_auto_check) == bool(checked):
            return
        self.main.config.update_auto_check = bool(checked)
        self.main.config.save()
        self.main.toast(
            "启动时会自动检查更新" if checked else "已关闭启动时自动检查更新",
            "success",
        )

    def _sync_personalization(self) -> None:
        """配置可能在别处改过，回到设置页时把个性化控件重新对齐。"""
        config = self.main.config
        if hasattr(self, "accent_btn"):
            self._sync_palette_swatches()
        if hasattr(self, "surface_slider"):
            value = int(getattr(config, "surface_opacity", 100) or 100)
            self.surface_slider.blockSignals(True)
            self.surface_slider.setValue(value)
            self.surface_slider.blockSignals(False)
            self.surface_label.setText(f"{value}%")
        if hasattr(self, "bg_zoom_slider"):
            for field, slider, suffix in (
                ("background_zoom", self.bg_zoom_slider, "%"),
                ("background_x", self.bg_x_slider, None),
                ("background_y", self.bg_y_slider, None),
            ):
                slider.blockSignals(True)
                slider.setValue(int(getattr(config, field, slider.value())))
                slider.blockSignals(False)
                slider.setToolTip(f"{slider.value()}{suffix or ''}")
                entry = getattr(self, "_slider_labels", {}).get(slider)
                if entry is not None:
                    entry[0].setText(f"{slider.value()}{entry[1]}")
        if hasattr(self, "wallpaper_opacity"):
            slider = self.wallpaper_opacity
            slider.blockSignals(True)
            slider.setValue(int(getattr(config, "background_opacity", 28)))
            slider.blockSignals(False)
            entry = getattr(self, "_slider_labels", {}).get(slider)
            if entry is not None:
                entry[0].setText(f"{slider.value()}{entry[1]}")
        self._paint_custom_buttons()
        if hasattr(self, "auto_optimize_switch"):
            self.auto_optimize_switch.blockSignals(True)
            self.auto_optimize_switch.setChecked(
                bool(getattr(config, "game_auto_optimize", True))
            )
            self.auto_optimize_switch.blockSignals(False)
        if hasattr(self, "launch_bg_switch"):
            self.launch_bg_switch.blockSignals(True)
            self.launch_bg_switch.setChecked(
                bool(getattr(config, "launch_background", True))
            )
            self.launch_bg_switch.blockSignals(False)
        if hasattr(self, "theme_seg"):
            self.theme_seg.set_value(config.theme)

    def on_show(self) -> None:
        self.refresh_account()
        self.isolation_switch.setChecked(bool(self.main.config.version_isolation))
        if hasattr(self, "background_switch"):
            self.background_switch.setChecked(
                bool(getattr(self.main.config, "background_enabled", True))
            )
        source_index = self.source_combo.findData(self.main.config.download_source)
        self.source_combo.setCurrentIndex(max(0, source_index))
        thread_index = self.thread_combo.findData(self.main.config.download_threads)
        if thread_index >= 0:
            self.thread_combo.setCurrentIndex(thread_index)
        self._populate_java(self.main.java_installs)
        self.refresh_shortcut_state()
        self.refresh_update_state()
        self._refresh_snapshot_hint()
        self.refresh_developer_state()
        self._sync_personalization()
        self.main.ensure_java_detected()
