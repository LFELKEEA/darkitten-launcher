from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import (
    QDesktopServices,
    QImage,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...accounts import (
    Account,
    account_key,
    create_offline_account,
    offline_uuid,
    ordered_accounts,
    primary_account,
    remove_account,
    upsert_account,
)
from ...littleskin import (
    LittleSkinAccount,
    clear_account as clear_littleskin_account,
    load_account as load_littleskin_account,
    save_account as save_littleskin_account,
)
from ...skin_library import (
    LibrarySkin,
    SkinLibraryError,
    add_skin,
    delete_skin,
    ensure_library,
    export_skin,
    get_skin,
    import_path,
    list_skins,
    load_entry_image,
    path_matches,
    rename_skin,
    set_variant,
    sync_preview_copy,
)
from ...skins import (
    SKIN_DIR,
    CurrentSkin,
    SkinError,
    SkinFile,
    account_skin_copy_path,
    default_skin,
    load_skin_file,
    local_skin_path,
    normalize_player_name,
    variant_text,
)
from ...workers import (
    LittleSkinSyncWorker,
    PlayerSkinLookupWorker,
    SkinFetchWorker,
    SkinResetWorker,
    SkinUploadWorker,
)
from .. import icons
from ..dialogs import ConfirmDialog, TextInputDialog
from ..littleskin_dialog import LittleSkinLoginDialog
from ..skin_preview import SkinPreviewWidget
from ..widgets import (
    Card,
    ChibiCompanion,
    SegmentedControl,
    badge,
    colors,
    hline,
    icon_button,
    repolish,
)

SKIN_FORUM_URL = "https://klpbbs.com/forum.php?mod=forumdisplay&fid=54"
FORUM_URL = "https://klpbbs.com/"
LITTLESKIN_URL = "https://littleskin.cn/"
LITTLESKIN_CLOSET_URL = "https://littleskin.cn/user/closet"


def _rounded_face(image: QImage, size: int = 48) -> QPixmap:
    if image.isNull():
        image = default_skin()
    face = image.copy(8, 8, 8, 8)
    scaled = face.scaled(
        size, size, Qt.IgnoreAspectRatio, Qt.FastTransformation
    )
    canvas = QImage(size, size, QImage.Format_ARGB32)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(0.5, 0.5, size - 1, size - 1, 11, 11)
    painter.setClipPath(path)
    painter.drawImage(0, 0, scaled)
    painter.end()
    return QPixmap.fromImage(canvas)


class LibrarySkinCard(QFrame):
    """皮肤库中的一个皮肤卡片。"""

    use_requested = Signal(str)
    delete_requested = Signal(str)
    rename_requested = Signal(str)
    download_requested = Signal(str)
    preview_requested = Signal(str)

    def __init__(
        self,
        entry: LibrarySkin,
        image: QImage,
        active: bool,
        previewing: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.entry = entry
        self._pressed = False
        self.setObjectName("SoftCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setProperty("previewing", "true" if previewing else "false")
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(132)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        tip = [
            f"名称：{entry.name}",
            f"尺寸：{'64×32 旧版' if entry.legacy else '64×64'}",
            f"模型：{'Slim' if entry.variant == 'slim' else 'Classic'}",
            "单击卡片在左侧预览，点“使用”才会应用到账户",
        ]
        if entry.source:
            tip.append(f"来源：{entry.source}")
        self.setToolTip("\n".join(tip))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 9, 9, 9)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(9)
        thumb = QLabel()
        thumb.setFixedSize(68, 68)
        thumb.setAlignment(Qt.AlignCenter)
        thumb.setStyleSheet(
            f"background: {colors()['card']}; border: 1px solid {colors()['border']};"
            " border-radius: 9px;"
        )
        if not image.isNull():
            thumb.setPixmap(
                QPixmap.fromImage(image).scaled(
                    64,
                    64,
                    Qt.KeepAspectRatio,
                    Qt.FastTransformation,
                )
            )
        top.addWidget(thumb)

        info = QVBoxLayout()
        info.setSpacing(3)
        name = QLabel(entry.name)
        name.setWordWrap(True)
        name.setMaximumHeight(36)
        name.setStyleSheet("font-weight: 700; font-size: 12px;")
        info.addWidget(name)

        badges = QHBoxLayout()
        badges.setSpacing(4)
        badges.addWidget(
            badge("Slim" if entry.variant == "slim" else "Classic",
                  "purple" if entry.variant == "slim" else "gray")
        )
        if entry.legacy:
            badges.addWidget(badge("64×32", "orange"))
        if active:
            badges.addWidget(badge("使用中", "green"))
        elif previewing:
            badges.addWidget(badge("预览中", "blue"))
        badges.addStretch(1)
        info.addLayout(badges)

        added = ""
        if entry.added:
            try:
                added = datetime.fromtimestamp(entry.added).strftime("%Y-%m-%d")
            except (OSError, ValueError, OverflowError):
                added = ""
        meta = QLabel(added or "本地皮肤")
        meta.setObjectName("Tiny")
        info.addWidget(meta)
        info.addStretch(1)
        top.addLayout(info, 1)
        layout.addLayout(top)

        actions = QHBoxLayout()
        actions.setSpacing(4)
        use_btn = QPushButton("使用中" if active else "使用")
        use_btn.setObjectName("Soft" if not active else "Ghost")
        use_btn.setCursor(Qt.PointingHandCursor)
        use_btn.setEnabled(not active)
        use_btn.clicked.connect(lambda: self.use_requested.emit(self.entry.id))
        rename_btn = icon_button(
            "edit", "重命名皮肤", colors()["text2"], 30, 16
        )
        rename_btn.setObjectName("SkinAction")
        rename_btn.clicked.connect(
            lambda: self.rename_requested.emit(self.entry.id)
        )
        download_btn = icon_button(
            "download", "下载皮肤 PNG 到其他位置", colors()["text2"], 30, 16
        )
        download_btn.setObjectName("SkinAction")
        download_btn.clicked.connect(
            lambda: self.download_requested.emit(self.entry.id)
        )
        delete_btn = icon_button(
            "trash", "从皮肤库移除", colors()["red"], 30, 16
        )
        delete_btn.setObjectName("SkinAction")
        delete_btn.clicked.connect(
            lambda: self.delete_requested.emit(self.entry.id)
        )
        actions.addWidget(use_btn)
        actions.addStretch(1)
        actions.addWidget(download_btn)
        actions.addWidget(rename_btn)
        actions.addWidget(delete_btn)
        layout.addLayout(actions)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._pressed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._pressed:
            self.preview_requested.emit(self.entry.id)
        self._pressed = False
        super().mouseReleaseEvent(event)


class SkinPage(QWidget):
    def __init__(self, main, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.main = main
        self._skin_file: SkinFile | None = None
        self._current_skin: CurrentSkin | None = None
        self._fetch_worker: SkinFetchWorker | None = None
        self._upload_worker: SkinUploadWorker | None = None
        self._reset_worker: SkinResetWorker | None = None
        self._player_worker: PlayerSkinLookupWorker | None = None
        self._littleskin = load_littleskin_account(self.main.config)
        self._littleskin_worker: LittleSkinSyncWorker | None = None
        self._busy = False
        self._auto_fetch_done: set[str] = set()
        self._syncing_variant = False
        self._previewing_id = ""
        self._target: Account = self.main.current_account()
        self._fetch_key = ""
        self.setAcceptDrops(True)
        self._build()
        self._load_initial_skin()
        self.main.account_changed.connect(self.refresh_account)
        self.refresh_account()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll = QScrollArea()
        scroll = self.scroll
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        container = QWidget()
        scroll.setWidget(container)
        outer.addWidget(scroll)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(22, 18, 22, 22)
        layout.setSpacing(14)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel("猫猫试衣间")
        title.setObjectName("PageTitle")
        sub = QLabel(
            "导入 64×64 或 64×32 的 PNG 皮肤，收进皮肤库并实时查看 3D 效果。"
            "正版账户可以上传到 Mojang，离线账户也能在游戏内使用本地皮肤。"
        )
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        titles.addWidget(title)
        titles.addWidget(sub)
        header.addLayout(titles, 1)
        header.addWidget(ChibiCompanion(60, "skin"), 0, Qt.AlignTop)

        self.account_badge = badge("离线预览", "gray")
        header.addWidget(self.account_badge, 0, Qt.AlignTop)
        layout.addLayout(header)

        content = QHBoxLayout()
        content.setSpacing(14)
        left = QVBoxLayout()
        left.setSpacing(12)
        left.addWidget(self._build_preview_card(), 0, Qt.AlignTop)
        left.addWidget(self._build_community_card(), 0, Qt.AlignTop)
        left.addStretch(1)
        content.addLayout(left, 0)

        right = QVBoxLayout()
        right.setSpacing(12)
        right.addWidget(self._build_account_card())
        right.addWidget(self._build_library_card())
        right.addWidget(self._build_upload_card())
        right.addStretch(1)
        content.addLayout(right, 1)
        layout.addLayout(content, 1)

    def _build_preview_card(self) -> QWidget:
        card = Card()
        self._preview_card = card
        card.setFixedWidth(438)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(9)

        header = QHBoxLayout()
        title = QLabel("3D 预览")
        title.setObjectName("H2")
        header.addWidget(title)
        header.addStretch(1)
        self.size_badge = badge("64×64", "blue")
        self.model_badge = badge("Classic", "gray")
        header.addWidget(self.size_badge)
        header.addWidget(self.model_badge)
        layout.addLayout(header)

        self.preview = SkinPreviewWidget()
        self.preview.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.preview.setMinimumHeight(240)
        layout.addWidget(self.preview, 1)

        self.action_control = SegmentedControl()
        for key, label in SkinPreviewWidget.ACTIONS:
            self.action_control.add_item(label, key)
        self.action_control.changed.connect(self._on_preview_action)
        layout.addWidget(self.action_control)

        hint = QLabel("切换动作 · 拖动旋转 · 滚轮缩放 · 双击复位")
        hint.setObjectName("Tiny")
        hint.setAlignment(Qt.AlignCenter)
        layout.addWidget(hint)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        flip_btn = QPushButton("翻面 180°")
        flip_btn.setObjectName("Secondary")
        flip_btn.setCursor(Qt.PointingHandCursor)
        flip_btn.setIcon(icons.icon("flip", colors()["text2"], 15))
        flip_btn.clicked.connect(self.preview.flip)
        reset_btn = QPushButton("重置视角")
        reset_btn.setObjectName("Ghost")
        reset_btn.setCursor(Qt.PointingHandCursor)
        reset_btn.setIcon(icons.icon("rotate", colors()["text2"], 15))
        reset_btn.clicked.connect(self.preview.reset_view)
        controls.addWidget(flip_btn)
        controls.addWidget(reset_btn)
        controls.addStretch(1)
        layout.addLayout(controls)
        return card

    def _on_preview_action(self, action: str) -> None:
        self.preview.set_action(action)

    def _fit_preview(self) -> None:
        """按窗口高度收缩预览，保证小窗口首屏能看到完整模型。"""
        if not hasattr(self, "preview") or not hasattr(self, "_preview_card"):
            return
        viewport = self.scroll.viewport()
        height = viewport.height() if viewport.height() > 200 else self.height()
        target = int(max(210, min(430, height - 350)))
        if self.preview.height() != target:
            self.preview.setFixedHeight(target)
            self._preview_card.updateGeometry()
        width = viewport.width() if viewport.width() > 300 else self.width()
        card_width = int(max(300, min(438, width * 0.47)))
        if self._preview_card.width() != card_width:
            self._preview_card.setFixedWidth(card_width)
        if (
            hasattr(self, "_community_card")
            and self._community_card.width() != card_width
        ):
            self._community_card.setFixedWidth(card_width)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_preview()

    def _build_account_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("账户皮肤")
        title.setObjectName("H2")
        header.addWidget(title)
        header.addStretch(1)
        self.mode_badge = badge("离线模式", "gray")
        header.addWidget(self.mode_badge)
        layout.addLayout(header)

        target_row = QHBoxLayout()
        target_row.setSpacing(9)
        target_label = QLabel("为账户设置")
        target_label.setStyleSheet("font-weight: 600;")
        self.account_combo = QComboBox()
        self.account_combo.setMinimumWidth(200)
        self.account_combo.setToolTip("切换要设置皮肤的账户，每个账户保存各自的皮肤")
        self.account_combo.currentIndexChanged.connect(self._on_target_changed)
        target_row.addWidget(target_label)
        target_row.addWidget(self.account_combo, 1)
        self.new_account_btn = icon_button(
            "user", "创建离线账号", colors()["accent"], 30, 16
        )
        self.new_account_btn.clicked.connect(self._create_offline_account)
        target_row.addWidget(self.new_account_btn)
        layout.addLayout(target_row)

        row = QHBoxLayout()
        row.setSpacing(11)
        self.face_label = QLabel()
        self.face_label.setFixedSize(48, 48)
        self.face_label.setPixmap(_rounded_face(default_skin(), 48))
        row.addWidget(self.face_label)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.account_name = QLabel("离线预览")
        self.account_name.setStyleSheet("font-size: 15px; font-weight: 700;")
        self.account_uuid = QLabel("")
        self.account_uuid.setObjectName("Tiny")
        self.account_uuid.setWordWrap(True)
        texts.addWidget(self.account_name)
        texts.addWidget(self.account_uuid)
        row.addLayout(texts, 1)
        layout.addLayout(row)
        layout.addWidget(hline())

        self.current_label = QLabel("尚未读取正版皮肤。")
        self.current_label.setObjectName("Tiny")
        self.current_label.setWordWrap(True)
        layout.addWidget(self.current_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.refresh_skin_btn = QPushButton("读取正版皮肤")
        self.refresh_skin_btn.setObjectName("Secondary")
        self.refresh_skin_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_skin_btn.setIcon(icons.icon("refresh", colors()["text2"], 15))
        self.refresh_skin_btn.clicked.connect(self._fetch_current_skin)
        self.reset_skin_btn = QPushButton("恢复默认皮肤")
        self.reset_skin_btn.setObjectName("Danger")
        self.reset_skin_btn.setCursor(Qt.PointingHandCursor)
        self.reset_skin_btn.clicked.connect(self._reset_skin)
        buttons.addWidget(self.refresh_skin_btn)
        buttons.addWidget(self.reset_skin_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Tiny")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        return card

    def _build_library_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(9)

        header = QHBoxLayout()
        title = QLabel("皮肤库")
        title.setObjectName("H2")
        header.addWidget(title)
        self.library_count = badge("0 款", "gray")
        header.addWidget(self.library_count)
        header.addStretch(1)
        self.lookup_btn = QPushButton("其他正版皮肤")
        self.lookup_btn.setObjectName("Soft")
        self.lookup_btn.setCursor(Qt.PointingHandCursor)
        self.lookup_btn.setIcon(icons.icon("search", colors()["accent"], 15))
        self.lookup_btn.setToolTip(
            "输入正版玩家名称，把对方当前使用的皮肤下载并加入皮肤库"
        )
        self.lookup_btn.clicked.connect(self._lookup_player_skin)
        header.addWidget(self.lookup_btn)
        import_btn = QPushButton("导入 PNG")
        import_btn.setObjectName("Soft")
        import_btn.setCursor(Qt.PointingHandCursor)
        import_btn.setIcon(icons.icon("import", colors()["accent"], 15))
        import_btn.clicked.connect(self._choose_skin)
        header.addWidget(import_btn)
        layout.addLayout(header)

        hint = QLabel(
            "可以保存多套皮肤。单击卡片可以在左侧预览，点卡片上的“使用”才会应用到账户；"
            "离线账户启动游戏时会自动加载，正版账户再点“上传并使用”同步。"
            "右上角“其他正版皮肤”可以按玩家名称查询并入库，"
            "卡片下方的下载按钮可以把皮肤 PNG 保存到其他位置。"
        )
        hint.setObjectName("Tiny")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.library_grid_host = QWidget()
        self.library_grid = QGridLayout(self.library_grid_host)
        self.library_grid.setContentsMargins(0, 0, 0, 0)
        self.library_grid.setHorizontalSpacing(8)
        self.library_grid.setVerticalSpacing(8)
        for column in range(3):
            self.library_grid.setColumnStretch(column, 1)
        layout.addWidget(self.library_grid_host)

        self.library_empty = QLabel(
            "皮肤库还是空的。导入一张 PNG，或把图片直接拖进窗口。"
        )
        self.library_empty.setObjectName("Tiny")
        self.library_empty.setWordWrap(True)
        layout.addWidget(self.library_empty)
        return card

    def _build_upload_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 13)
        layout.setSpacing(9)

        header = QHBoxLayout()
        title = QLabel("选择与上传")
        title.setObjectName("H2")
        header.addWidget(title)
        header.addStretch(1)
        info = QLabel("PNG · 64×64 / 64×32")
        info.setObjectName("Tiny")
        header.addWidget(info)
        layout.addLayout(header)

        file_row = QHBoxLayout()
        file_row.setSpacing(7)
        self.file_edit = QLineEdit()
        self.file_edit.setReadOnly(True)
        self.file_edit.setPlaceholderText("尚未选择皮肤，也可以把 PNG 拖进窗口")
        self.file_edit.setMinimumWidth(260)
        self.select_btn = QPushButton("选择 PNG")
        self.select_btn.setObjectName("Soft")
        self.select_btn.setCursor(Qt.PointingHandCursor)
        self.select_btn.setIcon(icons.icon("image", colors()["accent"], 15))
        self.select_btn.clicked.connect(self._choose_skin)
        file_row.addWidget(self.file_edit, 1)
        file_row.addWidget(self.select_btn)
        layout.addLayout(file_row)

        model_row = QHBoxLayout()
        model_row.setSpacing(10)
        model_label = QLabel("皮肤模型")
        model_label.setStyleSheet("font-weight: 600;")
        self.variant_tabs = SegmentedControl()
        self.variant_tabs.add_item("Classic（标准手臂）", "classic")
        self.variant_tabs.add_item("Slim（Alex 细手臂）", "slim")
        self.variant_tabs.set_value(self._target.skin_variant)
        self.variant_tabs.changed.connect(self._on_variant_changed)
        model_row.addWidget(model_label)
        model_row.addWidget(self.variant_tabs)
        model_row.addStretch(1)
        layout.addLayout(model_row)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.upload_btn = QPushButton("上传并使用")
        self.upload_btn.setObjectName("Primary")
        self.upload_btn.setCursor(Qt.PointingHandCursor)
        self.upload_btn.setIcon(icons.icon("shirt", "#FFFFFF", 15))
        self.upload_btn.clicked.connect(self._upload_skin)
        folder_btn = QPushButton("打开皮肤文件夹")
        folder_btn.setObjectName("Ghost")
        folder_btn.setCursor(Qt.PointingHandCursor)
        folder_btn.setIcon(icons.icon("folder", colors()["text2"], 15))
        folder_btn.clicked.connect(self._open_skin_folder)
        actions.addWidget(self.upload_btn)
        actions.addWidget(folder_btn)
        actions.addStretch(1)
        layout.addLayout(actions)

        note = QLabel(
            "选择文件后会复制一份到皮肤库，原始图片不会被修改。"
            "正版账户点击“上传并使用”会替换 Mojang 账户皮肤；"
            "离线账户点击“离线使用”后，启动游戏时由本地皮肤服务加载。"
        )
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        layout.addWidget(note)
        return card

    def _build_community_card(self) -> QWidget:
        card = Card()
        self._community_card = card
        card.setFixedWidth(438)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 13, 18, 13)
        layout.setSpacing(8)

        title = QLabel("资源与社区")
        title.setObjectName("H2")
        layout.addWidget(title)
        desc = QLabel(
            "登录 LittleSkin 后会自动读取角色皮肤并加入皮肤库；"
            "也可以打开皮肤站挑选或上传作品，再去苦力怕论坛找资源。"
        )
        desc.setObjectName("Tiny")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        account_row = QHBoxLayout()
        account_row.setSpacing(9)
        self.ls_avatar = QLabel()
        self.ls_avatar.setFixedSize(38, 38)
        self.ls_avatar.setPixmap(_rounded_face(default_skin(), 38))
        account_row.addWidget(self.ls_avatar)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        self.ls_title = QLabel("未登录 LittleSkin")
        self.ls_title.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.ls_sub = QLabel("登录后自动同步角色皮肤，密码不会保存。")
        self.ls_sub.setObjectName("Tiny")
        self.ls_sub.setWordWrap(True)
        texts.addWidget(self.ls_title)
        texts.addWidget(self.ls_sub)
        account_row.addLayout(texts, 1)
        layout.addLayout(account_row)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.ls_login_btn = QPushButton("登录 LittleSkin")
        self.ls_login_btn.setObjectName("Soft")
        self.ls_login_btn.setCursor(Qt.PointingHandCursor)
        self.ls_login_btn.setIcon(icons.icon("user", colors()["accent"], 15))
        self.ls_login_btn.clicked.connect(self._littleskin_login)

        self.ls_sync_btn = QPushButton("同步皮肤")
        self.ls_sync_btn.setObjectName("Soft")
        self.ls_sync_btn.setCursor(Qt.PointingHandCursor)
        self.ls_sync_btn.setIcon(icons.icon("refresh", colors()["accent"], 15))
        self.ls_sync_btn.clicked.connect(self._littleskin_sync)

        self.ls_open_btn = QPushButton("打开 LittleSkin")
        self.ls_open_btn.setObjectName("Ghost")
        self.ls_open_btn.setCursor(Qt.PointingHandCursor)
        self.ls_open_btn.setIcon(icons.icon("globe", colors()["text2"], 15))
        self.ls_open_btn.clicked.connect(lambda: self._open_url(LITTLESKIN_URL))

        self.ls_logout_btn = QPushButton("退出")
        self.ls_logout_btn.setObjectName("Ghost")
        self.ls_logout_btn.setCursor(Qt.PointingHandCursor)
        self.ls_logout_btn.setToolTip("清除 LittleSkin 登录令牌，保留已同步的皮肤")
        self.ls_logout_btn.clicked.connect(self._littleskin_logout)

        buttons.addWidget(self.ls_login_btn)
        buttons.addWidget(self.ls_sync_btn)
        buttons.addWidget(self.ls_open_btn)
        buttons.addWidget(self.ls_logout_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(hline())

        forum_row = QHBoxLayout()
        forum_row.setSpacing(8)
        skin_forum = QPushButton("苦力怕皮肤版块")
        skin_forum.setObjectName("Ghost")
        skin_forum.setCursor(Qt.PointingHandCursor)
        skin_forum.setIcon(icons.icon("shirt", colors()["text2"], 15))
        skin_forum.clicked.connect(lambda: self._open_url(SKIN_FORUM_URL))
        home = QPushButton("论坛首页")
        home.setObjectName("Ghost")
        home.setCursor(Qt.PointingHandCursor)
        home.setIcon(icons.icon("external", colors()["text2"], 15))
        home.clicked.connect(lambda: self._open_url(FORUM_URL))
        forum_row.addWidget(skin_forum)
        forum_row.addWidget(home)
        forum_row.addStretch(1)
        layout.addLayout(forum_row)

        self._refresh_littleskin()
        return card

    # ------------------------------------------------------------------
    def _ensure_target(self) -> Account:
        """确保当前目标账户仍在账户列表里，并同步为最新数据。"""
        accounts = ordered_accounts(self.main.config)
        key = account_key(self._target)
        for account in accounts:
            if account_key(account) == key:
                self._target = account
                return self._target
        self._target = primary_account(self.main.config)
        return self._target

    def set_target_account(self, account: Account) -> None:
        self._target = account
        self._load_target_skin()
        self.refresh_account()

    def _target_skin_path(self, account: Account | None = None) -> Path | None:
        account = account or self._target
        configured = str(account.skin_path or "").strip()
        if configured:
            path = Path(configured)
            if path.is_file():
                return path
        # 旧版本只保存了全局预览副本，仅主账号可以回退使用，避免串皮肤。
        if account_key(account) == account_key(self.main.current_account()):
            local = local_skin_path()
            if local.is_file():
                return local
        return None

    def _refresh_account_combo(self) -> None:
        if not hasattr(self, "account_combo"):
            return
        accounts = ordered_accounts(self.main.config)
        primary = primary_account(self.main.config)
        primary_key = account_key(primary)
        target_key = account_key(self._target)
        self.account_combo.blockSignals(True)
        try:
            self.account_combo.clear()
            target_index = 0
            for index, account in enumerate(accounts):
                label = f"{account.display_name} · {account.kind_label}"
                if account_key(account) == primary_key:
                    label += "（主账号）"
                self.account_combo.addItem(label, account_key(account))
                if account_key(account) == target_key:
                    target_index = index
            if self.account_combo.count():
                self.account_combo.setCurrentIndex(target_index)
        finally:
            self.account_combo.blockSignals(False)

    def _create_offline_account(self) -> None:
        dialog = TextInputDialog(
            self.main,
            "创建离线账号",
            "离线账号使用 3-16 位字母、数字或下划线作为游戏名称，"
            "创建后可以单独设置皮肤并用于启动游戏。",
            "",
        )
        if not dialog.exec():
            return
        try:
            account = create_offline_account(self.main.config, dialog.value())
        except ValueError as exc:
            self.main.toast(str(exc), "error")
            return
        self._target = account
        self._current_skin = None
        self._skin_file = None
        self._previewing_id = ""
        self._refresh_account_combo()
        self._load_target_skin()
        self.refresh_account()
        self.main.account_changed.emit()
        self.main.toast(f"已创建离线账号：{account.name}，可以给它选皮肤了", "success")

    def _on_target_changed(self, index: int) -> None:
        if index < 0:
            return
        key = self.account_combo.itemData(index)
        if not key or key == account_key(self._target):
            return
        account = next(
            (
                item
                for item in ordered_accounts(self.main.config)
                if account_key(item) == key
            ),
            None,
        )
        if account is None:
            return
        self._target = account
        self._current_skin = None
        self._skin_file = None
        self._load_target_skin()
        self.refresh_account()

    def _load_target_skin(self) -> None:
        self._ensure_target()
        self._previewing_id = ""
        path = self._target_skin_path()
        if path is None:
            self._skin_file = None
            self.file_edit.clear()
            self.file_edit.setToolTip("")
            self._set_variant_silently(self._target.skin_variant)
            self._show_skin(default_skin(), False)
            self.current_label.setText(
                "这个账户还没有绑定皮肤。从皮肤库选择一套，或导入新的 PNG。"
            )
            self._refresh_library()
            return
        try:
            skin = load_skin_file(path)
        except SkinError as exc:
            self._set_status(str(exc), "error")
            self._skin_file = None
            self._show_skin(default_skin(), False)
            self._refresh_library()
            return
        self._skin_file = skin
        value = "classic" if skin.legacy else self._target.skin_variant
        self._set_variant_silently(value)
        self._show_skin(skin.image, skin.legacy)
        self.file_edit.setText(str(path))
        self.file_edit.setToolTip(str(path))
        entry = next(
            (item for item in list_skins() if path_matches(item, path)),
            None,
        )
        skin_name = entry.name if entry is not None else "本地皮肤"
        if self._target.is_msa:
            self.current_label.setText(
                f"{self._target.display_name} 已绑定本地皮肤「{skin_name}」。"
                "点击“上传并使用”可以同步到该正版账户。"
            )
        elif self._target.is_littleskin:
            self.current_label.setText(
                f"{self._target.display_name} 的本地预览皮肤「{skin_name}」。"
                "游戏内皮肤由 LittleSkin 衣柜决定。"
            )
        else:
            self.current_label.setText(
                f"离线皮肤「{skin_name}」已绑定到 {self._target.display_name}。"
                "启动游戏时由本地皮肤服务加载。"
            )
        self._refresh_library()

    def _load_initial_skin(self) -> None:
        try:
            ensure_library(self.main.config)
        except Exception:
            pass
        self._refresh_account_combo()
        self._load_target_skin()

    def _active_skin_path(self) -> Path | None:
        return self._target_skin_path()

    def _refresh_library(self) -> None:
        if not hasattr(self, "library_grid"):
            return
        while self.library_grid.count():
            item = self.library_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        entries = list_skins()
        active = self._active_skin_path()
        for index, entry in enumerate(entries):
            card = LibrarySkinCard(
                entry,
                load_entry_image(entry),
                path_matches(entry, active),
                previewing=entry.id == self._previewing_id,
            )
            card.use_requested.connect(self._use_library_skin)
            card.delete_requested.connect(self._delete_library_skin)
            card.rename_requested.connect(self._rename_library_skin)
            card.download_requested.connect(self._download_library_skin)
            card.preview_requested.connect(self._preview_library_skin)
            self.library_grid.addWidget(card, index // 3, index % 3)
        self.library_empty.setVisible(not entries)
        self.library_count.setText(f"{len(entries)} 款")

    def _show_skin(self, image: QImage, legacy: bool) -> None:
        self.preview.set_skin(image, legacy)
        self.preview.set_variant(self.variant_tabs.current())
        self.size_badge.setText("64×32 · 旧版" if legacy else "64×64")
        self.size_badge.setProperty("badge", "orange" if legacy else "blue")
        self._update_model_badge()
        self.face_label.setPixmap(_rounded_face(image, 48))
        repolish(self.size_badge)

    def _update_model_badge(self) -> None:
        variant = self.variant_tabs.current()
        self.model_badge.setText("Slim" if variant == "slim" else "Classic")
        self.model_badge.setProperty("badge", "purple" if variant == "slim" else "gray")
        repolish(self.model_badge)

    def _set_variant_silently(self, value: str) -> None:
        """程序化切换模型时不写入皮肤库，避免误改其他皮肤条目。"""
        self._syncing_variant = True
        try:
            self.variant_tabs.set_value(value)
        finally:
            self._syncing_variant = False

    def _activate_entry(
        self,
        entry: LibrarySkin,
        skin: SkinFile,
        *,
        original: str = "",
        announce: bool = True,
    ) -> None:
        self._skin_file = skin
        self._previewing_id = ""
        legacy_note = ""
        if skin.legacy:
            value = "classic"
            legacy_note = " 旧版 64×32 皮肤只支持 Classic 模型。"
        elif entry.variant == "slim":
            value = "slim"
        else:
            value = self.variant_tabs.current()
        if self.variant_tabs.current() != value:
            self._set_variant_silently(value)
        self._target.skin_variant = value
        self._target.skin_path = str(entry.path)
        self._save_target_skins()

        preview_note = ""
        if account_key(self._target) == account_key(self.main.current_account()):
            # 只为主账号维护旧版 local-skin.png 预览副本，避免覆盖其他账户的皮肤。
            try:
                sync_preview_copy(entry)
            except SkinLibraryError as exc:
                preview_note = f" 预览副本同步失败：{exc}"

        self._show_skin(skin.image, skin.legacy)
        self.file_edit.setText(original or str(entry.path))
        tooltip = f"皮肤库：{entry.path}"
        if entry.source:
            tooltip += f"\n原始文件：{entry.source}"
        self.file_edit.setToolTip(tooltip)

        account = self._target
        owner = (
            "当前账户"
            if account_key(account) == account_key(self.main.current_account())
            else f"账户「{account.display_name}」"
        )
        if account.is_msa:
            self.current_label.setText(
                f"{owner}已选择皮肤库中的「{entry.name}」。"
                "点击“上传并使用”同步到这个正版账户。"
                + legacy_note
            )
            status = f"已为{owner}切换到皮肤：{entry.name}{legacy_note}"
        elif account.is_littleskin:
            self.current_label.setText(
                f"{owner}已选择皮肤库中的「{entry.name}」，当前仅用于本地预览。"
                "LittleSkin 游戏内皮肤由 LittleSkin 衣柜决定。"
                + legacy_note
            )
            status = f"已为{owner}选择 LittleSkin 预览皮肤：{entry.name}{legacy_note}"
        else:
            self.current_label.setText(
                f"{owner}的离线皮肤「{entry.name}」已启用。"
                "启动游戏时会通过本地皮肤服务加载，不需要正版账户。"
                + legacy_note
            )
            status = f"离线皮肤已启用：{entry.name}（{owner}）{legacy_note}"
        self._set_status(status + preview_note, "success" if not preview_note else "info")
        self._refresh_library()
        self._update_buttons()
        self.main.account_changed.emit()
        if announce:
            self.main.toast(status, "success")

    def _apply_local_file(self, path: str | Path, *, original: str = "") -> None:
        source = original or str(path)
        try:
            skin = load_skin_file(path)
            entry = add_skin(
                skin,
                name=Path(source).stem,
                variant=self.variant_tabs.current(),
                source=source,
            )
        except (SkinError, SkinLibraryError) as exc:
            self._set_status(str(exc), "error")
            self.main.toast(str(exc), "error")
            return
        self._activate_entry(entry, skin, original=source, announce=False)
        self._set_status(f"已加入皮肤库并切换：{entry.name}", "success")

    def _import_to_library(self, path: str | Path) -> None:
        try:
            entry = import_path(
                path,
                variant=self.variant_tabs.current(),
            )
        except (SkinError, SkinLibraryError) as exc:
            self._set_status(f"{Path(path).name}：{exc}", "error")
            self.main.toast(f"无法加入皮肤库：{exc}", "error")
            return
        self._refresh_library()
        self._set_status(f"已加入皮肤库：{entry.name}", "success")
        self.main.toast(f"已加入皮肤库：{entry.name}", "success")

    def _preview_library_skin(self, entry_id: str) -> None:
        """单击皮肤库卡片：只在左侧预览，不修改账户正在使用的皮肤。"""
        entry = get_skin(entry_id)
        if entry is None:
            self._set_status("皮肤库中找不到这个皮肤，列表已刷新。", "error")
            self._refresh_library()
            return
        try:
            skin = load_skin_file(entry.path)
        except SkinError as exc:
            self._set_status(str(exc), "error")
            self._refresh_library()
            return
        self._previewing_id = entry.id
        value = "classic" if skin.legacy else entry.variant
        self.preview.set_skin(skin.image, skin.legacy)
        self.preview.set_variant(value)
        self.size_badge.setText("64×32 · 旧版" if skin.legacy else "64×64")
        self.size_badge.setProperty("badge", "orange" if skin.legacy else "blue")
        repolish(self.size_badge)
        self.model_badge.setText("Slim" if value == "slim" else "Classic")
        self.model_badge.setProperty("badge", "purple" if value == "slim" else "gray")
        repolish(self.model_badge)
        self._refresh_library()
        self._set_status(
            f"正在预览「{entry.name}」。点卡片上的“使用”才会应用到账户。",
            "info",
        )

    def _use_library_skin(self, entry_id: str) -> None:
        entry = get_skin(entry_id)
        if entry is None:
            self._set_status("皮肤库中找不到这个皮肤，列表已刷新。", "error")
            self._refresh_library()
            return
        try:
            skin = load_skin_file(entry.path)
        except SkinError as exc:
            self._set_status(str(exc), "error")
            self.main.toast(str(exc), "error")
            self._refresh_library()
            return
        self._activate_entry(entry, skin)

    def _delete_library_skin(self, entry_id: str) -> None:
        entry = get_skin(entry_id)
        if entry is None:
            self._refresh_library()
            return
        active = path_matches(entry, self._target.skin_path)
        dialog = ConfirmDialog(
            self.main,
            "从皮肤库移除",
            f"将把「{entry.name}」从皮肤库中移除。",
            primary_text="移除",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["red"],
            details=(
                "只会删除启动器皮肤库中的副本，不会修改你导入的原始图片。"
                + (
                    f" 这是账户「{self._target.display_name}」正在使用的皮肤，"
                    "移除后会恢复默认皮肤。"
                    if active
                    else ""
                )
            ),
        )
        if not dialog.exec():
            return
        if active:
            self._target.skin_path = ""
            self._save_target_skins()
            self._skin_file = None
            self.file_edit.clear()
            self.file_edit.setToolTip("")
            self._show_skin(default_skin(), False)
            self.current_label.setText(
                "已移除当前皮肤，恢复默认预览。可以重新选择皮肤库中的其他皮肤。"
            )
            if account_key(self._target) == account_key(self.main.current_account()):
                try:
                    local_skin_path().unlink(missing_ok=True)
                except OSError:
                    pass
            self.main.account_changed.emit()
        if entry.id == self._previewing_id:
            self._previewing_id = ""
            self._show_skin(
                self._skin_file.image if self._skin_file is not None else default_skin(),
                self._skin_file.legacy if self._skin_file is not None else False,
            )
        ok, message = delete_skin(entry.id, to_recycle_bin=True)
        self._refresh_library()
        self._update_buttons()
        if ok:
            self._set_status(message, "success")
            self.main.toast(message, "success")
        else:
            self._set_status(message, "error")
            self.main.toast(message, "error")

    def _rename_library_skin(self, entry_id: str) -> None:
        entry = get_skin(entry_id)
        if entry is None:
            self._refresh_library()
            return
        name, ok = QInputDialog.getText(
            self,
            "重命名皮肤",
            "给这套皮肤起个名字：",
            text=entry.name,
        )
        if not ok:
            return
        clean = str(name or "").strip()
        if not clean:
            self._set_status("皮肤名称不能为空。", "error")
            return
        updated = rename_skin(entry.id, clean)
        self._refresh_library()
        if updated is not None:
            self._set_status(f"已重命名：{updated.name}", "success")

    def _download_library_skin(self, entry_id: str) -> None:
        entry = get_skin(entry_id)
        if entry is None:
            self._set_status("皮肤库中找不到这个皮肤，列表已刷新。", "error")
            self._refresh_library()
            return
        downloads = Path.home() / "Downloads"
        start = downloads if downloads.is_dir() else Path.home()
        path, _ = QFileDialog.getSaveFileName(
            self,
            "下载皮肤",
            str(start / f"{entry.name}.png"),
            "PNG 图片 (*.png)",
        )
        if not path:
            return
        try:
            dest = export_skin(entry.id, path)
        except SkinLibraryError as exc:
            self._set_status(f"下载失败：{exc}", "error")
            self.main.toast(f"下载失败：{exc}", "error")
            return
        self._set_status(f"皮肤已下载到：{dest}", "success")
        self.main.toast(f"已下载皮肤：{dest.name}", "success")

    def _lookup_player_skin(self) -> None:
        if self._player_worker is not None:
            return
        name, ok = QInputDialog.getText(
            self,
            "使用其他正版皮肤",
            "输入正版玩家名称（3-16 位字母、数字或下划线）：",
        )
        if not ok:
            return
        try:
            clean = normalize_player_name(name)
        except SkinError as exc:
            self._set_status(str(exc), "error")
            self.main.toast(str(exc), "error")
            return
        self._set_busy(True, f"正在查询玩家「{clean}」的当前皮肤…")
        worker = PlayerSkinLookupWorker(clean, self)
        self._player_worker = worker
        worker.status.connect(lambda text: self._set_status(text, "busy"))
        worker.finished.connect(self._on_player_skin_loaded)
        worker.start()

    def _on_player_skin_loaded(self, player, error: str) -> None:
        self._player_worker = None
        self._busy = False
        self._update_buttons()
        if error or player is None:
            message = error or "没有查询到皮肤。"
            self._set_status(f"查询失败：{message}", "error")
            self.main.toast(f"查询失败：{message}", "error")
            return
        try:
            entry = add_skin(
                player.file,
                name=player.name,
                variant=player.variant,
                source=player.url or f"Mojang · {player.name}",
            )
        except SkinLibraryError as exc:
            self._set_status(str(exc), "error")
            self.main.toast(str(exc), "error")
            return
        # 查询到的皮肤只加入皮肤库并预览，是否使用由用户再点“使用”决定。
        self._preview_library_skin(entry.id)
        message = (
            f"已获取 {player.name} 的当前皮肤并加入皮肤库；"
            "点卡片上的“使用”才会应用到账户。"
        )
        self._set_status(message, "success")
        self.main.toast(message, "success")

    def _choose_skin(self) -> None:
        start = str(Path.home() / "Pictures")
        configured = str(self._target.skin_path or "").strip()
        if configured:
            parent = Path(configured).parent
            if parent.is_dir():
                start = str(parent)
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "导入 Minecraft 皮肤",
            start,
            "Minecraft 皮肤 (*.png)",
        )
        if not paths:
            return
        self._apply_local_file(paths[0], original=paths[0])
        for extra in paths[1:]:
            self._import_to_library(extra)
        if len(paths) > 1:
            self.main.toast(
                f"已导入 {len(paths)} 张皮肤，当前使用「{Path(paths[0]).stem}」",
                "success",
            )

    def _on_variant_changed(self, value: str) -> None:
        if self._syncing_variant:
            return
        if value == "slim" and self.preview.is_legacy():
            self._set_variant_silently("classic")
            value = "classic"
            self._set_status(
                "64×32 旧版皮肤没有独立的细手臂纹理，已保持 Classic 模型。",
                "info",
            )
        self._target.skin_variant = "slim" if value == "slim" else "classic"
        self._save_target_skins()
        self.preview.set_variant(value)
        self._update_model_badge()
        configured = self._target.skin_path
        for entry in list_skins():
            if path_matches(entry, configured):
                set_variant(entry.id, value)
                self._refresh_library()
                break

    # ------------------------------------------------------------------
    def _set_status(self, text: str, kind: str = "info") -> None:
        color = {
            "error": colors()["red"],
            "success": colors()["green"],
            "busy": colors()["accent"],
            "info": colors()["muted"],
        }.get(kind, colors()["muted"])
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color}; font-size: 11px;")

    def _update_buttons(self) -> None:
        account = self._target
        online = account.is_msa
        littleskin = account.is_littleskin
        available = not self._busy
        has_file = self._skin_file is not None
        self.refresh_skin_btn.setEnabled(online and available)
        self.reset_skin_btn.setEnabled(online and available)
        self.upload_btn.setEnabled(available and (has_file or littleskin))
        self.select_btn.setEnabled(available)
        self.lookup_btn.setEnabled(available)
        if online:
            self.upload_btn.setText("上传并使用")
            self.upload_btn.setToolTip(
                "" if has_file else "请先选择一张 64×64 或 64×32 的 PNG 皮肤"
            )
        elif littleskin:
            self.upload_btn.setText("在 LittleSkin 更换")
            self.upload_btn.setToolTip(
                "打开 LittleSkin 衣柜更换角色皮肤，游戏会自动加载"
            )
        else:
            self.upload_btn.setText("离线使用")
            self.upload_btn.setToolTip(
                f"把当前皮肤设为「{account.display_name}」的离线皮肤，启动游戏时自动生效"
                if has_file
                else "请先从皮肤库选择或导入一张皮肤"
            )

    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        if text:
            self._set_status(text, "busy")
        self._update_buttons()
        self._refresh_littleskin()

    def _save_account(self, account) -> None:
        upsert_account(self.main.config, account)
        self.main.config.save()
        self.main.account_changed.emit()

    def _save_target_skins(self) -> None:
        """把当前目标账户的皮肤写回账户列表；主账号会同步到全局镜像。"""
        account = self._target
        account.skin_path = str(account.skin_path or "").strip()
        account.skin_variant = (
            "slim" if str(account.skin_variant).lower() == "slim" else "classic"
        )
        upsert_account(self.main.config, account)
        self.main.config.save()
        self.main.account_changed.emit()

    def _client_id(self, silent: bool = False) -> str | None:
        account = self._target
        client_id = str(getattr(account, "client_id", "") or "").strip()
        if not client_id:
            client_id = str(self.main.config.microsoft_client_id or "").strip()
        if not client_id:
            if not silent:
                self.main.toast("请先在设置中填写客户端 ID", "error")
                self.main.switch_page("settings")
            return None
        return client_id

    # ------------------------------------------------------------------
    def _fetch_current_skin(self, silent: bool = False) -> None:
        account = self._target
        if account.is_littleskin:
            if not silent:
                self._littleskin_sync()
            return
        if not account.is_msa:
            if not silent:
                self.main.toast("请选择 Microsoft 正版账户后再读取皮肤", "info")
            return
        if self._busy:
            return
        client_id = self._client_id(silent=silent)
        if client_id is None:
            return
        self._fetch_key = account_key(account)
        self._auto_fetch_done.add(self._fetch_key)
        self._set_busy(True, f"正在读取 {account.display_name} 的正版皮肤…")
        worker = SkinFetchWorker(account, client_id, self)
        self._fetch_worker = worker
        worker.status.connect(lambda text: self._set_status(text, "busy"))
        worker.finished.connect(self._on_skin_loaded)
        worker.start()

    def _on_skin_loaded(self, skin, account, error: str) -> None:
        self._fetch_worker = None
        self._busy = False
        fetched_key = self._fetch_key or account_key(account)
        account = upsert_account(self.main.config, account)
        self.main.config.save()
        if account_key(account) == account_key(self._target):
            self._target = account
        if error:
            self._set_status(f"读取皮肤失败：{error}", "error")
            self._update_buttons()
            self.main.account_changed.emit()
            return
        if skin is None:
            if fetched_key == account_key(self._target):
                self._current_skin = None
                self.current_label.setText("该正版账户目前使用默认皮肤（Steve/Alex）。")
                self._set_status("账户当前没有自定义皮肤。", "info")
                if self._skin_file is None:
                    self._show_skin(default_skin(), False)
            else:
                self._set_status(
                    f"已读取 {account.display_name}：当前使用默认皮肤。", "info"
                )
            self._update_buttons()
            self.main.account_changed.emit()
            return
        self._current_skin = skin
        if skin.image.height() == 32:
            skin.variant = "classic"
        variant = "slim" if skin.variant == "slim" else "classic"
        # 账户还没有绑定皮肤时，把读取到的正版皮肤存成该账户自己的副本；
        # 已有本地皮肤选择时不覆盖。
        if self._target_skin_path(account) is None:
            try:
                dest = account_skin_copy_path(account)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if skin.image.save(str(dest), "PNG"):
                    account.skin_path = str(dest)
                    account.skin_variant = variant
                    account = upsert_account(self.main.config, account)
                    self.main.config.save()
            except Exception:
                pass
        if fetched_key == account_key(self._target):
            self._target = account
            self._target.skin_variant = variant
            self._set_variant_silently(variant)
            if self._skin_file is None:
                self._show_skin(skin.image, skin.image.height() == 32)
            else:
                self.face_label.setPixmap(_rounded_face(skin.image, 48))
                self._update_model_badge()
            self.current_label.setText(
                f"正版当前皮肤 · {variant_text(skin.variant)}"
                + (f" · {skin.alias}" if skin.alias else "")
            )
            self._set_status("已读取正版账户当前皮肤。", "success")
        else:
            self._set_status(
                f"已读取 {account.display_name} 的正版皮肤。", "success"
            )
        self._update_buttons()
        self._refresh_library()
        self.main.account_changed.emit()

    def _use_offline_skin(self) -> None:
        if self._busy:
            return
        if self._skin_file is None:
            self.main.toast("请先从皮肤库选择或导入一张皮肤", "info")
            return
        configured = str(self._target.skin_path or "").strip()
        entry = next(
            (item for item in list_skins() if path_matches(item, configured)),
            None,
        )
        if entry is None:
            source = self.file_edit.text().strip()
            try:
                entry = add_skin(
                    self._skin_file,
                    name=Path(source).stem if source else "我的皮肤",
                    variant=self.variant_tabs.current(),
                    source=source,
                )
            except SkinLibraryError as exc:
                self._set_status(str(exc), "error")
                self.main.toast(str(exc), "error")
                return
        self._activate_entry(
            entry,
            self._skin_file,
            original=self.file_edit.text().strip() or str(entry.path),
        )

    # ------------------------------------------------------------------
    def _refresh_littleskin(self) -> None:
        if not hasattr(self, "ls_title"):
            return
        account = self._littleskin
        logged = account.is_logged_in
        self.ls_login_btn.setVisible(not logged)
        self.ls_sync_btn.setVisible(logged)
        self.ls_logout_btn.setVisible(logged)
        available = not self._busy
        self.ls_login_btn.setEnabled(available)
        self.ls_sync_btn.setEnabled(available)
        self.ls_logout_btn.setEnabled(available)
        image = self._skin_file.image if self._skin_file is not None else default_skin()
        self.ls_avatar.setPixmap(_rounded_face(image, 38))
        if logged:
            self.ls_title.setText(f"LittleSkin · {account.name}")
            if account.last_sync:
                try:
                    stamp = datetime.fromtimestamp(account.last_sync).strftime(
                        "%m-%d %H:%M"
                    )
                except (OSError, ValueError, OverflowError):
                    stamp = ""
                synced = f"上次同步 {stamp}" if stamp else "已同步角色皮肤"
            else:
                synced = "尚未同步角色皮肤"
            self.ls_sub.setText(
                f"角色 UUID {account.short_uuid} · {synced}"
            )
            self.ls_title.setToolTip(
                f"LittleSkin 账号：{account.username or '已登录'}"
            )
        else:
            self.ls_title.setText("未登录 LittleSkin")
            self.ls_sub.setText("登录后自动同步角色皮肤，密码不会保存。")
            self.ls_title.setToolTip("")

    def _littleskin_login(self) -> None:
        if self._busy:
            return
        dialog = LittleSkinLoginDialog(
            self.main,
            self._littleskin.username,
            self._littleskin.client_token,
        )
        if dialog.exec() != QDialog.Accepted or dialog.account is None:
            return
        account = dialog.account
        skin = dialog.skin
        self._littleskin = account
        save_littleskin_account(self.main.config, account)
        # LittleSkin 角色同时成为当前游戏账户，不再只是皮肤来源。
        self.main.apply_littleskin_account(account)
        self._target = self.main.current_account()
        self._load_target_skin()
        self._refresh_littleskin()
        if skin is None:
            message = (
                f"已登录 LittleSkin：{account.name}，"
                "这个角色还没有设置皮肤，但已经可以用于启动游戏。"
            )
            self._set_status(message, "info")
            self.main.toast(message, "info")
            return
        self._apply_littleskin_skin(account, skin)

    def _littleskin_sync(self) -> None:
        if self._busy or not self._littleskin.is_logged_in:
            return
        self._set_busy(True, "正在同步 LittleSkin 角色皮肤…")
        worker = LittleSkinSyncWorker(self._littleskin, self)
        self._littleskin_worker = worker
        worker.finished.connect(self._on_littleskin_synced)
        worker.start()

    def _on_littleskin_synced(self, account, skin, error: str) -> None:
        self._littleskin_worker = None
        self._set_busy(False)
        if error:
            message = f"同步 LittleSkin 皮肤失败：{error}"
            self._set_status(message, "error")
            self.main.toast(message, "error")
            return
        self._littleskin = account
        save_littleskin_account(self.main.config, account)
        if self.main.current_account().is_littleskin:
            self.main.apply_littleskin_account(account)
        if skin is None:
            self._refresh_littleskin()
            message = "LittleSkin 角色当前没有自定义皮肤。"
            self._set_status(message, "info")
            self.main.toast(message, "info")
            return
        self._apply_littleskin_skin(account, skin)

    def _apply_littleskin_skin(self, account, skin) -> None:
        value = "slim" if account.variant == "slim" and not skin.legacy else "classic"
        try:
            entry = add_skin(
                skin,
                name=f"LittleSkin · {account.name}",
                variant=value,
                source=f"LittleSkin · {account.name}",
            )
        except (SkinError, SkinLibraryError) as exc:
            message = f"无法保存 LittleSkin 皮肤：{exc}"
            self._set_status(message, "error")
            self.main.toast(message, "error")
            return
        target = Account.from_littleskin(account)
        target.skin_path = str(entry.path)
        target.skin_variant = value
        upsert_account(self.main.config, target)
        self.main.config.save()
        if account_key(target) == account_key(self._target):
            self._target = target
            self._set_variant_silently(value)
            self._activate_entry(
                entry,
                skin,
                original=str(entry.path),
                announce=False,
            )
        else:
            self._refresh_library()
        save_littleskin_account(self.main.config, account)
        self._refresh_littleskin()
        if account_key(target) == account_key(self.main.current_account()):
            note = (
                f"LittleSkin 角色「{account.name}」的皮肤已同步并设为预览。"
                "游戏内皮肤由 LittleSkin 自动提供，本地这份用于预览和皮肤库。"
            )
        elif self.main.current_account().is_msa:
            note = (
                f"LittleSkin 角色「{account.name}」的皮肤已同步并设为预览。"
                "微软正版启动仍使用 Mojang 账户皮肤，需要时可在上方上传。"
            )
        else:
            note = (
                f"LittleSkin 角色「{account.name}」的皮肤已同步并保存到皮肤库。"
                "用这个角色启动游戏时会自动加载。"
            )
        self.current_label.setText(note)
        self._set_status(note, "success")
        self.main.toast(f"已同步 LittleSkin 皮肤：{account.name}", "success")

    def _littleskin_logout(self) -> None:
        if not self._littleskin.is_logged_in or self._busy:
            return
        dialog = ConfirmDialog(
            self.main,
            "退出 LittleSkin 登录",
            f"将清除 LittleSkin 账号「{self._littleskin.name}」保存在本机的登录令牌。",
            primary_text="退出登录",
            secondary_text="取消",
            icon_name="user",
            details="皮肤库中已经同步的皮肤会保留，不会删除本地图片。",
        )
        if not dialog.exec():
            return
        clear_littleskin_account(self.main.config)
        self._littleskin = LittleSkinAccount()
        current = self.main.current_account()
        if current.is_littleskin:
            # LittleSkin 同时是游戏账户，退出后必须一并移除这个账户。
            if account_key(current) == account_key(self._target):
                self._target = remove_account(self.main.config, current)
            else:
                remove_account(self.main.config, current)
            self.main.config.save()
            self._load_target_skin()
            self.main.account_changed.emit()
        self._refresh_littleskin()
        self._set_status("已退出 LittleSkin 登录，已同步的皮肤仍保留在皮肤库。", "info")
        self.main.toast("已退出 LittleSkin 登录", "info")

    def _upload_skin(self) -> None:
        account = self._target
        if account.is_littleskin:
            QDesktopServices.openUrl(QUrl(LITTLESKIN_CLOSET_URL))
            self.main.toast(
                "已打开 LittleSkin 衣柜；在网页更换皮肤后，游戏会自动同步",
                "info",
            )
            return
        if not account.is_msa:
            self._use_offline_skin()
            return
        if self._busy:
            return
        if self._skin_file is None:
            self.main.toast("请先选择一张本地 PNG 皮肤", "info")
            return
        client_id = self._client_id()
        if client_id is None:
            return
        variant = self.variant_tabs.current()
        dialog = ConfirmDialog(
            self.main,
            "上传并更换皮肤",
            f"将把当前预览的皮肤上传到 {account.display_name}，"
            "并立即替换该账户正在使用的 Minecraft 皮肤。",
            primary_text="上传并使用",
            secondary_text="取消",
            icon_name="shirt",
            details="上传后通常几秒内生效；其他玩家和皮肤站点的缓存可能需要更长时间同步。",
        )
        if not dialog.exec():
            return

        self._set_busy(True, "正在准备上传皮肤…")
        worker = SkinUploadWorker(
            account, client_id, self._skin_file.data, variant, self
        )
        self._upload_worker = worker
        worker.status.connect(lambda text: self._set_status(text, "busy"))
        worker.finished.connect(self._on_skin_uploaded)
        worker.start()

    def _on_skin_uploaded(self, success: bool, message: str, account) -> None:
        self._upload_worker = None
        self._busy = False
        account = upsert_account(self.main.config, account)
        self.main.config.save()
        if account_key(account) == account_key(self._target):
            self._target = account
        if success:
            if self._skin_file is not None:
                self._current_skin = CurrentSkin(
                    image=self._skin_file.image,
                    variant=self.variant_tabs.current(),
                )
                self.current_label.setText(
                    f"正版当前皮肤 · 刚刚上传 · {variant_text(self.variant_tabs.current())}"
                )
            self._set_status(message, "success")
            self.main.toast(message, "success")
        else:
            self._set_status(f"上传失败：{message}", "error")
            self.main.toast(f"皮肤上传失败：{message}", "error")
        self._update_buttons()
        self.main.account_changed.emit()

    def _reset_skin(self) -> None:
        account = self._target
        if account.is_littleskin:
            self.main.toast("LittleSkin 皮肤请在 LittleSkin 衣柜中管理", "info")
            return
        if not account.is_msa:
            self.main.toast("请选择 Microsoft 正版账户后再恢复皮肤", "error")
            return
        if self._busy:
            return
        client_id = self._client_id()
        if client_id is None:
            return
        dialog = ConfirmDialog(
            self.main,
            "恢复默认皮肤",
            f"将移除 {account.display_name} 当前的自定义皮肤，恢复为默认皮肤。",
            primary_text="恢复默认",
            secondary_text="取消",
            icon_name="warning",
            details="这个操作会修改正版账户皮肤，但不会删除启动器 skins 文件夹中的本地图片。",
        )
        if not dialog.exec():
            return

        self._set_busy(True, "正在恢复默认皮肤…")
        worker = SkinResetWorker(account, client_id, self)
        self._reset_worker = worker
        worker.status.connect(lambda text: self._set_status(text, "busy"))
        worker.finished.connect(self._on_skin_reset)
        worker.start()

    def _on_skin_reset(self, success: bool, message: str, account) -> None:
        self._reset_worker = None
        self._busy = False
        account = upsert_account(self.main.config, account)
        if success:
            account.skin_path = ""
            account.skin_variant = "classic"
            account = upsert_account(self.main.config, account)
            if account_key(account) == account_key(self._target):
                self._target = account
                self._current_skin = None
                self._skin_file = None
                self.file_edit.clear()
                self.file_edit.setToolTip("")
                self._set_variant_silently("classic")
                self.current_label.setText("正版账户已恢复默认皮肤。")
                self._show_skin(default_skin(), False)
            self._set_status(message, "success")
            self.main.toast(message, "success")
        else:
            self._set_status(f"恢复失败：{message}", "error")
            self.main.toast(f"恢复默认皮肤失败：{message}", "error")
        self.main.config.save()
        self._refresh_library()
        self._update_buttons()
        self.main.account_changed.emit()

    # ------------------------------------------------------------------
    def refresh_account(self) -> None:
        self._ensure_target()
        self._littleskin = load_littleskin_account(self.main.config)
        self._refresh_account_combo()
        account = self._target
        primary = self.main.current_account()
        is_primary = account_key(account) == account_key(primary)
        suffix = "（主账号）" if is_primary else ""
        if account.is_msa:
            self.account_badge.setText("微软正版")
            self.account_badge.setProperty("badge", "green")
            self.mode_badge.setText("正版账户")
            self.mode_badge.setProperty("badge", "green")
            self.account_name.setText(f"{account.display_name}{suffix}")
            uid = account.uuid or ""
            self.account_uuid.setText(
                f"UUID {uid[:8]}…{uid[-4:]}" if uid else "已登录 Microsoft 账户"
            )
        elif account.is_littleskin:
            self.account_badge.setText("LittleSkin")
            self.account_badge.setProperty("badge", "blue")
            self.mode_badge.setText("LittleSkin")
            self.mode_badge.setProperty("badge", "blue")
            self.account_name.setText(f"{account.display_name}{suffix}")
            uid = account.uuid or ""
            self.account_uuid.setText(
                f"角色 UUID {uid[:8]}…{uid[-4:]}"
                if uid
                else "已登录 LittleSkin，可直接启动游戏"
            )
            self.current_label.setText(
                "游戏内皮肤与披风由 LittleSkin 自动提供；"
                "皮肤库中的本地选择只用于预览。"
            )
        else:
            has_skin = self._skin_file is not None
            self.account_badge.setText("离线皮肤" if has_skin else "离线预览")
            self.account_badge.setProperty("badge", "purple" if has_skin else "gray")
            self.mode_badge.setText("离线模式")
            self.mode_badge.setProperty("badge", "purple" if has_skin else "gray")
            name = account.name
            self.account_name.setText(f"离线玩家 · {name}{suffix}")
            uid = account.uuid or offline_uuid(name)
            if has_skin:
                entry = next(
                    (
                        item
                        for item in list_skins()
                        if path_matches(item, account.skin_path)
                    ),
                    None,
                )
                skin_name = entry.name if entry is not None else "本地皮肤"
                self.current_label.setText(
                    f"离线皮肤「{skin_name}」已绑定到这个账户。"
                    "启动游戏时由本地皮肤服务加载，不需要正版账户。"
                )
                self.account_uuid.setText(
                    f"UUID {uid[:8]}…{uid[-4:]} · 本地皮肤已启用"
                )
            else:
                self.account_uuid.setText(
                    f"UUID {uid[:8]}…{uid[-4:]} · 可在皮肤库选择皮肤"
                )
                if not self.current_label.text().strip():
                    self.current_label.setText(
                        "这个账户还没有绑定皮肤。从皮肤库选择一套，或导入新的 PNG。"
                    )
        repolish(self.account_badge)
        repolish(self.mode_badge)
        if not self._busy:
            if account.is_littleskin:
                self._set_status(
                    "LittleSkin 账户已连接，游戏内皮肤由 LittleSkin 提供。", "info"
                )
            elif account.is_msa:
                if self._current_skin is not None:
                    self._set_status("正版账户已连接，可以上传或恢复皮肤。", "info")
                else:
                    self._set_status(
                        "可以点击“读取正版皮肤”查看账户当前效果。", "info"
                    )
            elif self._skin_file is not None:
                self._set_status(
                    "离线模式已启用本地皮肤，游戏内会显示这个账户的皮肤。", "info"
                )
            else:
                self._set_status(
                    "离线模式可以使用皮肤库中的皮肤，启动后自动生效。", "info"
                )
        self._update_buttons()
        self._refresh_littleskin()
        self.preview.update()

    def on_show(self) -> None:
        self._fit_preview()
        self.refresh_account()
        if not self._busy:
            self._load_target_skin()
        account = self._target
        if not account.is_msa:
            return
        key = account_key(account)
        if self._skin_file is None and key not in self._auto_fetch_done:
            self._auto_fetch_done.add(key)
            self._fetch_current_skin(silent=True)

    def refresh_theme(self) -> None:
        self.preview.update()
        if self._skin_file is not None:
            self.face_label.setPixmap(_rounded_face(self._skin_file.image, 48))
        elif self._current_skin is not None:
            self.face_label.setPixmap(_rounded_face(self._current_skin.image, 48))
        else:
            self.face_label.setPixmap(_rounded_face(default_skin(), 48))
        self._refresh_littleskin()

    # ------------------------------------------------------------------
    def _open_skin_folder(self) -> None:
        try:
            SKIN_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.main.toast(f"无法创建皮肤文件夹：{exc}", "error")
            return
        self.main.open_path(SKIN_DIR)

    @staticmethod
    def _open_url(url: str) -> None:
        QDesktopServices.openUrl(QUrl(url))

    # ------------------------------------------------------------------
    def dragEnterEvent(self, event) -> None:
        urls = event.mimeData().urls()
        if any(url.toLocalFile().lower().endswith(".png") for url in urls):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        paths = [
            url.toLocalFile()
            for url in event.mimeData().urls()
            if url.toLocalFile().lower().endswith(".png")
        ]
        if not paths:
            super().dropEvent(event)
            return
        self._apply_local_file(paths[0], original=paths[0])
        for extra in paths[1:]:
            self._import_to_library(extra)
        if len(paths) > 1:
            self.main.toast(
                f"已导入 {len(paths)} 张皮肤，当前使用「{Path(paths[0]).stem}」",
                "success",
            )
        event.acceptProposedAction()
