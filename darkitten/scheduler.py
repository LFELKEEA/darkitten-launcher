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
import time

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
_limiter: DynamicLimiter | None = None
_task_limiter: DynamicLimiter | None = None


class DynamicLimiter:
    """容量可以原地调整的信号量。

    旧实现每次预算变化都换一个新的 ``BoundedSemaphore``，正在下载的任务
    仍握着旧对象，新任务却按新对象计数，实际连接数会叠加。这里让所有
    任务始终共享同一个对象：缩容只影响后续申请，已持有的名额通过
    ``release`` 自然归还；扩容立即唤醒等待者。
    """

    def __init__(self, capacity: int) -> None:
        self._capacity = max(1, int(capacity))
        self._used = 0
        self._waiting = 0
        self._condition = threading.Condition()

    @property
    def _value(self) -> int:
        """剩余名额；保留这个属性方便旧代码和测试观察预算。"""
        with self._condition:
            return max(0, self._capacity - self._used)

    def capacity(self) -> int:
        with self._condition:
            return self._capacity

    def active(self) -> int:
        with self._condition:
            return self._used

    def waiting(self) -> int:
        with self._condition:
            return self._waiting

    def set_capacity(self, capacity: int) -> None:
        capacity = max(1, int(capacity))
        with self._condition:
            if capacity == self._capacity:
                return
            self._capacity = capacity
            self._condition.notify_all()

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        with self._condition:
            if not blocking:
                if self._used >= self._capacity:
                    return False
                self._used += 1
                return True
            if timeout is None:
                while self._used >= self._capacity:
                    self._waiting += 1
                    try:
                        self._condition.wait()
                    finally:
                        self._waiting -= 1
                self._used += 1
                return True
            deadline = time.monotonic() + max(0.0, float(timeout))
            while self._used >= self._capacity:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._waiting += 1
                try:
                    if not self._condition.wait(remaining):
                        return False
                finally:
                    self._waiting -= 1
            self._used += 1
            return True

    def release(self) -> None:
        with self._condition:
            if self._used > 0:
                self._used -= 1
            self._condition.notify()

    def __enter__(self) -> "DynamicLimiter":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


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
        existing = (_limiter, _task_limiter)
    # 已有实例立即套用新容量：如果只在下次 limiter()/stats() 访问时
    # 才更新，运行中的任务切换模式后新上限可能迟迟不生效。
    connections, tasks = existing
    if connections is not None:
        connections.set_capacity(connection_budget())
    if tasks is not None:
        tasks.set_capacity(task_budget())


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


def limiter() -> DynamicLimiter:
    """共享连接限制器；预算变化时原地调整容量，不换对象。"""
    global _limiter
    budget = connection_budget()
    with _lock:
        if _limiter is None:
            _limiter = DynamicLimiter(budget)
        else:
            _limiter.set_capacity(budget)
        return _limiter


def task_limiter() -> DynamicLimiter:
    global _task_limiter
    budget = task_budget()
    with _lock:
        if _task_limiter is None:
            _task_limiter = DynamicLimiter(budget)
        else:
            _task_limiter.set_capacity(budget)
        return _task_limiter


def stats() -> dict[str, int]:
    """实时占用，供下载中心显示；不会重置或新建限制器。"""
    connections = limiter()
    tasks = task_limiter()
    return {
        "connections_active": connections.active(),
        "connections_waiting": connections.waiting(),
        "connections_budget": connections.capacity(),
        "tasks_active": tasks.active(),
        "tasks_waiting": tasks.waiting(),
        "tasks_budget": tasks.capacity(),
    }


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
        **stats(),
    }


def reset_for_tests() -> None:
    global _limiter, _task_limiter
    with _lock:
        _limiter = None
        _task_limiter = None
