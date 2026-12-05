from __future__ import annotations

import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QProgressDialog,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..mod_repair import (
    RepairBlocked,
    RepairError,
    apply_repair,
    build_repair_plan,
    resolve_dependencies,
)
from ..server_health import (
    ServerHealth,
    backup_addon_files,
    install_server_plugins,
)
from ..servers import addons_dir
from .dialogs import ConfirmDialog, NoticeDialog, StyledDialog
from .mod_health_dialog import _IssueRow
from .widgets import badge, colors, main_window_of


class ServerHealthDialog(StyledDialog):
    """服务端插件 / Mod 环境检查结果与一键修复。"""

    def __init__(
        self,
        parent,
        health: ServerHealth,
        running: bool = False,
        *,
        crash_mode: bool = False,
        exit_code: int | None = None,
        runtime_seconds: float = 0.0,
    ) -> None:
        self.health = health
        self.info = health.info
        self.running = bool(running)
        self.crash_mode = bool(crash_mode)
        self.exit_code = exit_code
        self.runtime_seconds = float(runtime_seconds or 0)
        self.repair_done = False
        self.ai_applied = False
        self.moved_files: list[str] = []
        self.installed_plugins: list[str] = []
        self.dependency_fixes: list = []
        self.remaining_errors: list[str] = []
        self.repair_backup = None

        errors = health.errors
        warnings = health.warnings
        if self.crash_mode:
            title = (
                f"服务端异常退出 · {errors} 个错误 / {warnings} 个警告"
                if health.issues
                else "服务端异常退出 · 未发现明确问题"
            )
        else:
            title = (
                f"环境检查：{errors} 个错误 / {warnings} 个警告"
                if health.issues
                else "环境检查：没有发现问题"
            )
        super().__init__(
            parent,
            title,
            "warning" if (health.issues or self.crash_mode) else "check",
            colors()["red"] if (errors or self.crash_mode) else colors()["green"],
            width=720,
        )

        self.directory = addons_dir(self.info)
        self.plan = None
        if not self.info.is_plugin_server and (
            health.issues or health.missing_mods
        ):
            self.plan = build_repair_plan(
                self.directory, health.descriptors, self.info.kind
            )
            self._merge_missing_mods()

        scope = QHBoxLayout()
        scope.setSpacing(6)
        scope.addWidget(QLabel("检查对象"))
        scope.addWidget(badge(self.info.name, "blue"))
        scope.addWidget(badge(self.info.kind or "原版", "gray"))
        scope.addWidget(badge(self.info.mc_version or "未知版本", "gray"))
        count = len(health.plugins) if self.info.is_plugin_server else sum(
            1 for item in health.descriptors if item.valid
        )
        scope.addWidget(badge(f"{count} 个{self.info.addon_label}", "gray"))
        if health.logs_checked:
            scope.addWidget(
                badge(f"已读 {len(health.logs_checked)} 份日志", "blue")
            )
        scope.addStretch(1)
        scope_widget = QWidget()
        scope_widget.setLayout(scope)
        self.body.addWidget(scope_widget)

        intro = QLabel(
            (
                f"本次服务端以代码 {self.exit_code} 退出"
                + (
                    f"（运行约 {self.runtime_seconds:.0f} 秒）"
                    if self.runtime_seconds
                    else ""
                )
                + "。下面读取插件/Mod 声明并解析最近的运行日志；一键修复只把"
                "重复文件移入 .dkl-server-backups，缺的前置从 Modrinth 补装，"
                "找不到匹配版本时保留提示，不会乱装。"
            )
            if self.crash_mode
            else (
                "读取插件 jar 里的 plugin.yml（或 Mod 的加载器声明），并解析最近"
                "一次服务端日志里的真实报错。检查不会改动文件；一键修复只把重复"
                "文件移入 .dkl-server-backups，缺的前置从 Modrinth 补装，"
                "找不到匹配版本时保留提示，不会乱装。"
            )
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        if self.running:
            note = QLabel("服务端正在运行，一键修复前需要先停止服务端。")
            note.setObjectName("Tiny")
            note.setWordWrap(True)
            note.setStyleSheet(f"color: {colors()['orange']};")
            self.body.addWidget(note)

        self._add_plan_summary()

        if not health.issues:
            empty = QLabel(
                "日志里没有定位到明确原因。可以点“AI 深度诊断”，让模型结合"
                "完整日志继续分析；也可以先提高服务端内存，或禁用最近安装的"
                "插件/Mod 再试。"
                if self.crash_mode
                else "当前服务端的插件/Mod 和最近的日志都没有检测到明显问题。"
            )
            empty.setObjectName("Muted")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            empty.setMinimumHeight(160)
            self.body.addWidget(empty, 1)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll.setMinimumHeight(300)
            scroll.setMaximumHeight(460)
            holder = QWidget()
            layout = QVBoxLayout(holder)
            layout.setContentsMargins(0, 0, 4, 0)
            layout.setSpacing(5)
            for issue in health.issues:
                layout.addWidget(_IssueRow(issue, holder))
            layout.addStretch(1)
            scroll.setWidget(holder)
            self.body.addWidget(scroll, 1)

        if self._auto_count():
            self.add_button(
                f"一键修复（{self._auto_count()}）", "Primary", self._repair
            )
        self.add_button("AI 深度诊断", "Secondary", self._open_ai_diagnosis)
        self.add_button("复制检查报告", "Secondary", self._copy)
        self.add_button("关闭", "Secondary", self.reject)

    # ------------------------------------------------------------------

    def _merge_missing_mods(self) -> None:
        """把日志里点名缺失、jar 声明里没体现的前置 Mod 并入补装计划。"""
        if self.plan is None or not self.health.missing_mods:
            return
        provided: set[str] = set()
        for desc in self.health.descriptors:
            if not desc.valid:
                continue
            provided.update(item.lower() for item in desc.modids)
            provided.update(item.lower() for item in desc.nested_provides)
        known = {
            item.modid.lower() for item in self.plan.blocked if item.modid
        }
        for name in self.health.missing_mods:
            key = name.lower()
            if key in provided or key in known:
                continue
            known.add(key)
            self.plan.blocked.append(
                RepairBlocked(
                    message=f"日志显示缺少前置「{name}」，需要下载安装。",
                    modid=name,
                    installable=True,
                )
            )

    def _duplicate_paths(self) -> list:
        result = []
        for paths in self.health.duplicates.values():
            result.extend(path for path in paths if path.is_file())
        return result

    def _auto_count(self) -> int:
        count = len(self._duplicate_paths())
        if self.info.is_plugin_server:
            count += len(self.health.missing_plugins)
        elif self.plan is not None:
            count += (
                len(self.plan.actions)
                + len(self.plan.installable)
                + len(self.plan.updatable)
            )
        return count

    def _add_plan_summary(self) -> None:
        duplicates = len(self._duplicate_paths())
        if duplicates:
            label = QLabel(
                f"自动处理：{duplicates} 个重复文件会移入备份，保留每个插件最新的一个。"
            )
            label.setObjectName("Tiny")
            label.setWordWrap(True)
            label.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(label)
        if self.info.is_plugin_server and self.health.missing_plugins:
            names = "、".join(self.health.missing_plugins[:10])
            if len(self.health.missing_plugins) > 10:
                names += " 等"
            label = QLabel(
                f"自动补装：缺少前置插件 {len(self.health.missing_plugins)} 项"
                f"（{names}），会按当前服务端版本从 Modrinth 查找匹配文件。"
            )
            label.setObjectName("Tiny")
            label.setWordWrap(True)
            label.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(label)
        if self.plan is not None and self.plan.installable:
            names = "、".join(
                dict.fromkeys(item.modid for item in self.plan.installable)
            )
            label = QLabel(
                f"自动补装：缺少前置 Mod {len(self.plan.installable)} 项（{names}）。"
            )
            label.setObjectName("Tiny")
            label.setWordWrap(True)
            label.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(label)
        if self.plan is not None and self.plan.updatable:
            label = QLabel(
                f"自动更新：{len(self.plan.updatable)} 个前置版本不符，"
                "会先检查有没有适配当前版本的更新。"
            )
            label.setObjectName("Tiny")
            label.setWordWrap(True)
            label.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(label)
        if self.plan is not None and self.plan.manual:
            label = QLabel(
                f"另有 {len(self.plan.manual)} 项需要手动处理，会在修复后保留提示。"
            )
            label.setObjectName("Tiny")
            label.setWordWrap(True)
            label.setStyleSheet(f"color: {colors()['muted']};")
            self.body.addWidget(label)

    # ------------------------------------------------------------------

    def _repair(self) -> None:
        if self._auto_count() <= 0:
            return
        if self.running:
            NoticeDialog(
                self,
                "服务端正在运行",
                "请先在服务端页面停止服务端，再执行一键修复，"
                "否则正在加载的插件文件可能无法移动。",
                button_text="知道了",
                icon_name="warning",
            ).exec()
            return

        details = ""
        paths = self._duplicate_paths()
        if paths:
            details += "移入备份：\n" + "\n".join(
                f"· {path.name}" for path in paths[:10]
            )
            if len(paths) > 10:
                details += f"\n…另有 {len(paths) - 10} 个文件"
        missing = (
            self.health.missing_plugins
            if self.info.is_plugin_server
            else [item.modid for item in (self.plan.installable if self.plan else [])]
        )
        if missing:
            details += "\n\n补装前置：\n" + "\n".join(
                f"· {name}" for name in missing[:8]
            )
            if len(missing) > 8:
                details += f"\n…另有 {len(missing) - 8} 项"
        if self.plan is not None and self.plan.manual:
            details += "\n\n需要手动处理：\n" + "\n".join(
                f"· {item.message}" for item in self.plan.manual[:4]
            )

        confirm = ConfirmDialog(
            self,
            "一键修复环境问题",
            "重复文件会移入服务端目录下的 .dkl-server-backups，不会直接删除；"
            "缺失的前置会按当前服务端版本从 Modrinth 找匹配文件补装。",
            primary_text="开始修复",
            icon_name="warning",
            details=details,
        )
        if not confirm.exec():
            return

        if paths:
            _backup, moved = backup_addon_files(paths, self.directory)
            self.moved_files = [path.name for path in moved]

        if self.info.is_plugin_server and self.health.missing_plugins:
            self._install_plugins()
        elif self.plan is not None and (self.plan.actions or self.plan.installable or self.plan.updatable):
            self._repair_mods()

        NoticeDialog(
            self,
            "修复已完成",
            self._result_text(),
            button_text="知道了",
            icon_name="check",
        ).exec()
        self.repair_done = True
        self.accept()

    def _install_plugins(self) -> None:
        progress = QProgressDialog("正在补装插件…", "取消", 0, 100, self)
        progress.setWindowTitle("补装插件")
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setMinimumDuration(0)
        cancel_event = threading.Event()
        progress.canceled.connect(cancel_event.set)
        progress.setValue(0)
        try:
            installed, errors = install_server_plugins(
                self.info,
                self.health.missing_plugins,
                progress_cb=lambda percent, message: (
                    progress.setValue(max(0, min(100, int(percent)))),
                    progress.setLabelText(message),
                ),
                cancel_event=cancel_event,
            )
        except Exception as exc:
            installed, errors = [], [f"补装插件失败：{exc}"]
        finally:
            progress.close()
        self.installed_plugins = list(installed)
        self.remaining_errors.extend(errors)

    def _repair_mods(self) -> None:
        if self.plan is None:
            return
        if self.plan.actions:
            try:
                self.repair_backup = apply_repair(
                    self.directory, self.plan.actions
                )
            except (RepairError, OSError) as exc:
                self.remaining_errors.append(f"移出冲突文件失败：{exc}")
                return
        if self.plan.installable or self.plan.updatable:
            progress = QProgressDialog("正在补装前置 Mod…", "取消", 0, 100, self)
            progress.setWindowTitle("补装前置 Mod")
            progress.setWindowModality(Qt.WindowModal)
            progress.setAutoClose(False)
            progress.setMinimumDuration(0)
            cancel_event = threading.Event()
            progress.canceled.connect(cancel_event.set)
            progress.setValue(0)
            try:
                fixes, errors = resolve_dependencies(
                    self.directory,
                    self.plan,
                    self.info.mc_version,
                    self.info.kind,
                    progress_cb=lambda percent, message: (
                        progress.setValue(max(0, min(100, int(percent)))),
                        progress.setLabelText(message),
                    ),
                    cancel_event=cancel_event,
                )
            except Exception as exc:
                fixes, errors = [], [f"补装前置失败：{exc}"]
            finally:
                progress.close()
            self.dependency_fixes = list(fixes)
            self.remaining_errors.extend(errors)

    def _result_text(self) -> str:
        lines: list[str] = []
        if self.moved_files:
            lines.append(
                f"{len(self.moved_files)} 个重复文件已移入 .dkl-server-backups。"
            )
        if self.installed_plugins:
            lines.append(
                "已安装前置插件：" + "、".join(self.installed_plugins)
            )
        if self.dependency_fixes:
            lines.append(
                "已处理前置 Mod：\n"
                + "\n".join(f"· {item.message}" for item in self.dependency_fixes)
            )
        if self.repair_backup is not None:
            lines.append(
                f"{len(self.repair_backup.files)} 个冲突文件已移入备份。"
            )
        if self.remaining_errors:
            lines.append(
                "这些没能自动处理，需要手动处理：\n"
                + "\n".join(f"· {item}" for item in self.remaining_errors)
            )
        if not lines:
            lines.append("没有需要处理的项。")
        lines.append("现在启动一次服务端确认；如果还有问题，请查看控制台输出。")
        return "\n\n".join(lines)

    def _open_ai_diagnosis(self) -> None:
        from ..ai_diagnosis import collect_server_context
        from .ai_diagnosis_dialog import AIDiagnosisDialog

        info = self.info
        main = main_window_of(self)
        config = getattr(main, "config", None)

        def build():
            return collect_server_context(
                info,
                exit_code=self.exit_code,
                runtime_seconds=self.runtime_seconds,
            )

        dialog = AIDiagnosisDialog(
            self,
            build,
            title="AI 深度诊断",
            intro=(
                "AI 会读取当前服务端的插件/Mod 清单和最近日志，"
                "给出原因与处理方案；勾选确认后才会执行，移出的文件会先备份。"
            ),
            main_config=config,
        )
        dialog.exec()
        if dialog.applied_any:
            self.ai_applied = True
            self.accept()

    def _copy(self) -> None:
        lines = ["Darkitten Launcher 服务端环境检查"]
        lines.append(
            f"{self.info.name} · {self.info.kind or '原版'} · {self.info.mc_version}"
        )
        if self.health.logs_checked:
            lines.append("已读取日志：" + "、".join(self.health.logs_checked))
        if not self.health.issues:
            lines.append("没有发现问题。")
        for issue in self.health.issues:
            lines.append(f"[{issue.badge}] {issue.title}")
            lines.append(f"  {issue.message}")
            if issue.filename:
                lines.append(f"  文件：{issue.filename}")
        if self.plan is not None:
            for item in self.plan.blocked:
                lines.append(f"[需处理] {item.message}")
        QApplication.clipboard().setText("\n".join(lines))
