"""伴侣模组安装窗：选一个 1.21.11 Fabric 实例，检查前置并一键补齐。"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from .. import companion, oc
from ..config import DEFAULT_UPDATE_URL
from ..workers import (
    CompanionInstallWorker,
    CompanionManifestWorker,
    CompanionPlanWorker,
)
from . import icons, theme
from .dialogs import ConfirmDialog, StyledDialog
from .download_center import TASK_CANCELLED, TASK_SUCCESS, DownloadTask
from .widgets import badge, repolish

STATE_LABELS = {
    companion.STATE_OK: ("已就绪", "green"),
    companion.STATE_MISSING: ("缺失", "gray"),
    companion.STATE_OUTDATED: ("可更新", "orange"),
    companion.STATE_UNKNOWN: ("未知", "gray"),
}

COMPANION_TASK_TYPE = "companion"


def _set_badge(label: QLabel, text: str, kind: str) -> None:
    label.setText(text)
    label.setProperty("badge", kind)
    repolish(label)


class CompanionDialog(StyledDialog):
    def __init__(self, main, parent: QWidget | None = None) -> None:
        super().__init__(parent, "伴侣模组 · LFELKEEA", "paw", width=560)
        self.main = main
        self._release: companion.CompanionRelease | None = None
        self._targets: list[companion.TargetVersion] = []
        self._plan: companion.InstallPlan | None = None
        self._manifest_error = ""
        self._manifest_worker: CompanionManifestWorker | None = None
        self._plan_worker: CompanionPlanWorker | None = None
        self._task_id: int | None = None
        self._last_message = ""
        self._last_progress_at = 0.0
        self._pending_result_message = ""
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(2000)
        self._tick_timer.timeout.connect(self._tick)
        self._build()
        self.main.download_center.task_progress.connect(self._on_task_progress)
        self.main.download_center.task_finished.connect(self._on_task_finished)
        self._load_targets()
        self._refresh_gate()
        self._restore_task()
        self._start_manifest()
        self.adjustSize()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        hero = QFrame()
        hero.setObjectName("SoftCard")
        hero.setAttribute(Qt.WA_StyledBackground, True)
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(14, 12, 14, 12)
        hero_layout.setSpacing(12)

        art = QLabel()
        art.setFixedSize(64, 64)
        art.setAlignment(Qt.AlignCenter)
        art.setStyleSheet(
            f"background: {theme.colors()['accent_soft']}; border-radius: 16px;"
        )
        image_path = icons.ASSETS_DIR / "chibi_face.png"
        if image_path.is_file():
            art.setPixmap(
                QPixmap(str(image_path)).scaled(
                    58, 58, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
            )
        else:
            art.setPixmap(icons.pixmap("paw", theme.colors()["accent"], 30))
        hero_layout.addWidget(art)

        texts = QVBoxLayout()
        texts.setSpacing(4)
        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name = QLabel("恶魔小猫伴侣")
        name.setObjectName("H2")
        self.version_badge = badge("检查中", "gray")
        name_row.addWidget(name)
        name_row.addWidget(self.version_badge)
        name_row.addStretch(1)
        texts.addLayout(name_row)
        intro = QLabel(
            "把 LFELKEEA 装进游戏。她和启动器共用同一份记忆与好感度，"
            "说话也是同一个活人内核。"
        )
        intro.setObjectName("Tiny")
        intro.setWordWrap(True)
        texts.addWidget(intro)
        hero_layout.addLayout(texts, 1)
        self.body.addWidget(hero)

        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        target_label = QLabel("安装到")
        target_label.setObjectName("Tiny")
        target_row.addWidget(target_label)
        self.target_combo = QComboBox()
        self.target_combo.setMinimumWidth(300)
        self.target_combo.currentIndexChanged.connect(self._on_target_changed)
        target_row.addWidget(self.target_combo, 1)
        self.body.addLayout(target_row)

        self.target_hint = QLabel("")
        self.target_hint.setObjectName("Tiny")
        self.target_hint.setWordWrap(True)
        self.body.addWidget(self.target_hint)

        self.rows_box = QVBoxLayout()
        self.rows_box.setSpacing(4)
        self.body.addLayout(self.rows_box)

        self.gate_label = QLabel("")
        self.gate_label.setObjectName("Tiny")
        self.gate_label.setWordWrap(True)
        self.body.addWidget(self.gate_label)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.body.addWidget(self.progress)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Tiny")
        self.status_label.setWordWrap(True)
        self.body.addWidget(self.status_label)

        self.folder_btn = self.add_button("打开 mods 文件夹", "Ghost", self._open_mods)
        self.refresh_btn = self.add_button("重新检查", "Ghost", self._start_plan)
        self.action_btn = self.add_button("检查中…", "Primary", self._primary)
        self.action_btn.setEnabled(False)

    # ------------------------------------------------------------------
    def _affinity(self) -> int:
        try:
            return int(oc.load_memory().get("affinity") or 0)
        except Exception:
            return 0

    def _gate_open(self) -> bool:
        developer = bool(getattr(self.main.config, "developer_unlocked", False))
        return companion.unlocked(self._affinity(), developer)

    def _refresh_gate(self) -> None:
        if self._gate_open():
            self.gate_label.setText("")
            self.gate_label.hide()
            return
        self.gate_label.setText(
            f"好感度达到 {companion.MIN_AFFINITY} 后解锁下载（当前 {self._affinity()}）。"
            "多和她说话、在游戏里一起行动都会涨。"
        )
        self.gate_label.show()

    # ------------------------------------------------------------------
    def _load_targets(self) -> None:
        self._targets = companion.list_targets(self.main.config)
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        for target in self._targets:
            self.target_combo.addItem(target.label, target.id)
        self.target_combo.blockSignals(False)
        preferred = str(getattr(self.main, "selected_version", "") or "")
        if preferred:
            for index, target in enumerate(self._targets):
                if target.id == preferred:
                    self.target_combo.setCurrentIndex(index)
                    break
        if not self._targets:
            self.target_hint.setText(
                "还没有 1.21.11 的 Fabric 实例。先在首页安装一个 1.21.11 的 "
                "Fabric 版本，再回来装伴侣模组。"
            )
            self.action_btn.setText("安装缺失项")
            self.action_btn.setEnabled(False)
        else:
            self.target_hint.setText("")

    def _current_target(self) -> companion.TargetVersion | None:
        index = self.target_combo.currentIndex()
        if 0 <= index < len(self._targets):
            return self._targets[index]
        return None

    # ------------------------------------------------------------------
    def _restore_task(self) -> None:
        for task in self.main.download_center.active_tasks():
            if str(task.content_type) != COMPANION_TASK_TYPE:
                continue
            self._task_id = task.id
            self._last_message = task.message
            self._last_progress_at = time.monotonic()
            self.progress.show()
            self.progress.setValue(task.progress)
            self.status_label.setText(task.message)
            self.action_btn.setText("取消安装")
            self.action_btn.setEnabled(True)
            self.refresh_btn.setEnabled(False)
            self._tick_timer.start()
            return

    def _start_manifest(self) -> None:
        url = str(self.main.config.update_url or DEFAULT_UPDATE_URL)
        self._manifest_worker = CompanionManifestWorker(url, self)
        self._manifest_worker.ready.connect(self._on_manifest)
        self._manifest_worker.start()

    def _on_manifest(self, release, error: str) -> None:
        self._manifest_worker = None
        self._manifest_error = str(error or "")
        self._release = release if isinstance(release, companion.CompanionRelease) else None
        if self._release is not None:
            _set_badge(self.version_badge, f"v{self._release.version}", "purple")
        else:
            _set_badge(self.version_badge, "清单不可用", "gray")
        if self._current_target() is not None:
            self._start_plan()

    def _on_target_changed(self, _index: int) -> None:
        self._start_plan()

    def _start_plan(self) -> None:
        if self._task_id is not None:
            return
        target = self._current_target()
        if target is None:
            return
        self._plan = None
        self.refresh_btn.setEnabled(False)
        self.action_btn.setEnabled(False)
        self.action_btn.setText("检查中…")
        self.status_label.setText("正在检查前置…")
        self.progress.setValue(0)
        self._plan_worker = CompanionPlanWorker(target, self._release, self)
        self._plan_worker.ready.connect(self._on_plan)
        self._plan_worker.start()

    def _on_plan(self, plan, error: str) -> None:
        self._plan_worker = None
        self.refresh_btn.setEnabled(True)
        if error:
            self.status_label.setText(f"检查失败：{error}")
            self._render_rows([])
            self.action_btn.setText("重新检查")
            self.action_btn.setEnabled(True)
            return
        self._plan = plan if isinstance(plan, companion.InstallPlan) else None
        if self._plan is None:
            self.status_label.setText("检查失败：没有拿到结果")
            self.action_btn.setEnabled(False)
            return
        self._render_rows(self._plan.items)
        pending = self._plan.pending
        problems = self._plan.problems
        if pending:
            self.action_btn.setText(f"安装缺失项（{len(pending)}）")
        else:
            self.action_btn.setText("安装缺失项")
        self._refresh_gate()
        self.action_btn.setEnabled(bool(pending) and self._gate_open())
        self.refresh_btn.setEnabled(True)
        if pending:
            self.status_label.setText(
                "还缺 "
                + "、".join(item.title for item in pending)
                + "，点右下角一键补齐。"
            )
        elif problems:
            self.status_label.setText("；".join(problems))
        else:
            self.status_label.setText("依赖都齐了，启动游戏就能在游戏里见到她。")

    def _render_rows(self, items) -> None:
        while self.rows_box.count():
            entry = self.rows_box.takeAt(0)
            widget = entry.widget()
            if widget is not None:
                widget.deleteLater()
        for item in items:
            row = QFrame()
            row.setObjectName("SoftCard")
            row.setAttribute(Qt.WA_StyledBackground, True)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(10, 6, 10, 6)
            layout.setSpacing(8)
            title = QLabel(item.title)
            title.setObjectName("DialogText")
            layout.addWidget(title, 1)
            note = QLabel(item.note or (f"v{item.installed}" if item.installed else ""))
            note.setObjectName("Tiny")
            note.setWordWrap(True)
            layout.addWidget(note)
            text, kind = STATE_LABELS.get(item.state, ("未知", "gray"))
            layout.addWidget(badge(text, kind))
            self.rows_box.addWidget(row)

    # ------------------------------------------------------------------
    def _primary(self) -> None:
        if self._task_id is not None:
            self.action_btn.setEnabled(False)
            self.action_btn.setText("正在取消…")
            self.main.download_center.cancel(self._task_id)
            return
        self._start_install()

    def _start_install(self) -> None:
        if self._plan is None or not self._plan.pending:
            return
        if not self._gate_open():
            self._refresh_gate()
            return
        worker = CompanionInstallWorker(
            self._plan,
            threads=int(getattr(self.main.config, "download_threads", 8) or 8),
        )

        def adapter(ok, message, detail) -> tuple[bool, str, str]:
            text = str(message or "")
            if detail:
                text = (text + "\n还需要处理：" + str(detail)).strip()
            # 下载中心成功时会统一把 message 覆盖成“下载完成”，
            # 这里把 worker 的原始结果留住，结束时优先显示。
            self._pending_result_message = text
            return bool(ok), text, ""

        task = self.main.download_center.start_worker(
            worker,
            title="伴侣模组",
            content_type=COMPANION_TASK_TYPE,
            target=self._plan.target.mods_dir,
            source="companion",
            finished_adapter=adapter,
            forward_log=False,
        )
        self._task_id = task.id
        self._last_message = "正在下载…"
        self._last_progress_at = time.monotonic()
        self.progress.setValue(1)
        self.progress.show()
        self.status_label.setText("正在下载…")
        self.action_btn.setText("取消安装")
        self.action_btn.setEnabled(True)
        self.refresh_btn.setEnabled(False)
        self._tick_timer.start()

    def _tick(self) -> None:
        if self._task_id is None:
            self._tick_timer.stop()
            return
        idle = time.monotonic() - self._last_progress_at
        if idle >= 8:
            self.status_label.setText(
                f"{self._last_message}（已等待 {int(idle)} 秒，网络较慢时"
                "会自动换线路）"
            )

    def _on_task_progress(self, task_id: int, percent: int, message: str) -> None:
        if self._task_id is None or int(task_id) != self._task_id:
            return
        self._last_progress_at = time.monotonic()
        self._last_message = str(message or "")
        self.progress.show()
        self.progress.setValue(max(0, min(100, int(percent))))
        self.status_label.setText(self._last_message)

    def _on_task_finished(self, task: DownloadTask) -> None:
        if self._task_id is None or task.id != self._task_id:
            return
        self._task_id = None
        self._tick_timer.stop()
        self.progress.hide()
        self.refresh_btn.setEnabled(True)
        if task.status == TASK_SUCCESS:
            text = self._pending_result_message or task.message or "伴侣模组已装好"
            self._pending_result_message = ""
            self.status_label.setText(text)
            self.main.toast("伴侣模组已装好", "success")
            self._start_plan()
            return
        self.status_label.setText(task.message or "安装失败")
        self.action_btn.setText("重试安装")
        self.action_btn.setEnabled(self._plan is not None)
        if task.status == TASK_CANCELLED:
            self.main.toast("伴侣模组下载已取消", "info")
        else:
            self.main.toast(task.message or "伴侣模组安装失败", "error")

    # ------------------------------------------------------------------
    def _open_mods(self) -> None:
        target = self._current_target()
        if target is None:
            return
        if not target.mods_dir.is_dir():
            self.main.toast("这个实例还没有 mods 目录，先启动一次游戏再回来", "error")
            return
        self.main.open_path(target.mods_dir)

    def reject(self) -> None:
        if self._task_id is not None:
            confirm = ConfirmDialog(
                self,
                "停止安装",
                "伴侣模组还在下载，关闭窗口会停止本次下载。确定停止吗？",
                "停止并关闭",
                "继续安装",
                "warning",
            )
            if not confirm.exec():
                return
            self.main.download_center.cancel(self._task_id)
            self.main.toast("伴侣模组下载已取消", "info")
            self._task_id = None
            self._tick_timer.stop()
        for worker in (self._manifest_worker, self._plan_worker):
            if worker is not None:
                try:
                    worker.deleteLater()
                except Exception:
                    pass
        self._manifest_worker = None
        self._plan_worker = None
        super().reject()
