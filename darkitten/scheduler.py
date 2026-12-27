"""启动器级有界下载调度器。

原版安装、加载器安装、整合包和 Mod 批量下载各自创建线程池与连接预算，
同时跑时会把出口打到几百条 socket。这里提供一个进程内共享的连接预算
和任务预算：所有下载器都从同一个信号量取名额，任何一条链路都不能把
其他任务饿死。

模式：
- ``auto``     跟随网络档位（默认）；
- ``gentle``   省流量/弱网，少并发；
- ``balanced`` 固定中等并发；
- ``speed``    固定高并发；
- ``custom``   使用高级连接上限。
"""

from __future__ import annotations

import threading

from . import net_tune

MODE_AUTO = "auto"
MODE_GENTLE = "gentle"
MODE_BALANCED = "balanced"
MODE_SPEED = "speed"
MODE_CUSTOM = "custom"
MODES = (MODE_AUTO, MODE_GENTLE, MODE_BALANCED, MODE_SPEED, MODE_CUSTOM)
MODE_LABELS = {
    MODE_AUTO: "自动（跟随网络）",
    MODE_GENTLE: "省流（低并发）",
    MODE_BALANCED: "均衡",
    MODE_SPEED: "高速",
    MODE_CUSTOM: "自定义",
}

_PRESETS = {
    MODE_GENTLE: {"connections": 12, "tasks": 8, "workers": 4},
    MODE_BALANCED: {"connections": 32, "tasks": 24, "workers": 12},
    MODE_SPEED: {"connections": 64, "tasks": 48, "workers": 24},
}

_lock = threading.RLock()
_mode = MODE_AUTO
_cap = 0
_limiter: threading.BoundedSemaphore | None = None
_limiter_budget = 0
_task_limiter: threading.BoundedSemaphore | None = None
_task_budget = 0


def configure(mode: str = MODE_AUTO, connection_cap: int = 0) -> None:
    """应用设置；mode 非法时回到自动，cap=0 表示不额外限制。"""
    global _mode, _cap
    mode = str(mode or MODE_AUTO).strip().lower()
    if mode not in MODES:
        mode = MODE_AUTO
    try:
        cap = max(0, min(128, int(connection_cap or 0)))
    except (TypeError, ValueError):
        cap = 0
    with _lock:
        _mode = mode
        _cap = cap


def mode() -> str:
    with _lock:
        return _mode


def connection_cap() -> int:
    with _lock:
        return _cap


def _auto_budget() -> int:
    level = net_tune.current().level
    return {
        "fast": 64,
        "normal": 64,
        "weak": 2,
        "offline": 1,
    }.get(level, 64)


def connection_budget() -> int:
    with _lock:
        mode = _mode
        cap = _cap
    if mode == MODE_CUSTOM and cap > 0:
        return max(1, min(128, cap))
    if mode == MODE_AUTO:
        budget = _auto_budget()
    else:
        budget = int(_PRESETS.get(mode, {}).get("connections", 32))
    if cap > 0:
        budget = min(budget, cap)
    return max(1, min(128, budget))


def max_file_connections() -> int:
    """单个文件最多占用的分段连接数，避免一个客户端 jar 吃光全局预算。"""
    budget = connection_budget()
    mode_now = mode()
    if mode_now == MODE_GENTLE:
        return max(1, min(budget, 4))
    if mode_now == MODE_BALANCED:
        return max(1, min(budget, 16))
    if mode_now == MODE_SPEED:
        return max(1, min(budget, 32))
    # 自动与自定义模式遵循用户/档位给出的上限：安装器对大文件本来就会
    # 用满 64 连接，这里不能再砍半，否则 2.0 的客户端 jar 下载会变慢。
    return max(1, min(budget, 64))


def task_budget() -> int:
    with _lock:
        mode = _mode
        cap = _cap
    if mode == MODE_CUSTOM and cap > 0:
        return max(2, min(64, cap))
    if mode == MODE_AUTO:
        level = net_tune.current().level
        return {
            "fast": 48,
            "normal": 40,
            "weak": 4,
            "offline": 2,
        }.get(level, 40)
    return max(2, int(_PRESETS.get(mode, {}).get("tasks", 24)))


def worker_limit(default: int) -> int:
    try:
        value = max(1, int(default))
    except (TypeError, ValueError):
        value = 8
    mode_now = mode()
    if mode_now == MODE_AUTO:
        return net_tune.workers(value)
    if mode_now == MODE_GENTLE:
        return max(1, min(value, 4))
    if mode_now == MODE_BALANCED:
        return max(1, min(value, 16))
    if mode_now == MODE_SPEED:
        return max(1, min(value, 32))
    return max(1, min(value, max(4, connection_budget() // 2)))


def limiter() -> threading.BoundedSemaphore:
    """共享连接信号量；预算变化时换新，旧下载自然结束。"""
    global _limiter, _limiter_budget
    budget = connection_budget()
    with _lock:
        if _limiter is None or _limiter_budget != budget:
            _limiter = threading.BoundedSemaphore(budget)
            _limiter_budget = budget
        return _limiter


def task_limiter() -> threading.BoundedSemaphore:
    global _task_limiter, _task_budget
    budget = task_budget()
    with _lock:
        if _task_limiter is None or _task_budget != budget:
            _task_limiter = threading.BoundedSemaphore(budget)
            _task_budget = budget
        return _task_limiter


def describe() -> dict[str, object]:
    level = net_tune.current().level
    budget = connection_budget()
    return {
        "mode": mode(),
        "mode_label": MODE_LABELS.get(mode(), mode()),
        "connection_cap": connection_cap(),
        "connection_budget": budget,
        "task_budget": task_budget(),
        "file_connections": max_file_connections(),
        "network_level": level,
    }


def reset_for_tests() -> None:
    global _limiter, _limiter_budget, _task_limiter, _task_budget
    with _lock:
        _limiter = None
        _limiter_budget = 0
        _task_limiter = None
        _task_budget = 0
