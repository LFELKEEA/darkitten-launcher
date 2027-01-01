from __future__ import annotations

from .dialogs import StyledDialog
from .pages.packs import PacksPage


class PacksDialog(StyledDialog):
    """Mod 页配置条里的材质包入口。

    复用 PacksPage 的紧凑模式：工具栏、筛选和列表现成可用，
    不再为材质包单独占一个导航大页面。
    """

    def __init__(self, main) -> None:
        super().__init__(main, "材质包", "image", width=820)
        self.main = main
        self.page = PacksPage(main, compact=True)
        self.page.setMinimumHeight(430)
        self.body.addWidget(self.page, 1)
        self.add_button("关闭", "Secondary", self.accept)

    def open_for_current(self) -> None:
        self.page._update_version_label()
        self.page.refresh_packs(force=True)
        self.show()
        self.raise_()
        self.activateWindow()
