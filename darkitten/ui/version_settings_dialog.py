from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from .. import game_guard
from ..versions import (
    LOADER_COLORS,
    instance_loader_profile,
    set_instance_loader,
)
from .dialogs import StyledDialog
from .widgets import badge, colors


class VersionSettingsDialog(StyledDialog):
    """单个游戏版本的启动设置：原版启动，或绑定一个已安装的加载器。"""

    def __init__(self, main, version_id: str) -> None:
        summary = next((v for v in main.versions if v.id == version_id), None)
        super().__init__(
            main,
            f"版本设置 · {main.version_display(version_id) or '未选择版本'}",
            "settings",
            width=580,
        )
        self.main = main
        self.summary = summary
        self.version_id = version_id
        self._profiles = []

        intro = QLabel(
            "加载器和游戏版本分开管理。这里只改变“用哪个加载器启动”，"
            "当前版本自己的存档、Mod、材质和光影都不会被移动。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        if summary is None:
            missing = QLabel("找不到这个版本，可能已经被删除。")
            missing.setObjectName("Muted")
            self.body.addWidget(missing)
            self.add_button("关闭", "Secondary", self.reject)
            return

        name_box = QFrame()
        name_box.setObjectName("SoftCard")
        name_box.setAttribute(Qt.WA_StyledBackground, True)
        name_layout = QVBoxLayout(name_box)
        name_layout.setContentsMargins(14, 11, 14, 11)
        name_layout.setSpacing(6)
        name_label = QLabel("显示名称")
        name_label.setStyleSheet("font-weight: 700; font-size: 12px;")
        name_layout.addWidget(name_label)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        self.name_edit = QLineEdit(main.config.version_name(version_id))
        self.name_edit.setMaxLength(48)
        self.name_edit.setPlaceholderText(summary.id)
        self.name_edit.returnPressed.connect(self._save_name)
        name_row.addWidget(self.name_edit, 1)
        save_name_btn = QPushButton("保存名称")
        save_name_btn.setObjectName("Soft")
        save_name_btn.setCursor(Qt.PointingHandCursor)
        save_name_btn.clicked.connect(self._save_name)
        name_row.addWidget(save_name_btn)
        name_layout.addLayout(name_row)
        name_hint = QLabel(
            "只改变启动器里显示的名称；版本目录、存档和 Mod 位置保持不变。"
        )
        name_hint.setObjectName("Tiny")
        name_hint.setWordWrap(True)
        name_layout.addWidget(name_hint)
        self.body.addWidget(name_box)

        info_box = QFrame()
        info_box.setObjectName("SoftCard")
        info_box.setAttribute(Qt.WA_StyledBackground, True)
        info_layout = QVBoxLayout(info_box)
        info_layout.setContentsMargins(14, 11, 14, 11)
        info_layout.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(7)
        display = main.version_display(summary.id)
        title = QLabel(display or summary.id)
        title.setStyleSheet("font-weight: 700; font-size: 14px;")
        head.addWidget(title)
        bound = main.loader_profile_for(summary.id)
        kind = (bound.loader if bound else "") or summary.loader
        if kind:
            head.addWidget(badge(kind, "purple"))
        else:
            head.addWidget(
                badge(
                    summary.type_name,
                    "green" if summary.type == "release" else "orange",
                )
            )
        if display and display != summary.id:
            head.addWidget(badge(summary.id, "gray"))
        head.addStretch(1)
        info_layout.addLayout(head)
        meta = QLabel(
            f"基础版本 {summary.base_id or summary.id} · "
            f"Java {summary.java_major or '自动'} · "
            f"目录 {main.config.version_game_path(summary.id)}"
        )
        meta.setObjectName("Tiny")
        meta.setWordWrap(True)
        info_layout.addWidget(meta)
        self.body.addWidget(info_box)

        memory_box = QFrame()
        memory_box.setObjectName("SoftCard")
        memory_box.setAttribute(Qt.WA_StyledBackground, True)
        memory_layout = QVBoxLayout(memory_box)
        memory_layout.setContentsMargins(14, 11, 14, 11)
        memory_layout.setSpacing(6)
        memory_head = QHBoxLayout()
        memory_head.setSpacing(8)
        memory_title = QLabel("游戏内存")
        memory_title.setStyleSheet("font-weight: 700; font-size: 12px;")
        memory_head.addWidget(memory_title)
        self.memory_spin = QSpinBox()
        low, high = game_guard.memory_limits()
        self.memory_spin.setRange(low, high)
        self.memory_spin.setSingleStep(512)
        self.memory_spin.setSuffix(" MB")
        self.memory_spin.setKeyboardTracking(False)
        self.memory_spin.setValue(
            int(main.config.memory_for(version_id))
        )
        self.memory_override = QCheckBox("单独设置这个版本")
        self.memory_override.setChecked(
            version_id in main.config.version_memory
        )
        self.memory_spin.setEnabled(self.memory_override.isChecked())
        self.memory_spin.valueChanged.connect(self._save_memory)
        self.memory_override.toggled.connect(self._toggle_memory)
        memory_head.addWidget(self.memory_spin)
        memory_head.addWidget(self.memory_override)
        memory_head.addStretch(1)
        memory_layout.addLayout(memory_head)
        self.memory_hint = QLabel("")
        self.memory_hint.setObjectName("Tiny")
        self.memory_hint.setWordWrap(True)
        memory_layout.addWidget(self.memory_hint)
        self.body.addWidget(memory_box)
        self._update_memory_hint()

        self.add_button("打开版本目录", "Secondary", self._open_folder)
        if not summary.is_loader_profile:
            self.add_button("游戏优化", "Soft", self._open_optimize)
        self.install_btn = self.add_button("安装加载器", "Secondary", self._open_installer)

        self._profiles = main.compatible_loader_profiles(summary.id)
        # 整合包实例自带加载器：它的加载器写在版本 JSON 的 inheritsFrom 上，
        # 不走 config 绑定。这里要让它也能解绑或换成别的加载器。
        self._is_instance = bool(summary.loader) and not summary.is_loader_profile
        self._instance_profile = (
            instance_loader_profile(main.config.game_path, summary.id)
            if self._is_instance
            else ""
        )

        if summary.is_loader_profile:
            note = QLabel(
                "这是一份加载器配置，不是游戏版本。它由绑定它的游戏版本决定"
                "是否启用；要给某个版本换上这个加载器，去那个版本的设置里选择。"
            )
            note.setObjectName("Muted")
            note.setWordWrap(True)
            self.body.addWidget(note)
            self.install_btn.setEnabled(False)
            self.add_button("关闭", "Primary", self.accept)
            return

        mode_box = QFrame()
        mode_box.setObjectName("SoftCard")
        mode_box.setAttribute(Qt.WA_StyledBackground, True)
        mode_layout = QVBoxLayout(mode_box)
        mode_layout.setContentsMargins(14, 12, 14, 12)
        mode_layout.setSpacing(8)

        label = QLabel("启动方式")
        label.setStyleSheet("font-weight: 700; font-size: 12px;")
        mode_layout.addWidget(label)

        self.mode_combo = QComboBox()
        self.mode_combo.setMinimumWidth(430)
        self.mode_combo.addItem("原版启动 · 不加载任何 Mod 加载器", "")
        for profile in self._profiles:
            text = f"{profile.loader or '加载器'} · {profile.id}"
            if profile.loader_version:
                text += f"（{profile.loader_version}）"
            self.mode_combo.addItem(text, profile.id)
        current = (
            self._instance_profile
            if self._is_instance
            else main.config.loader_for(summary.id)
        )
        # 实例当前继承的加载器可能不在可选列表里（例如配置目录已被删）。
        # 补一项进去，避免下拉框落回“原版启动”后在保存时被误解绑。
        if (
            self._is_instance
            and self._instance_profile
            and self.mode_combo.findData(self._instance_profile) < 0
        ):
            self.mode_combo.addItem(
                f"当前内置加载器 · {self._instance_profile}",
                self._instance_profile,
            )
        index = self.mode_combo.findData(current)
        self.mode_combo.setCurrentIndex(index if index >= 0 else 0)
        self.mode_combo.currentIndexChanged.connect(self._update_hint)
        mode_layout.addWidget(self.mode_combo)

        self.hint = QLabel("")
        self.hint.setObjectName("Tiny")
        self.hint.setWordWrap(True)
        mode_layout.addWidget(self.hint)
        self.body.addWidget(mode_box)

        if not self._profiles and not self._instance_profile:
            empty = QLabel(
                f"基础版本 {summary.base_id or summary.id} 还没有可用的加载器配置。"
                "点击“安装加载器”去添加 Fabric、Forge 或 NeoForge。"
            )
            empty.setObjectName("Muted")
            empty.setWordWrap(True)
            self.body.addWidget(empty)

        if self._is_instance:
            note = QLabel(
                "这个版本自带加载器（例如导入的整合包）。选择「原版启动」会解绑"
                "加载器，版本目录里的存档、Mod 和材质不会被删除。"
            )
        else:
            note = QLabel(
                "同一个加载器可以分配给多个游戏版本。绑定后，启动器会用加载器的依赖库"
                "启动游戏，但运行目录仍然是当前游戏版本。"
            )
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        self.body.addWidget(note)

        self.add_button("取消", "Secondary", self.reject)
        self.save_btn = self.add_button("保存设置", "Primary", self._save)
        self.save_btn.setEnabled(
            bool(self._profiles) or bool(current) or self._is_instance
        )
        self._update_hint()

    # ------------------------------------------------------------------
    def _update_hint(self) -> None:
        if not hasattr(self, "hint"):
            return
        profile_id = self.mode_combo.currentData()
        profile = next((p for p in self._profiles if p.id == profile_id), None)
        if not profile:
            if self._is_instance and profile_id:
                self.hint.setText(f"继续使用当前内置的加载器 {profile_id} 启动。")
            elif self._is_instance:
                self.hint.setText(
                    "解绑加载器后按原版启动。版本里的 Mod 会留在原地，但不会加载。"
                )
            else:
                self.hint.setText(
                    "直接使用 Mojang 原版启动。已经放进版本目录的 Mod 不会生效。"
                )
            self.hint.setStyleSheet("")
            return
        accent = LOADER_COLORS.get(profile.loader, colors()["accent"])
        details = [f"将使用 {profile.loader or '加载器'} 配置 {profile.id} 启动"]
        if profile.java_major:
            details.append(f"需要 Java {profile.java_major}+")
        self.hint.setText(" · ".join(details))
        self.hint.setStyleSheet(f"color: {accent};")

    def _save_name(self) -> None:
        name = self.name_edit.text().strip()
        self.main.config.set_version_name(self.version_id, name)
        self.main.config.save()
        display = name or self.version_id
        self.name_edit.setText(name)
        self.name_edit.setPlaceholderText(self.version_id)
        self.title_label.setText(f"版本设置 · {display}")
        if hasattr(self.main, "home_page"):
            self.main.home_page.refresh_versions()
        if hasattr(self.main, "_update_status_version"):
            self.main._update_status_version()
        self.main.toast("版本显示名称已更新", "success")

    def _toggle_memory(self, checked: bool) -> None:
        self.memory_spin.setEnabled(checked)
        config = self.main.config
        if checked:
            game_guard.set_version_memory(
                config, self.version_id, self.memory_spin.value()
            )
        else:
            game_guard.set_version_memory(config, self.version_id, None)
            self.memory_spin.blockSignals(True)
            self.memory_spin.setValue(int(config.memory_for(self.version_id)))
            self.memory_spin.blockSignals(False)
        config.save()
        self._update_memory_hint()

    def _save_memory(self, value: int) -> None:
        if not self.memory_override.isChecked():
            return
        config = self.main.config
        game_guard.set_version_memory(config, self.version_id, int(value))
        config.save()
        self._update_memory_hint()

    def _update_memory_hint(self) -> None:
        if not hasattr(self, "memory_hint"):
            return
        config = self.main.config
        global_mb = int(config.memory_mb)
        effective = int(config.memory_for(self.version_id))
        if self.memory_override.isChecked():
            text = f"这个版本单独使用 {effective} MB，不随全局内存变化。"
        else:
            text = f"跟随设置页的全局内存（{global_mb} MB）。"
        try:
            xmx = game_guard.jvm_xmx_mb(
                config.jvm_args_for(self.version_id)
            )
        except Exception:
            xmx = None
        if xmx and xmx != effective:
            text += f" 当前 JVM 参数里的 -Xmx{xmx}M 会覆盖这里的堆大小。"
        text += " 内存不足异常退出后会自动上调一档。"
        self.memory_hint.setText(text)

    def _open_folder(self) -> None:
        self.main.open_path(
            Path(self.main.config.version_game_path(self.version_id))
        )

    def _open_installer(self) -> None:
        self.accept()
        QTimer.singleShot(0, self.main.open_loader_dialog)

    def _open_optimize(self) -> None:
        version_id = self.version_id
        self.accept()
        QTimer.singleShot(
            0, lambda: self.main.open_optimize_dialog(version_id)
        )

    def _save(self) -> None:
        if self.summary is None:
            self.reject()
            return
        profile_id = str(self.mode_combo.currentData() or "")
        if self._is_instance:
            # 实例的加载器写在版本 JSON 的 inheritsFrom 上，改这里才是真解绑；
            # 写 config 绑定对这种版本没有生效入口。
            ok = set_instance_loader(
                self.main.config.game_path, self.version_id, profile_id
            )
            if not ok:
                self.main.toast(
                    "切换失败：版本文件被占用或继承关系无法改写", "error"
                )
                return
            self.main.refresh_versions()
            self.main.select_version(self.version_id)
            if profile_id:
                profile = next(
                    (p for p in self._profiles if p.id == profile_id), None
                )
                name = profile.loader if profile and profile.loader else "加载器"
                self.main.toast(
                    f"{self.version_id} 将使用 {name} 启动", "success"
                )
            else:
                self.main.toast(
                    f"{self.version_id} 已解绑加载器，切回原版启动", "success"
                )
            self.accept()
            return
        self.main.bind_loader(self.version_id, profile_id)
        self.main.select_version(self.version_id)
        if profile_id:
            profile = next((p for p in self._profiles if p.id == profile_id), None)
            name = profile.loader if profile and profile.loader else "加载器"
            self.main.toast(f"{self.version_id} 将使用 {name} 启动", "success")
        else:
            self.main.toast(f"{self.version_id} 已切换为原版启动", "success")
        self.accept()
