from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..config import APP_DIR
from ..curseforge_pack import (
    CurseForgePackInfo,
    inspect_curseforge_pack,
    looks_like_curseforge_pack,
)
from ..modrinth_pack import (
    ModrinthPackInfo,
    inspect_modrinth_pack,
    looks_like_modrinth_pack,
)
from ..packs import (
    CONTENT_LABELS,
    PACK_EXTENSION,
    PackInfo,
    PackOptions,
    check_runtime_files,
    human_size,
    inspect_pack,
    normalize_version_id,
    unique_version_id,
)
from ..paths import version_game_dir
from ..stage_timing import StageEtaTracker
from ..versions import resolve_version
from ..workers import (
    CurseForgePackImportWorker,
    ModrinthPackImportWorker,
    PackExportWorker,
    PackFetchWorker,
    PackImportWorker,
)
from . import icons
from .dialogs import ConfirmDialog, StyledDialog
from .download_center import TASK_CANCELLED, DownloadTask, TASK_SUCCESS
from .widgets import badge, colors


def _pack_wrapper_resumable(version_dir: Path, version_id: str) -> bool:
    """上一次导入中断留下的版本骨架（只有 inheritsFrom）可以继续导入。"""
    path = version_dir / f"{version_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return False
    if not isinstance(data, dict) or str(data.get("id") or "") != version_id:
        return False
    return bool(
        data.get("inheritsFrom")
        and not data.get("libraries")
        and not data.get("mainClass")
    )


def _count_files(root: Path) -> int:
    if not root.is_dir():
        return 0
    count = 0
    try:
        for path in root.rglob("*"):
            if path.is_file():
                count += 1
    except OSError:
        pass
    return count


def _inspect_pack_file(path: Path) -> tuple[str, object | None, str]:
    """识别整合包类型并读取清单；返回 (kind, info, error)。

    这个函数会打开 ZIP、必要时把 HMCL 内层 mrpack 流式解到缓存，
    大文件时耗时明显，必须放在后台线程里跑。
    """
    dkl_error: Exception | None = None
    try:
        info = inspect_pack(path)
    except Exception as exc:
        dkl_error = exc
    else:
        return "dkl", info, ""

    if looks_like_modrinth_pack(path):
        try:
            return "modrinth", inspect_modrinth_pack(path), ""
        except Exception as exc:
            return "", None, f"Modrinth 整合包无法导入：{exc}"
    if looks_like_curseforge_pack(path):
        try:
            return "curseforge", inspect_curseforge_pack(path), ""
        except Exception as exc:
            return "", None, f"CurseForge 整合包无法导入：{exc}"

    # HMCL 导出包：内层还套着一个 mrpack，先解到缓存再按 Modrinth
    # 包导入，外层 exe 与配置忽略。
    from ..local_import import nested_modrinth_pack

    nested = nested_modrinth_pack(path)
    if nested is not None:
        try:
            return "modrinth", inspect_modrinth_pack(nested), ""
        except Exception as exc:
            return "", None, f"HMCL 整合包无法导入：{exc}"
    return "", None, str(dkl_error or "无法识别这个整合包")


class _PackInspectWorker(QObject):
    """后台识别整合包，避免大 ZIP / HMCL 包把窗口卡住。"""

    ready = Signal(str, object, str)

    def __init__(self, path: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.path = Path(path)

    def start(self) -> None:
        threading.Thread(
            target=self._run, name="dkl-pack-inspect", daemon=True
        ).start()

    def _run(self) -> None:
        try:
            kind, info, error = _inspect_pack_file(self.path)
        except Exception as exc:  # 兜底，绝不让后台线程静默死掉
            kind, info, error = "", None, str(exc)
        self.ready.emit(kind, info, error)


class _OfflineIncompleteDialog(StyledDialog):
    """完整离线文件不全时，让用户选择补齐、降级轻量包或取消。"""

    REPAIR = "repair"
    LIGHT = "light"

    def __init__(self, parent: QWidget, report) -> None:
        super().__init__(
            parent,
            "完整离线包缺少文件",
            "warning",
            colors()["orange"],
            width=520,
        )
        self.choice = ""
        text = QLabel(
            "当前版本还缺少运行所需的文件，直接导出会得到一个宣传为"
            "完整离线、实际导入后仍要联网的包。"
        )
        text.setObjectName("DialogText")
        text.setWordWrap(True)
        self.body.addWidget(text)

        detail = QFrame()
        detail.setObjectName("SoftCard")
        detail.setAttribute(Qt.WA_StyledBackground, True)
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(12, 10, 12, 10)
        summary = QLabel(
            report.summary()
            + "\n\n"
            + "\n".join(report.detail_lines(8))
        )
        summary.setObjectName("Tiny")
        summary.setWordWrap(True)
        detail_layout.addWidget(summary)
        self.body.addWidget(detail)

        hint = QLabel(
            "「补齐后打包」会先通过当前下载线路补齐缺失文件，再重新检查；"
            "「改为轻量包」只带整合包内容，导入时再联网补齐。"
        )
        hint.setObjectName("Tiny")
        hint.setWordWrap(True)
        self.body.addWidget(hint)

        self.add_button("取消", "Secondary", self.reject)
        self.add_button(
            "改为轻量包", "Secondary", lambda: self._choose(self.LIGHT)
        )
        self.add_button(
            "补齐后打包", "Primary", lambda: self._choose(self.REPAIR)
        )

    def _choose(self, choice: str) -> None:
        self.choice = choice
        self.accept()


class PackExportDialog(StyledDialog):
    """把当前版本连同 mods / config 打包成 .dklpack。"""

    def __init__(self, main, version_id: str) -> None:
        super().__init__(main, "打包带走", "package", colors()["accent"], width=570)
        self.main = main
        self.version_id = version_id
        self._worker: PackExportWorker | None = None
        self._busy = False
        self._result_path = ""
        self._base_pack: Path | None = None
        self._stage_eta = StageEtaTracker()

        run_dir = version_game_dir(
            self.main.config.game_path,
            version_id,
            self.main.config.version_isolation,
        )
        mods = _count_files(run_dir / "mods")
        configs = _count_files(run_dir / "config") + _count_files(
            run_dir / "defaultconfigs"
        )

        intro = QLabel(
            f"把 <b>{version_id}</b> 装进猫猫的纸箱，"
            "带去别的电脑也能一键还原。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        state = QFrame()
        state.setObjectName("SoftCard")
        state.setAttribute(Qt.WA_StyledBackground, True)
        state_box = QHBoxLayout(state)
        state_box.setContentsMargins(12, 9, 12, 9)
        state_box.setSpacing(10)
        state_box.addWidget(badge(f"Mod {mods}", "purple"))
        state_box.addWidget(badge(f"配置文件 {configs}", "blue"))
        state_box.addStretch(1)
        isolated = badge(
            "版本隔离" if self.main.config.version_isolation else "共享目录",
            "green" if self.main.config.version_isolation else "orange",
        )
        state_box.addWidget(isolated)
        self.body.addWidget(state)

        self.name_edit = QLineEdit(f"{version_id} 的猫猫整合包")
        self.name_edit.setPlaceholderText("整合包名称")
        self.name_edit.setMaxLength(80)
        self.body.addWidget(self._field_label("整合包名称"))
        self.body.addWidget(self.name_edit)

        self.desc_edit = QLineEdit()
        self.desc_edit.setPlaceholderText("写一句给接手的猫猫看的话（可选）")
        self.desc_edit.setMaxLength(300)
        self.body.addWidget(self._field_label("简介"))
        self.body.addWidget(self.desc_edit)

        self.body.addWidget(self._field_label("纸箱里还要装什么？"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        self.option_boxes: dict[str, QCheckBox] = {}
        options = [
            ("config", "config 配置", True),
            ("defaultconfigs", "defaultconfigs", True),
            ("resourcepacks", "资源包", False),
            ("shaderpacks", "光影包", False),
            ("saves", "存档", False),
        ]
        for index, (key, text, default) in enumerate(options):
            box = QCheckBox(text)
            box.setChecked(default)
            box.setToolTip(
                "存档可能包含大量区域文件，默认不打包，避免纸箱太重。"
                if key == "saves"
                else "会以文件夹结构原样放进整合包。"
            )
            self.option_boxes[key] = box
            grid.addWidget(box, index // 3, index % 3)
        mods_note = QLabel("mods 文件夹会自动包含，不需要额外勾选。")
        mods_note.setObjectName("Tiny")
        grid.addWidget(mods_note, 2, 0, 1, 3)
        self.body.addLayout(grid)

        self.offline_box = QCheckBox(
            "完整离线模式：把原版客户端、依赖库、资源文件和日志配置也装进纸箱"
        )
        self.offline_box.setToolTip(
            "导入端可以完全离线还原。体积会明显变大（通常多出数百 MB）；"
            "只包含这个版本运行需要的文件，不会打包整个 .minecraft。"
        )
        self.offline_box.toggled.connect(self._on_offline_toggled)
        self.body.addWidget(self.offline_box)
        self.offline_hint = QLabel(
            "默认轻量模式：只带整合包内容，导入时再补齐原版依赖。"
        )
        self.offline_hint.setObjectName("Tiny")
        self.offline_hint.setWordWrap(True)
        self.body.addWidget(self.offline_hint)

        base_row = QHBoxLayout()
        base_row.setSpacing(8)
        self.base_btn = QPushButton("选择基础包做增量")
        self.base_btn.setObjectName("Soft")
        self.base_btn.setCursor(Qt.PointingHandCursor)
        self.base_btn.setIcon(icons.icon("folder", colors()["text2"], 14))
        self.base_btn.clicked.connect(self._choose_base_pack)
        self.base_label = QLabel("可选：只打包相对旧包新增或变化的文件")
        self.base_label.setObjectName("Tiny")
        self.base_label.setWordWrap(True)
        self.base_clear_btn = QPushButton("取消")
        self.base_clear_btn.setObjectName("Ghost")
        self.base_clear_btn.setCursor(Qt.PointingHandCursor)
        self.base_clear_btn.clicked.connect(self._clear_base_pack)
        self.base_clear_btn.setVisible(False)
        base_row.addWidget(self.base_btn)
        base_row.addWidget(self.base_label, 1)
        base_row.addWidget(self.base_clear_btn)
        self.body.addLayout(base_row)

        note = QLabel(
            "不会打包账户令牌、启动器配置或下载缓存。"
            "每个文件都会记录 SHA-256 和大小，导入时先校验包内文件与本地缓存。"
            "使用增量包时，需要把基础包放在同一个文件夹里一起交给对方。"
        )
        note.setObjectName("Tiny")
        note.setWordWrap(True)
        self.body.addWidget(note)

        if not self.main.config.version_isolation:
            warning = QLabel(
                "版本隔离当前是关闭的：这里打包的是游戏目录下共享的 "
                "mods 和 config，可能混入其他版本的文件。"
            )
            warning.setWordWrap(True)
            warning.setStyleSheet(
                f"color: {colors()['orange']}; font-size: 11px;"
            )
            self.body.addWidget(warning)

        self.progress_box = QWidget()
        progress_layout = QVBoxLayout(self.progress_box)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(5)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        self.progress_text = QLabel("")
        self.progress_text.setObjectName("Tiny")
        self.progress_text.setWordWrap(True)
        progress_layout.addWidget(self.progress)
        progress_layout.addWidget(self.progress_text)
        self.progress_box.setVisible(False)
        self.body.addWidget(self.progress_box)

        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet(f"color: {colors()['red']}; font-size: 11px;")
        self.error.setVisible(False)
        self.body.addWidget(self.error)

        self.cancel_btn = self.add_button("取消", "Secondary", self._on_cancel)
        self.pack_btn = self.add_button(
            "选择位置并打包", "Primary", self._start_export
        )

    @staticmethod
    def _field_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("SegLabel")
        return label

    def _on_offline_toggled(self, checked: bool) -> None:
        if checked:
            self.offline_hint.setText(
                "完整离线：会扫描并打包这个版本真正用到的客户端 jar、"
                "依赖库、资源对象与日志配置，导入端无需联网补齐。"
            )
        else:
            self.offline_hint.setText(
                "默认轻量模式：只带整合包内容，导入时再补齐原版依赖。"
            )

    def _choose_base_pack(self) -> None:
        if self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择作为增量基础的上一个整合包",
            str(self.main.config.game_path),
            f"Darkitten 整合包 (*{PACK_EXTENSION})",
        )
        if not path:
            return
        candidate = Path(path)
        try:
            info = inspect_pack(candidate)
        except Exception as exc:
            self._show_error(f"这个基础包无法使用：{exc}")
            return
        if not info.files or info.requires_base:
            self._show_error("基础包必须是当前版本导出的、不依赖其他包的完整 DKL 包。")
            return
        self._base_pack = candidate
        self.base_label.setText(
            f"增量基础：{candidate.name}（{human_size(info.total_bytes)}，"
            f"{len(info.files)} 个文件）"
        )
        self.base_clear_btn.setVisible(True)
        self._hide_error()

    def _clear_base_pack(self) -> None:
        self._base_pack = None
        self.base_label.setText("可选：只打包相对旧包新增或变化的文件")
        self.base_clear_btn.setVisible(False)

    def _options(self) -> PackOptions:
        values = {key: box.isChecked() for key, box in self.option_boxes.items()}
        return PackOptions(
            offline="full" if self.offline_box.isChecked() else "light",
            **values,
        )

    def _start_export(self) -> None:
        if self._busy:
            return
        if not self.name_edit.text().strip():
            self._show_error("给纸箱写个名字吧，空名字会被猫猫叼走。")
            return
        repair_missing = False
        if self.offline_box.isChecked():
            try:
                resolved = resolve_version(
                    self.main.config.game_path, self.version_id
                )
                report = check_runtime_files(
                    self.main.config.game_path, resolved
                )
            except Exception as exc:
                self._show_error(f"完整离线检查失败：{exc}")
                return
            if not report.complete:
                dialog = _OfflineIncompleteDialog(self, report)
                if dialog.exec() != QDialog.Accepted:
                    return
                if dialog.choice == _OfflineIncompleteDialog.LIGHT:
                    self.offline_box.setChecked(False)
                else:
                    repair_missing = True
        default_name = normalize_version_id(self.name_edit.text()) or self.version_id
        path, _ = QFileDialog.getSaveFileName(
            self,
            "保存 DKL 整合包",
            str(self.main.config.game_path / f"{default_name}{PACK_EXTENSION}"),
            f"Darkitten 整合包 (*{PACK_EXTENSION})",
        )
        if not path:
            return
        output = Path(path)
        if output.suffix.lower() != PACK_EXTENSION:
            output = output.with_suffix(PACK_EXTENSION)
        if self._base_pack is not None:
            same_path = os.path.normcase(
                os.path.abspath(self._base_pack)
            ) == os.path.normcase(os.path.abspath(output))
            if same_path:
                self._show_error(
                    "增量包不能覆盖自己的基础包，请换一个文件名。"
                )
                return
        self._begin_busy()
        worker = PackExportWorker(
            self.main.config.game_path,
            self.version_id,
            output,
            name=self.name_edit.text().strip(),
            description=self.desc_edit.text().strip(),
            options=self._options(),
            isolated=self.main.config.version_isolation,
            base_pack=self._base_pack,
            repair_missing=repair_missing,
            source=self.main.config.download_source,
            threads=self.main.config.download_threads,
            parent=self,
        )
        self._worker = worker
        worker.progress.connect(self._on_progress)
        worker.log_line.connect(self.main.log)
        worker.finished.connect(self._on_finished)
        worker.start()

    def _begin_busy(self) -> None:
        self._busy = True
        self._hide_error()
        self._stage_eta.reset()
        self.name_edit.setEnabled(False)
        self.desc_edit.setEnabled(False)
        for box in self.option_boxes.values():
            box.setEnabled(False)
        self.offline_box.setEnabled(False)
        self.base_btn.setEnabled(False)
        self.base_clear_btn.setEnabled(False)
        self.progress.setValue(0)
        self.progress_box.setVisible(True)
        self.progress_text.setText("正在折纸箱…")
        self.pack_btn.setEnabled(False)
        self.cancel_btn.setText("取消打包")

    def _on_progress(self, percent: int, message: str) -> None:
        self.progress.setValue(percent)
        note = self._stage_eta.describe(message)
        self.progress_text.setText(f"{message} · {note}" if note else message)

    def _on_finished(self, success: bool, message: str, path: str) -> None:
        self._busy = False
        self._worker = None
        self.progress.setValue(100 if success else 0)
        if success:
            self._result_path = path
            self.progress_text.setText(message)
            self.pack_btn.setText("完成")
            self.pack_btn.setEnabled(True)
            try:
                self.pack_btn.clicked.disconnect()
            except (RuntimeError, TypeError):
                pass
            self.pack_btn.clicked.connect(self.accept)
            self.cancel_btn.setVisible(False)
            self.main.log(message)
            self.main.toast("整合包已经装进纸箱，喵。", "success")
            return
        self.progress_box.setVisible(False)
        self.name_edit.setEnabled(True)
        self.desc_edit.setEnabled(True)
        for box in self.option_boxes.values():
            box.setEnabled(True)
        self.offline_box.setEnabled(True)
        self.base_btn.setEnabled(True)
        self.base_clear_btn.setEnabled(True)
        self.pack_btn.setEnabled(True)
        self.pack_btn.setText("重新打包")
        self.cancel_btn.setText("取消")
        self._show_error(message or "打包失败")
        self.main.log(f"打包失败：{message}")

    def _show_error(self, text: str) -> None:
        self.error.setText(text)
        self.error.setVisible(True)

    def _hide_error(self) -> None:
        self.error.clear()
        self.error.setVisible(False)

    def _on_cancel(self) -> None:
        if self._busy:
            if not self._worker:
                return
            self._worker.cancel()
            self.progress_text.setText("正在把纸箱收回来…")
            self.cancel_btn.setEnabled(False)
            return
        self.reject()

    def reject(self) -> None:
        if self._busy:
            dialog = ConfirmDialog(
                self,
                "停止打包",
                "纸箱还没封好，现在离开会取消打包。确定吗？",
                primary_text="停止打包",
                secondary_text="继续",
                icon_name="warning",
                icon_color=colors()["orange"],
            )
            if not dialog.exec():
                return
            if self._worker:
                self._worker.cancel()
            self._busy = False
        super().reject()

    def result_path(self) -> str:
        return self._result_path


class PackImportDialog(StyledDialog):
    """从本地文件或链接导入 .dklpack / .mrpack，并补齐原版依赖。"""

    def __init__(self, main, initial_path: Path | str | None = None) -> None:
        super().__init__(main, "领养整合包", "package", colors()["accent"], width=640)
        self.main = main
        self._info: PackInfo | ModrinthPackInfo | CurseForgePackInfo | None = None
        self._kind = ""
        self._task: DownloadTask | None = None
        self._download_bound = False
        self._mode = "idle"
        self._attempted_version_id = ""
        self._inspect_worker: _PackInspectWorker | None = None
        self.imported_version = ""

        intro = QLabel(
            "把别人打包好的猫窝搬回来。选择本地 .dklpack、Modrinth "
            "整合包（.mrpack / .zip）或 CurseForge 整合包（.zip），"
            "也可以粘贴下载链接，本喵会补齐原版与依赖。"
        )
        intro.setObjectName("DialogText")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        local_label = QLabel("本地整合包")
        local_label.setObjectName("SegLabel")
        self.body.addWidget(local_label)
        local_row = QHBoxLayout()
        local_row.setSpacing(8)
        self.path_edit = QLineEdit()
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText("还没有选择文件")
        choose_btn = QPushButton("选择文件")
        choose_btn.setObjectName("Secondary")
        choose_btn.setIcon(icons.icon("folder", colors()["text2"], 15))
        choose_btn.setCursor(Qt.PointingHandCursor)
        choose_btn.clicked.connect(self._choose_file)
        self.choose_btn = choose_btn
        local_row.addWidget(self.path_edit, 1)
        local_row.addWidget(choose_btn)
        self.body.addLayout(local_row)

        url_label = QLabel("或者从链接下载")
        url_label.setObjectName("SegLabel")
        self.body.addWidget(url_label)
        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://…/某个整合包.dklpack 或 .mrpack")
        self.url_edit.returnPressed.connect(self._download_url)
        self.download_btn = QPushButton("下载并查看")
        self.download_btn.setObjectName("Soft")
        self.download_btn.setIcon(icons.icon("download", colors()["accent"], 15))
        self.download_btn.setCursor(Qt.PointingHandCursor)
        self.download_btn.clicked.connect(self._download_url)
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(self.download_btn)
        self.body.addLayout(url_row)

        self.progress_box = QWidget()
        progress_layout = QVBoxLayout(self.progress_box)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(5)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        self.progress_text = QLabel("")
        self.progress_text.setObjectName("Tiny")
        self.progress_text.setWordWrap(True)
        progress_layout.addWidget(self.progress)
        progress_layout.addWidget(self.progress_text)
        self.progress_box.setVisible(False)
        self.body.addWidget(self.progress_box)

        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet(f"color: {colors()['red']}; font-size: 11px;")
        self.error.setVisible(False)
        self.body.addWidget(self.error)

        self.preview = QFrame()
        self.preview.setObjectName("SoftCard")
        self.preview.setAttribute(Qt.WA_StyledBackground, True)
        preview_layout = QVBoxLayout(self.preview)
        preview_layout.setContentsMargins(14, 12, 14, 12)
        preview_layout.setSpacing(7)

        head = QHBoxLayout()
        head.setSpacing(7)
        self.preview_name = QLabel("")
        self.preview_name.setStyleSheet("font-size: 15px; font-weight: 800;")
        head.addWidget(self.preview_name)
        self.preview_loader = badge("", "purple")
        self.preview_mc = badge("", "blue")
        head.addWidget(self.preview_loader)
        head.addWidget(self.preview_mc)
        head.addStretch(1)
        preview_layout.addLayout(head)

        self.preview_meta = QLabel("")
        self.preview_meta.setObjectName("Tiny")
        self.preview_meta.setWordWrap(True)
        preview_layout.addWidget(self.preview_meta)
        self.preview_contents = QLabel("")
        self.preview_contents.setObjectName("Tiny")
        self.preview_contents.setWordWrap(True)
        preview_layout.addWidget(self.preview_contents)
        self.preview_desc = QLabel("")
        self.preview_desc.setObjectName("Muted")
        self.preview_desc.setWordWrap(True)
        preview_layout.addWidget(self.preview_desc)
        self.preview.setVisible(False)
        self.body.addWidget(self.preview)

        self.import_options = QWidget()
        options_layout = QVBoxLayout(self.import_options)
        options_layout.setContentsMargins(0, 0, 0, 0)
        options_layout.setSpacing(6)
        name_label = QLabel("导入后的版本名称（也是版本文件夹名）")
        name_label.setObjectName("SegLabel")
        options_layout.addWidget(name_label)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如：猫猫的 1.21.1 整合包")
        self.name_edit.setMaxLength(64)
        self.name_edit.textChanged.connect(self._clear_error)
        options_layout.addWidget(self.name_edit)
        self.name_hint = QLabel("")
        self.name_hint.setObjectName("Tiny")
        self.name_hint.setWordWrap(True)
        options_layout.addWidget(self.name_hint)
        self.overwrite = QCheckBox("覆盖目标版本中已经存在的 mods / config 文件")
        self.overwrite.setToolTip(
            "不勾选时会跳过同名文件，避免覆盖你原来的配置。"
        )
        options_layout.addWidget(self.overwrite)
        self.import_options.setVisible(False)
        self.body.addWidget(self.import_options)

        self.cancel_btn = self.add_button("取消", "Secondary", self._on_cancel)
        self.import_btn = self.add_button(
            "导入猫窝", "Primary", self._start_import
        )
        self.import_btn.setEnabled(False)
        self.finished.connect(self._detach_download_center)
        if initial_path:
            self._load_pack(Path(initial_path))

    # ------------------------------------------------------------------
    def _choose_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择整合包",
            str(self.main.config.game_path),
            "整合包 (*.dklpack *.mrpack *.zip);;所有文件 (*)",
        )
        if path:
            self._load_pack(Path(path))

    def _load_pack(self, path: Path) -> None:
        if self._inspect_worker is not None or self._mode != "idle":
            return
        self._info = None
        self._kind = ""
        self.path_edit.setText(str(path))
        self.preview.setVisible(False)
        self.import_options.setVisible(False)
        self.import_btn.setEnabled(False)
        self._hide_error()
        self.choose_btn.setEnabled(False)
        self.download_btn.setEnabled(False)
        self.progress.setRange(0, 0)
        self.progress_box.setVisible(True)
        self.progress_text.setText("正在识别整合包…大压缩包需要一点时间")
        self._inspect_worker = _PackInspectWorker(path, self)
        self._inspect_worker.ready.connect(self._on_inspected)
        self._inspect_worker.start()

    def _on_inspected(self, kind: str, info, error: str) -> None:
        self._inspect_worker = None
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress_box.setVisible(False)
        self.choose_btn.setEnabled(True)
        self.download_btn.setEnabled(True)
        if error or not kind or info is None:
            self._show_error(str(error or "无法识别这个整合包"))
            self.preview.setVisible(False)
            self.import_options.setVisible(False)
            self.import_btn.setEnabled(False)
            return

        self._kind = kind
        self._info = info
        self._attempted_version_id = ""
        self._hide_error()
        self.preview.setVisible(True)
        self.import_options.setVisible(True)
        self.preview_name.setText(info.name)
        loader_text = info.loader or "原版"
        if info.loader and info.loader_version:
            loader_text += f" {info.loader_version}"
        self.preview_loader.setText(loader_text)
        self.preview_mc.setText(f"Minecraft {info.minecraft_version or '未知'}")
        self.preview_loader.setVisible(bool(info.loader))
        if self._kind == "modrinth":
            self.preview_meta.setText(
                f"来自 Modrinth · {info.total_files} 个文件 · "
                f"下载约 {human_size(info.total_bytes)} · "
                f"压缩包 {human_size(info.archive_bytes)}"
            )
        elif self._kind == "curseforge":
            self.preview_meta.setText(
                f"来自 CurseForge · 在线下载 {len(info.files)} 个文件 · "
                f"覆盖文件 {human_size(info.total_bytes)} · "
                f"压缩包 {human_size(info.archive_bytes)}"
            )
        else:
            created = (
                info.created_at[:19].replace("T", " ")
                if info.created_at
                else "未知"
            )
            mode_text = (
                f"完整离线 · 版本文件 {info.runtime_files} 个 · "
                f"{human_size(info.runtime_bytes)}"
                if info.is_full_offline and info.runtime_files
                else "轻量（导入时补齐原版依赖）"
            )
            self.preview_meta.setText(
                f"来自 {info.created_with or 'DKL'} · {created} · "
                f"{info.total_files} 个文件 · 解压后 {human_size(info.total_bytes)} · "
                f"压缩包 {human_size(info.archive_bytes)} · {mode_text}"
            )
            if info.requires_base:
                base_path = info.path.parent / info.base_name
                if info.base_name and base_path.is_file():
                    self.preview_meta.setText(
                        self.preview_meta.text()
                        + f" · 增量包（基础包 {info.base_name} 已找到）"
                    )
                else:
                    self._show_error(
                        f"这是增量整合包，需要把基础包 {info.base_name or '（旧版 DKL 包）'}"
                        " 放在同一个文件夹里，导入才能继续。"
                    )
        parts = []
        for key in ("mods", "config", "defaultconfigs", "resourcepacks", "shaderpacks", "saves"):
            count = int(info.counts.get(key) or 0)
            if count:
                parts.append(f"{CONTENT_LABELS.get(key, key)} {count}")
        self.preview_contents.setText("纸箱里装着：" + ("、".join(parts) or "只有版本信息"))
        self.preview_contents.setVisible(bool(parts))
        self.preview_desc.setText(info.description)
        self.preview_desc.setVisible(bool(info.description))

        default_id = unique_version_id(self.main.config.game_path, info.name)
        self.name_edit.setText(default_id)
        hint = "默认使用整合包名称；如果已存在同名版本会自动加序号。"
        if self._kind in ("modrinth", "curseforge"):
            hint += (
                f" 导入时会安装 Minecraft {info.minecraft_version}"
                + (
                    f" + {info.loader} {info.loader_version}"
                    if info.loader
                    else ""
                )
                + "，并下载清单里的文件。"
            )
        if not self.main.config.version_isolation:
            hint += "  版本隔离关闭，mods 会写入共享目录。"
        self.name_hint.setText(hint)
        self.import_btn.setEnabled(True)
        self.import_btn.setText("导入猫窝")

    @staticmethod
    def _fetch_result(path: str, error: str) -> tuple[bool, str, str]:
        if error:
            return False, str(error), ""
        target = Path(path)
        return True, "压缩包下载完成", target.name

    def _bind_download_center(self) -> None:
        if self._download_bound:
            return
        center = self.main.download_center
        center.task_progress.connect(self._on_task_progress)
        center.task_finished.connect(self._on_task_finished)
        self._download_bound = True

    def _detach_download_center(self, _result: int = 0) -> None:
        if not self._download_bound:
            return
        center = self.main.download_center
        try:
            center.task_progress.disconnect(self._on_task_progress)
            center.task_finished.disconnect(self._on_task_finished)
        except (RuntimeError, TypeError):
            pass
        self._download_bound = False

    def _on_task_progress(self, task_id: int, percent: int, message: str) -> None:
        if self._task is None or int(task_id) != self._task.id:
            return
        self.progress.setValue(percent)
        self.progress_text.setText(message)

    def _on_task_finished(self, task: DownloadTask) -> None:
        if self._task is None or task.id != self._task.id:
            return
        self._task = None
        self._mode = "idle"
        self.cancel_btn.setText("取消")
        if task.status == TASK_SUCCESS:
            self.progress.setValue(100)
            self.progress_text.setText(task.message)
            if task.content_type == "pack-fetch":
                self._set_controls_enabled(True)
                self.progress_box.setVisible(False)
                path = task.target / task.filename
                if path.is_file():
                    self._load_pack(path)
                else:
                    self._show_error("下载完成但找不到压缩包，请重试。")
                return
            self.imported_version = task.filename
            self.accept()
            return
        self._set_controls_enabled(True)
        self.progress_box.setVisible(False)
        self.import_btn.setEnabled(True)
        self.import_btn.setText("重新导入")
        cancelled = task.status == TASK_CANCELLED
        message = task.error or task.message or (
            "导入已取消" if cancelled else "导入失败"
        )
        target = normalize_version_id(self.name_edit.text())
        target_dir = self.main.config.game_path / "versions" / target
        if target and target_dir.exists():
            self._attempted_version_id = target
            message = (
                f"{message}\n已保留这个版本里已经下载/解压的内容，"
                "再次点击“重新导入”会接着补全；已完成的文件不会重复处理。"
            )
        if cancelled:
            message = (
                "导入已取消。\n已保留已经下载/解压的内容，再次点击"
                "“重新导入”会接着补全；已完成的文件不会重复处理。"
                if target_dir.exists()
                else "导入已取消。可以再次点击“重新导入”重新开始。"
            )
        self._show_error(message)
        self.main.log(
            f"整合包任务{'已取消' if cancelled else '失败'}：{message}"
        )

    def _download_url(self) -> None:
        if self._mode != "idle":
            return
        url = self.url_edit.text().strip()
        if not url:
            self._show_error("链接是空的，猫猫找不到纸箱。")
            return
        self._hide_error()
        self._begin_busy("fetch")
        worker = PackFetchWorker(
            url,
            threads=self.main.config.download_threads,
            inspect_result=False,
            parent=None,
        )
        self._bind_download_center()
        self._task = self.main.download_center.start_worker(
            worker,
            title="下载整合包",
            content_type="pack-fetch",
            source="url",
            target=APP_DIR / "cache" / "packs",
            pack_mode=True,
            finished_adapter=self._fetch_result,
        )

    # ------------------------------------------------------------------
    def _start_import(self) -> None:
        if self._mode != "idle" or not self._info:
            return
        target = normalize_version_id(self.name_edit.text())
        if not target:
            self._show_error("导入名称不能为空。")
            return
        version_dir = self.main.config.game_path / "versions" / target
        resume = bool(
            version_dir.exists()
            and (
                (
                    self._attempted_version_id
                    and self._attempted_version_id == target
                )
                # 上次导入中途失败（例如缺少 Java）会留下版本骨架，
                # 再次导入同名整合包时直接续传，不要逼用户先删目录。
                or _pack_wrapper_resumable(version_dir, target)
            )
        )
        if version_dir.exists() and not resume:
            suggestion = unique_version_id(self.main.config.game_path, target)
            self.name_edit.setText(suggestion)
            self._show_error(
                f"版本 {target} 已经存在。可以改用 {suggestion}，或先删除旧版本。"
            )
            return
        self._hide_error()
        # 记住本次尝试的目标，取消或失败后用同一个名字可以直接续传，
        # 不会被“目录已存在”挡在门外。
        self._attempted_version_id = target
        self._begin_busy("import")
        # 续传工厂只用局部变量，避免对话框关掉后还通过 self 取控件。
        kind = self._kind
        pack_path = self._info.path
        game_dir = self.main.config.game_path
        java_path = self.main.config.java_path
        overwrite = self.overwrite.isChecked()
        isolated = self.main.config.version_isolation
        source = self.main.config.download_source
        threads = self.main.config.download_threads

        def make_worker(resume_import: bool):
            if kind == "modrinth":
                return ModrinthPackImportWorker(
                    pack_path,
                    game_dir,
                    target,
                    java_path=java_path,
                    overwrite=overwrite,
                    resume=resume_import,
                    isolated=isolated,
                    source=source,
                    threads=threads,
                )
            if kind == "curseforge":
                return CurseForgePackImportWorker(
                    pack_path,
                    game_dir,
                    target,
                    java_path=java_path,
                    overwrite=overwrite,
                    resume=resume_import,
                    isolated=isolated,
                    source=source,
                    threads=threads,
                )
            return PackImportWorker(
                pack_path,
                game_dir,
                target,
                overwrite=overwrite,
                resume=resume_import,
                isolated=isolated,
                source=source,
                threads=threads,
            )

        worker: (
            PackImportWorker | ModrinthPackImportWorker | CurseForgePackImportWorker
        ) = make_worker(resume)
        self._bind_download_center()
        self._task = self.main.download_center.start_worker(
            worker,
            title=f"导入整合包 · {target}",
            content_type="modpack",
            source=source,
            target=version_dir,
            restart=lambda: make_worker(True),
            metadata={"pack_import": True},
        )

    def _begin_busy(self, mode: str) -> None:
        self._mode = mode
        self._hide_error()
        self._set_controls_enabled(False)
        self.progress.setValue(0)
        self.progress_box.setVisible(True)
        self.progress_text.setText(
            "正在下载纸箱…" if mode == "fetch" else "正在给猫窝腾位置…"
        )
        self.cancel_btn.setText("取消下载" if mode == "fetch" else "取消导入")
        self.cancel_btn.setEnabled(True)
        self.import_btn.setEnabled(False)

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.choose_btn.setEnabled(enabled)
        self.download_btn.setEnabled(enabled)
        self.url_edit.setEnabled(enabled)
        self.name_edit.setEnabled(enabled)
        self.overwrite.setEnabled(enabled)
        self.import_btn.setEnabled(enabled and self._info is not None)

    def _on_cancel(self) -> None:
        if self._mode != "idle" and self._task is not None:
            self.cancel_btn.setEnabled(False)
            self.progress_text.setText("正在收回猫爪…")
            self.main.download_center.cancel(self._task.id)
            return
        self.reject()

    def _show_error(self, text: str) -> None:
        self.error.setText(text)
        self.error.setVisible(True)

    def _clear_error(self) -> None:
        self.error.clear()
        self.error.setVisible(False)

    def _hide_error(self) -> None:
        self._clear_error()

    def reject(self) -> None:
        if self._mode != "idle" and self._task is not None:
            self._detach_download_center()
            self.main.toast(
                "任务已转到顶栏继续，可以继续操作启动器；点击顶栏进度查看任务",
                "info",
            )
        super().reject()
