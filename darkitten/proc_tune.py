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
from ctypes import wintypes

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
    """游戏不在前台时让出 CPU 与磁盘优先级，返回是否至少成功一项。"""
    if not SUPPORTED or not pid:
        return False
    handle = _open_process(pid, PROCESS_QUERY_INFORMATION | PROCESS_SET_INFORMATION)
    if not handle:
        return False
    try:
        changed = _set_priority(handle, BELOW_NORMAL_PRIORITY_CLASS)
        if _set_io_priority(handle, IO_PRIORITY_LOW):
            changed = True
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
        if _set_io_priority(handle, IO_PRIORITY_NORMAL):
            changed = True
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
