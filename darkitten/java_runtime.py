from __future__ import annotations

import os
import platform
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Callable

from .config import APP_DIR
from .downloader import download_to_file
from .java import JavaInfo, probe_java

StatusCallback = Callable[[str], None]

# 自动下载时优先落到这些长期支持的版本上，避免去要 12/13 这类
# 已经很难找到安装包的 Java。
SUPPORTED_MAJORS = (8, 11, 17, 21, 25)


def runtime_root() -> Path:
    """启动器自带的 Java 运行环境都放在 <启动器目录>/runtime 下。"""
    return APP_DIR / "runtime"


def _standard_major(required: int) -> int:
    required = max(8, int(required or 8))
    for major in SUPPORTED_MAJORS:
        if required <= major:
            return major
    return required


def _arch() -> str:
    machine = platform.machine().lower()
    if "arm" in machine or "aarch64" in machine:
        return "aarch64"
    if machine in ("x86", "i386", "i686"):
        return "x86"
    return "x64"


def _java_exe(folder: Path) -> Path | None:
    direct = folder / "bin" / "java.exe"
    if direct.is_file():
        return direct
    try:
        for candidate in folder.glob("*/bin/java.exe"):
            if candidate.is_file():
                return candidate
    except OSError:
        return None
    return None


def bundled_java(required_major: int) -> JavaInfo | None:
    """在启动器 runtime 目录里找一个满足要求的 Java。"""
    required = max(8, int(required_major or 8))
    base = runtime_root()
    if not base.is_dir():
        return None
    try:
        folders = sorted(base.glob("java-*"), reverse=True)
    except OSError:
        return None
    for folder in folders:
        exe = _java_exe(folder)
        if exe is None:
            continue
        info = probe_java(str(exe))
        if info is not None and (not required_major or info.major >= required):
            return info
    return None


def _download_url(major: int) -> str:
    return (
        f"https://api.adoptium.net/v3/binary/latest/{major}/ga/"
        f"windows/{_arch()}/jre/hotspot/normal/eclipse"
    )


def ensure_java_runtime(
    required_major: int,
    *,
    status_cb: StatusCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> JavaInfo | None:
    """确保本地有一个满足要求的 Java；没有就下载到启动器的 runtime 目录。

    只在 Windows 上自动下载，返回 None 表示没能准备好（调用方给出提示）。
    """
    existing = bundled_java(required_major)
    if existing is not None:
        return existing
    if os.name != "nt":
        return None

    major = _standard_major(required_major)
    dest_dir = runtime_root() / f"java-{major}"
    runtime_root().mkdir(parents=True, exist_ok=True)

    def status(text: str) -> None:
        if status_cb is not None:
            try:
                status_cb(text)
            except Exception:
                pass

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    status(f"没有找到合适的 Java，正在下载 Java {major} 运行环境…")
    with tempfile.TemporaryDirectory(
        prefix="dkl-java-", dir=str(runtime_root())
    ) as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / "java.zip"

        def progress(done: int, total: int) -> None:
            if total > 0:
                percent = min(99, done * 100 // total)
                status(f"正在下载 Java {major} 运行环境… {percent}%")
            else:
                status(
                    f"正在下载 Java {major} 运行环境… "
                    f"{done // (1024 * 1024)} MB"
                )

        download_to_file(
            _download_url(major),
            archive,
            cancel_event=cancel_event,
            progress_cb=progress,
        )
        if cancelled():
            return None

        status(f"正在解压 Java {major} 运行环境…")
        unpack = tmp_path / "unpack"
        unpack.mkdir()
        with zipfile.ZipFile(archive) as zf:
            try:
                zf.extractall(unpack, filter="data")
            except TypeError:  # Python < 3.12
                zf.extractall(unpack)

        exe = _java_exe(unpack)
        if exe is None:
            matches = list(unpack.rglob("bin/java.exe"))
            if not matches:
                raise RuntimeError("下载的 Java 包里没有找到 java.exe")
            exe = matches[0]
        source_root = exe.parent.parent

        if dest_dir.exists():
            shutil.rmtree(dest_dir, ignore_errors=True)
        shutil.move(str(source_root), str(dest_dir))

    info = probe_java(str(dest_dir / "bin" / "java.exe"))
    if info is None:
        raise RuntimeError("下载的 Java 无法运行")
    if required_major and info.major < max(8, int(required_major)):
        raise RuntimeError(
            f"下载的 Java 版本过低（{info.major} < {required_major}）"
        )
    status(f"Java {info.major} 运行环境已准备好")
    return info
