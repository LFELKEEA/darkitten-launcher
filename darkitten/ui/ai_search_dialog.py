from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import ai_service
from ..ai_search import SearchCandidate
from ..descriptions import category_labels, project_zh_intro
from ..workers import AIInstallWorker, AISearchWorker
from . import icons
from .ai_settings_dialog import AISettingsDialog
from .dialogs import NoticeDialog, StyledDialog
from .widgets import badge, colors, repolish


def _human_number(value) -> str:
    try:
        number = int(value)
    except Exception:
        return "0"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}K"
    return str(number)


class _SearchRow(QFrame):
    changed = Signal()

    def __init__(
        self,
        candidate: SearchCandidate,
        *,
        kind: str,
        game_version: str,
        loader: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.candidate = candidate
        hit = candidate.hit
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 8, 11, 8)
        layout.setSpacing(9)

        self.check = QCheckBox()
        self.check.setChecked(True)
        self.check.stateChanged.connect(lambda _: self.changed.emit())
        layout.addWidget(self.check, 0, Qt.AlignTop)

        texts = QVBoxLayout()
        texts.setSpacing(2)

        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        title = QLabel(str(hit.get("title") or hit.get("slug") or "未知项目"))
        title.setStyleSheet("font-weight: 700; font-size: 12px;")
        title.setWordWrap(True)
        title_row.addWidget(title, 1)
        title_row.addWidget(
            badge(f"{_human_number(hit.get('downloads'))} 下载", "gray")
        )
        texts.addLayout(title_row)

        intro = QLabel(
            project_zh_intro(
                hit,
                content_type="plugin" if kind == "plugin" else "mod",
                loader=loader,
                game_version=game_version,
                limit=260,
            )
        )
        intro.setObjectName("Tiny")
        intro.setWordWrap(True)
        intro.setTextInteractionFlags(Qt.TextSelectableByMouse)
        texts.addWidget(intro)

        if candidate.reason:
            reason = QLabel("推荐理由：" + candidate.reason)
            reason.setObjectName("Tiny")
            reason.setWordWrap(True)
            reason.setStyleSheet(f"color: {colors()['accent']};")
            texts.addWidget(reason)

        author = str(hit.get("author") or "").strip()
        categories = "、".join(category_labels(hit.get("categories"), 3))
        meta = " · ".join(item for item in (author, categories) if item)
        if meta:
            label = QLabel(meta)
            label.setObjectName("Tiny")
            label.setStyleSheet(f"color: {colors()['muted']};")
            label.setWordWrap(True)
            texts.addWidget(label)
        layout.addLayout(texts, 1)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.check.toggle()
        super().mouseReleaseEvent(event)

    def is_checked(self) -> bool:
        return self.check.isChecked()


class AISearchDialog(StyledDialog):
    installed = Signal(int)

    def __init__(
        self,
        parent,
        *,
        kind: str,
        game_version: str,
        loader: str,
        target_dir: Path,
        target_label: str,
        on_installed=None,
    ) -> None:
        self.kind = kind
        self.game_version = game_version
        self.loader = loader
        self.target_dir = Path(target_dir)
        self.on_installed = on_installed
        title = "AI 搜索插件" if kind == "plugin" else "AI 搜索 Mod"
        super().__init__(parent, title, "search", colors()["purple"], width=860)

        self.search_worker: AISearchWorker | None = None
        self.install_worker: AIInstallWorker | None = None
        self.rows: list[_SearchRow] = []
        self.plan = None

        intro = QLabel(
            f"用一句中文描述你想要的功能，AI 会生成检索词并在 Modrinth 找"
            f"适配 {target_label} 的项目。勾选后一键安装到：{self.target_dir}"
        )
        intro.setObjectName("Tiny")
        intro.setWordWrap(True)
        self.body.addWidget(intro)

        self.description = QPlainTextEdit()
        self.description.setPlaceholderText(
            "例如：想要一个能显示小地图和生物标记的 Mod；"
            "或者：服务端需要经济系统和玩家商店，能配合 Vault。"
        )
        self.description.setMaximumHeight(82)
        self.description.setMinimumHeight(62)
        self.body.addWidget(self.description)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.search_btn = QPushButton("AI 搜索")
        self.search_btn.setObjectName("Primary")
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.setIcon(icons.icon("search", "#FFFFFF", 15))
        self.search_btn.clicked.connect(self._search)
        actions.addWidget(self.search_btn)

        self.settings_btn = QPushButton("AI 设置")
        self.settings_btn.setObjectName("Ghost")
        self.settings_btn.setCursor(Qt.PointingHandCursor)
        self.settings_btn.clicked.connect(self._open_settings)
        actions.addWidget(self.settings_btn)

        self.status = QLabel("")
        self.status.setObjectName("Tiny")
        self.status.setWordWrap(True)
        actions.addWidget(self.status, 1)
        self.body.addLayout(actions)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(320)
        self.scroll.setMaximumHeight(470)
        self.holder = QWidget()
        self.result_layout = QVBoxLayout(self.holder)
        self.result_layout.setContentsMargins(0, 0, 4, 0)
        self.result_layout.setSpacing(5)
        self.result_layout.addStretch(1)
        self.scroll.setWidget(self.holder)
        self.body.addWidget(self.scroll, 1)

        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setObjectName("Ghost")
        self.select_all_btn.setCursor(Qt.PointingHandCursor)
        self.select_all_btn.clicked.connect(self._toggle_all)
        self.footer.insertWidget(0, self.select_all_btn)

        self.install_btn = QPushButton("安装所选")
        self.install_btn.setObjectName("Primary")
        self.install_btn.setCursor(Qt.PointingHandCursor)
        self.install_btn.setVisible(False)
        self.install_btn.clicked.connect(self._install)
        self.footer.insertWidget(1, self.install_btn)

        self.add_button("关闭", "Secondary", self.reject)

    # ------------------------------------------------------------------

    def _open_settings(self) -> None:
        dialog = AISettingsDialog(self)
        if dialog.exec() and dialog.saved:
            self.status.setText("AI 设置已保存，可以重新搜索。")
            self.status.setStyleSheet(f"color: {colors()['text2']};")

    def _search(self) -> None:
        if self.search_worker is not None or self.install_worker is not None:
            return
        description = self.description.toPlainText().strip()
        if not description:
            self.status.setText("先写一句你想要的功能描述。")
            self.status.setStyleSheet(f"color: {colors()['orange']};")
            return
        config = ai_service.load_ai_config()
        use_ai = config.ready
        self._clear_rows()
        self.install_btn.setVisible(False)
        self.status.setStyleSheet(f"color: {colors()['text2']};")
        self.status.setText(
            "AI 正在理解需求并搜索…" if use_ai else "正在按描述直接搜索…"
        )
        self.search_btn.setEnabled(False)
        worker = AISearchWorker(
            config,
            description,
            self.kind,
            self.game_version,
            self.loader,
            use_ai=use_ai,
            parent=self,
        )
        self.search_worker = worker
        worker.finished.connect(self._on_searched)
        worker.start()

    def _on_searched(self, plan, candidates, warnings, error: str) -> None:
        self.search_worker = None
        self.search_btn.setEnabled(True)
        if error:
            self.status.setText(f"搜索失败：{error}")
            self.status.setStyleSheet(f"color: {colors()['red']};")
            return
        self.plan = plan
        notes = list(warnings or [])
        if plan is not None and getattr(plan, "note", ""):
            notes.insert(0, getattr(plan, "note"))
        if candidates:
            notes.append(f"找到 {len(candidates)} 个候选，默认全部勾选。")
        self.status.setText("；".join(notes) or "没有找到候选。")
        self.status.setStyleSheet(f"color: {colors()['text2']};")
        self._render(candidates or [])

    def _clear_rows(self) -> None:
        while self.result_layout.count():
            item = self.result_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.result_layout.addStretch(1)
        self.rows = []

    def _render(self, candidates: list[SearchCandidate]) -> None:
        self._clear_rows()
        if not candidates:
            empty = QLabel(
                "没有找到适配当前版本的内容。可以换一种说法、检查游戏版本，"
                "或在 AI 设置里换一个模型再试。"
            )
            empty.setObjectName("Muted")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            empty.setMinimumHeight(180)
            self.result_layout.insertWidget(0, empty)
            return
        for index, candidate in enumerate(candidates):
            row = _SearchRow(
                candidate,
                kind=self.kind,
                game_version=self.game_version,
                loader=self.loader,
                parent=self.holder,
            )
            row.changed.connect(self._sync_install_button)
            self.rows.append(row)
            self.result_layout.insertWidget(index, row)
        self.install_btn.setVisible(True)
        self._sync_install_button()

    def _toggle_all(self) -> None:
        if not self.rows:
            return
        target = not all(row.is_checked() for row in self.rows)
        for row in self.rows:
            row.check.setChecked(target)
        self._sync_install_button()

    def _sync_install_button(self) -> None:
        count = sum(1 for row in self.rows if row.is_checked())
        self.install_btn.setEnabled(count > 0)
        self.install_btn.setText(
            f"安装所选（{count}）" if count else "安装所选"
        )

    def _install(self) -> None:
        if self.install_worker is not None:
            return
        selected = [row.candidate for row in self.rows if row.is_checked()]
        if not selected:
            return
        progress = QProgressDialog("正在安装所选内容…", "取消", 0, 100, self)
        progress.setWindowTitle("安装")
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        worker = AIInstallWorker(
            selected,
            self.kind,
            self.game_version,
            self.loader,
            self.target_dir,
            self,
        )
        self.install_worker = worker
        progress.canceled.connect(worker.cancel)
        worker.progress.connect(
            lambda percent, message: (
                progress.setValue(max(0, min(100, int(percent)))),
                progress.setLabelText(message),
            )
        )
        worker.finished.connect(
            lambda report, error, p=progress: self._on_installed(
                report, error, p
            )
        )
        self.install_btn.setEnabled(False)
        self.search_btn.setEnabled(False)
        worker.start()

    def _on_installed(self, report, error: str, progress) -> None:
        progress.close()
        self.install_worker = None
        self.search_btn.setEnabled(True)
        self._sync_install_button()
        if error:
            NoticeDialog(
                self,
                "安装失败",
                error,
                button_text="知道了",
                icon_name="warning",
            ).exec()
            return
        text = report.message if report is not None else "安装完成"
        NoticeDialog(
            self,
            "安装完成",
            text + "\n\n启动游戏或重启服务端后生效。",
            button_text="知道了",
            icon_name="check" if report is not None and not report.errors else "warning",
        ).exec()
        if report is not None and report.count:
            if self.on_installed is not None:
                try:
                    self.on_installed(report)
                except Exception:
                    pass
            self.installed.emit(report.count)
