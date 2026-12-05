"""启动器自身的崩溃与卡顿保护。

启动器以前只把未捕获异常写进 crash.log，界面已经卡死或闪退时用户拿不到
任何提示。这里做三件不依赖 Qt 的小事：

- 始终开启 faulthandler，原生崩溃（访问冲突、栈溢出）也会留下线程栈；
- 未捕获异常统一写成带时间、版本、系统信息的 crash 文件，交给界面弹窗；
- 后台看门狗监视主线程心跳，界面卡住超过阈值时把当时的线程栈写进
  launcher-stall.log，方便定位是谁堵住了事件循环。

所有写盘失败都静默降级，保护模块本身不能反过来把启动器弄崩。
"""

from __future__ import annotations

import faulthandler
import os
import platform
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

_FAULT_HANDLE = None
_FAULT_PATH: Path | None = None


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def install_faulthandler(log_dir: Path) -> Path | None:
    """把 faulthandler 输出接到固定文件，进程整个生命周期保持打开。"""
    global _FAULT_HANDLE, _FAULT_PATH
    if _FAULT_HANDLE is not None:
        return _FAULT_PATH
    try:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / "launcher-faulthandler.log"
        handle = open(path, "a", encoding="utf-8", buffering=1)
        handle.write(f"\n===== 启动器启动 {_stamp()} =====\n")
        handle.flush()
        faulthandler.enable(file=handle, all_threads=True)
        _FAULT_HANDLE = handle
        _FAULT_PATH = path
        return path
    except Exception:
        return None


def format_exception_text(exc_type, exc_value, exc_tb) -> str:
    body = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    header = (
        f"时间：{_stamp()}\n"
        f"版本：{_app_version()}\n"
        f"系统：{platform.platform()}\n"
        f"Python：{sys.version.split()[0]}\n"
        f"工作目录：{os.getcwd()}\n"
        f"命令行：{' '.join(sys.argv)}\n"
        "----------------------------------------\n"
    )
    return header + body


def _app_version() -> str:
    try:
        from .config import APP_VERSION

        return APP_VERSION
    except Exception:
        return "unknown"


def write_crash_log(
    exc_type,
    exc_value,
    exc_tb,
    log_dir: Path,
    *,
    thread_name: str = "",
) -> Path:
    """写一份新的 crash 文件并返回路径；写盘失败时返回一个占位路径。"""
    log_dir = Path(log_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = log_dir / f"crash-{stamp}.log"
    text = format_exception_text(exc_type, exc_value, exc_tb)
    if thread_name:
        text = f"线程：{thread_name}\n" + text
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except Exception:
        try:
            # 至少保留旧版固定文件，方便用户找到。
            fallback = log_dir / "crash.log"
            fallback.write_text(text, encoding="utf-8")
            return fallback
        except Exception:
            pass
    return path


class StallWatchdog:
    """主线程心跳看门狗。

    只做记录，不尝试重启或杀线程。看门狗线程在界面卡住时调用
    ``faulthandler.dump_traceback``，把当时所有线程的调用栈追加到日志。
    """

    def __init__(
        self,
        log_path: Path,
        *,
        threshold: float = 15.0,
        repeat_after: float = 60.0,
        interval: float = 1.0,
    ) -> None:
        self.log_path = Path(log_path)
        self.threshold = max(3.0, float(threshold))
        self.repeat_after = max(self.threshold, float(repeat_after))
        self.interval = max(0.2, float(interval))
        self._last = time.monotonic()
        self._last_dump = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._last = time.monotonic()
        self._thread = threading.Thread(
            target=self._loop,
            name="dkl-stall-watchdog",
            daemon=True,
        )
        self._thread.start()

    def beat(self) -> None:
        with self._lock:
            self._last = time.monotonic()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            now = time.monotonic()
            with self._lock:
                gap = now - self._last
            if gap < self.threshold:
                continue
            if self._last_dump and now - self._last_dump < self.repeat_after:
                continue
            self._last_dump = now
            self._dump(gap)

    def _dump(self, gap: float) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"\n===== 界面卡顿 {_stamp()} · 主线程约 {gap:.1f} 秒无响应 =====\n"
                )
                handle.flush()
                faulthandler.dump_traceback(file=handle, all_threads=True)
                handle.flush()
        except Exception:
            pass
