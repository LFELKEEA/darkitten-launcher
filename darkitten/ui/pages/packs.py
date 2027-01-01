from __future__ import annotations

import time
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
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

from ...resourcepacks import ResourcePack, list_resource_packs, toggle_resource_pack
from ...workers import DeleteWorker, ResourcePackImportWorker
from .. import icons
from ..dialogs import ConfirmDialog
from ..widgets import (
    Card,
    ChibiCompanion,
    SegmentedControl,
    Switch,
    badge,
    colors,
    icon_button,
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


@lru_cache(maxsize=128)
def _icon_pixmap(data: bytes, size: int = 40, radius: int = 9) -> QPixmap:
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


class PackRow(QFrame):
    toggled = Signal(object, bool)
    delete_requested = Signal(object)
    reveal_requested = Signal(object)

    def __init__(self, pack: ResourcePack, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.pack = pack
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(82)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(13, 7, 13, 7)
        layout.setSpacing(11)

        icon_box = QLabel()
        icon_box.setFixedSize(40, 40)
        icon_box.setAlignment(Qt.AlignCenter)
        pixmap = _icon_pixmap(pack.icon_bytes or b"", 40, 9)
        if pack.icon_bytes and not pixmap.isNull():
            icon_box.setPixmap(pixmap)
            icon_box.setStyleSheet("background: transparent;")
        else:
            icon_box.setPixmap(icons.pixmap("image", colors()["orange"], 22))
            icon_box.setStyleSheet(
                f"background: {colors()['orange_soft']}; border-radius: 9px;"
            )
        self.icon_box = icon_box

        info = QVBoxLayout()
        info.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(6)
        name = QLabel(pack.name)
        name.setStyleSheet("font-weight: 700; font-size: 12px;")
        name.setToolTip(pack.name)
        top.addWidget(name)
        if pack.format_text:
            top.addWidget(badge(pack.format_text, "blue"))
        top.addWidget(badge("文件夹" if pack.is_dir else "ZIP", "gray"))
        if not pack.enabled:
            top.addWidget(badge("已禁用", "gray"))
        if pack.error:
            top.addWidget(badge("无法识别", "red"))
        top.addStretch(1)
        info.addLayout(top)

        intro = _ElidedLabel(pack.description or "没有填写介绍")
        intro.setObjectName("Tiny")
        intro.setToolTip(pack.description or "pack.mcmeta 里没有 description")
        self.intro_label = intro
        info.addWidget(intro)

        meta_text = f"{pack.filename} · {pack.size_text}"
        if pack.error:
            meta_text += f" · {pack.error}"
        meta = _ElidedLabel(meta_text)
        meta.setObjectName("Tiny")
        meta.setToolTip(meta_text)
        info.addWidget(meta)

        reveal_btn = icon_button(
            "folder", "打开材质包所在文件夹", colors()["text2"], 30, 15
        )
        reveal_btn.clicked.connect(
            lambda _=False: self.reveal_requested.emit(self.pack)
        )

        switch = Switch()
        switch.setChecked(pack.enabled)
        switch.setToolTip("启用或禁用此材质包（下次启动游戏生效）")
        switch.toggled.connect(
            lambda checked: self.toggled.emit(self.pack, checked)
        )

        delete_btn = icon_button(
            "trash", "删除此材质包", colors()["muted"], 30, 15
        )
        delete_btn.clicked.connect(
            lambda _=False: self.delete_requested.emit(self.pack)
        )

        layout.addWidget(icon_box)
        layout.addLayout(info, 1)
        layout.addWidget(reveal_btn)
        layout.addWidget(switch)
        layout.addWidget(delete_btn)
        transparent_children(self)
        reveal_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        switch.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        delete_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)


class PacksPage(QWidget):
    def __init__(
        self,
        main,
        parent: QWidget | None = None,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self.main = main
        # compact 供 Mod 页的材质包弹窗复用：去掉大标题和猫猫插画，
        # 只留工具栏和列表，避免同一个界面在弹窗里再摆一遍页头。
        self.compact = bool(compact)
        self._packs: list[ResourcePack] = []
        self._filter = "all"
        self._signature = None
        self._import_worker: ResourcePackImportWorker | None = None
        self._delete_worker: DeleteWorker | None = None
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self.refresh_packs)
        self._build()
        self.main.versions_changed.connect(self._update_version_label)
        self.main.selection_changed.connect(self._on_selection_changed)

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        if self.compact:
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(10)
        else:
            outer.setContentsMargins(22, 18, 22, 18)
            outer.setSpacing(14)

        self.version_label = badge("未选择版本", "blue")
        if not self.compact:
            header = QHBoxLayout()
            titles = QVBoxLayout()
            titles.setSpacing(2)
            title = QLabel("猫猫的材质衣橱")
            title.setObjectName("PageTitle")
            self.sub = QLabel("")
            self.sub.setObjectName("Muted")
            self.sub.setWordWrap(True)
            titles.addWidget(title)
            titles.addWidget(self.sub)
            header.addLayout(titles, 1)
            header.addWidget(ChibiCompanion(60, "packs"), 0, Qt.AlignTop)
            header.addWidget(self.version_label)
            outer.addLayout(header)

        toolbar = Card()
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(15, 10, 15, 10)
        toolbar_layout.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(9)

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索材质包…")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(
            icons.icon("search", colors()["muted"], 15),
            QLineEdit.LeadingPosition,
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

        if self.compact:
            top_row.addWidget(self.version_label)

        self.count_label = QLabel("")
        self.count_label.setObjectName("Tiny")
        top_row.addWidget(self.count_label)

        self.folder_btn = QPushButton("添加文件夹")
        self.folder_btn.setObjectName("Ghost")
        self.folder_btn.setCursor(Qt.PointingHandCursor)
        self.folder_btn.setIcon(icons.icon("folder", colors()["text2"], 14))
        self.folder_btn.setToolTip("把一个已经解开的材质包文件夹放进 resourcepacks")
        self.folder_btn.clicked.connect(self._import_folder)
        top_row.addWidget(self.folder_btn)

        self.open_btn = QPushButton("打开目录")
        self.open_btn.setObjectName("Ghost")
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.setIcon(icons.icon("folder", colors()["text2"], 14))
        self.open_btn.setToolTip("在资源管理器中打开当前版本的 resourcepacks 文件夹")
        self.open_btn.clicked.connect(self._open_folder)
        top_row.addWidget(self.open_btn)

        self.import_btn = QPushButton("导入材质包")
        self.import_btn.setObjectName("Primary")
        self.import_btn.setCursor(Qt.PointingHandCursor)
        self.import_btn.setIcon(icons.icon("plus", "#FFFFFF", 15))
        self.import_btn.setToolTip("选择一个或多个材质包 ZIP")
        self.import_btn.clicked.connect(self._import_zip)
        top_row.addWidget(self.import_btn)
        toolbar_layout.addLayout(top_row)
        outer.addWidget(toolbar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        if self.compact:
            # 弹窗没有页面级高度，滚动区自己撑出一块可用的列表空间。
            self.scroll.setMinimumHeight(340)
        self.holder = QWidget()
        self.list_layout = QVBoxLayout(self.holder)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(5)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.holder)
        outer.addWidget(self.scroll, 1)

        self.empty = Card()
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(24, 24, 24, 24)
        empty_layout.setSpacing(10)
        icon_label = QLabel()
        icon_label.setPixmap(icons.pixmap("image", colors()["muted"], 54))
        icon_label.setAlignment(Qt.AlignCenter)
        self.empty_title = QLabel("衣橱里还没有材质包")
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_title.setStyleSheet("font-size: 16px; font-weight: 700;")
        empty_hint = QLabel(
            "把材质包 ZIP 拖进启动器，或点右上角的「导入材质包」。"
            "启用后下次启动游戏即可在选项里看到。"
        )
        empty_hint.setObjectName("Muted")
        empty_hint.setWordWrap(True)
        empty_hint.setAlignment(Qt.AlignCenter)
        empty_btn = QPushButton("导入第一个材质包")
        empty_btn.setObjectName("Primary")
        empty_btn.setCursor(Qt.PointingHandCursor)
        empty_btn.setIcon(icons.icon("plus", "#FFFFFF", 15))
        empty_btn.clicked.connect(self._import_zip)
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_row.addWidget(empty_btn)
        btn_row.addStretch(1)
        empty_layout.addWidget(icon_label)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(empty_hint)
        empty_layout.addLayout(btn_row)
        outer.addWidget(self.empty, 1)
        self.empty.hide()

        self._update_version_label()

    # ------------------------------------------------------------------
    def _packs_dir(self) -> Path:
        return self.main.config.resourcepacks_path(self.main.selected_version)

    def _update_version_label(self) -> None:
        version = self.main.version_display(self.main.selected_version) or "未选择版本"
        isolated = bool(
            self.main.selected_version and self.main.config.version_isolation
        )
        self.version_label.setText(
            f"当前版本：{version} · {'独立目录' if isolated else '公共目录'}"
        )
        if not self.compact:
            if self.main.config.version_isolation:
                self.sub.setText(
                    "材质包按游戏版本隔离存放在 versions/<版本>/resourcepacks。"
                    "禁用会保留文件，但游戏不会加载；修改在下次启动游戏时生效。"
                )
            else:
                self.sub.setText(
                    "版本隔离已关闭，所有版本共用游戏目录下的 resourcepacks 文件夹。"
                    "修改在下次启动游戏时生效。"
                )
        if not self.main.selected_version:
            self.empty_title.setText("先在首页选择一个游戏版本")
        else:
            self.empty_title.setText(
                f"{version} 的衣橱里还没有材质包"
            )

    def _on_selection_changed(self, _version_id: str = "") -> None:
        self._update_version_label()
        self.refresh_packs(force=True)

    def _on_filter(self, value: str) -> None:
        self._filter = value
        self.refresh_packs()

    def on_show(self) -> None:
        self._update_version_label()
        self.refresh_packs()

    def refresh_theme(self) -> None:
        self.refresh_packs(force=True)

    # ------------------------------------------------------------------
    def refresh_packs(self, force: bool = False) -> None:
        packs_dir = self._packs_dir()
        packs = list_resource_packs(packs_dir)
        self._packs = packs
        query = self.search.text().strip().lower()
        visible = []
        for pack in packs:
            if self._filter == "enabled" and not pack.enabled:
                continue
            if self._filter == "disabled" and pack.enabled:
                continue
            if query and (
                query not in pack.name.lower()
                and query not in pack.filename.lower()
                and query not in pack.description.lower()
            ):
                continue
            visible.append(pack)
        self.count_label.setText(f"{len(visible)} / {len(packs)}")
        signature = (
            int(getattr(self.main, "_theme_revision", 0)),
            str(packs_dir),
            self._filter,
            query,
            tuple(
                (
                    pack.filename,
                    pack.enabled,
                    pack.name,
                    pack.description,
                    pack.pack_format,
                    pack.size_bytes,
                    bool(pack.icon_bytes),
                    pack.error,
                )
                for pack in packs
            ),
        )
        if not force and signature == self._signature:
            return
        self._signature = signature

        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

        if not packs:
            self.holder.setMinimumHeight(0)
            self.scroll.hide()
            self.empty.show()
            return
        self.empty.hide()
        self.scroll.show()

        if not visible:
            self.holder.setMinimumHeight(0)
            hint = QLabel("没有匹配的材质包")
            hint.setObjectName("Muted")
            hint.setAlignment(Qt.AlignCenter)
            self.list_layout.insertWidget(0, hint)
            return

        spacing = self.list_layout.spacing()
        self.holder.setMinimumHeight(
            len(visible) * 82 + max(0, len(visible) - 1) * spacing
        )

        batch_budget = 0.012
        # 每次刷新递增代次；旧的 singleShot 批次发现代次变了就停手，
        # 否则搜索或切换后旧批次还会往新列表里插上一轮的条目。
        generation = getattr(self, "_build_generation", 0) + 1
        self._build_generation = generation

        def build_batch(start: int) -> None:
            if getattr(self, "_build_generation", 0) != generation:
                return
            begin = time.perf_counter()
            index = start
            while index < len(visible):
                pack = visible[index]
                row = PackRow(pack)
                row.toggled.connect(self._toggle_pack)
                row.delete_requested.connect(self._delete_pack)
                row.reveal_requested.connect(self._reveal_pack)
                self.list_layout.insertWidget(
                    self.list_layout.count() - 1, row
                )
                index += 1
                if time.perf_counter() - begin >= batch_budget:
                    break
            if index < len(visible):
                QTimer.singleShot(0, lambda: build_batch(index))

        build_batch(0)

    # ------------------------------------------------------------------
    def _toggle_pack(self, pack: ResourcePack, checked: bool) -> None:
        try:
            toggle_resource_pack(pack)
        except Exception as exc:
            self.main.toast(f"切换失败：{exc}", "error")
            self.refresh_packs(force=True)
            return
        self.main.toast(
            f"{pack.name} 已{'启用' if checked else '禁用'}", "success"
        )
        self.refresh_packs(force=True)

    def _delete_pack(self, pack: ResourcePack) -> None:
        if self._delete_worker is not None:
            self.main.toast("已有删除任务正在进行", "info")
            return
        if (
            self.main.game_running
            and self.main._running_version == self.main.selected_version
        ):
            self.main.toast("游戏正在运行，请先关闭游戏再删除材质包", "error")
            return
        dialog = ConfirmDialog(
            self,
            "删除材质包",
            f"确定删除 {pack.name} 吗？文件会移入系统回收站，可在回收站恢复。",
            primary_text="移入回收站",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["red"],
            details=f"文件：{pack.filename}\n位置：{pack.path.parent}",
        )
        if not dialog.exec():
            return
        self.main.set_status(f"正在删除 {pack.filename}…", "busy")
        worker = DeleteWorker(pack.path, self)
        self._delete_worker = worker
        worker.finished.connect(
            lambda ok, message, p=pack: self._on_pack_deleted(p, ok, message)
        )
        worker.start()

    def _on_pack_deleted(
        self, pack: ResourcePack, success: bool, message: str
    ) -> None:
        self._delete_worker = None
        if not success:
            self.main.set_status(f"删除失败：{message}", "error")
            self.main.toast(f"删除失败：{message}", "error")
            return
        self.main.set_status(f"已删除 {pack.filename}", "success")
        self.main.toast(f"{pack.name} 已移入回收站", "success")
        self.refresh_packs(force=True)

    def _reveal_pack(self, pack: ResourcePack) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(pack.path.parent)))

    def _open_folder(self) -> None:
        path = self._packs_dir()
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # ------------------------------------------------------------------
    def _check_version(self) -> bool:
        if not self.main.selected_version:
            self.main.toast("先在首页选择一个游戏版本，猫猫才知道材质包放哪", "error")
            return False
        return True

    def _import_zip(self) -> None:
        if not self._check_version():
            return
        files, _selected = QFileDialog.getOpenFileNames(
            self,
            "选择材质包",
            str(self._packs_dir()),
            "材质包 (*.zip);;所有文件 (*.*)",
        )
        if files:
            self._start_import([Path(item) for item in files])

    def _import_folder(self) -> None:
        if not self._check_version():
            return
        folder = QFileDialog.getExistingDirectory(
            self, "选择材质包文件夹", str(self._packs_dir())
        )
        if folder:
            self._start_import([Path(folder)])

    def _start_import(self, sources: list[Path]) -> None:
        if self._import_worker is not None:
            self.main.toast("已有导入任务正在进行", "info")
            return
        dest = self._packs_dir()
        self.import_btn.setEnabled(False)
        self.folder_btn.setEnabled(False)
        self.main.set_status("正在导入材质包…", "busy")
        worker = ResourcePackImportWorker(sources, dest, self)
        self._import_worker = worker
        worker.progress.connect(
            lambda value: self.main.set_status(
                f"正在导入材质包… {max(0, min(100, int(value)))}%", "busy"
            )
        )
        worker.finished.connect(self._on_import_finished)
        worker.start()

    def _on_import_finished(
        self, success: bool, message: str, payload
    ) -> None:
        self._import_worker = None
        self.import_btn.setEnabled(True)
        self.folder_btn.setEnabled(True)
        errors = []
        if isinstance(payload, dict):
            errors = list(payload.get("errors") or [])
        if success:
            self.main.set_status(message, "success")
            self.main.toast(message, "success")
            if errors:
                self.main.toast(errors[0], "info")
        else:
            self.main.set_status(f"导入失败：{message}", "error")
            self.main.toast(f"导入失败：{message}", "error")
        self.refresh_packs(force=True)
