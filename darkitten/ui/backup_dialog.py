from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..backups import (
    BackupEntry,
    delete_entries,
    restore_entry,
    scan_backups,
    size_text,
    summarize,
)
from ..workers import safe_emit
from .dialogs import ConfirmDialog, StyledDialog
from .widgets import badge, colors, icon_button

KIND_COLORS = {
    "snapshot": "blue",
    "optimize": "green",
    "optimize_restored": "gray",
    "mod_repair": "orange",
    "ai_game": "purple",
    "ai_server": "purple",
    "mod_update": "blue",
    "addon_update": "blue",
    "server_health": "orange",
    "server_config": "orange",
    "launcher_update": "gray",
    "launcher_config": "gray",
    "launcher_package": "gray",
    "launcher_staging": "gray",
    "world_import": "green",
}


class _ScanWorker(QObject):
    finished = Signal(bool, str, object)

    def __init__(self, config, version_ids, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.config = config
        self.version_ids = list(version_ids or [])

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            entries = scan_backups(self.config, self.version_ids)
        except Exception as exc:
            safe_emit(self.finished, False, str(exc), None)
        else:
            safe_emit(self.finished, True, "", entries)


class _RestoreWorker(QObject):
    finished = Signal(bool, str)

    def __init__(self, entry: BackupEntry, config, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.entry = entry
        self.config = config

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            message = restore_entry(self.entry, self.config)
        except Exception as exc:
            safe_emit(self.finished, False, str(exc))
        else:
            safe_emit(self.finished, True, message)


class _DeleteWorker(QObject):
    finished = Signal(bool, str)

    def __init__(self, entries, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.entries = list(entries)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        deleted, errors = delete_entries(self.entries)
        if errors:
            message = f"已移入回收站 {deleted} 份，失败 {len(errors)} 份：\n" + "\n".join(errors)
            safe_emit(self.finished, False, message)
        else:
            safe_emit(self.finished, True, f"已把 {deleted} 份备份移入系统回收站。")


def _muted(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("Tiny")
    label.setStyleSheet(f"color: {colors()['text2']};")
    label.setToolTip(text)
    return label


def _notify_toast(main, message: str, kind: str = "info") -> None:
    """找到真正带 toast 的对象。

    备份管理是从设置页打开的，对话框拿到的 main 是 SettingsPage，
    它没有 toast，直接调用会抛 AttributeError 让整个启动器退出。
    """
    target = main
    for _ in range(3):
        if target is None:
            return
        callback = getattr(target, "toast", None)
        if callable(callback):
            try:
                callback(message, kind)
            except Exception:
                pass
            return
        target = getattr(target, "main", None)


class _BackupRow(QFrame):
    def __init__(
        self,
        entry: BackupEntry,
        on_toggle,
        on_restore,
        on_open,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.entry = entry
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(10)

        self.check = QCheckBox()
        self.check.toggled.connect(lambda _checked: on_toggle())
        layout.addWidget(self.check)

        texts = QVBoxLayout()
        texts.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        title = QLabel(entry.title)
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        title_row.addWidget(title)
        title_row.addWidget(
            badge(entry.kind_label, KIND_COLORS.get(entry.kind, "gray"))
        )
        title_row.addStretch(1)
        texts.addLayout(title_row)

        detail = f"{entry.target} · {entry.created_text}"
        if entry.files:
            detail += f" · {entry.files} 个文件"
        if entry.size_bytes:
            detail += f" · {size_text(entry.size_bytes)}"
        if entry.note:
            detail += f" · {entry.note}"
        texts.addWidget(_muted(detail))
        path_label = _muted(str(entry.path))
        path_label.setWordWrap(True)
        texts.addWidget(path_label)
        layout.addLayout(texts, 1)

        open_btn = icon_button("folder", "打开备份目录", size=28, icon_size=14)
        open_btn.clicked.connect(lambda: on_open(entry))
        layout.addWidget(open_btn)

        if entry.restorable:
            restore = icon_button("restore", "还原这份备份", size=28, icon_size=14)
            restore.clicked.connect(lambda: on_restore(entry))
            layout.addWidget(restore)


class BackupManagerDialog(StyledDialog):
    """汇总启动器产生的全部备份，支持还原、单份/批量/一键删除。"""

    def __init__(self, main, config, version_ids) -> None:
        super().__init__(main, "备份管理", "log", width=760)
        self.main = main
        self.config = config
        self.version_ids = list(version_ids or [])
        self.entries: list[BackupEntry] = []
        self._rows: list[tuple[QCheckBox, BackupEntry]] = []
        self._scan_worker: _ScanWorker | None = None
        self._restore_worker: _RestoreWorker | None = None
        self._delete_worker: _DeleteWorker | None = None

        intro = QLabel(
            "这里汇总启动器产生的全部备份：世界快照、一键优化、Mod 修复、"
            "AI 诊断、Mod/插件更新、服务端健康检查与配置备份、启动器更新备份、"
            "启动器配置、更新包和世界导入备份。每份备份都会显示实际路径，"
            "删除操作只会移入系统回收站，随时可以从回收站找回。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        summary_row = QHBoxLayout()
        summary_row.setSpacing(8)
        self.summary_label = QLabel("正在扫描备份…")
        self.summary_label.setObjectName("Tiny")
        summary_row.addWidget(self.summary_label, 1)
        self.select_all = QCheckBox("全选")
        self.select_all.toggled.connect(self._on_select_all)
        summary_row.addWidget(self.select_all)
        self.body.addLayout(summary_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(380)
        scroll.setMaximumHeight(440)
        holder = QWidget()
        self.list_layout = QVBoxLayout(holder)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(8)
        scroll.setWidget(holder)
        self.body.addWidget(scroll, 1)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Tiny")
        self.status_label.setWordWrap(True)
        self.body.addWidget(self.status_label)

        self.refresh_btn = self.add_button("刷新", "Ghost", self._reload)
        self.delete_all_btn = self.add_button("一键删除全部", "Danger", self._delete_all)
        self.restore_btn = self.add_button("还原所选", "Secondary", self._restore_selected)
        self.delete_btn = self.add_button("删除所选", "Danger", self._delete_selected)
        self.add_button("关闭", "Secondary", self.reject)
        self._update_actions()
        self._reload()

    # ------------------------------------------------------------------
    def _clear_list(self) -> None:
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []

    def _reload(self) -> None:
        if self._scan_worker is not None:
            return
        self.status_label.setText("正在扫描备份，备份较大时可能需要几秒…")
        self.summary_label.setText("正在扫描备份…")
        self.refresh_btn.setEnabled(False)
        self.restore_btn.setEnabled(False)
        self.delete_btn.setEnabled(False)
        self.delete_all_btn.setEnabled(False)
        self.select_all.setEnabled(False)
        worker = _ScanWorker(self.config, self.version_ids, parent=self)
        self._scan_worker = worker
        worker.finished.connect(self._on_scanned)
        worker.start()

    def _on_scanned(self, success: bool, message: str, entries) -> None:
        self._scan_worker = None
        self.refresh_btn.setEnabled(True)
        self._clear_list()
        if not success:
            self.entries = []
            self.summary_label.setText("扫描失败")
            self.status_label.setText(message)
            self._update_actions()
            return
        self.entries = list(entries or [])
        if not self.entries:
            empty = QLabel(
                "还没有任何备份。创建快照、优化、更新 Mod、修改服务端配置"
                "或导入世界后，备份会出现在这里。"
            )
            empty.setObjectName("Muted")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            empty.setMinimumHeight(120)
            self.list_layout.addWidget(empty)
            self.summary_label.setText("共 0 份备份")
            self.status_label.setText("")
            self._update_actions()
            return
        count, total = summarize(self.entries)
        self.summary_label.setText(
            f"共 {count} 份备份 · 合计 {size_text(total)} · 勾选后可批量删除"
        )
        self.status_label.setText("")
        for entry in self.entries:
            row = _BackupRow(
                entry,
                self._update_actions,
                self._restore_entry,
                self._open_entry,
            )
            self._rows.append((row.check, entry))
            self.list_layout.addWidget(row)
        self.list_layout.addStretch(1)
        self.select_all.setEnabled(True)
        self._update_actions()

    def _selected_entries(self) -> list[BackupEntry]:
        return [entry for check, entry in self._rows if check.isChecked()]

    def _on_select_all(self, checked: bool) -> None:
        for check, _entry in self._rows:
            check.blockSignals(True)
            check.setChecked(bool(checked))
            check.blockSignals(False)
        self._update_actions()

    def _update_actions(self) -> None:
        if not hasattr(self, "restore_btn"):
            return
        selected = self._selected_entries()
        self.restore_btn.setEnabled(
            len(selected) == 1 and selected[0].restorable
        )
        self.delete_btn.setEnabled(bool(selected))
        self.delete_all_btn.setEnabled(bool(self.entries))
        if self._rows:
            all_selected = len(selected) == len(self._rows)
            self.select_all.blockSignals(True)
            self.select_all.setChecked(all_selected)
            self.select_all.blockSignals(False)

    def _open_entry(self, entry: BackupEntry) -> None:
        target = entry.path if entry.path.is_dir() else entry.path.parent
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ------------------------------------------------------------------
    def _restore_selected(self) -> None:
        selected = self._selected_entries()
        if len(selected) == 1:
            self._restore_entry(selected[0])

    def _restore_entry(self, entry: BackupEntry) -> None:
        if not entry.restorable:
            return
        warnings: list[str] = []
        if entry.kind == "snapshot":
            message = (
                "会用快照里的文件覆盖当前版本的同名文件。"
                "快照之外新建的世界或配置会保留。"
            )
        elif entry.kind == "optimize":
            message = (
                "会撤销这个版本的一键优化：恢复内存、JVM、画面参数，"
                "并把启动器安装的优化 Mod 移出。"
            )
        elif entry.kind == "optimize_restored":
            message = "会把之前移出的优化 Mod/光影/材质放回对应目录；同名文件不会覆盖。"
        elif entry.kind == "mod_repair":
            message = "会把修复时移出的 Mod 放回 mods 目录；同名文件不会覆盖。"
        elif entry.kind == "world_import":
            message = (
                "会把这个导入前的旧存档恢复成原来的名字；"
                "当前同名存档会先移入系统回收站。"
            )
        elif entry.kind == "launcher_update":
            message = (
                "会用这份备份覆盖当前启动器代码。"
                "还原完成后需要重启启动器才会生效。"
            )
        elif entry.kind == "server_config":
            message = (
                "会用这份备份覆盖当前服务端配置文件；"
                "当前同名文件会先移入系统回收站。"
                "如果服务端正在运行，请先停止或重启后再确认效果。"
            )
        elif entry.kind == "launcher_config":
            message = (
                "会用这份备份覆盖当前启动器配置 config.json；"
                "当前配置会先移入系统回收站。还原后需要重启启动器才会生效。"
            )
        else:
            message = "会把备份里的文件移回原来的目录；同名文件会先保存在备份目录的 conflicts 子目录。"
        if entry.kind in ("optimize", "launcher_update", "server_config", "launcher_config"):
            warnings.append("这类操作会改变当前运行环境，请确认后再继续。")
        details = (
            f"类型：{entry.kind_label}\n"
            f"范围：{entry.target}\n"
            f"时间：{entry.created_text}\n"
            f"内容：{entry.files} 个文件 · {size_text(entry.size_bytes)}"
            + (f"\n备注：{entry.note}" if entry.note else "")
            + ("\n\n" + "\n".join(warnings) if warnings else "")
        )
        dialog = ConfirmDialog(
            self,
            "还原备份",
            message,
            primary_text="还原",
            secondary_text="取消",
            icon_name="restore",
            icon_color=colors()["accent"],
            details=details,
        )
        if not dialog.exec():
            return
        worker = _RestoreWorker(entry, self.config, parent=self)
        self._restore_worker = worker
        self.status_label.setText("正在还原…")
        self._set_busy(True)
        worker.finished.connect(self._on_restored)
        worker.start()

    def _on_restored(self, success: bool, message: str) -> None:
        self._restore_worker = None
        self._set_busy(False)
        self.status_label.setText(message)
        # 先刷新列表：提示只是锦上添花，不能因为提示失败挡住刷新。
        self._reload()
        if success:
            _notify_toast(self.main, message, "success")
        else:
            _notify_toast(self.main, f"还原失败：{message}", "error")

    # ------------------------------------------------------------------
    def _delete_selected(self) -> None:
        self._confirm_delete(self._selected_entries())

    def _delete_all(self) -> None:
        self._confirm_delete(list(self.entries))

    def _confirm_delete(self, entries: list[BackupEntry]) -> None:
        if not entries:
            return
        _count, total = summarize(entries)
        names = [f"{entry.kind_label} · {entry.target} · {entry.created_text}" for entry in entries[:6]]
        if len(entries) > 6:
            names.append(f"…… 以及另外 {len(entries) - 6} 份")
        warning = ""
        if any(entry.kind == "optimize" for entry in entries):
            warning += "\n其中包含一键优化备份，删除后该版本将无法再撤销优化。"
        if any(entry.kind == "launcher_update" for entry in entries):
            warning += "\n其中包含启动器更新备份，删除后无法回退到旧代码。"
        if any(entry.kind == "launcher_config" for entry in entries):
            warning += "\n其中包含启动器配置备份，删除后无法找回旧设置。"
        if any(entry.kind == "server_config" for entry in entries):
            warning += "\n其中包含服务端配置备份，删除后无法回退这些配置。"
        if any(entry.kind == "launcher_package" for entry in entries):
            warning += "\n其中包含启动器更新包，删除后下次更新会重新下载。"
        dialog = ConfirmDialog(
            self,
            "删除备份",
            f"将把 {len(entries)} 份备份移入系统回收站，不会动当前游戏文件。"
            "之后可以随时从回收站找回。",
            primary_text="移入回收站",
            secondary_text="取消",
            icon_name="trash",
            icon_color=colors()["red"],
            details="\n".join(names)
            + f"\n\n合计：{size_text(total)}"
            + warning,
        )
        if not dialog.exec():
            return
        worker = _DeleteWorker(entries, parent=self)
        self._delete_worker = worker
        self.status_label.setText("正在删除备份…")
        self._set_busy(True)
        worker.finished.connect(self._on_deleted)
        worker.start()

    def _on_deleted(self, success: bool, message: str) -> None:
        self._delete_worker = None
        self._set_busy(False)
        self.status_label.setText(message)
        # 先刷新列表，删除失败时也能把残留项重新扫描出来。
        self._reload()
        _notify_toast(self.main, message, "success" if success else "error")

    def _set_busy(self, busy: bool) -> None:
        self.refresh_btn.setEnabled(not busy)
        for check, _entry in self._rows:
            check.setEnabled(not busy)
        if busy:
            self.restore_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            self.delete_all_btn.setEnabled(False)
            self.select_all.setEnabled(False)
        else:
            self._update_actions()
