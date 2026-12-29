"""游戏会话性能统计。

启动器只能从进程外部观察游戏，所以这里不猜 FPS，只记录确实能采到的
数据：窗口出现耗时、运行时长、进程峰值工作集与平均 CPU。统计只写本机
``cache/game_perf.json``，不上报任何内容。

采样每隔几秒做一次轻量查询（GetProcessMemoryInfo / GetProcessTimes），
对游戏本身没有可感知开销；拿不到数据时静默跳过，不影响启动与退出。
"""

from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

from .config import APP_DIR
from .stage_timing import format_duration

STATE_PATH = APP_DIR / "cache" / "game_perf.json"
STATE_VERSION = 1
MAX_SESSIONS = 20
MAX_INSTANCES = 60
MAX_MARKS = 20
SAMPLE_INTERVAL = 2.0
WINDOW_WAIT_SECONDS = 300.0

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_lock = threading.RLock()


class _MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def sample_process(pid: int) -> tuple[int, float, int] | None:
    """返回（峰值工作集字节，累计 CPU 秒，当前工作集字节）。

    非 Windows 或查询失败返回 None。
    """
    if sys.platform != "win32" or not pid:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
    except Exception:
        return None
    handle = None
    try:
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_MemoryCounters),
            wintypes.DWORD,
        ]
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            int(pid),
        )
        if not handle:
            return None
        counters = _MemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        ):
            return None
        current = int(counters.WorkingSetSize)
        peak = max(int(counters.PeakWorkingSetSize), current)
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        cpu_seconds: float | None = None
        if kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            ticks = (
                (kernel.dwHighDateTime << 32 | kernel.dwLowDateTime)
                + (user.dwHighDateTime << 32 | user.dwLowDateTime)
            )
            cpu_seconds = ticks / 10_000_000.0
        return peak, cpu_seconds if cpu_seconds is not None else -1.0, current
    except Exception:
        return None
    finally:
        if handle:
            try:
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _pid_alive(pid: int) -> bool:
    if sys.platform != "win32" or not pid:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code)))
        finally:
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle(handle)
    except Exception:
        return False


class SessionSampler:
    """在游戏运行期间按固定间隔观察进程，退出后给出一份汇总。

    sample_fn / alive_fn / window_probe 可注入，便于离线测试；默认使用
    Windows 真实接口，其他平台直接给空汇总。
    """

    def __init__(
        self,
        pid: int,
        *,
        interval: float = SAMPLE_INTERVAL,
        sample_fn=None,
        alive_fn=None,
        window_probe=None,
        clock=None,
    ) -> None:
        self.pid = int(pid or 0)
        self.interval = max(0.01, float(interval))
        self._sample_fn = sample_fn or sample_process
        self._alive_fn = alive_fn or _pid_alive
        self._window_probe = window_probe
        self._clock = clock or time.monotonic
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peak_ram_mb = 0
        self.current_ram_mb = 0
        self.window_seconds = 0.0
        self.samples = 0
        self._first_cpu: float | None = None
        self._first_wall = 0.0
        self._last_cpu = 0.0
        self._last_wall = 0.0

    def start(self) -> None:
        if self.pid <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="dkl-game-perf", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> dict:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(max(0.1, float(timeout)))
        return self.summary()

    def summary(self) -> dict:
        cpu_percent = 0.0
        if self._first_cpu is not None and self._last_wall > self._first_wall:
            elapsed = self._last_wall - self._first_wall
            if elapsed >= 1.0:
                cpu_percent = max(
                    0.0, (self._last_cpu - self._first_cpu) / elapsed * 100.0
                )
        return {
            "peak_ram_mb": int(self.peak_ram_mb),
            "avg_cpu_percent": round(cpu_percent, 1),
            "window_seconds": round(float(self.window_seconds), 1),
            "samples": int(self.samples),
        }

    def _run(self) -> None:
        started = self._clock()
        window_deadline = started + WINDOW_WAIT_SECONDS
        while not self._stop.is_set():
            try:
                result = self._sample_fn(self.pid)
            except Exception:
                result = None
            if result is not None:
                peak_bytes, cpu_seconds, current_bytes = result
                if current_bytes > 0:
                    self.current_ram_mb = int(current_bytes // (1024 * 1024))
                if peak_bytes > 0:
                    self.peak_ram_mb = max(
                        self.peak_ram_mb, int(peak_bytes // (1024 * 1024))
                    )
                    self.samples += 1
                if cpu_seconds is not None and cpu_seconds >= 0:
                    now = self._clock()
                    if self._first_cpu is None:
                        self._first_cpu = float(cpu_seconds)
                        self._first_wall = now
                    self._last_cpu = float(cpu_seconds)
                    self._last_wall = now
            if (
                self._window_probe is not None
                and not self.window_seconds
                and self._clock() < window_deadline
            ):
                try:
                    if self._window_probe(self.pid):
                        self.window_seconds = max(
                            0.0, self._clock() - started
                        )
                except Exception:
                    pass
            try:
                alive = self._alive_fn(self.pid)
            except Exception:
                alive = False
            if not alive:
                break
            self._stop.wait(self.interval)


def _read_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("instances"), dict):
        data["instances"] = {}
    return data


def _write_state(state: dict) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        temp.write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )
        temp.replace(STATE_PATH)
    except OSError:
        pass


def _sessions(state: dict, version_id: str) -> list[dict]:
    entry = (state.get("instances") or {}).get(str(version_id or ""))
    if not isinstance(entry, dict):
        return []
    sessions = entry.get("sessions")
    if not isinstance(sessions, list):
        return []
    return [item for item in sessions if isinstance(item, dict)]


def record_session(
    version_id: str,
    *,
    runtime: float,
    exit_code: int = 0,
    peak_ram_mb: int = 0,
    avg_cpu_percent: float = 0.0,
    window_seconds: float = 0.0,
    startup_seconds: float = 0.0,
    lag_events: int = 0,
    samples: int = 0,
    tps: float = 0.0,
    mspt: float = 0.0,
) -> dict | None:
    """记录一局游戏/服务端的性能汇总，返回写入的记录。"""
    version_id = str(version_id or "").strip()
    if not version_id:
        return None
    record = {
        "at": round(time.time(), 1),
        "runtime": round(max(0.0, float(runtime or 0)), 1),
        "exit_code": int(exit_code or 0),
        "peak_ram_mb": max(0, int(peak_ram_mb or 0)),
        "avg_cpu_percent": round(max(0.0, float(avg_cpu_percent or 0)), 1),
        "window_seconds": round(max(0.0, float(window_seconds or 0)), 1),
        "startup_seconds": round(max(0.0, float(startup_seconds or 0)), 1),
        "lag_events": max(0, int(lag_events or 0)),
        "samples": max(0, int(samples or 0)),
        "tps": round(max(0.0, float(tps or 0)), 1),
        "mspt": round(max(0.0, float(mspt or 0)), 2),
    }
    with _lock:
        state = _read_state()
        instances = state.setdefault("instances", {})
        entry = instances.get(version_id)
        if not isinstance(entry, dict):
            entry = {}
            instances[version_id] = entry
        sessions = entry.get("sessions")
        if not isinstance(sessions, list):
            sessions = []
        sessions.append(record)
        entry["sessions"] = sessions[-MAX_SESSIONS:]
        if len(instances) > MAX_INSTANCES:
            ordered = sorted(
                instances.items(),
                key=lambda item: max(
                    (
                        float(s.get("at") or 0)
                        for s in (item[1].get("sessions") or [])
                        if isinstance(s, dict)
                    ),
                    default=0.0,
                ),
                reverse=True,
            )
            state["instances"] = dict(ordered[:MAX_INSTANCES])
        _write_state(state)
    return record


def recent_sessions(version_id: str, limit: int = 5) -> list[dict]:
    with _lock:
        sessions = _sessions(_read_state(), version_id)
    if limit > 0:
        return sessions[-int(limit):]
    return sessions


def note_optimization(
    version_id: str, *, kind: str = "performance", summary: str = ""
) -> dict | None:
    """记录一次“一键优化”应用时间，供优化前后性能对比分组。"""
    version_id = str(version_id or "").strip()
    if not version_id:
        return None
    record = {
        "at": round(time.time(), 1),
        "kind": str(kind or "performance")[:32],
        "summary": str(summary or "")[:200],
    }
    with _lock:
        state = _read_state()
        instances = state.setdefault("instances", {})
        entry = instances.get(version_id)
        if not isinstance(entry, dict):
            entry = {"sessions": []}
            instances[version_id] = entry
        marks = entry.get("marks")
        if not isinstance(marks, list):
            marks = []
        marks.append(record)
        entry["marks"] = marks[-MAX_MARKS:]
        _write_state(state)
    return record


def last_optimization(version_id: str) -> dict:
    with _lock:
        state = _read_state()
        entry = (state.get("instances") or {}).get(str(version_id or ""))
        marks = entry.get("marks") if isinstance(entry, dict) else []
    if not isinstance(marks, list):
        return {}
    marks = [item for item in marks if isinstance(item, dict)]
    return marks[-1] if marks else {}


def _average(sessions: list[dict], key: str, *, positive: bool = True):
    values: list[float] = []
    for session in sessions:
        try:
            value = float(session.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if positive and value <= 0:
            continue
        if not positive and key == "avg_cpu_percent" and not int(
            session.get("samples") or 0
        ):
            continue
        values.append(value)
    if not values:
        return None
    return sum(values) / len(values)


def comparison(version_id: str) -> dict:
    """按最近一次一键优化分组，比较之前的会话与之后的会话。

    服务端 TPS/MSPT 来自服务端命令输出，有记录才比较。FPS、1% Low、
    GC 停顿与进入世界耗时没有可信数据来源，返回 ``available=False``，
    界面必须显示不可用，不能从普通日志猜测。
    """
    mark = last_optimization(version_id)
    sessions = recent_sessions(version_id, limit=0)
    if not mark:
        return {
            "available": False,
            "reason": "还没有应用过一键优化，缺少对比起点。",
            "mark": {},
            "before_count": 0,
            "after_count": 0,
            "rows": [],
        }
    cut = float(mark.get("at") or 0)
    before = [
        item
        for item in sessions
        if float(item.get("at") or 0) <= cut
    ][-10:]
    after = [
        item
        for item in sessions
        if float(item.get("at") or 0) > cut
    ]
    specs = (
        ("startup_seconds", "游戏启动耗时", "秒", True, "startup"),
        ("peak_ram_mb", "Java 内存峰值", "MB", True, "ram"),
        ("avg_cpu_percent", "平均 CPU 占用", "%", True, "cpu"),
        ("lag_events", "卡顿警告", "次", True, "lag"),
        ("fps", "平均 FPS", "", True, None),
        ("fps_low", "1% Low", "", True, None),
        ("gc_pause", "GC 停顿", "", True, None),
        ("world_load", "进入世界耗时", "秒", True, None),
        ("server_tps", "服务端 TPS", "", False, "tps"),
        ("server_mspt", "服务端 MSPT", "ms", True, "mspt"),
    )
    rows = []
    for key, label, unit, lower_better, source in specs:
        if source is None:
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "unit": unit,
                    "available": False,
                    "reason": "不可用：需要游戏内或服务端插件采集，当前版本未提供",
                    "before": None,
                    "after": None,
                }
            )
            continue
        lookup = source if source in ("tps", "mspt") else key
        if source == "lag":
            before_value = _average(before, key, positive=False)
            after_value = _average(after, key, positive=False)
        else:
            before_value = _average(before, lookup)
            after_value = _average(after, lookup)
        if before_value is not None or after_value is not None:
            missing_reason = ""
        elif source == "tps":
            missing_reason = (
                "需要服务端支持 tick query/tps 命令，当前会话没有 TPS 数据"
            )
        elif source == "mspt":
            missing_reason = (
                "需要服务端支持 tick query/tps 命令，当前会话没有 MSPT 数据"
            )
        else:
            missing_reason = "还没有实测数据"
        rows.append(
            {
                "key": key,
                "label": label,
                "unit": unit,
                "available": before_value is not None or after_value is not None,
                "reason": missing_reason,
                "before": before_value,
                "after": after_value,
                "lower_better": bool(lower_better),
            }
        )
    available = bool(before and after)
    reason = ""
    if not before:
        reason = "优化前还没有游戏会话记录，只能显示优化后的数据。"
    elif not after:
        reason = "优化后还没有新的游戏会话；启动一次游戏并正常退出后再来看对比。"
    return {
        "available": available,
        "reason": reason,
        "mark": mark,
        "before_count": len(before),
        "after_count": len(after),
        "rows": rows,
    }


def session_stats(version_id: str) -> dict:
    """汇总该版本的最近表现；没有记录时返回空字典。"""
    sessions = recent_sessions(version_id, limit=0)
    if not sessions:
        return {}
    runtimes = [float(s.get("runtime") or 0) for s in sessions]
    ram = [
        int(s.get("peak_ram_mb") or 0)
        for s in sessions
        if int(s.get("peak_ram_mb") or 0) > 0
    ]
    cpu = [
        float(s.get("avg_cpu_percent") or 0)
        for s in sessions
        if int(s.get("samples") or 0) > 0
    ]
    windows = [
        float(s.get("window_seconds") or 0)
        for s in sessions
        if float(s.get("window_seconds") or 0) > 0
    ]
    tps = [
        float(s.get("tps") or 0)
        for s in sessions
        if float(s.get("tps") or 0) > 0
    ]
    mspt = [
        float(s.get("mspt") or 0)
        for s in sessions
        if float(s.get("mspt") or 0) > 0
    ]
    return {
        "count": len(sessions),
        "avg_runtime": sum(runtimes) / len(runtimes) if runtimes else 0.0,
        "avg_peak_ram_mb": sum(ram) / len(ram) if ram else 0,
        "max_peak_ram_mb": max(ram) if ram else 0,
        "avg_cpu_percent": sum(cpu) / len(cpu) if cpu else 0.0,
        "avg_window_seconds": (
            sum(windows) / len(windows) if windows else 0.0
        ),
        "avg_tps": sum(tps) / len(tps) if tps else 0.0,
        "avg_mspt": sum(mspt) / len(mspt) if mspt else 0.0,
        "last": sessions[-1],
    }


def format_perf(perf: dict) -> str:
    """把一次会话的汇总字段拼成中文短句；没有可用数据返回空串。"""
    parts: list[str] = []
    runtime = float(perf.get("runtime") or 0)
    if runtime > 0:
        parts.append(f"运行 {format_duration(runtime)}")
    window = float(perf.get("window_seconds") or 0)
    if window > 0:
        parts.append(f"窗口出现 {window:.0f} 秒")
    startup = float(perf.get("startup_seconds") or 0)
    if startup > 0:
        parts.append(f"启动耗时 {startup:.1f} 秒")
    if perf.get("peak_ram_mb"):
        parts.append(f"峰值内存 {int(perf['peak_ram_mb'])} MB")
    if perf.get("samples") and perf.get("avg_cpu_percent"):
        parts.append(f"平均 CPU {float(perf['avg_cpu_percent']):.0f}%")
    if perf.get("tps"):
        parts.append(f"TPS {float(perf['tps']):.1f}")
    if perf.get("mspt"):
        parts.append(f"MSPT {float(perf['mspt']):.1f} ms")
    if perf.get("lag_events"):
        parts.append(f"卡顿警告 {int(perf['lag_events'])} 次")
    return " · ".join(parts)


def stats_line(version_id: str, recent: int = 5) -> str:
    """给日志/诊断用的一行中文汇总；没有记录返回空串。"""
    sessions = recent_sessions(version_id, limit=recent)
    if not sessions:
        return ""
    runtimes = [
        float(s.get("runtime") or 0)
        for s in sessions
        if float(s.get("runtime") or 0) > 0
    ]
    ram = [
        int(s.get("peak_ram_mb") or 0)
        for s in sessions
        if int(s.get("peak_ram_mb") or 0) > 0
    ]
    cpu = [
        float(s.get("avg_cpu_percent") or 0)
        for s in sessions
        if int(s.get("samples") or 0) > 0
    ]
    windows = [
        float(s.get("window_seconds") or 0)
        for s in sessions
        if float(s.get("window_seconds") or 0) > 0
    ]
    startups = [
        float(s.get("startup_seconds") or 0)
        for s in sessions
        if float(s.get("startup_seconds") or 0) > 0
    ]
    tps = [
        float(s.get("tps") or 0)
        for s in sessions
        if float(s.get("tps") or 0) > 0
    ]
    mspt = [
        float(s.get("mspt") or 0)
        for s in sessions
        if float(s.get("mspt") or 0) > 0
    ]
    lag_total = sum(int(s.get("lag_events") or 0) for s in sessions)
    parts: list[str] = []
    if runtimes:
        parts.append(
            f"平均运行 {format_duration(sum(runtimes) / len(runtimes))}"
        )
    if ram:
        parts.append(f"平均峰值内存 {int(sum(ram) / len(ram))} MB")
    if cpu:
        parts.append(f"平均 CPU {sum(cpu) / len(cpu):.0f}%")
    if windows:
        parts.append(f"窗口出现 {sum(windows) / len(windows):.1f} 秒")
    if startups:
        parts.append(
            f"平均启动 {sum(startups) / len(startups):.1f} 秒"
        )
    if tps:
        parts.append(f"平均 TPS {sum(tps) / len(tps):.1f}")
    if mspt:
        parts.append(f"平均 MSPT {sum(mspt) / len(mspt):.1f} ms")
    if lag_total:
        parts.append(f"卡顿警告 {lag_total} 次")
    if not parts:
        return ""
    return f"最近 {len(sessions)} 局：" + " · ".join(parts)


def reset(version_id: str = "") -> None:
    """清空统计（诊断/设置页用）；传空字符串清空全部。"""
    with _lock:
        state = _read_state()
        if not version_id:
            state["instances"] = {}
        else:
            (state.get("instances") or {}).pop(str(version_id), None)
        _write_state(state)
