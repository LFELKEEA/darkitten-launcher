from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..server_optimize import (
    build_server_plan,
    restore_server_optimization,
    state_summary,
)
from ..servers import ServerInfo, load_server
from ..workers import PlanWorker, ServerOptimizeWorker
from .dialogs import ConfirmDialog, StyledDialog
from .widgets import badge, colors, repolish


def _human_mb(value: int) -> str:
    value = max(0, int(value or 0))
    if value >= 1024:
        return f"{value / 1024:.1f} GB"
    return f"{value} MB"


def _section() -> tuple[QFrame, QVBoxLayout]:
    box = QFrame()
    box.setObjectName("SoftCard")
    box.setAttribute(Qt.WA_StyledBackground, True)
    layout = QVBoxLayout(box)
    layout.setContentsMargins(15, 13, 15, 13)
    layout.setSpacing(8)
    return box, layout


class ServerOptimizeDialog(StyledDialog):
    """服务端一键性能优化：内存、JVM 参数与服务端优化 Mod。"""

    def __init__(self, main, info: ServerInfo, running: bool = False) -> None:
        super().__init__(
            main,
            f"服务端优化 · {info.name or info.folder}",
            "bolt",
            width=680,
        )
        self.main = main
        self.info = info
        self.running = bool(running)
        self._worker: ServerOptimizeWorker | None = None
        self._plan_worker: PlanWorker | None = None
        self._plan = None
        self._closing = False

        intro = QLabel(
            "为当前服务端推荐内存与服务端 JVM 参数，并按加载器安装服务端专用的优化 Mod。"
            "Paper / Spigot 只调整内存与 JVM 参数。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        status_row = QHBoxLayout()
        status_row.setSpacing(7)
        self.state_badge = badge("正在读取配置", "gray")
        status_row.addWidget(self.state_badge)
        self.state_note = QLabel("")
        self.state_note.setObjectName("Tiny")
        self.state_note.setWordWrap(True)
        status_row.addWidget(self.state_note, 1)
        self.body.addLayout(status_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(360)
        scroll.setMaximumHeight(480)
        holder = QWidget()
        content = QVBoxLayout(holder)
        content.setContentsMargins(0, 0, 4, 0)
        content.setSpacing(10)

        self.hardware_box, hardware_layout = _section()
        self.hardware_label = QLabel("")
        self.hardware_label.setObjectName("Tiny")
        self.hardware_label.setWordWrap(True)
        self.hardware_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        hardware_layout.addWidget(self.hardware_label)
        content.addWidget(self.hardware_box)

        self.performance_box, performance_layout = _section()
        perf_head = QHBoxLayout()
        perf_title = QLabel("一键性能优化")
        perf_title.setStyleSheet("font-weight: 700; font-size: 13px;")
        perf_head.addWidget(perf_title)
        perf_head.addWidget(badge("推荐", "green"))
        perf_head.addStretch(1)
        performance_layout.addLayout(perf_head)

        self.memory_label = QLabel("")
        self.memory_label.setObjectName("Tiny")
        self.memory_label.setWordWrap(True)
        performance_layout.addWidget(self.memory_label)

        self.jvm_label = QLabel("")
        self.jvm_label.setObjectName("Tiny")
        self.jvm_label.setWordWrap(True)
        performance_layout.addWidget(self.jvm_label)

        self.mods_label = QLabel("")
        self.mods_label.setObjectName("Tiny")
        self.mods_label.setWordWrap(True)
        performance_layout.addWidget(self.mods_label)

        self.memory_box = QCheckBox("应用推荐内存（重启后生效）")
        self.jvm_box = QCheckBox("应用推荐 JVM 参数（重启后生效）")
        self.install_mods_box = QCheckBox("安装缺失的服务端优化 Mod")
        performance_layout.addWidget(self.memory_box)
        performance_layout.addWidget(self.jvm_box)
        performance_layout.addWidget(self.install_mods_box)

        perf_actions = QHBoxLayout()
        perf_actions.addStretch(1)
        self.optimize_btn = QPushButton("一键优化")
        self.optimize_btn.setObjectName("Primary")
        self.optimize_btn.setCursor(Qt.PointingHandCursor)
        self.optimize_btn.setMinimumWidth(126)
        self.optimize_btn.clicked.connect(self._start_optimize)
        perf_actions.addWidget(self.optimize_btn)
        performance_layout.addLayout(perf_actions)
        content.addWidget(self.performance_box)

        self.warn_box, warn_layout = _section()
        warn_title = QLabel("注意事项")
        warn_title.setStyleSheet("font-weight: 700; font-size: 12px;")
        warn_layout.addWidget(warn_title)
        self.warn_label = QLabel("")
        self.warn_label.setObjectName("Tiny")
        self.warn_label.setWordWrap(True)
        warn_layout.addWidget(self.warn_label)
        content.addWidget(self.warn_box)

        self.result_label = QLabel("")
        self.result_label.setObjectName("Tiny")
        self.result_label.setWordWrap(True)
        self.result_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result_label.setVisible(False)
        content.addWidget(self.result_label)
        content.addStretch(1)
        scroll.setWidget(holder)
        self.body.addWidget(scroll, 1)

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
        self.progress_text.setWordWrap(True)
        progress_layout.addWidget(self.progress)
        progress_layout.addWidget(self.progress_text)
        self.progress_box.setVisible(False)
        self.body.addWidget(self.progress_box)

        self.add_button("打开服务端目录", "Secondary", self._open_folder)
        self.restore_btn = self.add_button("撤销优化", "Secondary", self._restore)
        self.close_btn = self.add_button("关闭", "Secondary", self.reject)

        self.optimize_btn.setEnabled(False)
        self._reload_plan(initial=True)

    # ------------------------------------------------------------------
    def _refresh_info(self) -> ServerInfo:
        latest = load_server(self.info.folder)
        if latest is not None:
            self.info = latest
        return self.info

    def _is_running(self) -> bool:
        page = getattr(self.main, "server_page", None)
        method = getattr(page, "is_server_running", None)
        if callable(method):
            try:
                return bool(method(self.info.folder))
            except Exception:
                pass
        return bool(self.running)

    def _reload_plan(self, initial: bool = False) -> None:
        if self._plan_worker is not None:
            return
        info = self._refresh_info()
        running = self._is_running()

        def build():
            # 服务端目录扫描和配置解析放在后台线程里做，避免开窗卡顿。
            return build_server_plan(info, running=running)

        worker = PlanWorker(build)
        worker.finished.connect(
            lambda payload: self._on_plan_ready(payload, initial)
        )
        worker.failed.connect(self._on_plan_failed)
        self._plan_worker = worker
        self.state_badge.setText("正在读取配置")
        self.state_badge.setProperty("badge", "gray")
        repolish(self.state_badge)
        self.state_note.setText("正在读取服务端目录与配置…")
        self.optimize_btn.setEnabled(False)
        worker.start()

    def _on_plan_ready(self, plan, initial: bool) -> None:
        self._plan_worker = None
        if self._closing:
            return
        if plan is None:
            self._on_plan_failed("读取服务端方案失败。")
            return
        self._plan = plan
        self._update_hardware(plan)
        self._update_performance(plan)
        self._update_warnings(plan)
        self._update_state()
        if initial:
            self._sync_defaults(plan)
        self.optimize_btn.setEnabled(True)
        self.adjustSize()

    def _on_plan_failed(self, message: str) -> None:
        self._plan_worker = None
        if self._closing:
            return
        self.state_badge.setText("不可用")
        self.state_badge.setProperty("badge", "red")
        repolish(self.state_badge)
        self.state_note.setText(message)
        self.performance_box.setVisible(False)
        self.optimize_btn.setEnabled(False)
        return

    def _sync_defaults(self, plan) -> None:
        self.memory_box.setChecked(True)
        self.jvm_box.setChecked(True)
        self.install_mods_box.setChecked(
            bool(plan.missing and not plan.is_plugin_server)
        )

    def _update_hardware(self, plan) -> None:
        label = "插件" if plan.is_plugin_server else "Mod"
        running = "运行中" if plan.running else "已停止"
        memory = f"系统内存 {_human_mb(plan.total_ram_mb)}"
        if getattr(plan, "available_ram_mb", 0):
            memory += f"（可用 {_human_mb(plan.available_ram_mb)}）"
        self.hardware_label.setText(
            f"{memory} · "
            f"{plan.type_name} · Minecraft {plan.mc_version or '未知版本'}\n"
            f"已装{label} {plan.addon_count} 个 · 服务端状态：{running}"
        )

    def _update_performance(self, plan) -> None:
        self.memory_label.setText(
            f"推荐内存 {_human_mb(plan.recommended_memory_mb)} "
            f"（当前 {_human_mb(plan.current_memory_mb)}）"
        )
        if plan.current_jvm_args.strip() == plan.recommended_jvm_args:
            self.jvm_label.setText("当前已经使用推荐的服务端 JVM 参数")
        else:
            self.jvm_label.setText("推荐服务端 JVM 参数：Aikar G1 参数（低停顿、适合长跑）")
        self.jvm_label.setToolTip(plan.recommended_jvm_args)

        present = "、".join(item.title for item in plan.present)
        missing = "、".join(item.title for item in plan.missing)
        if plan.is_plugin_server:
            self.mods_label.setText(
                "Paper / Spigot 服务端不加载 Mod，只调整内存与 JVM 参数。"
            )
        elif missing:
            text = (
                f"将安装：{missing}\n"
                "没有适配当前版本的 Mod 会自动跳过，并在结果里说明原因。"
            )
            if present:
                text += f"\n已装：{present}"
            self.mods_label.setText(text)
        elif present:
            self.mods_label.setText(f"服务端优化 Mod 已齐全：{present}")
        else:
            self.mods_label.setText("这个服务端类型暂时没有可自动安装的优化 Mod。")

        mods_available = bool(plan.missing and not plan.is_plugin_server)
        self.install_mods_box.setEnabled(mods_available)
        if not mods_available:
            self.install_mods_box.setChecked(False)
        if plan.is_plugin_server:
            self.install_mods_box.setText("插件服务端无需安装优化 Mod")
        elif plan.missing:
            self.install_mods_box.setText(
                f"安装 {len(plan.missing)} 个缺失的服务端优化 Mod"
            )
        else:
            self.install_mods_box.setText("服务端优化 Mod 已齐全")

    def _update_warnings(self, plan) -> None:
        self.warn_label.setText("\n".join(f"· {item}" for item in plan.warnings))
        self.warn_box.setVisible(bool(plan.warnings))

    def _update_state(self) -> None:
        state = state_summary(self.info)
        active = bool(state)
        if active:
            installed = state.get("installed") or []
            self.state_badge.setText("已应用优化")
            self.state_badge.setProperty("badge", "green")
            self.state_note.setText(
                f"记录到 {len(installed)} 个由启动器安装的文件；"
                "撤销时会把它们移到优化备份目录。"
            )
        else:
            self.state_badge.setText("尚未优化")
            self.state_badge.setProperty("badge", "gray")
            self.state_note.setText("优化只影响当前服务端，随时可以撤销并恢复原设置。")
        repolish(self.state_badge)
        self.restore_btn.setVisible(active)

    # ------------------------------------------------------------------
    def _start_optimize(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self._set_progress(-1, "正在取消服务端优化…")
            return
        if self._plan is None:
            return
        choices = (
            self.install_mods_box.isChecked(),
            self.memory_box.isChecked(),
            self.jvm_box.isChecked(),
        )
        if not any(choices):
            self.main.toast("至少勾选一项优化内容", "info")
            return
        worker = ServerOptimizeWorker(
            self._plan,
            install_mods=choices[0],
            apply_memory=choices[1],
            apply_jvm=choices[2],
            threads=self.main.config.download_threads,
            parent=self,
        )
        self._worker = worker
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        self._set_busy(True)
        self._set_progress(0, "准备服务端优化…")
        worker.start()

    def _set_busy(self, busy: bool) -> None:
        for box in (self.memory_box, self.jvm_box, self.install_mods_box):
            box.setEnabled(not busy and self._box_available(box))
        self.restore_btn.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)
        self.optimize_btn.setEnabled(not busy or self._worker is not None)
        self.optimize_btn.setText("取消优化" if busy else "一键优化")

    def _box_available(self, box) -> bool:
        if box is self.install_mods_box:
            return bool(
                self._plan
                and self._plan.missing
                and not self._plan.is_plugin_server
            )
        return True

    def _set_progress(self, percent: int, message: str) -> None:
        self.progress_box.setVisible(True)
        if percent >= 0:
            self.progress.setValue(max(0, min(100, percent)))
        self.progress_text.setText(message)

    def _on_progress(self, percent: int, message: str) -> None:
        self._set_progress(percent, message)

    def _on_finished(self, success: bool, message: str, result) -> None:
        self._worker = None
        if self._closing:
            self._closing = False
            super().reject()
            return
        if not success or result is None:
            self._set_busy(False)
            self.progress.setValue(0)
            self._set_progress(0, f"操作失败：{message}")
            self.main.toast(message or "服务端优化失败", "error")
            return
        parts = []
        if getattr(result, "memory_mb", 0):
            parts.append(f"内存 {_human_mb(result.memory_mb)}")
        if getattr(result, "jvm_args", ""):
            parts.append("JVM 参数")
        installed = getattr(result, "installed", []) or []
        if installed:
            parts.append(f"{len(installed)} 个优化 Mod")
        if getattr(result, "cancelled", False):
            parts.append("已取消")
        cancelled = bool(getattr(result, "cancelled", False))
        errors = getattr(result, "errors", []) or []
        text = ("服务端优化已取消" if cancelled else "服务端优化完成") + (
            f"：{'、'.join(parts)}" if parts else ""
        )
        if errors:
            text += "\n" + "\n".join(f"· {item}" for item in errors)
        self._set_busy(False)
        self.progress.setValue(100)
        self.result_label.setText(text)
        self.result_label.setStyleSheet(
            f"color: {colors()['orange']};" if errors else f"color: {colors()['green']};"
        )
        self.result_label.setVisible(True)
        self._reload_plan()
        self._refresh_server_page()
        self.main.toast(message, "success" if not errors else "warning")

    def _refresh_server_page(self) -> None:
        page = getattr(self.main, "server_page", None)
        method = getattr(page, "refresh_servers", None)
        if callable(method):
            try:
                method(self.info.folder)
            except Exception:
                pass

    # ------------------------------------------------------------------
    def _restore(self) -> None:
        if self._worker is not None:
            return
        state = state_summary(self.info)
        if not state:
            return
        installed = state.get("installed") or []
        confirm = ConfirmDialog(
            self,
            "撤销当前服务端的优化？",
            "会恢复优化前保存的内存与 JVM 参数，"
            "并把启动器安装的优化 Mod 移到优化备份目录。",
            "撤销优化",
            "继续保留",
            "warning",
            details=(
                f"将处理 {len(installed)} 个由启动器安装的文件。"
                "手动改过内容的文件会保留原位，不会覆盖或删除。"
            ),
        )
        if confirm.exec() != ConfirmDialog.Accepted:
            return
        try:
            result = restore_server_optimization(self.info)
        except Exception as exc:
            self.main.toast(str(exc), "error")
            return
        bits = []
        if result.settings_restored:
            bits.append("内存与 JVM 参数")
        if result.moved_files:
            bits.append(f"{len(result.moved_files)} 个文件已移到备份目录")
        if result.kept_files:
            bits.append(f"{len(result.kept_files)} 个文件因内容变化被保留")
        text = "已撤销优化" + (f"：{'、'.join(bits)}" if bits else "")
        if result.errors:
            text += "\n" + "\n".join(f"· {item}" for item in result.errors)
        self.result_label.setText(text)
        self.result_label.setVisible(True)
        self._set_progress(0, "服务端优化已撤销")
        self._reload_plan()
        self._refresh_server_page()
        self.main.toast("已撤销优化", "success" if not result.errors else "warning")

    def _open_folder(self) -> None:
        self.main.open_path(str(self.info.path))

    # ------------------------------------------------------------------
    def reject(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self._closing = True
            self._set_progress(-1, "正在取消并清理任务，请稍候…")
            return
        if self._plan_worker is not None:
            # 方案构建没有副作用，直接关窗，结果回来时会被忽略。
            self._closing = True
        super().reject()

    def closeEvent(self, event) -> None:
        if self._worker is not None:
            event.ignore()
            self.reject()
            return
        if self._plan_worker is not None:
            self._closing = True
        super().closeEvent(event)
