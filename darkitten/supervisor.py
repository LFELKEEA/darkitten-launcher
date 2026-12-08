"""启动器崩溃后的自动重启。

启动器是 Python + Qt 写的，显卡驱动、Qt 插件这类原生崩溃不会走 Python
的异常钩子，界面会直接消失，用户只看到一个“程序没了”。这里用一个父进程
守住子进程：

- 子进程异常退出就自动拉起来，界面上不会出现任何“重启”按钮；
- 连续崩溃两次后带 ``--safe-boot`` 启动（软件渲染、跳过预热），
  用来绕开显卡或缓存引起的固定崩溃；
- 稳定运行两分钟后把崩溃计数清零，避免历史崩溃影响下一次使用；
- 连续崩溃超过上限时停止重启，用系统原生弹窗说明并把日志目录打开，
  这时不再依赖 Qt，界面起不来也能把信息交给用户。

父进程本身不创建 Qt 窗口，也不会拿单实例锁，锁仍然由子进程持有。
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

CHILD_FLAG = "--dkl-child"
SUPERVISE_FLAG = "--dkl-supervise"
SAFE_FLAG = "--safe-boot"
STATE_NAME = "supervisor-state.json"
LOG_NAME = "supervisor.log"
MAX_CONSECUTIVE = 4
STABLE_RUN_SECONDS = 120.0
_RESTART_DELAYS = (0.8, 2.0, 4.0, 8.0)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(log_dir: Path, message: str) -> None:
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / LOG_NAME).open("a", encoding="utf-8") as handle:
            handle.write(f"[{_now()}] {message}\n")
    except Exception:
        pass


def state_path(log_dir: Path) -> Path:
    return Path(log_dir) / STATE_NAME


def read_state(log_dir: Path) -> dict:
    """读崩溃计数；文件损坏时按“没有崩溃”处理，不能反过来卡住启动。"""
    try:
        data = json.loads(state_path(log_dir).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_state(log_dir: Path, data: dict) -> None:
    path = state_path(log_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(path)
    except Exception:
        pass


def should_supervise(argv: list[str] | None = None) -> bool:
    """判断当前进程要不要当父进程。

    截图、调试、离屏渲染这些场景需要拿到真实退出码，不能自动重启；
    子进程和已经被监督的进程也不会再次套一层。
    """
    argv = list(sys.argv if argv is None else argv)
    if CHILD_FLAG in argv:
        return False
    if os.environ.get("DKL_NO_SUPERVISOR") == "1":
        return False
    if os.environ.get("DKL_SUPERVISED") == "1":
        return False
    if "--screenshot" in argv or "--debug" in argv:
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    return True


def work_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def child_command(safe: bool, argv: list[str] | None = None) -> list[str]:
    """构造子进程命令；用户参数原样传下去，只去掉控制用的标记。"""
    argv = list(sys.argv if argv is None else argv)
    extra = [
        item
        for item in argv[1:]
        if item not in (SUPERVISE_FLAG, CHILD_FLAG, SAFE_FLAG)
    ]
    if safe and SAFE_FLAG not in extra:
        extra.append(SAFE_FLAG)
    if getattr(sys, "frozen", False):
        return [sys.executable, CHILD_FLAG, *extra]
    app = Path(__file__).resolve().parent.parent / "app.py"
    return [sys.executable, str(app), CHILD_FLAG, *extra]


def _run_once(command: list[str], log_dir: Path) -> tuple[int, float]:
    """启动子进程并等它退出，返回（退出码，运行秒数）。"""
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        console = log_dir / "child-console.log"
        # 子进程输出在崩溃循环里会不断累积，超过 2MB 就换一份旧日志。
        try:
            if console.exists() and console.stat().st_size > 2 * 1024 * 1024:
                console.replace(console.with_name(console.name + ".old"))
        except Exception:
            pass
        stream = console.open("a", encoding="utf-8", errors="replace")
    except Exception:
        stream = None
    env = dict(os.environ)
    env["DKL_SUPERVISED"] = "1"
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            cwd=str(work_dir()),
            stdout=stream if stream is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if stream is not None else subprocess.DEVNULL,
            env=env,
        )
    except OSError as exc:
        _log(log_dir, f"无法启动子进程：{exc}")
        return 1, 0.0
    finally:
        if stream is not None:
            stream.close()
    try:
        code = int(process.wait())
    except Exception as exc:  # noqa: BLE001 - 等待失败也按异常退出处理
        _log(log_dir, f"等待子进程失败：{exc}")
        code = 1
    return code, max(0.0, time.monotonic() - started)


def _show_fatal(log_dir: Path, crashes: int, code: int) -> None:
    text = (
        f"启动器连续 {crashes - 1} 次异常退出，已经停止自动重启。\n\n"
        f"最后一次退出代码：{code}\n"
        f"日志目录：{log_dir}\n\n"
        "请把 supervisor.log 和 crash-*.log 发给开发者。"
    )
    try:
        ctypes.windll.user32.MessageBoxW(0, text, "Darkitten Launcher", 0x10)
    except Exception:
        try:
            print(text, file=sys.stderr)
        except Exception:
            pass
    try:
        os.startfile(str(log_dir))  # type: ignore[attr-defined]
    except Exception:
        pass


def run(log_dir: Path) -> int:
    """父进程主循环，返回最终退出码。"""
    log_dir = Path(log_dir)
    state = read_state(log_dir)
    try:
        crashes = max(0, int(state.get("crashes") or 0))
    except (TypeError, ValueError):
        crashes = 0
    _log(log_dir, f"守护进程启动，历史连续崩溃 {crashes} 次")
    while True:
        safe = crashes >= 2
        command = child_command(safe)
        code, runtime = _run_once(command, log_dir)
        if code == 0:
            _log(log_dir, f"子进程正常退出（运行 {runtime:.0f}s）")
            write_state(log_dir, {"crashes": 0, "updated": _now()})
            return 0
        if runtime >= STABLE_RUN_SECONDS and crashes:
            # 已经稳定跑过一阵，这次崩溃重新计数。
            crashes = 0
        crashes += 1
        write_state(
            log_dir,
            {
                "crashes": crashes,
                "code": code,
                "runtime": round(runtime, 1),
                "updated": _now(),
            },
        )
        _log(
            log_dir,
            f"子进程异常退出 code={code} 运行 {runtime:.0f}s，"
            f"连续第 {crashes} 次",
        )
        if crashes > MAX_CONSECUTIVE:
            _show_fatal(log_dir, crashes, code)
            return code
        delay = _RESTART_DELAYS[min(crashes - 1, len(_RESTART_DELAYS) - 1)]
        suffix = "，下次使用安全启动" if crashes >= 2 else ""
        _log(log_dir, f"{delay:.1f}s 后自动重启{suffix}")
        time.sleep(delay)


def maybe_take_over() -> int | None:
    """入口：需要守护时阻塞运行并返回退出码，否则返回 None。"""
    if not should_supervise():
        return None
    from .config import LOG_DIR

    return run(Path(LOG_DIR))
