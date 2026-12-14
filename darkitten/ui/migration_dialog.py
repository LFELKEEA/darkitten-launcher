from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from ..java import pick_java
from ..loaders import LOADER_NAMES, cached_loader_versions, prefetch_loader_versions
from ..mc_versions import release_versions
from ..migration import (
    CATEGORY_NAMES,
    DEFAULT_CATEGORIES,
)
from ..servers import required_java_major
from ..versions import base_version, resolve_version
from ..workers import LoaderVersionsWorker, MigrationPlanWorker, MigrationWorker
from .dialogs import StyledDialog
from .widgets import Card, SegmentedControl

CATEGORY_ORDER = (
    "saves",
    "config",
    "mods",
    "resourcepacks",
    "shaderpacks",
    "options",
)

CATEGORY_HINTS = {
    "saves": "存档",
    "config": "配置",
    "mods": "模组",
    "resourcepacks": "资源包",
    "shaderpacks": "光影",
    "options": "选项 / 服务器列表",
}


class MigrationDialog(StyledDialog):
    """把存档、配置和 Mod 迁移到另一个版本，或修改目标的 MC 版本与加载器。"""

    def __init__(self, main, source_id: str = "") -> None:
        super().__init__(
            main, "迁移游戏版本", "package", width=720, scrollable=True
        )
        self.main = main
        self._busy = False
        self._background = False
        self._closing = False
        self._finished_ok = False
        self._finished_target = ""
        self._versions_worker: LoaderVersionsWorker | None = None
        self._versions_key = ""
        self._worker: MigrationWorker | None = None
        self._plan = None
        self._loader_error = ""
        self._summaries = {
            v.id: v for v in main.versions
        }
        # 迁移预览要遍历整个版本目录，放在 UI 线程会卡住窗口。这里用
        # 120ms 防抖 + 后台线程扫描，连续切换目标或勾选分类时只算最后一次。
        self._plan_token = 0
        self._plan_pending = False
        self._plan_worker: MigrationPlanWorker | None = None
        self._plan_context: dict[str, str] = {}
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self._request_plan)

        intro = QLabel(
            "把源版本的存档、配置、资源包和 Mod 迁移到目标版本。"
            "迁移到另一个已安装版本时源版本保持不动；「修改版本 / 加载器」"
            "可以直接换 MC 版本或切换加载器（也可以退回原版）。切换加载器"
            "会原地替换当前实例的加载器，不会另外新建游戏版本；目标 MC "
            "不存在时会先自动安装。Mod 会按新的加载器与 MC 版本自动匹配，"
            "OptiFine 不做处理。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        self.mode_tabs = SegmentedControl()
        self.mode_tabs.add_item("迁移到已有版本", "existing")
        self.mode_tabs.add_item("修改版本 / 加载器", "loader")
        self.body.addWidget(self.mode_tabs)

        self.body.addWidget(self._build_form())
        self.body.addWidget(self._build_categories())
        self.body.addWidget(self._build_options())

        self.preview_box = QFrame()
        self.preview_box.setObjectName("SoftCard")
        self.preview_box.setAttribute(Qt.WA_StyledBackground, True)
        preview_layout = QVBoxLayout(self.preview_box)
        preview_layout.setContentsMargins(12, 9, 12, 9)
        preview_layout.setSpacing(3)
        self.preview = QLabel("选择源版本后显示迁移内容。")
        self.preview.setObjectName("Tiny")
        self.preview.setWordWrap(True)
        # 预览要等后台扫描完才有内容，先按三行预留高度。否则弹窗先按一行
        # 文字撑开，结果回来后又长高，看起来像界面自己变了。
        self.preview.setMinimumHeight(
            self.preview.fontMetrics().lineSpacing() * 3
        )
        preview_layout.addWidget(self.preview)
        self.body.addWidget(self.preview_box)

        self.progress_box = QWidget()
        progress_layout = QVBoxLayout(self.progress_box)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(5)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.progress_text = QLabel("")
        self.progress_text.setObjectName("Tiny")
        progress_layout.addWidget(self.progress)
        progress_layout.addWidget(self.progress_text)
        self.progress_box.setVisible(False)
        self.body.addWidget(self.progress_box)

        self.log = QPlainTextEdit()
        self.log.setObjectName("SoftLog")
        self.log.setReadOnly(True)
        self.log.setFixedHeight(128)
        self.log.setMaximumBlockCount(1200)
        self.log.setPlaceholderText("迁移日志会显示在这里")
        self.log.setVisible(False)
        self.body.addWidget(self.log)

        note = QLabel(
            "Mod 会先通过 Modrinth 的 SHA-1 记录匹配目标加载器/MC 版本，"
            "匹配成功后换成目标版本对应的 jar；匹配失败时按下方选项保留原文件或跳过。"
        )
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        self.body.addWidget(note)

        self.close_btn = self.add_button("关闭", "Secondary", self.reject)
        self.background_btn = self.add_button(
            "后台运行", "Secondary", self._send_to_background
        )
        self.background_btn.setToolTip(
            "隐藏迁移窗口，让迁移在后台继续；完成后会通知你"
        )
        self.background_btn.setVisible(False)
        self.start_btn = self.add_button("开始迁移", "Primary", self._start_or_finish)
        self.start_btn.setMinimumWidth(110)

        self._populate_sources(source_id)
        self._mode_changed(self.mode_tabs.current())
        self.mode_tabs.changed.connect(self._mode_changed)
        self.source_combo.currentIndexChanged.connect(lambda _: self._source_changed())
        self.target_combo.currentIndexChanged.connect(lambda _: self._refresh_preview())
        self.target_mc_combo.currentIndexChanged.connect(
            lambda _: self._target_mc_changed()
        )
        self.loader_tabs.changed.connect(lambda _: self._loader_kind_changed())
        self.loader_version_combo.currentIndexChanged.connect(
            lambda _: self._loader_version_changed()
        )
        for box in self.category_boxes.values():
            box.toggled.connect(lambda _: self._refresh_preview())
        main.java_installs_changed.connect(lambda _: self._update_info())
        main.ensure_java_detected()
        self._refresh_preview()
        self._update_action()
        # 打开时就把源版本加载器的版本列表取回来，切到“修改版本 / 加载器”
        # 时通常已经命中缓存，不用再等镜像。
        source_kind = self._source_loader_kind()
        if source_kind:
            prefetch_loader_versions(source_kind, self._source_mc())
        self.refresh_layout()

    # ------------------------------------------------------------------
    def _build_form(self) -> QWidget:
        form = QFrame()
        form.setObjectName("SoftCard")
        form.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(form)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(9)

        source_row = QHBoxLayout()
        source_row.setSpacing(10)
        source_label = QLabel("源版本")
        source_label.setFixedWidth(70)
        source_label.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.source_combo = QComboBox()
        self.source_combo.setMinimumWidth(380)
        source_row.addWidget(source_label)
        source_row.addWidget(self.source_combo, 1)
        layout.addLayout(source_row)

        self.existing_box = QWidget()
        existing = QVBoxLayout(self.existing_box)
        existing.setContentsMargins(0, 0, 0, 0)
        existing.setSpacing(9)
        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        target_label = QLabel("目标版本")
        target_label.setFixedWidth(70)
        target_label.setStyleSheet("font-weight: 700; font-size: 12px;")
        self.target_combo = QComboBox()
        self.target_combo.setMinimumWidth(380)
        target_row.addWidget(target_label)
        target_row.addWidget(self.target_combo, 1)
        existing.addLayout(target_row)
        self.existing_hint = QLabel("")
        self.existing_hint.setObjectName("Tiny")
        self.existing_hint.setWordWrap(True)
        existing.addWidget(self.existing_hint)
        layout.addWidget(self.existing_box)

        self.loader_box = QWidget()
        loader = QVBoxLayout(self.loader_box)
        loader.setContentsMargins(0, 0, 0, 0)
        loader.setSpacing(9)

        def bold_label(text: str) -> QLabel:
            label = QLabel(text)
            label.setFixedWidth(70)
            label.setStyleSheet("font-weight: 700; font-size: 12px;")
            return label

        mc_row = QHBoxLayout()
        mc_row.setSpacing(10)
        self.target_mc_combo = QComboBox()
        self.target_mc_combo.setMinimumWidth(380)
        mc_row.addWidget(bold_label("Minecraft"))
        mc_row.addWidget(self.target_mc_combo, 1)
        loader.addLayout(mc_row)

        kind_row = QHBoxLayout()
        kind_row.setSpacing(10)
        self.loader_tabs = SegmentedControl()
        self.loader_tabs.add_item("原版", "")
        self.loader_tabs.add_item("Fabric", "fabric")
        self.loader_tabs.add_item("NeoForge", "neoforge")
        self.loader_tabs.add_item("Forge", "forge")
        kind_row.addWidget(bold_label("加载器"))
        kind_row.addWidget(self.loader_tabs)
        kind_row.addStretch(1)
        loader.addLayout(kind_row)

        self.loader_version_box = QWidget()
        version_row = QHBoxLayout(self.loader_version_box)
        version_row.setContentsMargins(0, 0, 0, 0)
        version_row.setSpacing(10)
        self.loader_version_combo = QComboBox()
        self.loader_version_combo.setMinimumWidth(380)
        version_row.addWidget(bold_label("加载器版本"))
        version_row.addWidget(self.loader_version_combo, 1)
        loader.addWidget(self.loader_version_box)

        self.loader_info = QLabel("")
        self.loader_info.setObjectName("Tiny")
        self.loader_info.setWordWrap(True)
        loader.addWidget(self.loader_info)

        self.compare_box = QFrame()
        self.compare_box.setObjectName("SoftCard")
        self.compare_box.setAttribute(Qt.WA_StyledBackground, True)
        compare = QGridLayout(self.compare_box)
        compare.setContentsMargins(12, 9, 12, 9)
        compare.setHorizontalSpacing(14)
        compare.setVerticalSpacing(3)
        for column, text in ((1, "当前"), (3, "修改后")):
            header = QLabel(text)
            header.setObjectName("Tiny")
            header.setStyleSheet("font-weight: 700;")
            compare.addWidget(header, 0, column)
        compare.addWidget(QLabel("→"), 0, 2)
        compare.addWidget(bold_label("Minecraft"), 1, 0)
        self.compare_mc_from = QLabel("—")
        self.compare_mc_to = QLabel("—")
        compare.addWidget(self.compare_mc_from, 1, 1)
        compare.addWidget(QLabel("→"), 1, 2)
        compare.addWidget(self.compare_mc_to, 1, 3)
        compare.addWidget(bold_label("加载器"), 2, 0)
        self.compare_loader_from = QLabel("—")
        self.compare_loader_to = QLabel("—")
        compare.addWidget(self.compare_loader_from, 2, 1)
        compare.addWidget(QLabel("→"), 2, 2)
        compare.addWidget(self.compare_loader_to, 2, 3)
        compare.addWidget(bold_label("OptiFine"), 3, 0)
        optifine = QLabel("不处理（保持原样）")
        optifine.setObjectName("Tiny")
        compare.addWidget(optifine, 3, 1, 1, 3)
        loader.addWidget(self.compare_box)
        layout.addWidget(self.loader_box)

        self.empty_label = QLabel("")
        self.empty_label.setObjectName("Muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label)
        return form

    def _build_categories(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(7)
        title = QLabel("要迁移的内容")
        title.setObjectName("H2")
        layout.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        self.category_boxes: dict[str, QCheckBox] = {}
        for index, key in enumerate(CATEGORY_ORDER):
            box = QCheckBox(CATEGORY_HINTS[key])
            box.setChecked(key in DEFAULT_CATEGORIES)
            self.category_boxes[key] = box
            grid.addWidget(box, index // 3, index % 3)
        layout.addLayout(grid)
        tip = QLabel("“选项”包含 options.txt、optionsof.txt 和 servers.dat。")
        tip.setObjectName("Tiny")
        layout.addWidget(tip)
        return card

    def _build_options(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 11, 14, 11)
        layout.setSpacing(5)
        self.match_mods_box = QCheckBox("通过 Modrinth 匹配目标加载器/MC 版本的 Mod")
        self.match_mods_box.setChecked(True)
        self.copy_unmatched_box = QCheckBox("匹配失败时保留原 Mod 文件（可能不兼容）")
        self.copy_unmatched_box.setChecked(True)
        self.overwrite_box = QCheckBox("覆盖目标版本中的同名文件")
        self.overwrite_box.setChecked(False)
        layout.addWidget(self.match_mods_box)
        layout.addWidget(self.copy_unmatched_box)
        layout.addWidget(self.overwrite_box)
        self.match_mods_box.toggled.connect(self._update_option_state)
        return card

    # ------------------------------------------------------------------
    def _populate_sources(self, preferred: str) -> None:
        self.source_combo.blockSignals(True)
        for summary in self.main.game_version_summaries():
            if summary.error:
                continue
            self.source_combo.addItem(self.main.version_label(summary), summary.id)
        if not self.source_combo.count():
            self.source_combo.addItem("没有可迁移的版本", "")
        index = self.source_combo.findData(preferred)
        if index < 0:
            index = self.source_combo.findData(self.main.selected_version)
        if index < 0:
            index = 0
        self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)
        self._populate_targets()
        self._reset_change_defaults(reload=False)
        if not self.main.game_version_summaries():
            self.empty_label.setText(
                "还没有安装版本。先到“下载”页面安装游戏，再回来迁移。"
            )
            self.empty_label.setVisible(True)
            self.start_btn.setEnabled(False)

    def _populate_targets(self) -> None:
        source = self.source_combo.currentData()
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        candidates = [
            v
            for v in self.main.game_version_summaries()
            if not v.error and v.id != source
        ]
        for summary in candidates:
            label = self.main.version_label(summary)
            if summary.id == self.main.selected_version:
                label += " · 当前选中"
            self.target_combo.addItem(label, summary.id)
        if not candidates:
            self.target_combo.addItem("没有其他已安装版本", "")
        self.target_combo.blockSignals(False)
        self.existing_hint.setText(
            "目标版本必须已经安装。若想改 MC 版本或切换加载器，"
            "请切换到“修改版本 / 加载器”。"
        )
        if not candidates:
            self.existing_hint.setText(
                "至少需要两个已安装版本才能迁移到已有版本；"
                "也可以切换到“修改版本 / 加载器”，直接改 MC 版本或加载器。"
            )

    def _source_changed(self) -> None:
        self._populate_targets()
        self._reset_change_defaults()
        self._refresh_preview()
        self._apply_layout_change()

    def _mode_changed(self, mode: str) -> None:
        loader_mode = mode == "loader"
        self.existing_box.setVisible(not loader_mode)
        self.loader_box.setVisible(loader_mode)
        self.start_btn.setText("开始修改" if loader_mode else "开始迁移")
        if loader_mode:
            self._sync_loader_kind()
            self._reload_loader_versions()
        self._refresh_preview()
        self._update_info()
        self._update_action()
        self._apply_layout_change()

    def _apply_layout_change(self) -> None:
        """整页切换后统一重排一次，并把滚动位置拉回顶部。

        切换模式时控件会成批显示/隐藏，逐个刷新会让窗口连续跳好几次；
        这里只在最后统一量一次高度。回到顶部是因为上一页可能把滚动条
        拉到了中间，切过去看到的就是半截内容。
        """
        self.refresh_layout(force=True)
        self.refresh_layout_later()
        if self._body_scroll is not None:
            self._body_scroll.verticalScrollBar().setValue(0)

    # ------------------------------------------------------------------
    def _source_mc(self) -> str:
        source_id = str(self.source_combo.currentData() or "")
        if not source_id:
            return ""
        try:
            resolved = resolve_version(self.main.config.game_path, source_id)
            return base_version(resolved)
        except Exception:
            return source_id

    def _source_summary(self):
        return self._summaries.get(str(self.source_combo.currentData() or ""))

    def _source_profile(self):
        """源版本实际使用的加载器 profile；原版返回 None。"""
        summary = self._source_summary()
        if summary is None:
            return None
        if summary.is_loader_profile or summary.loader:
            return summary
        try:
            return self.main.loader_profile_for(summary.id)
        except Exception:
            return None

    def _source_loader_kind(self) -> str:
        profile = self._source_profile()
        kind = str(profile.loader or "").strip().lower() if profile else ""
        return kind if kind in LOADER_NAMES else ""

    def _source_loader_text(self) -> str:
        profile = self._source_profile()
        if profile is None or not profile.loader:
            return "无（原版）"
        version = str(profile.loader_version or "")
        return f"{profile.loader} {version}".strip()

    def _target_mc(self) -> str:
        return str(self.target_mc_combo.currentData() or "")

    def _populate_target_mc(self, preferred: str = "") -> None:
        source_mc = self._source_mc()
        values: list[str] = [source_mc] if source_mc else []
        for summary in self.main.versions:
            if summary.error or summary.is_loader_profile:
                continue
            base = str(summary.base_id or "")
            if base and base not in values:
                values.append(base)
        versions = release_versions(extra=values)
        self.target_mc_combo.blockSignals(True)
        self.target_mc_combo.clear()
        for version in versions:
            label = version + (" · 当前" if version == source_mc else "")
            self.target_mc_combo.addItem(label, version)
        target = str(preferred or source_mc)
        index = self.target_mc_combo.findData(target)
        if index < 0:
            index = self.target_mc_combo.findData(source_mc)
        self.target_mc_combo.setCurrentIndex(max(0, index))
        self.target_mc_combo.blockSignals(False)

    def _reset_change_defaults(self, reload: bool = True) -> None:
        self._populate_target_mc(self._source_mc())
        self.loader_tabs.set_value(self._source_loader_kind())
        self._sync_loader_kind()
        if reload:
            self._reload_loader_versions()
        self.refresh_layout()

    def _target_mc_changed(self) -> None:
        self._update_compare()
        self._reload_loader_versions()
        self._update_info()
        self._update_action()
        self._refresh_preview()
        self.refresh_layout()

    def _loader_kind_changed(self) -> None:
        self._sync_loader_kind()
        self._reload_loader_versions()
        self._refresh_preview()
        self.refresh_layout()

    def _loader_version_changed(self) -> None:
        self._update_compare()
        self._update_info()
        self._refresh_preview()
        self.refresh_layout()

    def _sync_loader_kind(self) -> None:
        # 这里只改可见性，重排留给调用方统一做一次，避免连续跳高度。
        vanilla = not self.loader_tabs.current()
        self.loader_version_box.setVisible(not vanilla)
        self._update_compare()
        self._update_info()
        self._update_action()

    def _update_compare(self) -> None:
        source_mc = self._source_mc()
        target_mc = self._target_mc()
        self.compare_mc_from.setText(source_mc or "—")
        self.compare_mc_to.setText(target_mc or "—")
        self.compare_loader_from.setText(self._source_loader_text())
        kind = self.loader_tabs.current()
        if not kind:
            self.compare_loader_to.setText("无（原版）")
            return
        name = LOADER_NAMES.get(kind, kind)
        version = str(self.loader_version_combo.currentData() or "")
        self.compare_loader_to.setText(
            f"{name} {version}".strip() if version else f"{name}（选择版本）"
        )

    def _required_java(self) -> int:
        if self.mode_tabs.current() == "loader":
            target_mc = self._target_mc()
            if target_mc:
                try:
                    return max(8, required_java_major(target_mc))
                except Exception:
                    pass
        summary = self._source_summary()
        return max(8, summary.java_major if summary else 8)

    def _chosen_java(self, required: int | None = None):
        if required is None:
            required = self._required_java()
        java = pick_java(
            self.main.java_installs, required, self.main.config.java_path
        )
        if java and java.major and java.major < required:
            return None, required, java
        return java, required, None

    def _reload_loader_versions(self) -> None:
        if self._busy or self.mode_tabs.current() != "loader":
            return
        kind = self.loader_tabs.current()
        if not kind:
            self._versions_worker = None
            self._versions_key = ""
            self._loader_error = ""
            self.loader_version_combo.blockSignals(True)
            self.loader_version_combo.clear()
            self.loader_version_combo.blockSignals(False)
            self._update_compare()
            self._update_info()
            return
        mc_version = self._target_mc()
        self._loader_error = ""
        if not mc_version:
            self._versions_worker = None
            self._versions_key = ""
            self.loader_version_combo.blockSignals(True)
            self.loader_version_combo.clear()
            self.loader_version_combo.addItem("请先选择 Minecraft 版本", "")
            self.loader_version_combo.blockSignals(False)
            self._loader_error = "请先选择 Minecraft 版本。"
            self._update_info()
            return
        key = f"{kind}|{mc_version}"
        cached = cached_loader_versions(kind, mc_version)
        if cached is not None:
            # 预取或上一次选择已经拿到的列表，直接填进去，不再等网络。
            self._versions_worker = None
            self._versions_key = ""
            self._apply_loader_versions(kind, mc_version, cached, "")
            return
        if key == self._versions_key and self._versions_worker is not None:
            self._update_info()
            return
        self.loader_version_combo.blockSignals(True)
        self.loader_version_combo.clear()
        self.loader_version_combo.blockSignals(False)
        self.loader_version_combo.addItem("正在获取版本列表…", "")
        worker = LoaderVersionsWorker(kind, mc_version, self)
        self._versions_worker = worker
        self._versions_key = key
        worker.ready.connect(
            lambda data, error, w=worker: self._loader_versions_ready(
                w, data, error
            )
        )
        worker.start()
        self._update_info()

    def _loader_versions_ready(self, worker, data, error: str) -> None:
        if worker is not self._versions_worker:
            return
        self._versions_worker = None
        self._versions_key = ""
        self._apply_loader_versions(worker.kind, worker.mc_version, data, error)

    def _apply_loader_versions(
        self, kind: str, mc_version: str, data, error: str
    ) -> None:
        self.loader_version_combo.blockSignals(True)
        self.loader_version_combo.clear()
        if error:
            self._loader_error = (
                f"获取 {LOADER_NAMES.get(kind, '')} 版本失败：{error}"
            )
            self.loader_version_combo.addItem("获取失败", "")
            self.loader_version_combo.blockSignals(False)
            self._update_info()
            self._refresh_preview()
            return
        if not data:
            self._loader_error = (
                f"{LOADER_NAMES.get(kind, '')} 目前没有适配 "
                f"{mc_version} 的版本。"
            )
            self.loader_version_combo.addItem("没有可用版本", "")
            self.loader_version_combo.blockSignals(False)
            self._update_info()
            self._refresh_preview()
            return
        self._loader_error = ""
        first_stable = next(
            (i for i, item in enumerate(data) if item.get("stable")), -1
        )
        for index, item in enumerate(data):
            version = str(item.get("version") or "")
            suffix = ""
            if index == first_stable:
                suffix = "  ·  推荐"
            elif first_stable < 0 and index == 0:
                suffix = "  ·  最新"
            self.loader_version_combo.addItem(version + suffix, version)
        self.loader_version_combo.setCurrentIndex(
            first_stable if first_stable >= 0 else 0
        )
        self.loader_version_combo.blockSignals(False)
        self._update_info()
        self._refresh_preview()

    def _update_info(self) -> None:
        self._update_compare()
        if self.mode_tabs.current() != "loader":
            self._update_action()
            return
        kind = self.loader_tabs.current()
        mc_version = self._target_mc()
        if not kind:
            text = (
                f"将把内容迁移到 MC {mc_version} 原版，并解除该版本上的加载器绑定。"
                if mc_version
                else "请先选择 Minecraft 版本。"
            )
            self.loader_info.setText(text)
            self._update_action()
            return
        if self._loader_error:
            self.loader_info.setText(self._loader_error)
            self._update_action()
            return
        version = str(self.loader_version_combo.currentData() or "")
        parts = []
        if version and mc_version:
            parts.append(
                f"将在 MC {mc_version} 上安装 "
                f"{LOADER_NAMES.get(kind, kind)} {version}，安装完成后自动迁移。"
            )
        if kind in ("forge", "neoforge"):
            java, required, fallback = self._chosen_java(self._required_java())
            if java:
                parts.append(
                    f"将使用 Java {java.major or '?'}（{java.path}）运行安装器。"
                )
            elif fallback:
                parts.append(
                    f"需要 Java {required}+，当前只有 Java "
                    f"{fallback.major or '?'}，请先在设置中指定 Java。"
                )
            else:
                parts.append(
                    f"未检测到 Java，安装 {LOADER_NAMES[kind]} 需要 Java {required}+。"
                )
        self.loader_info.setText("\n".join(parts))
        self._update_action()

    def _selected_categories(self) -> list[str]:
        return [
            key for key in CATEGORY_ORDER
            if key in self.category_boxes and self.category_boxes[key].isChecked()
        ]

    def _cancel_preview_request(self) -> None:
        """取消还没开始的防抖任务，并让在途结果作废。"""
        self._preview_timer.stop()
        self._plan_token += 1
        self._plan_pending = False

    def _refresh_preview(self) -> None:
        if self._busy:
            return
        source_id = str(self.source_combo.currentData() or "")
        if not source_id:
            self._cancel_preview_request()
            self.preview.setText("没有可迁移的源版本。")
            self._update_action()
            return
        categories = self._selected_categories()
        if not categories:
            self._cancel_preview_request()
            self.preview.setText("还没有勾选任何内容。")
            self._plan = None
            self._update_action()
            return
        loader_mode = self.mode_tabs.current() == "loader"
        target_mc = self._target_mc() if loader_mode else ""
        if loader_mode and not target_mc:
            self._cancel_preview_request()
            self.preview.setText("请先选择目标 Minecraft 版本。")
            self._plan = None
            self._update_action()
            return
        # 其它情况统一交给防抖计时器：连续切目标/勾分类时只扫描最后一次，
        # 扫描本身在后台线程里做，UI 线程不会被目录遍历卡住。
        self._preview_timer.start()

    def _request_plan(self) -> None:
        if self._busy:
            return
        source_id = str(self.source_combo.currentData() or "")
        categories = self._selected_categories()
        if not source_id or not categories:
            return
        loader_mode = self.mode_tabs.current() == "loader"
        target_id = "" if loader_mode else str(self.target_combo.currentData() or "")
        target_mc = self._target_mc() if loader_mode else ""
        if loader_mode and not target_mc:
            return
        self._plan_token += 1
        token = self._plan_token
        self._plan_pending = True
        self._plan_context = {
            "loader_mode": "1" if loader_mode else "",
            "target_id": target_id,
            "target_mc": target_mc,
            "loader_kind": self.loader_tabs.current() if loader_mode else "",
            "loader_version": str(self.loader_version_combo.currentData() or "")
            if loader_mode
            else "",
        }
        worker = MigrationPlanWorker(
            token,
            self.main.config.game_path,
            source_id,
            target_id,
            categories,
            isolated=bool(self.main.config.version_isolation),
            content_id=target_mc,
            config=self.main.config,
            parent=self,
        )
        worker.ready.connect(self._on_plan_ready)
        self._plan_worker = worker
        worker.start()
        # 扫描很快时结果会在下一轮事件循环前返回，延迟一点再显示
        # “正在统计”，避免预览文字闪一下又变回去。
        QTimer.singleShot(220, lambda: self._show_plan_pending(token))

    def _show_plan_pending(self, token: int) -> None:
        if token != self._plan_token or not self._plan_pending:
            return
        self.preview.setText("正在统计迁移内容…")

    def _on_plan_ready(self, token: int, plan, error: str) -> None:
        if int(token) != self._plan_token:
            # 参数已经变了，这份结果作废。
            return
        self._plan_pending = False
        if self._plan_worker is not None:
            worker = self._plan_worker
            if worker.token == int(token):
                self._plan_worker = None
                worker.deleteLater()
        if self._busy:
            # 已经点下迁移，预览不再跟着变。
            return
        if error:
            self.preview.setText(error)
            self._plan = None
            self._update_action()
            self.refresh_layout()
            return
        if plan is None:
            return
        self._plan = plan
        self.preview.setText(self._plan_text(plan, self._plan_context))
        self._update_action()
        self.refresh_layout_later()

    def _plan_text(self, plan, context: dict[str, str]) -> str:
        loader_mode = bool(context.get("loader_mode"))
        target_id = context.get("target_id", "")
        counts = "、".join(
            f"{CATEGORY_NAMES.get(key, key)} {count}"
            for key, count in plan.file_counts.items()
            if count
        )
        lines = [
            f"源：{self.main.version_display(plan.source_id)}（MC {plan.source_mc}"
            + (f" · {plan.source_loader}" if plan.source_loader else "")
            + "）"
        ]
        if target_id:
            lines.append(
                f"目标：{self.main.version_display(plan.target_id)}（MC {plan.target_mc}"
                + (f" · {plan.target_loader}" if plan.target_loader else "")
                + "）"
            )
        elif loader_mode:
            kind = context.get("loader_kind", "")
            if kind:
                version = context.get("loader_version", "")
                name = LOADER_NAMES.get(kind, kind)
                action = f"安装 {name}" + (f" {version}" if version else "")
                action += "，并把该版本的加载器切换过去"
            else:
                action = "切换为原版（解除加载器绑定）"
            lines.append(f"目标：MC {plan.target_mc} · {action}")
        lines.append(
            f"共 {plan.total_files} 个文件 · "
            f"{plan.total_bytes / 1024 / 1024:.1f} MB"
            + (f" · {counts}" if counts else " · 没有找到内容")
        )
        if plan.same_dir:
            if loader_mode:
                lines.append(
                    "存档、配置和资源包继续留在原版本目录；"
                    "Mod 会按新加载器与 MC 版本重新匹配并替换。"
                )
            else:
                lines.append("源与目标共用同一个游戏目录，只会重新匹配 Mod，不复制其他内容。")
        elif plan.conflicts:
            lines.append(
                f"目标已有 {plan.conflicts} 个同名文件，默认跳过；"
                "需要替换时勾选“覆盖同名文件”。"
            )
        return "\n".join(lines)

    def _update_option_state(self) -> None:
        self.copy_unmatched_box.setEnabled(
            self.match_mods_box.isChecked() and not self._busy
        )

    def _update_action(self) -> None:
        if self._busy or self._finished_ok:
            return
        enabled = bool(self.source_combo.currentData())
        enabled = enabled and bool(self._selected_categories())
        if self.mode_tabs.current() == "loader":
            enabled = enabled and bool(self._target_mc())
            kind = self.loader_tabs.current()
            if kind:
                enabled = enabled and bool(self.loader_version_combo.currentData())
                if kind in ("forge", "neoforge"):
                    java, _required, _fallback = self._chosen_java(
                        self._required_java()
                    )
                    enabled = enabled and java is not None
        else:
            enabled = enabled and bool(self.target_combo.currentData())
        self.start_btn.setEnabled(enabled)

    # ------------------------------------------------------------------
    def _start_or_finish(self) -> None:
        if self._finished_ok:
            self.accept()
            return
        if self._busy:
            self._cancel()
            return
        if not self._selected_categories():
            self.main.toast("至少勾选一类要迁移的内容", "info")
            return
        source_id = str(self.source_combo.currentData() or "")
        if not source_id:
            self.main.toast("请选择源版本", "info")
            return

        loader_mode = self.mode_tabs.current() == "loader"
        loader_kind = ""
        loader_version = ""
        java_path = ""
        target_id = ""
        target_mc = ""
        if loader_mode:
            target_mc = self._target_mc()
            if not target_mc:
                self.main.toast("请选择目标 Minecraft 版本", "info")
                return
            loader_kind = self.loader_tabs.current()
            if loader_kind:
                loader_version = str(self.loader_version_combo.currentData() or "")
                if not loader_version:
                    self.main.toast("请选择加载器版本", "info")
                    return
                if loader_kind in ("forge", "neoforge"):
                    java, _required, _fallback = self._chosen_java(
                        self._required_java()
                    )
                    if not java:
                        self.main.toast(
                            "未找到满足要求的 Java，请先在设置中指定", "error"
                        )
                        return
                    java_path = java.path
        else:
            target_id = str(self.target_combo.currentData() or "")
            if not target_id:
                self.main.toast("请选择目标版本", "info")
                return

        self._busy = True
        self._finished_ok = False
        # 迁移开始后预览不再需要，先把排队中的扫描取消掉。
        self._cancel_preview_request()
        self._set_busy(True)
        self.progress.setValue(0)
        self.progress_text.setText("准备迁移…")
        self.progress_box.setVisible(True)
        self.log.clear()
        self.log.setVisible(True)
        self.start_btn.setText("取消迁移")
        self.close_btn.setEnabled(False)
        self.refresh_layout()

        worker = MigrationWorker(
            self.main.config.game_path,
            source_id,
            target_id,
            self._selected_categories(),
            match_mods=self.match_mods_box.isChecked(),
            copy_unmatched=self.copy_unmatched_box.isEnabled()
            and self.copy_unmatched_box.isChecked(),
            overwrite=self.overwrite_box.isChecked(),
            isolated=bool(self.main.config.version_isolation),
            loader_kind=loader_kind,
            loader_version=loader_version,
            java_path=java_path,
            source=self.main.config.download_source,
            threads=self.main.config.download_threads,
            config=self.main.config,
            parent=self,
            target_mc=target_mc,
        )
        self._worker = worker
        worker.progress.connect(self._on_progress)
        worker.log_line.connect(self._append_log)
        worker.finished.connect(self._on_finished)
        worker.start()

    def _cancel(self) -> None:
        if self._worker:
            self.progress_text.setText("正在取消…")
            self.start_btn.setEnabled(False)
            self._worker.cancel()

    def _set_busy(self, busy: bool) -> None:
        self.mode_tabs.setEnabled(not busy)
        self.source_combo.setEnabled(not busy and self.source_combo.count() > 0)
        self.target_combo.setEnabled(not busy)
        self.target_mc_combo.setEnabled(not busy)
        self.loader_tabs.setEnabled(not busy)
        self.loader_version_combo.setEnabled(not busy)
        for box in self.category_boxes.values():
            box.setEnabled(not busy)
        self.match_mods_box.setEnabled(not busy)
        self.copy_unmatched_box.setEnabled(
            not busy and self.match_mods_box.isChecked()
        )
        self.overwrite_box.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)
        self.background_btn.setVisible(busy)
        self.start_btn.setText(
            "取消迁移"
            if busy
            else ("开始修改" if self.mode_tabs.current() == "loader" else "开始迁移")
        )
        if not busy and not self._finished_ok:
            self._update_action()
        self.refresh_layout()

    def _on_progress(self, percent: int, message: str) -> None:
        self.progress.setValue(max(0, min(100, percent)))
        self.progress_text.setText(message)

    def _append_log(self, line: str) -> None:
        self.log.appendPlainText(line)
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _on_finished(
        self, success: bool, message: str, version_id: str, bound_id: str = ""
    ) -> None:
        self._busy = False
        self._worker = None
        self._set_busy(False)
        self.close_btn.setEnabled(True)
        self.start_btn.setEnabled(True)
        if success:
            self._finished_ok = True
            self._finished_target = version_id
            self.progress.setValue(100)
            self.progress_text.setText("迁移完成")
            self.start_btn.setText("完成")
            # 加载器模式里真正生效的是被绑定的原版版本，选它才看得到结果。
            select_id = bound_id or version_id
            if select_id:
                self.main.config.last_version = select_id
                self.main.config.save()
                self.main.refresh_versions()
                self.main.select_version(select_id)
            self.main.set_status("版本迁移完成", "success")
            self.main.toast(message or "迁移完成", "success")
            self._append_log("迁移完成：" + message)
            if bound_id and version_id and bound_id != version_id:
                self._append_log(f"{bound_id} 的加载器已切换为 {version_id}")
            elif bound_id:
                self._append_log(f"{bound_id} 已切换为原版")
            self._set_busy(False)
            self.start_btn.setText("完成")
            self.start_btn.setEnabled(True)
        else:
            self.progress_text.setText(message)
            self.start_btn.setText(
                "开始修改" if self.mode_tabs.current() == "loader" else "开始迁移"
            )
            self.main.toast(f"迁移失败：{message}", "error")
            self._append_log("迁移失败：" + message)
            self._update_action()

        if self._closing:
            return
        if self._background:
            self._background = False
            self._notify_background(success, message)
            self.hide()
            if getattr(self.main, "_migration_dialog", None) is self:
                self.main._migration_dialog = None
            QTimer.singleShot(0, self.deleteLater)

    # ------------------------------------------------------------------
    def is_busy(self) -> bool:
        return self._busy

    def reveal(self) -> None:
        """把已转入后台的迁移窗口重新显示出来。"""
        self._background = False
        if self._busy:
            self._set_busy(True)
        self.show()
        self.raise_()
        self.activateWindow()

    def _send_to_background(self) -> None:
        """隐藏窗口但保留 Worker，让迁移继续在后台跑。"""
        if not self._busy or self._background:
            return
        self._background = True
        self.background_btn.setVisible(False)
        self.main.set_status("版本迁移正在后台继续，完成后会通知你", "busy")
        self.main.toast("迁移已转入后台，完成后会通知你", "info")
        self.hide()
        self.done(0)

    def cancel_for_exit(self) -> None:
        """主窗口确认退出时中止迁移，不再发送后台完成通知。"""
        self._closing = True
        self._background = False
        if self._worker is not None:
            self._worker.cancel()

    def _notify_background(self, success: bool, message: str) -> None:
        title = "版本迁移完成" if success else "版本迁移失败"
        text = message or ("迁移完成" if success else "迁移失败")
        tray = getattr(self.main, "_tray", None)
        if tray is not None:
            icon = (
                QSystemTrayIcon.Information
                if success
                else QSystemTrayIcon.Warning
            )
            tray.showMessage(title, text, icon, 5000)
        if success:
            self.main.set_status("版本迁移完成", "success")
        else:
            self.main.set_status(f"迁移失败：{message}", "error")

    def reject(self) -> None:
        if self._busy:
            # 点 X / Esc 不再直接中断迁移，而是转入后台继续。
            self._send_to_background()
            return
        super().reject()
