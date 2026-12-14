from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressDialog,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..mod_conflicts import ModDescriptor, ModIssue
from ..mod_repair import (
    RepairBlocked,
    RepairError,
    apply_repair,
    build_repair_plan,
    latest_repair,
    resolve_dependencies,
)
from .dialogs import ConfirmDialog, NoticeDialog, StyledDialog
from .widgets import badge, colors, main_window_of


class _IssueRow(QFrame):
    def __init__(self, issue: ModIssue, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 9, 11, 9)
        layout.setSpacing(10)

        color = {
            "error": "red",
            "warning": "orange",
            "info": "blue",
        }.get(issue.severity, "gray")
        layout.addWidget(badge(issue.badge, color), 0, Qt.AlignTop)

        texts = QVBoxLayout()
        texts.setSpacing(2)
        title = QLabel(issue.title)
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        texts.addWidget(title)
        message = QLabel(issue.message)
        message.setObjectName("Tiny")
        message.setWordWrap(True)
        message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        texts.addWidget(message)
        if issue.filename:
            names = "、".join(
                dict.fromkeys(
                    item for item in [issue.filename, *issue.related] if item
                )
            )
            files = QLabel(names)
            files.setObjectName("Tiny")
            files.setWordWrap(True)
            files.setStyleSheet(f"color: {colors()['muted']};")
            texts.addWidget(files)
        layout.addLayout(texts, 1)


class ModHealthDialog(StyledDialog):
    def __init__(
        self,
        parent,
        issues: list[ModIssue],
        descriptors: list[ModDescriptor] | None = None,
        *,
        mods_dir: Path | None = None,
        game_version: str = "",
        loader: str = "",
        version_id: str = "",
        log_missing: list[str] | None = None,
        logs_checked: list[str] | None = None,
        crash_mode: bool = False,
        exit_code: int | None = None,
        runtime_seconds: float = 0.0,
    ) -> None:
        errors = sum(1 for item in issues if item.severity == "error")
        warnings = sum(1 for item in issues if item.severity == "warning")
        if crash_mode:
            title = (
                f"游戏异常退出 · {errors} 个错误 / {warnings} 个警告"
                if issues
                else "游戏异常退出 · 未发现明确问题"
            )
        else:
            title = (
                f"环境检查：{errors} 个错误 / {warnings} 个警告"
                if issues
                else "环境检查：没有发现问题"
            )
        super().__init__(
            parent,
            title,
            "warning" if (issues or crash_mode) else "check",
            colors()["red"] if (errors or crash_mode) else colors()["green"],
            width=720,
        )
        self.issues = list(issues)
        self.descriptors = list(descriptors or [])
        self.mods_dir = Path(mods_dir) if mods_dir else None
        self.game_version = str(game_version or "")
        self.loader = str(loader or "")
        self.version_id = str(version_id or "")
        self.crash_mode = bool(crash_mode)
        self.exit_code = exit_code
        self.runtime_seconds = float(runtime_seconds or 0)
        self.log_missing = [
            str(item) for item in (log_missing or []) if str(item).strip()
        ]
        self.logs_checked = [
            str(item) for item in (logs_checked or []) if str(item).strip()
        ]
        self.repair_backup = None
        self.dependency_fixes: list = []
        self.remaining_errors: list[str] = []
        self.ai_applied = False

        scope = QHBoxLayout()
        scope.setSpacing(6)
        scope.addWidget(QLabel("检查对象"))
        version_text = version_id or game_version or "未选择版本"
        scope.addWidget(badge(version_text, "blue"))
        scope.addWidget(badge(loader or "原版", "gray"))
        enabled = sum(1 for item in self.descriptors if item.valid)
        scope.addWidget(badge(f"{enabled} 个已启用 Mod", "gray"))
        if self.logs_checked:
            scope.addWidget(badge(f"已读 {len(self.logs_checked)} 份日志", "blue"))
        scope.addStretch(1)
        scope_widget = QWidget()
        scope_widget.setLayout(scope)
        self.body.addWidget(scope_widget)

        intro = QLabel(
            (
                f"本次游戏以代码 {self.exit_code} 退出"
                + (f"（运行约 {self.runtime_seconds:.0f} 秒）" if self.runtime_seconds else "")
                + "。下面读取 Mod 声明并解析最近的游戏日志；"
                "一键解决只把确认冲突的文件移入备份，缺的前置按当前版本补装，"
                "找不到匹配文件时不会乱装。"
            )
            if self.crash_mode
            else (
                "读取每个 Mod 的加载器、modId、前置与冲突声明，并解析最近一次"
                "游戏日志里的真实报错（缺前置、Mixin 冲突、Java 版本等）。"
                "检查本身不会改动文件；一键解决只把确认冲突的文件移入备份，"
                "缺的前置按当前游戏版本和加载器补装，找不到匹配文件时不会乱装。"
            )
        )
        intro.setObjectName("Muted")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        self.plan = None
        if (issues or self.log_missing) and self.mods_dir is not None:
            self.plan = build_repair_plan(
                self.mods_dir, self.descriptors, self.loader
            )
            self._merge_log_missing()
        if self.plan is not None and self.plan.actions:
            fixable = QLabel(
                f"自动修复：可移出 {len(self.plan.actions)} 个冲突文件并保留备份。"
            )
            fixable.setObjectName("Tiny")
            fixable.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(fixable)
        if self.plan is not None and self.plan.installable:
            names = "、".join(
                dict.fromkeys(item.modid for item in self.plan.installable)
            )
            installable = QLabel(
                f"自动补装：缺少前置 {len(self.plan.installable)} 项（{names}），"
                "会按当前游戏版本和加载器从 Modrinth 找匹配文件，"
                "找不到合适文件时不会乱装。"
            )
            installable.setObjectName("Tiny")
            installable.setWordWrap(True)
            installable.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(installable)
        if self.plan is not None and self.plan.updatable:
            updatable = QLabel(
                f"自动更新：{len(self.plan.updatable)} 个前置版本不符，"
                "一键解决会先检查有没有适配当前版本的更新。"
            )
            updatable.setObjectName("Tiny")
            updatable.setWordWrap(True)
            updatable.setStyleSheet(f"color: {colors()['text2']};")
            self.body.addWidget(updatable)
        if self.plan is not None and self.plan.manual:
            skipped = QLabel(
                f"另有 {len(self.plan.manual)} 项需要手动处理（需要取舍的冲突），"
                "会在修复后保留提示。"
            )
            skipped.setObjectName("Tiny")
            skipped.setWordWrap(True)
            skipped.setStyleSheet(f"color: {colors()['muted']};")
            self.body.addWidget(skipped)

        existing = latest_repair(self.mods_dir) if self.mods_dir else None
        if existing is not None:
            note = QLabel(
                f"已有一份修复备份（{existing.state}，"
                f"{len(existing.files)} 个文件）。启动游戏确认正常后可以在"
                " Mod 页面删除它。"
            )
            note.setObjectName("Tiny")
            note.setWordWrap(True)
            note.setStyleSheet(f"color: {colors()['muted']};")
            self.body.addWidget(note)

        if not issues and not self.log_missing:
            empty = QLabel(
                "日志里没有定位到明确原因。可以点“AI 深度诊断”，让模型结合完整"
                "日志继续分析；也可以先提高游戏内存，或禁用最近安装的 Mod 再试。"
                if self.crash_mode
                else "当前 mods 文件夹和最近的游戏日志都没有检测到明显问题，猫猫盖章。"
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
            for issue in issues:
                layout.addWidget(_IssueRow(issue, holder))
            layout.addStretch(1)
            scroll.setWidget(holder)
            self.body.addWidget(scroll, 1)

        if self.plan is not None and self.plan.auto_count:
            self.add_button(
                f"一键解决（{self.plan.auto_count}）",
                "Primary",
                self._repair,
            )
        self.add_button("AI 深度诊断", "Secondary", self._open_ai_diagnosis)
        self.add_button("复制检查报告", "Secondary", self._copy)
        self.add_button("关闭", "Secondary", self.reject)

    def _merge_log_missing(self) -> None:
        """把日志里点名缺失、但 jar 声明里没有体现的前置并入补装计划。"""
        if self.plan is None or not self.log_missing:
            return
        provided: set[str] = set()
        for desc in self.descriptors:
            if not desc.valid:
                continue
            provided.update(item.lower() for item in desc.modids)
            provided.update(item.lower() for item in desc.nested_provides)
        known = {
            item.modid.lower() for item in self.plan.blocked if item.modid
        }
        for name in self.log_missing:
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

    def _repair(self) -> None:
        if self.plan is None or not self.plan.auto_count or self.mods_dir is None:
            return
        details = "\n".join(
            f"· {item.path.name}：{item.reason}"
            for item in self.plan.actions[:8]
        )
        if len(self.plan.actions) > 8:
            details += f"\n…另有 {len(self.plan.actions) - 8} 个文件"
        if self.plan.installable:
            details += "\n\n补装前置：\n" + "\n".join(
                f"· {item.modid}" for item in self.plan.installable[:6]
            )
        if self.plan.updatable:
            details += "\n\n检查更新：\n" + "\n".join(
                f"· {name}" for name in self.plan.updatable[:6]
            )
        if self.plan.manual:
            details += "\n\n需要手动处理：\n" + "\n".join(
                f"· {item.message}" for item in self.plan.manual[:4]
            )
            if len(self.plan.manual) > 4:
                details += f"\n…另有 {len(self.plan.manual) - 4} 项"
        confirm = ConfirmDialog(
            self,
            "一键解决环境问题",
            "冲突文件会移到版本目录下的 .dkl-mod-backups，不会直接删除；"
            "缺失或版本不符的前置会按当前游戏版本和加载器从 Modrinth 找匹配"
            "文件补装。改动前请先关掉游戏。",
            primary_text="开始修复",
            icon_name="warning",
            details=details,
        )
        if not confirm.exec():
            return

        if self.plan.actions:
            try:
                self.repair_backup = apply_repair(
                    self.mods_dir, self.plan.actions
                )
            except (RepairError, OSError) as exc:
                NoticeDialog(
                    self,
                    "修复没有完成",
                    f"移出文件时出错：{exc}\n\n已尝试把移出的文件放回原位。",
                    button_text="知道了",
                    icon_name="warning",
                ).exec()
                return

        if self.plan.installable or self.plan.updatable:
            self._resolve_dependencies()

        NoticeDialog(
            self,
            "修复已完成",
            self._result_text(),
            button_text="知道了",
            icon_name="check",
        ).exec()
        self.accept()

    def _result_text(self) -> str:
        lines: list[str] = []
        if self.repair_backup is not None:
            lines.append(
                f"{len(self.repair_backup.files)} 个冲突文件已移入备份，"
                "不会影响还原。"
            )
        if self.dependency_fixes:
            lines.append(
                "已处理前置：\n"
                + "\n".join(f"· {item.message}" for item in self.dependency_fixes)
            )
        if self.remaining_errors:
            lines.append(
                "这些没能自动处理，需要手动处理：\n"
                + "\n".join(f"· {item}" for item in self.remaining_errors)
            )
        lines.append(
            "现在启动一次游戏确认；如果还有问题，可以在 Mod 页面还原备份。"
        )
        return "\n\n".join(lines)

    def _resolve_dependencies(self) -> None:
        progress = QProgressDialog(
            "正在补装前置…", "取消", 0, 100, self
        )
        progress.setWindowTitle("补装前置")
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(0)
        cancel_event = threading.Event()
        progress.canceled.connect(cancel_event.set)
        progress.setValue(0)
        # 补装前置要从 Modrinth 下载文件，放在 UI 线程会让整个启动器
        # 冻住十几秒（之前的卡顿看门狗里就是这段调用栈）。这里改成后台
        # 线程执行，用本地事件循环驱动进度条，界面仍然能重绘和取消。
        state: dict[str, object] = {
            "percent": 0,
            "message": "",
            "done": False,
        }
        fixes_holder: list = []
        errors_holder: list = []

        def on_progress(percent: int, message: str) -> None:
            state["percent"] = int(percent)
            state["message"] = str(message or "")

        def work() -> None:
            try:
                fixes, errors = resolve_dependencies(
                    self.mods_dir,
                    self.plan,
                    self.game_version,
                    self.loader,
                    progress_cb=on_progress,
                    cancel_event=cancel_event,
                )
                fixes_holder.extend(fixes)
                errors_holder.extend(errors)
            except Exception as exc:
                errors_holder.append(f"补装前置失败：{exc}")
            finally:
                state["done"] = True

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(80)

        def poll() -> None:
            progress.setValue(max(0, min(100, int(state["percent"]))))
            message = str(state["message"] or "")
            if message:
                progress.setLabelText(message)
            if state["done"]:
                loop.quit()

        timer.timeout.connect(poll)
        timer.start()
        progress.show()
        try:
            loop.exec()
        finally:
            timer.stop()
            progress.close()
        self.dependency_fixes = list(fixes_holder)
        self.remaining_errors = list(errors_holder)

    def _open_ai_diagnosis(self) -> None:
        from ..ai_diagnosis import collect_game_context
        from ..config import LOG_DIR
        from .ai_diagnosis_dialog import AIDiagnosisDialog

        if self.mods_dir is None:
            return
        main = main_window_of(self)
        config = getattr(main, "config", None)
        mods_dir = self.mods_dir

        def build():
            memory = 0
            if config is not None and self.version_id:
                try:
                    memory = int(config.memory_for(self.version_id) or 0)
                except Exception:
                    memory = 0
            return collect_game_context(
                mods_dir=mods_dir,
                game_dir=mods_dir.parent,
                log_dir=LOG_DIR,
                version_id=self.version_id,
                game_version=self.game_version,
                loader=self.loader,
                memory_mb=memory,
                exit_code=self.exit_code,
                runtime_seconds=self.runtime_seconds,
            )

        dialog = AIDiagnosisDialog(
            self,
            build,
            title="AI 深度诊断",
            intro=(
                "AI 会读取当前版本的 Mod 清单、最近日志和环境检查结果，"
                "给出原因与处理方案；勾选确认后才会执行，移出的文件会先备份。"
            ),
            main_config=config,
        )
        dialog.exec()
        if dialog.applied_any:
            self.ai_applied = True
            self.accept()

    def _copy(self) -> None:
        lines = ["Darkitten Launcher Mod 环境检查"]
        if self.logs_checked:
            lines.append("已读取日志：" + "、".join(self.logs_checked))
        if not self.issues:
            lines.append("没有发现问题。")
        for issue in self.issues:
            lines.append(f"[{issue.badge}] {issue.title}")
            lines.append(f"  {issue.message}")
            if issue.filename:
                lines.append(f"  文件：{issue.filename}")
        if self.plan is not None:
            for item in self.plan.blocked:
                lines.append(f"[需处理] {item.message}")
        QApplication.clipboard().setText("\n".join(lines))
