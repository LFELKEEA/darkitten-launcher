"""游戏进程调度：只在游戏不在前台时让出资源，切回前台立刻恢复。

只做两件低风险的事：
- 游戏窗口不在前台时把进程优先级降到 BELOW_NORMAL；
- 同时把 IO 优先级降到 Low，避免后台写存档时抢盘。

**不碰工作集**。以前这里会调 SetProcessWorkingSetSizeEx(0, 0)，那等于把
整个 JVM 的物理页全压回页面文件；玩家一按 Alt+Tab 切回来，或者刚进世界
需要重新加载区块时，就是一次全量缺页调入，表现为明显的长时间卡顿。这个
调用已经从代码里移除，不要再加回来。

也不在游戏处于前台时降优先级：前台降优先级会直接减少游戏能拿到的 CPU
时间片，是"优化之后更卡"的另一个来源。

全部按 pid 操作，不注入、不改游戏本体；失败时静默返回，不影响启动。
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from typing import Callable

SUPPORTED = sys.platform == "win32"

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
HIGH_PRIORITY_CLASS = 0x00000080
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_SET_INFORMATION = 0x0200
GA_ROOT = 2

IO_PRIORITY_LOW = 1
IO_PRIORITY_NORMAL = 2
_PROCESS_IO_PRIORITY = 33


def _kernel32():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _user32():
    return ctypes.WinDLL("user32", use_last_error=True)


def _open_process(pid: int, access: int):
    handle = _kernel32().OpenProcess(access, False, int(pid))
    return handle or None


def _close(handle) -> None:
    try:
        _kernel32().CloseHandle(handle)
    except Exception:
        pass


def _set_io_priority(handle, value: int) -> bool:
    try:
        return bool(
            _kernel32().SetProcessInformation(
                handle,
                _PROCESS_IO_PRIORITY,
                ctypes.byref(ctypes.c_int(int(value))),
                ctypes.sizeof(ctypes.c_int),
            )
        )
    except Exception:
        return False


def _set_priority(handle, priority_class: int) -> bool:
    try:
        return bool(_kernel32().SetPriorityClass(handle, priority_class))
    except Exception:
        return False


def set_background(pid: int) -> bool:
    """游戏不在前台时让出 CPU 与磁盘优先级。

    返回值只表示 **CPU 优先级** 是否真的改成功。IO 优先级是附加项，
    它成功而 CPU 设置失败时不能当作已切到后台，否则状态机会误以为
    已经离开 HIGH，实际进程还占着高优先级。
    """
    if not SUPPORTED or not pid:
        return False
    handle = _open_process(pid, PROCESS_QUERY_INFORMATION | PROCESS_SET_INFORMATION)
    if not handle:
        return False
    try:
        changed = _set_priority(handle, BELOW_NORMAL_PRIORITY_CLASS)
        _set_io_priority(handle, IO_PRIORITY_LOW)
        return changed
    finally:
        _close(handle)


def _apply_priority(pid: int, priority_class: int) -> bool:
    if not SUPPORTED or not pid:
        return False
    handle = _open_process(pid, PROCESS_QUERY_INFORMATION | PROCESS_SET_INFORMATION)
    if not handle:
        return False
    try:
        changed = _set_priority(handle, priority_class)
        _set_io_priority(handle, IO_PRIORITY_NORMAL)
        return changed
    finally:
        _close(handle)


def restore_foreground(pid: int) -> bool:
    """游戏回到前台时把优先级全部恢复正常，这是流畅度的关键一步。"""
    return _apply_priority(pid, NORMAL_PRIORITY_CLASS)


def set_above_normal(pid: int) -> bool:
    """自动优化的基础档：比普通进程多拿一点 CPU，但不会压过系统交互。"""
    return _apply_priority(pid, ABOVE_NORMAL_PRIORITY_CLASS)


def set_high(pid: int) -> bool:
    """只在检测到游戏窗口卡住时短暂使用，恢复响应后立刻退回基础档。"""
    return _apply_priority(pid, HIGH_PRIORITY_CLASS)


def is_alive(pid: int) -> bool:
    """进程还在就返回 True；用来在游戏退出时结束监视循环。"""
    if not SUPPORTED or not pid:
        return False
    handle = _open_process(pid, PROCESS_QUERY_INFORMATION)
    if not handle:
        return False
    _close(handle)
    return True


def window_handle(pid: int) -> int:
    """找到进程的主窗口句柄，用于判断游戏是否在前台。"""
    if not SUPPORTED or not pid:
        return 0
    try:
        user32 = _user32()
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        found = [0]

        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def enum_window(hwnd, _lparam) -> bool:
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(hwnd):
                found[0] = int(hwnd)
                return False
            return True

        user32.EnumWindows(callback_type(enum_window), 0)
        return found[0]
    except Exception:
        return 0


SW_SHOWNORMAL = 1


def reveal_hidden_window(pid: int) -> bool:
    """把游戏进程里被系统隐藏的主窗口重新显示出来。

    Java 8 + LWJGL 2 的窗口一旦继承到 STARTUPINFO 的 SW_HIDE，会创建成
    不可见状态：进程在跑、日志也在走，桌面上却看不到游戏。这里只认标题
    里带 minecraft 的窗口，别的隐藏窗口（IME、驱动的辅助窗口）一律不碰。
    """
    if not SUPPORTED or not pid:
        return False
    try:
        user32 = _user32()
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        ]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        revealed = [False]
        callback_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )

        def enum_window(hwnd, _lparam) -> bool:
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid or user32.IsWindowVisible(hwnd):
                return True
            length = int(user32.GetWindowTextLengthW(hwnd) or 0)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if "minecraft" not in buffer.value.lower():
                return True
            user32.ShowWindow(hwnd, SW_SHOWNORMAL)
            revealed[0] = True
            return False

        user32.EnumWindows(callback_type(enum_window), 0)
        return revealed[0]
    except Exception:
        return False


def _root(hwnd: int) -> int:
    """取顶层窗口：Minecraft 的渲染窗口有时是子窗口，直接比句柄会误判。"""
    if not hwnd:
        return 0
    try:
        user32 = _user32()
        root = user32.GetAncestor(wintypes.HWND(hwnd), GA_ROOT)
        return int(root or hwnd)
    except Exception:
        return int(hwnd)


def is_foreground(pid: int, window: int = 0) -> bool:
    """游戏主窗口是否就是当前前台窗口。"""
    if not SUPPORTED or not pid:
        return False
    try:
        user32 = _user32()
        window = window or window_handle(pid)
        if not window:
            return False
        front = user32.GetForegroundWindow()
        if not front:
            return False
        return _root(int(front)) == _root(int(window))
    except Exception:
        return False


def is_hung(pid: int, window: int = 0) -> bool:
    """游戏主窗口是否处于“未响应”状态。

    IsHungAppWindow 只做一次轻量查询，不会向游戏线程投递消息，也不会像
    SendMessageTimeout 那样在游戏真卡住时把调用方一起拖住。判断到卡顿后
    由调用方连续观察几次再决定是否临时提优先级。
    """
    if not SUPPORTED or not pid:
        return False
    try:
        user32 = _user32()
        window = window or window_handle(pid)
        if not window:
            return False
        return bool(user32.IsHungAppWindow(wintypes.HWND(int(window))))
    except Exception:
        return False


class PriorityPolicy:
    """游戏进程优先级的纯状态机，便于离线测试。

    规则：
    - 自动优化：窗口连续多次未响应时临时提到 HIGH，最多保持
      ``boost_max_seconds`` 秒；恢复响应或到达上限后回到基础档。
    - 后台优化：游戏切到后台降到 BELOW_NORMAL + Low IO，切回前台恢复。
    - 两者叠加时，切后台必须先离开 HIGH；后台优化关闭时也回到基础档，
      不能把 HIGH 留在后台进程上。
    - 任何一次设置失败都不改状态，下一次 tick 继续重试；只有确认 CPU
      优先级已经降下来才清除 ``boosted`` / ``background``。

    ``apply_*`` 都返回 bool，表示 CPU 优先级是否设置成功。窗口是否
    未响应只作为辅助信号，不做 FPS 推断。
    """

    def __init__(
        self,
        *,
        auto_optimize: bool,
        background_tune: bool,
        apply_above: Callable[[], bool],
        apply_normal: Callable[[], bool],
        apply_high: Callable[[], bool],
        apply_background: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
        boost_max_seconds: float = 30.0,
        boost_cooldown_seconds: float = 60.0,
        hang_ticks: int = 3,
        recover_ticks: int = 2,
    ) -> None:
        self.auto_optimize = bool(auto_optimize)
        self.background_tune = bool(background_tune)
        self.apply_above = apply_above
        self.apply_normal = apply_normal
        self.apply_high = apply_high
        self.apply_background = apply_background
        self.clock = clock
        self.boost_max_seconds = max(1.0, float(boost_max_seconds))
        self.boost_cooldown_seconds = max(0.0, float(boost_cooldown_seconds))
        self.hang_ticks = max(1, int(hang_ticks))
        self.recover_ticks = max(1, int(recover_ticks))

        self.seen_foreground = False
        self.background = False
        self.boosted = False
        self.hang_streak = 0
        self.ok_streak = 0
        self.boost_started = 0.0
        self.cooldown_until = 0.0

    def _apply_base(self) -> bool:
        return self.apply_above() if self.auto_optimize else self.apply_normal()

    def tick(
        self, foreground: bool, hung: bool, now: float | None = None
    ) -> list[str]:
        moment = self.clock() if now is None else float(now)
        messages: list[str] = []

        if not foreground:
            # 还没露过面的窗口不要降优先级，否则会拖慢加载世界。
            if not self.seen_foreground:
                return messages
            self.hang_streak = 0
            self.ok_streak = 0
            if self.boosted:
                if self.background_tune and self.apply_background():
                    self.boosted = False
                    self.background = True
                    messages.append(
                        "[后台优化] 游戏已切到后台，已让出 CPU 与磁盘优先级"
                    )
                    return messages
                if self._apply_base():
                    self.boosted = False
                    self.background = False
                    messages.append(
                        "[自动优化] 游戏切到后台，已取消临时提升并恢复基础优先级"
                    )
                return messages
            if self.background_tune and not self.background:
                if self.apply_background():
                    self.background = True
                    messages.append(
                        "[后台优化] 游戏已切到后台，已让出 CPU 与磁盘优先级"
                    )
            return messages

        self.seen_foreground = True
        if self.background:
            if not self._apply_base():
                # 恢复失败就保持 background 状态，下一次继续尝试。
                return messages
            self.background = False
            messages.append("[后台优化] 游戏回到前台，已恢复正常优先级")

        if not self.auto_optimize:
            self.hang_streak = 0
            self.ok_streak = 0
            return messages

        if self.boosted:
            if hung:
                self.ok_streak = 0
                if moment - self.boost_started >= self.boost_max_seconds:
                    if self._apply_base():
                        self.boosted = False
                        self.hang_streak = 0
                        self.cooldown_until = (
                            moment + self.boost_cooldown_seconds
                        )
                        messages.append(
                            "[自动优化] 临时提升已达到 "
                            f"{int(self.boost_max_seconds)} 秒上限，"
                            "先回到基础档；持续卡顿会稍后再试"
                        )
            else:
                self.ok_streak += 1
                if self.ok_streak >= self.recover_ticks:
                    if self._apply_base():
                        self.boosted = False
                        self.ok_streak = 0
                        messages.append(
                            "[自动优化] 游戏已恢复响应，优先级回到基础档"
                        )
            return messages

        if hung:
            self.hang_streak += 1
        else:
            self.hang_streak = 0
        if (
            self.hang_streak >= self.hang_ticks
            and moment >= self.cooldown_until
            and self.apply_high()
        ):
            self.boosted = True
            self.boost_started = moment
            self.ok_streak = 0
            messages.append(
                "[自动优化] 检测到游戏窗口未响应，已临时提升优先级，"
                f"最多保持 {int(self.boost_max_seconds)} 秒"
            )
        return messages
