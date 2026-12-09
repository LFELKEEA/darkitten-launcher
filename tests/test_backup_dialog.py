"""备份管理提示路由的单元测试：设置页作为对话框父对象时不能崩。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.ui.backup_dialog import _notify_toast  # noqa: E402


class _FakeMain:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def toast(self, text: str, kind: str = "info") -> None:
        self.calls.append((text, kind))


class _FakePage:
    """模拟 SettingsPage：自己没 toast，但持有真正的主窗口。"""

    def __init__(self, main) -> None:
        self.main = main


class _BrokenToast:
    def toast(self, text: str, kind: str = "info") -> None:
        raise RuntimeError("toast 失败不能影响删除/还原流程")


class NotifyToastTests(unittest.TestCase):
    def test_main_window_is_called_directly(self) -> None:
        main = _FakeMain()
        _notify_toast(main, "已移入回收站", "success")
        self.assertEqual(main.calls, [("已移入回收站", "success")])

    def test_settings_page_forwards_to_main_window(self) -> None:
        main = _FakeMain()
        page = _FakePage(main)
        _notify_toast(page, "已移入回收站 1 份备份", "success")
        self.assertEqual(main.calls, [("已移入回收站 1 份备份", "success")])

    def test_nested_page_forwards(self) -> None:
        main = _FakeMain()
        page = _FakePage(_FakePage(main))
        _notify_toast(page, "还原完成", "info")
        self.assertEqual(main.calls, [("还原完成", "info")])

    def test_missing_toast_is_ignored(self) -> None:
        _notify_toast(object(), "没有 toast 也不该抛异常")
        _notify_toast(None, "空对象也不该抛异常")

    def test_toast_exception_is_swallowed(self) -> None:
        _notify_toast(_BrokenToast(), "提示失败不影响刷新")


if __name__ == "__main__":
    unittest.main()
