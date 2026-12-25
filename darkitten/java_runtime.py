from __future__ import annotations

import json
import os
import platform
import shutil
import tempfile
import threading
import urllib.parse
import urllib.request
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


# 华为云长期保留这几个 Windows x64 安装包，官方线路失效时优先走这里。
_HUAWEI_VERSIONS = {11: "11.0.2", 17: "17.0.2", 21: "21.0.2", 25: "25"}


def _huawei_url(major: int) -> str:
    version = _HUAWEI_VERSIONS.get(major)
    if version is None or _arch() != "x64":
        return ""
    return (
        f"https://mirrors.huaweicloud.com/openjdk/{version}/"
        f"openjdk-{version}_windows-x64_bin.zip"
    )


def _microsoft_url(major: int) -> str:
    arch = "aarch64" if _arch() == "aarch64" else "x64"
    return (
        "https://aka.ms/download-jdk/"
        f"microsoft-jdk-{major}-windows-{arch}.zip"
    )


def _azul_url(major: int) -> str:
    arch = {"x64": "x86_64", "aarch64": "arm64"}.get(_arch())
    if arch is None:
        raise RuntimeError("当前架构没有可用的 Azul 安装包")
    query = urllib.parse.urlencode(
        {
            "java_version": major,
            "os": "windows",
            "arch": arch,
            "archive_type": "zip",
            "java_package_type": "jre",
            "latest": "true",
            "release_status": "ga",
            "availability_types": "CA",
        }
    )
    request = urllib.request.Request(
        "https://api.azul.com/metadata/v1/zulu/packages/?" + query,
        headers={"User-Agent": "DarkittenLauncher"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").lower()
        url = str(item.get("download_url") or "")
        if not url or "-fx-" in name:
            continue
        return url
    raise RuntimeError("Azul 没有返回可用的安装包")


def _download_sources(major: int) -> list[tuple[str, str]]:
    """候选下载线路，按顺序尝试；空 URL 表示到用时再解析。"""
    sources = [("Adoptium 官方线路", _download_url(major))]
    arch = _arch()
    if major in _HUAWEI_VERSIONS and arch == "x64":
        sources.append(("华为云镜像", _huawei_url(major)))
    if major >= 11 and arch in ("x64", "aarch64"):
        sources.append(("微软镜像", _microsoft_url(major)))
    # Java 8 没有国内官方镜像，Azul 作为最后的兜底。
    if major == 8 and arch == "x64":
        sources.append(("Azul 镜像", ""))
    return sources


def _candidate_alive(url: str, deadline: float = 8.0) -> bool:
    """限时确认线路能返回数据。

    有些 CDN 会接受 TCP 连接却一直不返回响应头，socket 超时管不到
    这种情况，探测和重试会把等待成倍放大。这里用一个后台线程发
    0-0 Range 请求，超过 deadline 就直接判死，换下一条线路。
    """
    result: list[bool] = []

    def check() -> None:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "DarkittenLauncher",
                "Range": "bytes=0-0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=6.0) as resp:
                resp.read(1)
            result.append(True)
        except Exception:
            result.append(False)

    thread = threading.Thread(
        target=check, name="dkl-jre-probe", daemon=True
    )
    thread.start()
    thread.join(deadline)
    if thread.is_alive():
        return False
    return bool(result and result[0])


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
    required = max(8, int(required_major or 8))
    with tempfile.TemporaryDirectory(
        prefix="dkl-java-", dir=str(runtime_root())
    ) as tmp:
        tmp_path = Path(tmp)
        errors: list[str] = []

        for index, (label, url) in enumerate(
            _download_sources(major), start=1
        ):
            if cancelled():
                return None
            if not url:
                try:
                    url = _azul_url(major)
                except Exception as exc:
                    errors.append(f"{label}：{exc}")
                    continue

            if not _candidate_alive(url):
                if cancelled():
                    return None
                errors.append(f"{label}：连接无响应")
                status(f"{label}连接无响应，正在切换下载线路…")
                continue

            archive = tmp_path / f"java-{index}.zip"
            unpack = tmp_path / f"unpack-{index}"

            def progress(
                done: int, total: int, label: str = label
            ) -> None:
                if total > 0:
                    percent = min(99, done * 100 // total)
                    status(
                        f"正在从{label}下载 Java {major} 运行环境… "
                        f"{percent}%"
                    )
                else:
                    status(
                        f"正在从{label}下载 Java {major} 运行环境… "
                        f"{done // (1024 * 1024)} MB"
                    )

            try:
                status(f"正在从{label}下载 Java {major} 运行环境…")
                download_to_file(
                    url,
                    archive,
                    cancel_event=cancel_event,
                    progress_cb=progress,
                    # JRE 安装包是单一大文件，4 条连接足够吃满带宽；
                    # 线路不通时也不会因为 64 段排队而拖几分钟。
                    connections=4,
                    attempts=1,
                    record_failure=False,
                )
                if cancelled():
                    return None

                status(f"正在解压 Java {major} 运行环境…")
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
                        raise RuntimeError(
                            "下载的 Java 包里没有找到 java.exe"
                        )
                    exe = matches[0]
                info = probe_java(str(exe))
                if info is None:
                    raise RuntimeError("下载的 Java 无法运行")
                if info.major < required:
                    raise RuntimeError(
                        f"下载的 Java 版本过低"
                        f"（{info.major} < {required}）"
                    )
                source_root = exe.parent.parent

                if dest_dir.exists():
                    shutil.rmtree(dest_dir, ignore_errors=True)
                shutil.move(str(source_root), str(dest_dir))

                final_exe = dest_dir / "bin" / "java.exe"
                if not final_exe.is_file():
                    found = _java_exe(dest_dir)
                    if found is None:
                        raise RuntimeError(
                            "Java 运行环境安装后缺少 java.exe"
                        )
                    final_exe = found
                final_info = probe_java(str(final_exe))
                if final_info is None:
                    raise RuntimeError("安装后的 Java 无法运行")
                if final_info.major < required:
                    raise RuntimeError(
                        f"安装后的 Java 版本过低"
                        f"（{final_info.major} < {required}）"
                    )
                status(f"Java {final_info.major} 运行环境已准备好")
                return final_info
            except Exception as exc:
                if cancelled():
                    return None
                errors.append(f"{label}：{exc}")
                status(f"{label}不可用，正在切换下载线路…")
            finally:
                try:
                    archive.unlink()
                except OSError:
                    pass

    detail = "；".join(errors) if errors else "没有可用的下载线路"
    raise RuntimeError(f"Java {major} 运行环境下载失败：{detail}")
