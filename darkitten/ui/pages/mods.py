from __future__ import annotations

import time
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...config import LOG_DIR
from ... import game_guard
from ...mod_updates import ModUpdate
from ...mods import (
    ModInfo,
    copy_mod_file,
    forget_mod_meta,
    list_mods,
    mod_base_name,
    mods_dir_signature,
    toggle_mod,
)
from ...mod_repair import (
    RepairError,
    delete_repair_backup,
    latest_repair,
    restore_repair,
)
from ...workers import (
    BatchDeleteWorker,
    DeleteWorker,
    ModConflictCheckWorker,
    ModListScanWorker,
    ModUpdateApplyWorker,
    ModUpdateCheckWorker,
)
from ..mod_health_dialog import ModHealthDialog
from ..mod_update_dialog import ModUpdatesDialog
from ..packs_dialog import PacksDialog
from .. import icons
from ..dialogs import ConfirmDialog, StyledDialog, TextInputDialog
from ..widgets import (
    Card,
    ChibiCompanion,
    SegmentedControl,
    Switch,
    badge,
    colors,
    icon_button,
    repolish,
    transparent_children,
)


class _ElidedLabel(QLabel):
    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:
        self._full_text = " ".join(str(text or "").split())
        self._refresh()

    def full_text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        width = self.contentsRect().width()
        if width <= 0:
            QLabel.setText(self, self._full_text)
            return
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.ElideRight, width
        )
        if QLabel.text(self) != elided:
            QLabel.setText(self, elided)


@lru_cache(maxsize=256)
def _icon_pixmap(data: bytes, size: int = 38, radius: int = 9) -> QPixmap:
    image = QImage()
    if data:
        image.loadFromData(data)
    canvas = QImage(size, size, QImage.Format_ARGB32)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    path = QPainterPath()
    path.addRoundedRect(0.5, 0.5, size - 1, size - 1, radius, radius)
    painter.setClipPath(path)
    if not image.isNull():
        scaled = image.scaled(
            size,
            size,
            Qt.KeepAspectRatioByExpanding,
            Qt.SmoothTransformation,
        )
        painter.drawImage(
            (size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled
        )
    painter.end()
    return QPixmap.fromImage(canvas)


class ModRow(QFrame):
    toggled = Signal(object, bool)
    delete_requested = Signal(object)
    update_requested = Signal(object, object)
    details_requested = Signal(object)
    selection_changed = Signal(object, bool)

    def __init__(
        self, mod: ModInfo, parent=None, update: ModUpdate | None = None
    ) -> None:
        super().__init__(parent)
        self.mod = mod
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(82)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(13, 7, 13, 7)
        layout.setSpacing(11)

        self.check = QCheckBox()
        self.check.setFixedWidth(18)
        self.check.setToolTip("选中这个 Mod 以便批量操作")
        self.check.setVisible(False)
        self.check.toggled.connect(
            lambda checked: self.selection_changed.emit(self.mod, checked)
        )
        layout.addWidget(self.check)

        icon_box = QLabel()
        icon_box.setFixedSize(40, 40)
        icon_box.setAlignment(Qt.AlignCenter)
        pixmap = _icon_pixmap(mod.icon_bytes, 40, 10)
        if pixmap.isNull() or not mod.icon_bytes:
            icon_box.setPixmap(icons.pixmap("cube", colors()["purple"], 22))
            icon_box.setStyleSheet(
                f"background: {colors()['purple_soft']}; border-radius: 9px;"
            )
        else:
            icon_box.setPixmap(pixmap)
            icon_box.setStyleSheet("background: transparent;")
        self.icon_box = icon_box

        info = QVBoxLayout()
        info.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(6)
        name = QLabel(mod.name)
        name.setStyleSheet("font-weight: 700; font-size: 12px;")
        name.setToolTip(mod.name)
        top.addWidget(name)
        if mod.version:
            version = QLabel(mod.version)
            version.setObjectName("Tiny")
            version.setToolTip(mod.version)
            top.addWidget(version)
        if mod.loader:
            top.addWidget(
                badge(
                    mod.loader,
                    "purple" if mod.loader == "Fabric" else "orange",
                )
            )
        if not mod.enabled:
            top.addWidget(badge("已禁用", "gray"))
        if update is not None:
            top.addWidget(badge("可更新", "green"))
        top.addStretch(1)
        info.addLayout(top)

        intro = _ElidedLabel(mod.intro)
        intro.setObjectName("Tiny")
        tip = mod.intro
        if mod.description and mod.description != mod.intro:
            tip += "\n\n原版简介：" + mod.description
        if mod.project_url:
            tip += "\n项目地址：" + mod.project_url
        intro.setToolTip(tip)
        self.intro_label = intro
        info.addWidget(intro)

        meta = _ElidedLabel(f"{mod.filename} · {mod.size_text}")
        meta.setObjectName("Tiny")
        meta.setToolTip(f"{mod.filename} · {mod.size_text}")
        info.addWidget(meta)

        update_btn = None
        if update is not None:
            update_btn = QPushButton("更新")
            update_btn.setObjectName("Soft")
            update_btn.setCursor(Qt.PointingHandCursor)
            update_btn.setToolTip(
                f"{mod.filename} → {update.file_name}\n"
                f"来源：{update.source_label}"
            )
            update_btn.clicked.connect(
                lambda _=False: self.update_requested.emit(self.mod, update)
            )

        switch = Switch()
        switch.setChecked(mod.enabled)
        switch.setToolTip("启用或禁用此 Mod")
        switch.toggled.connect(lambda checked: self.toggled.emit(self.mod, checked))

        info_btn = icon_button("message", "查看介绍", colors()["accent"], 30, 15)
        info_btn.clicked.connect(lambda _=False: self.details_requested.emit(self.mod))

        delete_btn = icon_button("trash", "删除此 Mod", colors()["muted"], 30, 15)
        delete_btn.clicked.connect(lambda _=False: self.delete_requested.emit(self.mod))

        layout.addWidget(icon_box)
        layout.addLayout(info, 1)
        if update_btn is not None:
            layout.addWidget(update_btn)
        layout.addWidget(info_btn)
        layout.addWidget(switch)
        layout.addWidget(delete_btn)
        transparent_children(self)
        self.check.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        switch.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        info_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        delete_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        if update_btn is not None:
            update_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)

    def set_selectable(self, selectable: bool) -> None:
        self.check.setVisible(selectable)
        if not selectable:
            self.check.setChecked(False)

    def set_selected(self, selected: bool) -> None:
        self.check.setChecked(selected)


class ModPresetDialog(StyledDialog):
    """管理当前版本/服务端的启用方案：应用、覆盖、重命名和删除。"""

    def __init__(
        self,
        parent: QWidget | None,
        page,
        title: str = "Mod 配置",
        item_label: str = "Mod",
        scope: str = "当前版本",
        tip_text: str = "",
    ) -> None:
        super().__init__(parent, title, "package", width=560)
        self.page = page
        self.item_label = item_label

        text = tip_text or (
            f"应用配置只会启用配置里保存的 {item_label}，{scope}其它 "
            f"{item_label} 会自动关闭。配置保存在启动器设置里，"
            f"不会改动或删除 {item_label} 文件。"
        )
        tip = QLabel(text)
        tip.setObjectName("Muted")
        tip.setWordWrap(True)
        self.body.addWidget(tip)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(300)
        self.scroll.setMaximumHeight(420)
        holder = QWidget()
        self.rows_layout = QVBoxLayout(holder)
        self.rows_layout.setContentsMargins(0, 0, 4, 0)
        self.rows_layout.setSpacing(5)
        self.rows_layout.addStretch(1)
        self.scroll.setWidget(holder)
        self.body.addWidget(self.scroll, 1)

        self.empty = QLabel(
            f"还没有保存任何配置。回到{item_label}页面挑好要启用的"
            f"{item_label}，点「保存当前…」就能存成一份配置。"
        )
        self.empty.setObjectName("Muted")
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setMinimumHeight(180)
        self.body.addWidget(self.empty, 1)

        self.add_button("关闭", "Secondary", self.accept)
        self._reload()

    def _reload(self) -> None:
        while self.rows_layout.count() > 1:
            item = self.rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        added = 0
        for preset in self.page._presets():
            name = str(preset.get("name") or "").strip()
            if not name:
                continue
            mods = preset.get("mods")
            count = (
                len([item for item in mods if str(item).strip()])
                if isinstance(mods, list)
                else 0
            )
            row = self._build_row(name, count)
            self.rows_layout.insertWidget(self.rows_layout.count() - 1, row)
            added += 1
        self.scroll.setVisible(added > 0)
        self.empty.setVisible(added == 0)

    def _build_row(self, name: str, count: int) -> QWidget:
        row = QFrame()
        row.setObjectName("SelectRow")
        row.setAttribute(Qt.WA_StyledBackground, True)
        row.setFixedHeight(58)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)

        icon_box = QLabel()
        icon_box.setFixedSize(32, 32)
        icon_box.setAlignment(Qt.AlignCenter)
        icon_box.setPixmap(icons.pixmap("package", colors()["accent"], 18))
        icon_box.setStyleSheet(
            f"background: {colors()['accent_soft']}; border-radius: 8px;"
        )
        layout.addWidget(icon_box)

        texts = QVBoxLayout()
        texts.setSpacing(1)
        title = QLabel(name)
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        texts.addWidget(title)
        meta = QLabel(f"{count} 个 {self.item_label}")
        meta.setObjectName("Tiny")
        texts.addWidget(meta)
        layout.addLayout(texts, 1)

        if name == self.page._active_preset:
            layout.addWidget(badge("使用中", "green"))

        apply_btn = icon_button(
            "check",
            f"应用这份配置（其它 {self.item_label} 自动关闭）",
            colors()["green"],
            30,
            15,
        )
        apply_btn.clicked.connect(lambda _=False, n=name: self._apply(n))
        layout.addWidget(apply_btn)

        update_btn = icon_button(
            "refresh",
            f"用当前启用的 {self.item_label} 覆盖这份配置",
            colors()["text2"],
            30,
            15,
        )
        update_btn.clicked.connect(lambda _=False, n=name: self._update(n))
        layout.addWidget(update_btn)

        rename_btn = icon_button(
            "edit", "重命名配置", colors()["text2"], 30, 15
        )
        rename_btn.clicked.connect(lambda _=False, n=name: self._rename(n))
        layout.addWidget(rename_btn)

        delete_btn = icon_button(
            "trash",
            f"删除配置（不会删除 {self.item_label} 文件）",
            colors()["muted"],
            30,
            15,
        )
        delete_btn.clicked.connect(lambda _=False, n=name: self._delete(n))
        layout.addWidget(delete_btn)
        return row

    def _apply(self, name: str) -> None:
        self.page._apply_preset(name)
        self._reload()

    def _update(self, name: str) -> None:
        self.page._update_preset_with_current(name)
        self._reload()

    def _rename(self, name: str) -> None:
        self.page._rename_preset(name)
        self._reload()

    def _delete(self, name: str) -> None:
        self.page._delete_preset(name)
        self._reload()


class ModsPage(QWidget):
    def __init__(self, main, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.main = main
        self._mods: list[ModInfo] = []
        self._mods_worker: ModListScanWorker | None = None
        self._mods_pending: tuple[Path, tuple, bool] | None = None
        self._mods_scan_key: tuple[str, tuple] | None = None
        self._mods_loaded = False
        self._loaded_stamp = None
        self._health_pending = False
        self._delete_worker: DeleteWorker | None = None
        self._update_worker: ModUpdateCheckWorker | None = None
        self._updates: dict[str, ModUpdate] = {}
        self._health_worker: ModConflictCheckWorker | None = None
        self._crash_health_worker: ModConflictCheckWorker | None = None
        self._crash_args: dict = {}
        self._crash_context: tuple[str, str, str] = ("", "", "")
        self._health_issues = []
        self._health_descriptors = []
        self._health_missing: list[str] = []
        self._health_logs: list[str] = []
        self._health_auto = False
        self._repair_backup = None
        self._filter = "all"
        self._rows: list[ModRow] = []
        self._selected: set[str] = set()
        self._select_mode = False
        self._batch_worker: BatchDeleteWorker | None = None
        # 搜索框每敲一个字都重建上百行会很卡，输入停顿后再刷新。
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self.refresh_mods)
        # 记住上次构建列表时的内容签名，切页/改主题时没变就直接复用控件。
        self._mods_signature = None
        self._mods_dir_stamp = None
        self._health_signature = None
        self._build_token = 0
        # 跨版本迁移用的启动器内剪贴板，只保存文件路径；粘贴时再复制。
        self._clipboard: list[Path] = []
        self._preset_syncing = False
        self._active_preset = ""
        self._packs_dialog = None
        self._build()
        self.main.versions_changed.connect(self._update_version_label)
        self.main.selection_changed.connect(self._on_selection_changed)
        # 构造时不扫描 mods 目录：启动器启动阶段不必为隐藏页面读上百个 jar，
        # 首次切到模组页时 on_show 会刷新。

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow_toolbar()

    def _reflow_toolbar(self) -> None:
        """宽度不足时把动作按钮折到第二行，优先保证筛选器完整显示。"""
        if not hasattr(self, "_actions_host") or self.width() <= 0:
            return
        content_width = self.width() - 44
        needed = (
            30
            + self.search.width()
            + 9
            + self._filters.minimumSizeHint().width()
            + 9
            + max(36, self.count_label.sizeHint().width())
            + 9
            + self._actions_host.sizeHint().width()
            + 12
        )
        compact = content_width < needed
        if compact == self._toolbar_compact:
            return
        self._toolbar_compact = compact
        actions_row = self._toolbar_actions_row.layout()
        if compact:
            self._toolbar_top.removeWidget(self._actions_host)
            actions_row.addWidget(self._actions_host)
            self._toolbar_actions_row.show()
        else:
            actions_row.removeWidget(self._actions_host)
            self._toolbar_top.addWidget(self._actions_host)
            self._toolbar_actions_row.hide()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(14)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel("猫猫的模组抽屉")
        title.setObjectName("PageTitle")
        self.sub = QLabel(
            "Mod 按游戏版本隔离存放在 versions/<版本>/mods。"
            "禁用会保留文件但不会被游戏加载。"
        )
        self.sub.setObjectName("Muted")
        titles.addWidget(title)
        titles.addWidget(self.sub)
        header.addLayout(titles, 1)
        header.addWidget(ChibiCompanion(60, "mods"), 0, Qt.AlignTop)
        self.version_label = badge("未选择版本", "blue")
        header.addWidget(self.version_label)
        self.health_badge = badge("环境待检查", "gray")
        self.health_badge.setToolTip("检查加载器混装、重复 modId、缺失前置和版本冲突")
        header.addWidget(self.health_badge)
        loader_btn = QPushButton("管理加载器")
        loader_btn.setObjectName("Ghost")
        loader_btn.setCursor(Qt.PointingHandCursor)
        loader_btn.setToolTip("前往加载器页面安装或分配 Fabric / Forge / NeoForge")
        loader_btn.clicked.connect(lambda: self.main.switch_page("loaders"))
        header.addWidget(loader_btn)
        outer.addLayout(header)

        toolbar = Card()
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(15, 10, 15, 10)
        toolbar_layout.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(9)
        self._toolbar_top = top_row

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索 Mod…")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(
            icons.icon("search", colors()["muted"], 15), QLineEdit.LeadingPosition
        )
        self.search.setFixedWidth(240)
        self.search.textChanged.connect(lambda _: self._search_timer.start(180))
        top_row.addWidget(self.search)

        self._filters = SegmentedControl()
        self._filters.add_item("全部", "all")
        self._filters.add_item("已启用", "enabled")
        self._filters.add_item("已禁用", "disabled")
        self._filters.changed.connect(self._on_filter)
        top_row.addWidget(self._filters)
        top_row.addStretch(1)

        self.count_label = QLabel("")
        self.count_label.setObjectName("Tiny")
        top_row.addWidget(self.count_label)

        # 动作按钮单独装一层：窄窗口时落到第二行，避免把筛选器挤到裁字。
        self._toolbar_actions_row = QWidget()
        actions_row = QHBoxLayout(self._toolbar_actions_row)
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(0)
        actions_row.addStretch(1)

        self._actions_host = QWidget()
        action_layout = QHBoxLayout(self._actions_host)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(9)

        self.check_btn = QPushButton("检查更新")
        self.check_btn.setObjectName("Ghost")
        self.check_btn.setCursor(Qt.PointingHandCursor)
        self.check_btn.setIcon(icons.icon("refresh", colors()["text2"], 14))
        self.check_btn.setToolTip(
            "通过 Modrinth / CurseForge 检查当前版本已安装 Mod 的新版本"
        )
        self.check_btn.clicked.connect(self._check_updates)
        action_layout.addWidget(self.check_btn)

        self.health_btn = QPushButton("环境检查")
        self.health_btn.setObjectName("Ghost")
        self.health_btn.setCursor(Qt.PointingHandCursor)
        self.health_btn.setToolTip("检查 Mod 冲突、缺失前置和加载器混装")
        self.health_btn.clicked.connect(self._show_health)
        action_layout.addWidget(self.health_btn)

        self.ai_diagnose_btn = QPushButton("AI 诊断")
        self.ai_diagnose_btn.setObjectName("Ghost")
        self.ai_diagnose_btn.setCursor(Qt.PointingHandCursor)
        self.ai_diagnose_btn.setIcon(
            icons.icon("sparkles", colors()["purple"], 14)
        )
        self.ai_diagnose_btn.setToolTip(
            "接入 AI 后，结合 Mod 清单和完整日志分析崩溃原因，确认后一键处理"
        )
        self.ai_diagnose_btn.clicked.connect(self._open_ai_diagnosis)
        action_layout.addWidget(self.ai_diagnose_btn)

        self.ai_search_btn = QPushButton("AI 搜索")
        self.ai_search_btn.setObjectName("Ghost")
        self.ai_search_btn.setCursor(Qt.PointingHandCursor)
        self.ai_search_btn.setIcon(
            icons.icon("sparkles", colors()["purple"], 14)
        )
        self.ai_search_btn.setToolTip(
            "描述想要的功能，让 AI 搜索 Mod 并给出中文说明，勾选后一键安装"
        )
        self.ai_search_btn.clicked.connect(self._open_ai_search)
        action_layout.addWidget(self.ai_search_btn)

        self.update_all_btn = QPushButton("全部更新")
        self.update_all_btn.setObjectName("Primary")
        self.update_all_btn.setCursor(Qt.PointingHandCursor)
        self.update_all_btn.setVisible(False)
        self.update_all_btn.clicked.connect(self._update_all)
        action_layout.addWidget(self.update_all_btn)

        learn_btn = QPushButton("模组学习")
        learn_btn.setObjectName("Secondary")
        learn_btn.setIcon(icons.icon("cube", colors()["text2"], 15))
        learn_btn.setCursor(Qt.PointingHandCursor)
        learn_btn.setToolTip("搜索模组并反编译成源码，阅读别人的实现思路")
        learn_btn.clicked.connect(self.main.open_mod_learn)
        action_layout.addWidget(learn_btn)

        download_btn = QPushButton("下载内容")
        download_btn.setObjectName("Primary")
        download_btn.setIcon(icons.icon("download", "#FFFFFF", 15))
        download_btn.setCursor(Qt.PointingHandCursor)
        download_btn.setToolTip("从 Modrinth 或 CurseForge 下载 Mod、整合包、材质与光影")
        download_btn.clicked.connect(self.main.open_mod_download)
        action_layout.addWidget(download_btn)

        add_btn = QPushButton("添加内容")
        add_btn.setObjectName("Secondary")
        add_btn.setIcon(icons.icon("plus", colors()["text2"], 15))
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.setToolTip("导入 Mod、材质包、光影包或内容合集")
        add_btn.clicked.connect(self.add_mods)
        action_layout.addWidget(add_btn)

        folder_btn = QPushButton("打开文件夹")
        folder_btn.setObjectName("Secondary")
        folder_btn.setIcon(icons.icon("folder", colors()["text2"], 15))
        folder_btn.setCursor(Qt.PointingHandCursor)
        folder_btn.clicked.connect(self.open_folder)
        action_layout.addWidget(folder_btn)

        refresh_btn = icon_button("refresh", "刷新 Mod 列表")
        refresh_btn.clicked.connect(self.refresh_mods)
        action_layout.addWidget(refresh_btn)

        self.select_btn = QPushButton("批量选择")
        self.select_btn.setObjectName("Ghost")
        self.select_btn.setCursor(Qt.PointingHandCursor)
        self.select_btn.setToolTip("勾选多个 Mod 后一次性移入回收站")
        self.select_btn.clicked.connect(lambda _=False: self._toggle_select_mode())
        action_layout.addWidget(self.select_btn)

        actions_row.addWidget(self._actions_host)
        toolbar_layout.addLayout(top_row)
        toolbar_layout.addWidget(self._toolbar_actions_row)
        self._toolbar_compact = True
        outer.addWidget(toolbar)

        # Mod 配置条：同一版本内保存多套启用方案，换配置只动启用状态。
        preset_card = Card(soft=True)
        preset_layout = QHBoxLayout(preset_card)
        preset_layout.setContentsMargins(15, 8, 15, 8)
        preset_layout.setSpacing(9)

        preset_icon = QLabel()
        preset_icon.setPixmap(icons.pixmap("package", colors()["accent"], 18))
        preset_layout.addWidget(preset_icon)
        preset_title = QLabel("Mod 配置")
        preset_title.setStyleSheet("font-weight: 700; font-size: 12px;")
        preset_layout.addWidget(preset_title)

        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(170)
        self.preset_combo.setToolTip(
            "选择保存过的配置：只启用配置里的 Mod，其它 Mod 自动关闭"
        )
        self.preset_combo.currentIndexChanged.connect(self._on_preset_selected)
        preset_layout.addWidget(self.preset_combo)

        self.preset_save_btn = QPushButton("保存当前…")
        self.preset_save_btn.setObjectName("Ghost")
        self.preset_save_btn.setCursor(Qt.PointingHandCursor)
        self.preset_save_btn.setToolTip("把当前启用的 Mod 保存成一份配置")
        self.preset_save_btn.clicked.connect(self._save_preset)
        preset_layout.addWidget(self.preset_save_btn)

        self.preset_manage_btn = QPushButton("管理")
        self.preset_manage_btn.setObjectName("Ghost")
        self.preset_manage_btn.setCursor(Qt.PointingHandCursor)
        self.preset_manage_btn.setToolTip("重命名、用当前勾选更新或删除配置")
        self.preset_manage_btn.clicked.connect(self._open_preset_manager)
        preset_layout.addWidget(self.preset_manage_btn)

        # 材质包不再单独占一个导航大页面，入口收进这条配置栏。
        self.packs_btn = QPushButton("材质包")
        self.packs_btn.setObjectName("Secondary")
        self.packs_btn.setCursor(Qt.PointingHandCursor)
        self.packs_btn.setIcon(icons.icon("image", colors()["text2"], 15))
        self.packs_btn.setToolTip("启用、禁用、导入和删除当前版本的材质包")
        self.packs_btn.clicked.connect(self._open_packs)
        preset_layout.addWidget(self.packs_btn)

        preset_layout.addStretch(1)

        self.paste_btn = QPushButton("粘贴")
        self.paste_btn.setObjectName("Secondary")
        self.paste_btn.setIcon(icons.icon("import", colors()["text2"], 15))
        self.paste_btn.setCursor(Qt.PointingHandCursor)
        self.paste_btn.setEnabled(False)
        self.paste_btn.setToolTip("先在其它版本复制 Mod，再切到这里粘贴")
        self.paste_btn.clicked.connect(self._paste_mods)
        preset_layout.addWidget(self.paste_btn)

        outer.addWidget(preset_card)

        self.repair_banner = Card(soft=True)
        self.repair_banner.setVisible(False)
        banner_layout = QHBoxLayout(self.repair_banner)
        banner_layout.setContentsMargins(13, 9, 13, 9)
        banner_layout.setSpacing(9)
        self.repair_label = QLabel("")
        self.repair_label.setWordWrap(True)
        self.repair_label.setObjectName("Tiny")
        banner_layout.addWidget(self.repair_label, 1)
        self.repair_restore_btn = QPushButton("还原备份")
        self.repair_restore_btn.setObjectName("Secondary")
        self.repair_restore_btn.setCursor(Qt.PointingHandCursor)
        self.repair_restore_btn.clicked.connect(self._restore_repair)
        banner_layout.addWidget(self.repair_restore_btn)
        self.repair_delete_btn = QPushButton("删除备份")
        self.repair_delete_btn.setObjectName("Ghost")
        self.repair_delete_btn.setCursor(Qt.PointingHandCursor)
        self.repair_delete_btn.clicked.connect(self._delete_repair)
        banner_layout.addWidget(self.repair_delete_btn)
        outer.addWidget(self.repair_banner)

        card = Card()
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(8)

        self.batch_bar = QFrame()
        self.batch_bar.setObjectName("SegmentBox")
        self.batch_bar.setAttribute(Qt.WA_StyledBackground, True)
        self.batch_bar.setStyleSheet(
            f"QFrame#SegmentBox {{ background: {colors()['accent_soft']};"
            f" border: 1px solid {colors()['accent_border']}; border-radius: 9px; }}"
        )
        batch_layout = QHBoxLayout(self.batch_bar)
        batch_layout.setContentsMargins(11, 7, 11, 7)
        batch_layout.setSpacing(9)
        self.batch_label = QLabel("已选 0 个 Mod")
        self.batch_label.setObjectName("Tiny")
        self.batch_label.setStyleSheet("font-weight: 700;")
        batch_layout.addWidget(self.batch_label, 1)
        self.batch_all_btn = QPushButton("全选")
        self.batch_all_btn.setObjectName("Ghost")
        self.batch_all_btn.setCursor(Qt.PointingHandCursor)
        self.batch_all_btn.setMinimumHeight(28)
        self.batch_all_btn.clicked.connect(self._select_all_visible)
        batch_layout.addWidget(self.batch_all_btn)
        self.batch_copy_btn = QPushButton("复制所选")
        self.batch_copy_btn.setObjectName("Ghost")
        self.batch_copy_btn.setCursor(Qt.PointingHandCursor)
        self.batch_copy_btn.setMinimumHeight(28)
        self.batch_copy_btn.setToolTip(
            "把选中的 Mod 放进启动器剪贴板，切换到其它版本后点「粘贴」即可迁移"
        )
        self.batch_copy_btn.clicked.connect(self._copy_selected)
        batch_layout.addWidget(self.batch_copy_btn)
        self.batch_disable_btn = QPushButton("批量禁用")
        self.batch_disable_btn.setObjectName("Ghost")
        self.batch_disable_btn.setCursor(Qt.PointingHandCursor)
        self.batch_disable_btn.setMinimumHeight(28)
        self.batch_disable_btn.setToolTip("把选中的 Mod 全部禁用（保留文件）")
        self.batch_disable_btn.clicked.connect(lambda: self._batch_toggle(False))
        batch_layout.addWidget(self.batch_disable_btn)
        self.batch_delete_btn = QPushButton("删除所选")
        self.batch_delete_btn.setObjectName("Danger")
        self.batch_delete_btn.setCursor(Qt.PointingHandCursor)
        self.batch_delete_btn.setMinimumHeight(28)
        self.batch_delete_btn.setToolTip("把选中的 Mod 移入系统回收站")
        self.batch_delete_btn.clicked.connect(self._delete_selected)
        batch_layout.addWidget(self.batch_delete_btn)
        self.batch_cancel_btn = QPushButton("退出批量")
        self.batch_cancel_btn.setObjectName("Ghost")
        self.batch_cancel_btn.setCursor(Qt.PointingHandCursor)
        self.batch_cancel_btn.setMinimumHeight(28)
        self.batch_cancel_btn.clicked.connect(lambda: self._toggle_select_mode(False))
        batch_layout.addWidget(self.batch_cancel_btn)
        self.batch_bar.setVisible(False)
        card_layout.addWidget(self.batch_bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.holder = QWidget()
        self.list_layout = QVBoxLayout(self.holder)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(3)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.holder)
        card_layout.addWidget(self.scroll, 1)

        self.empty = QWidget()
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(0, 40, 0, 40)
        empty_layout.addStretch(1)
        empty_icon = QLabel()
        empty_icon.setPixmap(icons.pixmap("cube", colors()["muted"], 52))
        empty_icon.setAlignment(Qt.AlignCenter)
        self.empty_title = QLabel("抽屉里还没有 Mod")
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_title.setStyleSheet("font-size: 15px; font-weight: 700;")
        empty_sub = QLabel(
            "右上角可以在线叼回内容，也可以把 Mod .jar、材质 / 光影 ZIP "
            "或内容合集直接拖进来。"
        )
        empty_sub.setAlignment(Qt.AlignCenter)
        empty_sub.setObjectName("Muted")
        empty_btn = QPushButton("打开 mods 文件夹")
        empty_btn.setObjectName("Soft")
        empty_btn.setCursor(Qt.PointingHandCursor)
        empty_btn.clicked.connect(self.open_folder)
        empty_layout.addWidget(empty_icon)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(empty_sub, 0, Qt.AlignHCenter)
        empty_layout.addSpacing(6)
        empty_layout.addWidget(empty_btn, 0, Qt.AlignHCenter)
        empty_layout.addStretch(1)
        card_layout.addWidget(self.empty, 1)

        outer.addWidget(card, 1)
        self._update_version_label()
        self._reload_presets()
        self._sync_clipboard_button()

    # ------------------------------------------------------------------
    def _mods_dir(self) -> Path:
        return self.main.config.mods_path(self.main.selected_version)

    def _update_version_label(self) -> None:
        version = self.main.version_display(self.main.selected_version) or "未选择版本"
        isolated = bool(
            self.main.selected_version and self.main.config.version_isolation
        )
        profile = (
            self.main.loader_profile_for(self.main.selected_version)
            if self.main.selected_version
            else None
        )
        summary = next(
            (v for v in self.main.versions if v.id == self.main.selected_version),
            None,
        )
        loader_name = profile.loader if profile else (
            summary.loader if summary else ""
        )
        loader_note = f" · {loader_name}" if loader_name else " · 原版"
        self.version_label.setText(
            f"当前版本：{version}{loader_note} · "
            f"{'独立目录' if isolated else '公共目录'}"
        )
        if self.main.selected_version:
            self.empty_title.setText(
                f"{self.main.version_display(self.main.selected_version)} 的 mods 文件夹是空的"
            )
        else:
            self.empty_title.setText("抽屉里还没有 Mod")
        self.sub.setText(
            "Mod 按游戏版本隔离存放在 versions/<版本>/mods。"
            if self.main.config.version_isolation
            else "版本隔离已关闭，所有版本共用游戏目录下的 mods 文件夹。"
        )

    def _on_selection_changed(self, _version_id: str = "") -> None:
        self._updates.clear()
        self._active_preset = ""
        self._update_version_label()
        self._reload_presets()
        self._sync_clipboard_button()
        self.refresh_mods()
        self._check_health(auto=True)

    def _on_filter(self, value: str) -> None:
        self._filter = value
        self.refresh_mods()

    def refresh_mods(self, force: bool = False) -> None:
        self._refresh_repair_banner()
        mods_dir = self._mods_dir()
        stamp = mods_dir_signature(mods_dir)
        self._mods_dir_stamp = stamp
        if self._mods_loaded and stamp == self._loaded_stamp:
            # 目录没变：直接用内存里的列表重建（主题/筛选变化时才真正重画）。
            self._render_mods(force=force)
            return
        self._scan_mods(mods_dir, stamp, force)

    def _scan_mods(self, mods_dir: Path, stamp: tuple, force: bool = False) -> None:
        """把读 jar 的活丢到后台线程，页面先响应用户操作。"""
        key = (str(mods_dir), stamp)
        if self._mods_worker is not None:
            # 同一个目录、同一份签名已经在扫了：切页回来不需要再扫一遍。
            if self._mods_scan_key == key:
                return
            # 已经有扫描在跑且目录变了：记下来，等它结束后再扫最新目录。
            self._mods_pending = (mods_dir, stamp, force)
            return
        if not self._mods_loaded:
            # 首次进入不要显示“文件夹是空的”，那会让用户以为 Mod 没了。
            self.empty.setVisible(True)
            self.scroll.setVisible(False)
            self.empty_title.setText("正在读取 Mod…")
        worker = ModListScanWorker(mods_dir, self)
        self._mods_worker = worker
        self._mods_scan_key = key
        self._mods_pending = None
        worker.finished.connect(self._on_mods_scanned)
        worker.start()

    def _on_mods_scanned(
        self, mods, stamp, mods_dir, error: str
    ) -> None:
        self._mods_worker = None
        self._mods_scan_key = None
        pending = self._mods_pending
        self._mods_pending = None
        current = self._mods_dir()
        if str(error):
            # 不标记为已加载：下次刷新会重新尝试扫描，而不是一直停在失败态。
            self._mods = []
            self._mods_loaded = False
            self._loaded_stamp = None
            self.empty.setVisible(True)
            self.scroll.setVisible(False)
            self.empty_title.setText("读取 Mod 列表失败")
            self.main.toast(f"读取 Mod 列表失败：{error}", "error")
        elif Path(mods_dir) == current:
            self._mods = list(mods or [])
            self._mods_loaded = True
            self._loaded_stamp = stamp
            self._update_version_label()
            self._render_mods()
            if self._health_pending:
                self._health_pending = False
                self._check_health(auto=True)
        if pending is not None:
            self._scan_mods(*pending)

    def _render_mods(self, force: bool = False) -> None:
        query = self.search.text().strip().lower()
        visible = []
        for mod in self._mods:
            if self._filter == "enabled" and not mod.enabled:
                continue
            if self._filter == "disabled" and mod.enabled:
                continue
            if (
                query
                and query not in mod.name.lower()
                and query not in mod.filename.lower()
                and query not in mod.intro.lower()
            ):
                continue
            visible.append(mod)

        self.count_label.setText(f"{len(visible)} / {len(self._mods)}")
        # 行控件很贵（每行十来个 QWidget），切页、改主题、选中状态变化时
        # 只要内容没变就复用现有行，不再整列表推倒重建。
        signature = (
            int(getattr(self.main, "_theme_revision", 0)),
            self._filter,
            query,
            self._mods_dir_stamp,
            tuple(
                (
                    m.filename,
                    m.enabled,
                    m.name,
                    m.version,
                    m.description_zh or m.description,
                )
                for m in visible
            ),
            tuple(
                sorted(
                    (name, getattr(update, "version_label", ""))
                    for name, update in self._updates.items()
                )
            ),
        )
        if not force and signature == self._mods_signature:
            self._sync_batch_bar()
            return
        self._mods_signature = signature
        self._build_token = getattr(self, "_build_token", 0) + 1
        token = self._build_token
        self._reflow_toolbar()
        self._rows = []
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

        if not self._mods:
            self.holder.setMinimumHeight(0)
            self.empty.setVisible(True)
            self.scroll.setVisible(False)
            self._sync_batch_bar()
            return
        self.empty.setVisible(False)
        self.scroll.setVisible(True)

        if not visible:
            self.holder.setMinimumHeight(0)
            hint = QLabel("没有匹配的 Mod")
            hint.setObjectName("Muted")
            hint.setAlignment(Qt.AlignCenter)
            self.list_layout.insertWidget(0, hint)
            self._sync_batch_bar()
            return

        # 行是固定高度，先把整张列表需要的高度占住。否则分批插入时
        # 滚动条反复出现/消失，视口宽度来回变化，整页看起来在抖。
        spacing = self.list_layout.spacing()
        self.holder.setMinimumHeight(
            len(visible) * 82 + max(0, len(visible) - 1) * spacing
        )

        self.update_all_btn.setVisible(bool(self._updates))
        if self._updates:
            self.update_all_btn.setText(f"全部更新 ({len(self._updates)})")

        # 上百个 Mod 时一次性创建所有行要几百毫秒。先建一批让页面立刻
        # 有内容，剩下的在事件循环空闲时分批补上，打开页面不再整窗卡住。
        # 每批按耗时切分（约 12ms），机器快就多建几行、慢就少建几行，
        # 避免固定行数在低配机器上又变成一次明显停顿。
        batch_budget = 0.012

        def build_batch(start: int) -> None:
            if token != self._build_token:
                return
            begin = time.perf_counter()
            index = start
            while index < len(visible):
                mod = visible[index]
                update = self._updates.get(mod.filename)
                row = ModRow(mod, update=update)
                row.toggled.connect(self._toggle_mod)
                row.delete_requested.connect(self._delete_mod)
                row.update_requested.connect(self._update_one)
                row.details_requested.connect(self.main.open_mod_info)
                row.selection_changed.connect(self._on_row_selected)
                row.set_selectable(self._select_mode)
                if mod.filename in self._selected:
                    row.set_selected(True)
                self._rows.append(row)
                self.list_layout.insertWidget(self.list_layout.count() - 1, row)
                index += 1
                if time.perf_counter() - begin >= batch_budget:
                    break
            if index < len(visible):
                QTimer.singleShot(0, lambda: build_batch(index))
            else:
                self._reflow_toolbar()
                self._sync_batch_bar()

        build_batch(0)

    # ------------------------------------------------------------------
    # 批量选择
    # ------------------------------------------------------------------
    def _toggle_select_mode(self, enabled: bool | None = None) -> None:
        self._select_mode = (not self._select_mode) if enabled is None else bool(enabled)
        if not self._select_mode:
            self._selected.clear()
        self.select_btn.setText("退出批量" if self._select_mode else "批量选择")
        self.select_btn.setObjectName("Primary" if self._select_mode else "Ghost")
        repolish(self.select_btn)
        for row in self._rows:
            row.set_selectable(self._select_mode)
        self._sync_batch_bar()

    def _on_row_selected(self, mod: ModInfo, selected: bool) -> None:
        if selected:
            self._selected.add(mod.filename)
        else:
            self._selected.discard(mod.filename)
        self._sync_batch_bar()

    def _select_all_visible(self) -> None:
        if not self._rows:
            return
        target = {row.mod.filename for row in self._rows}
        if self._selected >= target:
            self._selected -= target
            for row in self._rows:
                row.set_selected(False)
        else:
            self._selected |= target
            for row in self._rows:
                row.set_selected(True)
        self._sync_batch_bar()

    def _sync_batch_bar(self) -> None:
        count = len(self._selected)
        self.batch_bar.setVisible(self._select_mode)
        self.select_btn.setEnabled(bool(self._mods) or self._select_mode)
        self.batch_label.setText(f"已选 {count} 个 Mod")
        total = len(self._rows)
        self.batch_all_btn.setText(
            "取消全选" if total and self._selected >= {r.mod.filename for r in self._rows} else "全选"
        )
        for btn in (
            self.batch_copy_btn,
            self.batch_delete_btn,
            self.batch_disable_btn,
        ):
            btn.setEnabled(bool(count))

    def _selected_mods(self) -> list[ModInfo]:
        return [mod for mod in self._mods if mod.filename in self._selected]

    # ------------------------------------------------------------------
    # 复制 / 粘贴：把 Mod 迁移到另一个游戏版本
    # ------------------------------------------------------------------
    def _sync_clipboard_button(self) -> None:
        if not hasattr(self, "paste_btn"):
            return
        valid = [path for path in self._clipboard if path.is_file()]
        self.paste_btn.setEnabled(
            bool(valid) and bool(self.main.selected_version)
        )
        self.paste_btn.setText(f"粘贴 ({len(valid)})" if valid else "粘贴")
        if valid:
            names = "\n".join(path.name for path in valid[:10])
            if len(valid) > 10:
                names += f"\n… 等共 {len(valid)} 个"
            self.paste_btn.setToolTip(f"粘贴到当前版本：\n{names}")
        else:
            self.paste_btn.setToolTip("先在其它版本复制 Mod，再切到这里粘贴")

    def _copy_selected(self) -> None:
        mods = self._selected_mods()
        if not mods:
            self.main.toast("先勾选要复制的 Mod", "info")
            return
        self._clipboard = [mod.path for mod in mods]
        self._sync_clipboard_button()
        self.main.toast(
            f"已复制 {len(mods)} 个 Mod，切换游戏版本后点「粘贴」", "success"
        )

    def _paste_mods(self) -> None:
        if not self._clipboard:
            self.main.toast("剪贴板里还没有 Mod，先在其它版本勾选并复制", "info")
            return
        version = self.main.selected_version or ""
        if not version:
            self.main.toast("请先选择要粘贴到的游戏版本", "info")
            return
        if self.main.game_running and self.main._running_version == version:
            self.main.toast("游戏正在运行，请先关闭游戏再粘贴 Mod", "error")
            return
        dest = self._mods_dir()
        copied: list[str] = []
        conflicts: list[str] = []
        missing: list[str] = []
        failed: list[str] = []
        same = 0
        for src in list(self._clipboard):
            if not src.is_file():
                missing.append(src.name)
                continue
            if src.parent == dest:
                same += 1
                continue
            try:
                copy_mod_file(src, dest)
            except FileExistsError:
                conflicts.append(src.name)
            except (OSError, ValueError) as exc:
                failed.append(f"{src.name}：{exc}")
            else:
                copied.append(src.name)
        self._sync_clipboard_button()
        if copied:
            self._mark_preset_custom()
            self.refresh_mods()
            self._check_health(auto=True)
        parts = [f"已粘贴 {len(copied)} 个 Mod"] if copied else []
        if conflicts:
            parts.append(f"{len(conflicts)} 个同名文件已存在（未覆盖）")
        if missing:
            parts.append(f"{len(missing)} 个源文件已不存在")
        if same:
            parts.append(f"{same} 个已在当前版本")
        if failed:
            parts.append(f"{len(failed)} 个失败")
        if not parts:
            self.main.toast("没有可粘贴的 Mod", "info")
            return
        message = "；".join(parts)
        if copied and not (conflicts or missing or failed):
            self.main.toast(message, "success")
        elif copied:
            self.main.toast(message, "info")
        else:
            self.main.toast(message, "error")

    # ------------------------------------------------------------------
    # Mod 配置（同一版本下的启用方案）
    # ------------------------------------------------------------------
    def _presets(self) -> list[dict]:
        version = self.main.selected_version or ""
        if not version:
            return []
        entries = self.main.config.version_mod_presets.get(version)
        return entries if isinstance(entries, list) else []

    def _store_presets(
        self, presets: list[dict], select: str | None = None
    ) -> None:
        version = self.main.selected_version or ""
        if not version:
            return
        if presets:
            self.main.config.version_mod_presets[version] = presets
        else:
            self.main.config.version_mod_presets.pop(version, None)
        self.main.config.save()
        self._reload_presets(select=select)

    def _reload_presets(self, select: str | None = None) -> None:
        if not hasattr(self, "preset_combo"):
            return
        presets = self._presets()
        self._preset_syncing = True
        try:
            self.preset_combo.clear()
            self.preset_combo.addItem("自由搭配（不套用配置）", "")
            for preset in presets:
                name = str(preset.get("name") or "").strip()
                if name:
                    self.preset_combo.addItem(name, name)
            target = select if select is not None else self._active_preset
            index = self.preset_combo.findData(target) if target else 0
            if index < 0:
                index = 0
                if target:
                    self._active_preset = ""
            elif target:
                self._active_preset = target
            self.preset_combo.setCurrentIndex(index)
        finally:
            self._preset_syncing = False
        self.preset_combo.setEnabled(bool(self.main.selected_version))

    def _on_preset_selected(self, index: int) -> None:
        if self._preset_syncing:
            return
        name = str(self.preset_combo.itemData(index) or "")
        if not name:
            self._active_preset = ""
            return
        self._apply_preset(name)

    def _enabled_base_names(self) -> list[str]:
        return [
            mod_base_name(mod.filename)
            for mod in list_mods(self._mods_dir())
            if mod.enabled
        ]

    def _apply_preset(self, name: str) -> None:
        version = self.main.selected_version or ""
        preset = next(
            (item for item in self._presets() if item.get("name") == name), None
        )
        if preset is None:
            self.main.toast("这个 Mod 配置已经不存在了", "error")
            self._reload_presets()
            return
        if not version:
            self.main.toast("请先选择游戏版本", "info")
            self._mark_preset_custom()
            return
        if self.main.game_running and self.main._running_version == version:
            self.main.toast("游戏正在运行，请先关闭游戏再切换 Mod 配置", "error")
            self._mark_preset_custom()
            return
        saved = {
            mod_base_name(str(item))
            for item in preset.get("mods", [])
            if str(item).strip()
        }
        mods = list_mods(self._mods_dir())
        changed = 0
        failed = 0
        for mod in mods:
            want = mod_base_name(mod.filename) in saved
            if mod.enabled == want:
                continue
            try:
                toggle_mod(mod)
            except (OSError, ValueError):
                failed += 1
            else:
                changed += 1
        present = {mod_base_name(mod.filename) for mod in mods}
        missing = len(saved - present)
        self._active_preset = name
        self._updates.clear()
        self.refresh_mods()
        self._check_health(auto=True)
        self._reload_presets(select=name)
        parts = [f"已应用「{name}」：启用 {len(saved) - missing} 个 Mod"]
        if changed:
            parts.append(f"切换 {changed} 个")
        if missing:
            parts.append(f"{missing} 个配置中的 Mod 不在当前版本")
        if failed:
            parts.append(f"{failed} 个切换失败")
        self.main.toast("；".join(parts), "error" if failed else "success")

    def _mark_preset_custom(self) -> None:
        self._active_preset = ""
        if not hasattr(self, "preset_combo"):
            return
        if self.preset_combo.currentIndex() != 0:
            self._preset_syncing = True
            try:
                self.preset_combo.setCurrentIndex(0)
            finally:
                self._preset_syncing = False

    def _save_preset(self) -> None:
        if not self.main.selected_version:
            self.main.toast("请先选择游戏版本", "info")
            return
        enabled = self._enabled_base_names()
        dialog = TextInputDialog(
            self,
            "保存 Mod 配置",
            f"当前启用了 {len(enabled)} 个 Mod。给这份配置起个名字，"
            "以后切换配置时只会启用这些 Mod。",
            "",
            button_text="保存",
            max_length=24,
            placeholder="例如：生存整合 / 纯净战斗",
            player_name=False,
        )
        if not dialog.exec():
            return
        name = dialog.value().strip()
        if not name:
            return
        presets = list(self._presets())
        existing = next(
            (item for item in presets if item.get("name") == name), None
        )
        if existing is not None:
            confirm = ConfirmDialog(
                self,
                "覆盖 Mod 配置",
                f"已经有一份名叫「{name}」的配置。要用当前勾选覆盖它吗？",
                primary_text="覆盖",
                icon_name="warning",
            )
            if not confirm.exec():
                return
            existing["mods"] = enabled
        else:
            presets.append({"name": name, "mods": enabled})
        self._store_presets(presets, select=name)
        self._active_preset = name
        self.main.toast(
            f"已保存 Mod 配置「{name}」（{len(enabled)} 个）", "success"
        )

    def _update_preset_with_current(self, name: str) -> None:
        presets = list(self._presets())
        preset = next(
            (item for item in presets if item.get("name") == name), None
        )
        if preset is None:
            return
        confirm = ConfirmDialog(
            self,
            "更新 Mod 配置",
            f"用当前启用的 Mod 覆盖配置「{name}」吗？",
            primary_text="覆盖",
            icon_name="warning",
        )
        if not confirm.exec():
            return
        preset["mods"] = self._enabled_base_names()
        self._store_presets(presets, select=name)
        self._active_preset = name
        self.main.toast(f"已更新配置「{name}」", "success")

    def _rename_preset(self, name: str) -> None:
        presets = list(self._presets())
        preset = next(
            (item for item in presets if item.get("name") == name), None
        )
        if preset is None:
            return
        dialog = TextInputDialog(
            self,
            "重命名 Mod 配置",
            "输入新的配置名称：",
            name,
            button_text="保存",
            max_length=24,
            placeholder="配置名称",
            player_name=False,
        )
        if not dialog.exec():
            return
        new_name = dialog.value().strip()
        if not new_name or new_name == name:
            return
        if any(item.get("name") == new_name for item in presets):
            self.main.toast(f"已经有叫「{new_name}」的配置了", "error")
            return
        preset["name"] = new_name
        select = new_name if self._active_preset == name else None
        if select:
            self._active_preset = new_name
        self._store_presets(presets, select=select)
        self.main.toast(f"配置已重命名为「{new_name}」", "success")

    def _delete_preset(self, name: str) -> None:
        presets = list(self._presets())
        target = next(
            (item for item in presets if item.get("name") == name), None
        )
        if target is None:
            return
        confirm = ConfirmDialog(
            self,
            "删除 Mod 配置",
            f"确定删除配置「{name}」吗？只会删除这份配置，不会删掉 Mod 文件。",
            primary_text="删除",
            icon_name="trash",
            icon_color=colors()["red"],
        )
        if not confirm.exec():
            return
        presets = [item for item in presets if item.get("name") != name]
        if self._active_preset == name:
            self._active_preset = ""
        self._store_presets(presets)
        self.main.toast(f"已删除配置「{name}」", "success")

    def _open_preset_manager(self) -> None:
        if not self.main.selected_version:
            self.main.toast("请先选择游戏版本", "info")
            return
        ModPresetDialog(self, self).exec()

    def _open_packs(self) -> None:
        """打开材质包管理弹窗；同一次启动内复用同一个窗口。"""
        if not self.main.selected_version:
            self.main.toast("请先选择游戏版本，猫猫才知道材质包放哪", "error")
            return
        if self._packs_dialog is None:
            self._packs_dialog = PacksDialog(self.main)
        self._packs_dialog.open_for_current()

    def _batch_toggle(self, enabled: bool) -> None:
        mods = self._selected_mods()
        if not mods:
            return
        if (
            self.main.game_running
            and self.main._running_version == self.main.selected_version
        ):
            self.main.toast("游戏正在运行，请先关闭游戏再修改 Mod", "error")
            return
        changed = 0
        failed = 0
        for mod in mods:
            if mod.enabled == enabled:
                continue
            try:
                toggle_mod(mod)
            except (OSError, ValueError):
                failed += 1
            else:
                changed += 1
        self._selected.clear()
        self.refresh_mods()
        self._mark_preset_custom()
        verb = "启用" if enabled else "禁用"
        if failed:
            self.main.toast(f"已{verb} {changed} 个，{failed} 个失败", "error")
        else:
            self.main.toast(f"已{verb} {changed} 个 Mod", "success")

    def _delete_selected(self) -> None:
        if self._batch_worker is not None:
            self.main.toast("已有删除任务正在进行", "info")
            return
        mods = self._selected_mods()
        if not mods:
            return
        if (
            self.main.game_running
            and self.main._running_version == self.main.selected_version
        ):
            self.main.toast("游戏正在运行，请先关闭游戏再删除 Mod", "error")
            return
        names = "\n".join(mod.filename for mod in mods[:12])
        if len(mods) > 12:
            names += f"\n… 等共 {len(mods)} 个文件"
        dialog = ConfirmDialog(
            self,
            "删除所选 Mod",
            f"确定删除选中的 {len(mods)} 个 Mod 吗？"
            "文件会移入系统回收站，可在回收站恢复。",
            primary_text=f"移入回收站（{len(mods)}）",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["red"],
            details=names,
        )
        if not dialog.exec():
            return
        worker = BatchDeleteWorker([mod.path for mod in mods], self)
        self._batch_worker = worker
        worker.finished.connect(self._on_batch_deleted)
        self.main.set_status(f"正在删除 {len(mods)} 个 Mod…", "busy")
        worker.start()

    def _on_batch_deleted(self, done: list, failed: list) -> None:
        self._batch_worker = None
        parent_dir = None
        for path in done:
            parent_dir = Path(path).parent
            forget_mod_meta(Path(path).parent, Path(path).name)
            self._updates.pop(Path(path).name, None)
        self._selected.clear()
        self.refresh_mods()
        self._mark_preset_custom()
        if failed:
            self.main.set_status(f"删除完成：{len(done)} 成功，{len(failed)} 失败", "error")
            self.main.toast(
                f"已删除 {len(done)} 个，{len(failed)} 个失败：{failed[0][1]}", "error"
            )
        else:
            self.main.set_status(f"已删除 {len(done)} 个 Mod", "success")
            self.main.toast(f"{len(done)} 个 Mod 已移入回收站", "success")
        if parent_dir is not None:
            self._check_health(auto=True)

    def _game_context(self) -> tuple[str, str]:
        version_id = self.main.selected_version or ""
        summary = next(
            (v for v in self.main.versions if v.id == version_id),
            None,
        )
        game_version = (
            (summary.base_id or summary.id) if summary else version_id
        )
        profile = (
            self.main.loader_profile_for(version_id) if version_id else None
        )
        loader = profile.loader if profile else (
            summary.loader if summary else ""
        )
        return game_version, loader

    def _check_updates(self) -> None:
        if self._update_worker is not None:
            self.main.toast("正在检查 Mod 更新，请稍候", "info")
            return
        mods = list_mods(self._mods_dir())
        if not mods:
            self.main.toast("当前版本还没有安装 Mod", "info")
            return
        game_version, loader = self._game_context()
        self.check_btn.setEnabled(False)
        self.check_btn.setText("检查中…")
        self.count_label.setText("正在读取项目版本…")
        worker = ModUpdateCheckWorker(mods, game_version, loader, self)
        self._update_worker = worker
        worker.progress.connect(self._on_update_check_progress)
        worker.finished.connect(self._on_update_checked)
        worker.start()

    def _on_update_check_progress(self, done: int, total: int, name: str) -> None:
        self.check_btn.setText(f"检查中 {done}/{total}")
        self.count_label.setText(f"正在检查 {name}…")

    def _on_update_checked(self, updates, errors) -> None:
        self._update_worker = None
        self.check_btn.setEnabled(True)
        self.check_btn.setText("检查更新")
        self.count_label.setText(f"{len(self._mods)} 个 Mod")
        found = list(updates or [])
        self._updates = {
            update.mod.filename: update for update in found
        }
        self.refresh_mods()
        if errors:
            detail = "；".join(str(item) for item in list(errors)[:2])
            self.main.toast(f"{len(found)} 个可更新，部分检查失败：{detail}", "info")
        if not found:
            self.main.toast("所有 Mod 都是最新版本，或没有找到可用项目来源", "success")
            return
        dialog = ModUpdatesDialog(self, found)
        if dialog.exec():
            self._apply_updates(dialog.selected)

    def _update_all(self) -> None:
        updates = list(self._updates.values())
        if not updates:
            self.main.toast("还没有可更新的 Mod，请先检查更新", "info")
            return
        dialog = ModUpdatesDialog(self, updates)
        if dialog.exec():
            self._apply_updates(dialog.selected)

    def _update_one(self, _mod: ModInfo, update: ModUpdate) -> None:
        if not isinstance(update, ModUpdate):
            return
        self._apply_updates([update])

    def _apply_updates(self, updates: list[ModUpdate]) -> None:
        if not updates:
            return
        if (
            self.main.game_running
            and self.main._running_version == self.main.selected_version
        ):
            self.main.toast("游戏正在运行，请先关闭游戏再更新 Mod", "error")
            return
        worker = ModUpdateApplyWorker(
            updates,
            self._mods_dir(),
            threads=self.main.config.download_threads,
            parent=self,
        )
        worker.finished.connect(self._on_updates_applied)
        title = (
            f"更新 {len(updates)} 个 Mod"
            if len(updates) > 1
            else f"更新 Mod：{updates[0].mod.name}"
        )
        self.main.download_center.start_worker(
            worker,
            title=title,
            content_type="mod-update",
            target=self._mods_dir(),
            source="mixed",
        )
        self.main.toast("更新已加入下载中心，关闭页面也会继续", "info")

    def _on_updates_applied(self, success: bool, message: str, _filename: str) -> None:
        self._updates.clear()
        self.refresh_mods()
        self._mark_preset_custom()
        self._check_health(auto=True)
        self.main.toast(message, "success" if success else "error")
        if success:
            self.main.set_status(message, "success")

    def _check_health(self, auto: bool = False) -> None:
        if self._health_worker is not None:
            if not auto:
                self._health_auto = False
            return
        if auto and self._mods_worker is not None:
            # 模组列表还在后台扫描：等它结束再查环境，避免同时读两遍 jar。
            self._health_pending = True
            return
        # 自动检查只在这个目录上次检查后又变过时才重跑；切回页面、改主题
        # 都会触发 on_show，但没必要每次都把上百个 jar 重新读一遍。
        stamp = getattr(self, "_mods_dir_stamp", None)
        if auto and stamp is not None and stamp == getattr(
            self, "_health_signature", None
        ):
            return
        self._health_auto = bool(auto)
        self._health_check_stamp = stamp
        self.health_badge.setText("检查中…")
        self.health_badge.setProperty("badge", "blue")
        repolish(self.health_badge)
        _game_version, loader = self._game_context()
        worker = ModConflictCheckWorker(
            self._mods_dir(),
            loader,
            self,
            game_dir=self.main.config.version_game_path(
                self.main.selected_version
            ),
            log_dir=LOG_DIR,
        )
        self._health_worker = worker
        worker.finished.connect(self._on_health_checked)
        worker.start()

    def _on_health_checked(
        self,
        issues,
        descriptors,
        error: str,
        log_issues=None,
        missing=None,
        logs_checked=None,
    ) -> None:
        self._health_worker = None
        self._health_signature = getattr(self, "_health_check_stamp", None)
        self._health_descriptors = list(descriptors or [])
        self._health_missing = [
            str(item) for item in (missing or []) if str(item).strip()
        ]
        self._health_logs = [
            str(item) for item in (logs_checked or []) if str(item).strip()
        ]
        self._health_issues = list(issues or []) + list(log_issues or [])
        errors = sum(
            1 for item in self._health_issues if item.severity == "error"
        )
        warnings = sum(
            1 for item in self._health_issues if item.severity == "warning"
        )
        if error:
            self.health_badge.setText("检查失败")
            self.health_badge.setProperty("badge", "red")
        elif errors:
            self.health_badge.setText(f"{errors} 个错误")
            self.health_badge.setProperty("badge", "red")
        elif warnings:
            self.health_badge.setText(f"{warnings} 个警告")
            self.health_badge.setProperty("badge", "orange")
        elif not self._mods:
            self.health_badge.setText("无 Mod")
            self.health_badge.setProperty("badge", "gray")
        else:
            self.health_badge.setText("环境正常")
            self.health_badge.setProperty("badge", "green")
        repolish(self.health_badge)
        if error:
            self.main.toast(f"环境检查失败：{error}", "error")
            return
        if not self._health_issues and not self._health_missing and not self._mods:
            if not self._health_auto:
                self.main.toast("当前版本还没有安装 Mod", "info")
            return
        if not self._health_auto:
            self._open_health_dialog()

    def _open_health_dialog(self) -> None:
        game_version, loader = self._game_context()
        dialog = ModHealthDialog(
            self.main,
            self._health_issues,
            self._health_descriptors,
            mods_dir=self._mods_dir(),
            game_version=game_version,
            loader=loader,
            version_id=self.main.selected_version or "",
            log_missing=self._health_missing,
            logs_checked=self._health_logs,
        )
        dialog.exec()
        if (
            dialog.repair_backup is not None
            or dialog.dependency_fixes
            or dialog.ai_applied
        ):
            self.refresh_mods()
            self._check_health(auto=True)

    def _open_ai_diagnosis(self) -> None:
        from ...ai_diagnosis import collect_game_context
        from ..ai_diagnosis_dialog import AIDiagnosisDialog

        version_id = self.main.selected_version or ""
        if not version_id:
            self.main.toast("请先选择一个游戏版本", "info")
            return
        game_version, loader = self._game_context()
        mods_dir = self._mods_dir()
        game_dir = self.main.config.version_game_path(version_id)
        memory = self.main.config.memory_for(version_id)

        def build():
            return collect_game_context(
                mods_dir=mods_dir,
                game_dir=game_dir,
                log_dir=LOG_DIR,
                version_id=version_id,
                game_version=game_version,
                loader=loader,
                memory_mb=memory,
            )

        dialog = AIDiagnosisDialog(
            self.main,
            build,
            title="AI 深度诊断",
            intro=(
                "AI 会读取当前版本的 Mod 清单、最近日志和环境检查结果，"
                "给出原因与处理方案；勾选确认后才会执行，移出的文件会先备份。"
            ),
            main_config=self.main.config,
        )
        dialog.exec()
        if dialog.applied_any:
            self.refresh_mods()
            self._check_health(auto=True)

    def _open_ai_search(self) -> None:
        from ..ai_search_dialog import AISearchDialog

        version_id = self.main.selected_version or ""
        if not version_id:
            self.main.toast("请先选择一个游戏版本", "info")
            return
        game_version, loader = self._game_context()
        dialog = AISearchDialog(
            self.main,
            kind="mod",
            game_version=game_version,
            loader=loader,
            target_dir=self._mods_dir(),
            target_label=f"{version_id} · Mod",
            on_installed=lambda _report: (
                self.refresh_mods(),
                self._check_health(auto=True),
            ),
        )
        dialog.exec()

    def offer_crash_repair(
        self,
        version_id: str,
        exit_code: int,
        runtime_seconds: float,
        crash_count: int = 0,
    ) -> None:
        """游戏异常退出后，在后台检查该版本的 Mod 与日志并弹出修复对话框。"""
        if self._crash_health_worker is not None:
            return
        version_id = str(version_id or "")
        if not version_id:
            return
        summary = next(
            (v for v in self.main.versions if v.id == version_id), None
        )
        game_version = (
            (summary.base_id or summary.id) if summary else version_id
        )
        profile = self.main.loader_profile_for(version_id)
        loader = profile.loader if profile else (
            summary.loader if summary else ""
        )
        mods_dir = self.main.config.mods_path(version_id)
        game_dir = self.main.config.version_game_path(version_id)
        self._crash_args = {
            "crash_mode": True,
            "exit_code": exit_code,
            "runtime_seconds": runtime_seconds,
            "crash_count": int(crash_count or 0),
        }
        self._crash_context = (game_version, loader, version_id)
        self.main.toast("游戏异常退出，正在分析原因…", "warning")
        worker = ModConflictCheckWorker(
            mods_dir,
            loader,
            self,
            game_dir=game_dir,
            log_dir=LOG_DIR,
        )
        self._crash_health_worker = worker
        worker.finished.connect(self._on_crash_health_checked)
        worker.start()

    def _on_crash_health_checked(
        self,
        issues,
        descriptors,
        error: str,
        log_issues=None,
        missing=None,
        logs_checked=None,
    ) -> None:
        self._crash_health_worker = None
        if error:
            self.main.toast(f"崩溃分析失败：{error}", "error")
            return
        issues = list(issues or []) + list(log_issues or [])
        game_version, loader, version_id = self._crash_context
        mods_dir = self.main.config.mods_path(version_id)
        # 有确定结论的问题直接自动处理，不再等用户点“一键修复”：
        # 对应文件移入修复备份，可随时还原。长时间游玩后的偶发崩溃
        # 只在连续崩溃时才动 Mod，避免误伤。
        runtime = float(self._crash_args.get("runtime_seconds") or 0)
        crash_count = int(self._crash_args.get("crash_count") or 0)
        if (
            runtime < game_guard.STABLE_RUN_SECONDS
            or crash_count >= game_guard.SAFE_MODE_THRESHOLD
        ):
            auto_result = game_guard.auto_repair(mods_dir, descriptors, loader)
            if auto_result.changed:
                moved = set(auto_result.files)
                descriptors = [
                    item
                    for item in descriptors
                    if getattr(item, "path", None) is not None
                    and Path(item.path).exists()
                ]
                issues = [
                    item
                    for item in issues
                    if str(getattr(item, "filename", "")) not in moved
                ]
                if version_id == (self.main.selected_version or ""):
                    self.refresh_mods()
                self.main.toast(auto_result.summary(), "success")
            elif auto_result.error:
                self.main.log(f"崩溃自动修复未执行：{auto_result.error}")
        dialog_args = dict(self._crash_args)
        dialog_args.pop("crash_count", None)
        dialog = ModHealthDialog(
            self.main,
            issues,
            descriptors,
            mods_dir=self.main.config.mods_path(version_id),
            game_version=game_version,
            loader=loader,
            version_id=version_id,
            log_missing=missing,
            logs_checked=logs_checked,
            **dialog_args,
        )
        dialog.exec()
        if (
            dialog.repair_backup is not None
            or dialog.dependency_fixes
            or dialog.ai_applied
        ):
            if version_id == (self.main.selected_version or ""):
                self.refresh_mods()
                self._check_health(auto=True)
            self.main.toast("崩溃修复已处理，建议再启动一次确认", "success")

    def _show_health(self) -> None:
        if self._health_worker is not None:
            self._health_auto = False
            self.main.toast("正在检查 Mod 环境，稍等一下", "info")
            return
        if self._health_issues or self._health_missing or not self._mods:
            self._open_health_dialog()
            return
        self._check_health(auto=False)

    def _refresh_repair_banner(self) -> None:
        backup = latest_repair(self._mods_dir())
        self._repair_backup = backup
        self.repair_banner.setVisible(backup is not None)
        if backup is None:
            return
        count = len(backup.files)
        messages = {
            "pending": f"修复备份里有 {count} 个文件。启动一次游戏，确认正常后再删除备份。",
            "launched": f"修复备份正在等待游戏验证（{count} 个文件）。游戏正常退出后即可删除。",
            "verified": f"游戏已正常运行，修复备份里的 {count} 个文件可以删除了。",
            "failed": f"上次启动异常退出，建议先还原这 {count} 个文件再排查。",
            "partial": f"有 {count} 个备份文件未能全部还原，请检查同名文件后再处理。",
        }
        self.repair_label.setText(
            messages.get(backup.state, f"修复备份中有 {count} 个文件。")
        )
        can_delete = backup.state == "verified"
        self.repair_delete_btn.setEnabled(can_delete)
        self.repair_delete_btn.setToolTip(
            "删除后备份会移入回收站"
            if can_delete
            else "先启动一次游戏并正常退出，确认没有问题后才能删除备份"
        )

    def _restore_repair(self) -> None:
        backup = self._repair_backup or latest_repair(self._mods_dir())
        if backup is None:
            return
        details = "\n".join(f"· {item.name}" for item in backup.files[:10])
        if len(backup.files) > 10:
            details += f"\n…另有 {len(backup.files) - 10} 个文件"
        confirm = ConfirmDialog(
            self,
            "还原修复备份",
            f"将把 {len(backup.files)} 个文件移回 mods 文件夹。"
            "如果目标位置已有同名文件，会保留现有文件，不会覆盖。",
            primary_text="还原",
            icon_name="warning",
            details=details,
        )
        if not confirm.exec():
            return
        restored, conflicts = restore_repair(backup)
        self.refresh_mods()
        self._mark_preset_custom()
        self._check_health(auto=True)
        if conflicts:
            self.main.toast(
                f"已还原 {len(restored)} 个文件，{len(conflicts)} 个同名文件未覆盖",
                "error",
            )
        else:
            self.main.toast(f"已还原 {len(restored)} 个文件", "success")

    def _delete_repair(self) -> None:
        backup = self._repair_backup or latest_repair(self._mods_dir())
        if backup is None:
            return
        if backup.state != "verified":
            self.main.toast("请先启动一次游戏，确认正常后再删除备份", "info")
            return
        confirm = ConfirmDialog(
            self,
            "删除修复备份",
            f"游戏已经正常运行过，确认删除这份包含 {len(backup.files)} 个文件的"
            "备份吗？备份会被移入系统回收站。",
            primary_text="移入回收站",
            icon_name="warning",
        )
        if not confirm.exec():
            return
        try:
            delete_repair_backup(backup)
        except (RepairError, OSError) as exc:
            self.main.toast(f"删除备份失败：{exc}", "error")
            return
        self.refresh_mods()
        self.main.toast("修复备份已移入回收站", "success")

    def _delete_mod(self, mod: ModInfo) -> None:
        if self._delete_worker is not None:
            self.main.toast("已有删除任务正在进行", "info")
            return
        if (
            self.main.game_running
            and self.main._running_version == self.main.selected_version
        ):
            self.main.toast("游戏正在运行，请先关闭游戏再删除 Mod", "error")
            return
        dialog = ConfirmDialog(
            self,
            "删除 Mod",
            f"确定删除 {mod.name} 吗？文件会移入系统回收站，可在回收站恢复。",
            primary_text="移入回收站",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["red"],
            details=f"文件：{mod.filename}\n位置：{mod.path.parent}",
        )
        if not dialog.exec():
            return
        self.main.set_status(f"正在删除 {mod.filename}…", "busy")
        worker = DeleteWorker(mod.path, self)
        self._delete_worker = worker
        worker.finished.connect(
            lambda ok, message, m=mod: self._on_mod_deleted(m, ok, message)
        )
        worker.start()

    def _on_mod_deleted(self, mod: ModInfo, success: bool, message: str) -> None:
        self._delete_worker = None
        if not success:
            self.main.set_status(f"删除失败：{message}", "error")
            self.main.toast(f"删除失败：{message}", "error")
            return
        self.main.set_status(f"已删除 {mod.filename}", "success")
        self.main.toast(f"{mod.name} 已移入回收站", "success")
        forget_mod_meta(mod.path.parent, mod.filename)
        self._updates.pop(mod.filename, None)
        self.refresh_mods()
        self._mark_preset_custom()
        self._check_health(auto=True)

    def _toggle_mod(self, mod: ModInfo, enabled: bool) -> None:
        if enabled == mod.enabled:
            return
        try:
            new_path = toggle_mod(mod)
        except Exception as exc:
            self.main.toast(f"修改失败：{exc}", "error")
            self.refresh_mods()
            return
        action = "已启用" if new_path.name.endswith(".jar") else "已禁用"
        self.main.toast(f"{action} {mod.name}", "success")
        self._updates.clear()
        self.refresh_mods()
        self._mark_preset_custom()
        self._check_health(auto=True)

    def open_folder(self) -> None:
        mods_dir = self._mods_dir()
        try:
            mods_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.main.toast(f"无法创建 mods 文件夹：{exc}", "error")
            return
        self.main.open_path(mods_dir)

    def add_mods(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要导入的本地内容",
            str(self._mods_dir()),
            (
                "Mod / 材质 / 光影 (*.jar *.litemod *.zip "
                "*.jar.disabled *.litemod.disabled);;所有文件 (*)"
            ),
        )
        if not files:
            return
        self.main.open_local_import([Path(item) for item in files])

    def on_show(self) -> None:
        self._update_version_label()
        self._reload_presets()
        self._sync_clipboard_button()
        self.refresh_mods()  # 版本或隔离设置可能在其他页面变化
        self._check_health(auto=True)
