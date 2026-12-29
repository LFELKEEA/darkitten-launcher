from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from . import game_perf
from .config import APP_DIR
from .downloader import DownloadCancelled, download_to_file
from .installer import (
    BMCL_MAVEN,
    CENTRAL_MAVEN,
    InstallCancelled,
    _http_open,
    fetch_json,
    get_manifest,
)
from .loaders import (
    FABRIC_META,
    FABRIC_META_BMCL,
    _check_cancel,
    _download,
    _installer_urls,
    _patch_installer,
    _preseed_libraries,
)
from .mods import (
    META_DIR_NAME,
    load_mod_meta,
    mod_meta_icon_path,
    mod_meta_json_path,
    write_mod_meta,
)
from .versions import maven_path

SERVER_NAMES = {
    "paper": "Paper",
    "spigot": "Spigot",
    "fabric": "Fabric",
    "forge": "Forge",
    "neoforge": "NeoForge",
}
PLUGIN_SERVERS = {"paper", "spigot"}
SERVER_BADGE = {
    "paper": "blue",
    "spigot": "orange",
    "fabric": "purple",
    "forge": "orange",
    "neoforge": "purple",
}

SERVERS_DIR = APP_DIR / "servers"
SERVER_CACHE = APP_DIR / "cache" / "servers"
BUILDTOOLS_URL = (
    "https://hub.spigotmc.org/jenkins/job/BuildTools/"
    "lastSuccessfulBuild/artifact/target/BuildTools.jar"
)
PAPER_API = "https://fill.papermc.io/v3/projects/paper"
# Paperclip 的启动缓存通常只有一两个文件；设上限是为了防止异常清单
# 让安装阶段替用户预下载一大串无关内容。超出部分交给首次启动按需下载。
PAPER_PRESEED_MAX_FILES = 4
PAPER_PRESEED_MAX_BYTES = 256 * 1024 * 1024
# Paper 启动缓存文件不多（最多 4 个），2～3 路并发足以把“逐个等首字节”
# 的串行时间压下去，又不会把全局下载预算吃满。真正的连接数仍由
# downloader 的全局调度器统一收口。
PAPER_PRESEED_WORKERS = 3
EULA_URL = "https://aka.ms/MinecraftEULA"
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str], None]
ProcessCallback = Callable[[subprocess.Popen | None], None]

DEFAULT_PROPERTIES = {
    "server-port": "25565",
    "online-mode": "false",
    "motd": "Darkitten Server",
    "max-players": "20",
    "view-distance": "10",
    "simulation-distance": "10",
    "enable-command-block": "true",
    "allow-flight": "true",
    "spawn-protection": "0",
    "difficulty": "easy",
    "gamemode": "survival",
    "level-name": "world",
    "pvp": "true",
}


class ServerError(Exception):
    pass


# ---------------------------------------------------------------------------
# 数据模型与目录


@dataclass
class ServerInfo:
    folder: str
    name: str
    kind: str
    mc_version: str
    loader_version: str = ""
    java_path: str = ""
    memory_mb: int = 4096
    jvm_args: str = ""
    port: int = 25565
    online_mode: bool = False
    seed: str = ""
    eula: bool = False
    installed: bool = False
    install_error: str = ""
    launch_kind: str = ""
    launch_target: str = ""
    launch_classpath: list[str] = field(default_factory=list)
    paper_build: int = 0
    created_at: str = ""
    installed_at: str = ""
    last_started: str = ""

    @property
    def type_name(self) -> str:
        return SERVER_NAMES.get(self.kind, self.kind or "未知")

    @property
    def is_plugin_server(self) -> bool:
        return self.kind in PLUGIN_SERVERS

    @property
    def addon_dir_name(self) -> str:
        return "plugins" if self.is_plugin_server else "mods"

    @property
    def addon_label(self) -> str:
        return "插件" if self.is_plugin_server else "Mod"

    @property
    def path(self) -> Path:
        return SERVERS_DIR / self.folder

    @property
    def display_version(self) -> str:
        if self.kind == "paper" and self.paper_build:
            return f"{self.mc_version} · #{self.paper_build}"
        if self.loader_version:
            return f"{self.mc_version} · {self.loader_version}"
        return self.mc_version


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_folder(name: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name or "")).strip()
    text = text.rstrip(". ")
    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if not text or text.upper() in reserved:
        text = "server"
    return text[:48]


def new_server_folder(name: str, kind: str, mc_version: str) -> str:
    SERVERS_DIR.mkdir(parents=True, exist_ok=True)
    base = _safe_folder(name) or _safe_folder(f"{kind}-{mc_version}")
    folder = base
    index = 2
    while (SERVERS_DIR / folder).exists():
        folder = f"{base}-{index}"
        index += 1
    return folder


def server_json_path(info: ServerInfo) -> Path:
    return info.path / "server.json"


def save_server(info: ServerInfo) -> None:
    path = server_json_path(info)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(info)
    data["kind"] = info.kind
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_server(folder: str) -> ServerInfo | None:
    folder = str(folder or "")
    if not folder or Path(folder).name != folder:
        return None
    path = SERVERS_DIR / folder / "server.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    data["folder"] = folder
    known = set(ServerInfo.__dataclass_fields__)
    clean = {k: v for k, v in data.items() if k in known}
    try:
        info = ServerInfo(**clean)
    except Exception:
        return None
    if info.kind not in SERVER_NAMES:
        return None
    try:
        info.memory_mb = max(512, min(65536, int(info.memory_mb or 4096)))
    except Exception:
        info.memory_mb = 4096
    info.jvm_args = str(info.jvm_args or "").strip()[:2000]
    try:
        info.port = max(1, min(65535, int(info.port or 25565)))
    except Exception:
        info.port = 25565
    if not isinstance(info.launch_classpath, list):
        info.launch_classpath = []
    info.launch_classpath = [str(item) for item in info.launch_classpath if item]
    info.eula = bool(info.eula) or eula_path(info).exists()
    return info


def scan_servers() -> list[ServerInfo]:
    if not SERVERS_DIR.exists():
        return []
    result: list[ServerInfo] = []
    try:
        folders = [p for p in SERVERS_DIR.iterdir() if p.is_dir()]
    except OSError:
        return []
    for folder in folders:
        info = load_server(folder.name)
        if info is not None:
            result.append(info)
    result.sort(key=lambda item: (item.installed, item.created_at), reverse=True)
    return result


def eula_path(info: ServerInfo) -> Path:
    return info.path / "eula.txt"


def write_eula(info: ServerInfo) -> None:
    info.path.mkdir(parents=True, exist_ok=True)
    eula_path(info).write_text("eula=true\n", encoding="utf-8")
    info.eula = True


def addons_dir(info: ServerInfo) -> Path:
    return info.path / info.addon_dir_name


def _properties_escape(value: str) -> str:
    text = str(value or "")
    text = text.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    text = text.replace("=", "\\=").replace(":", "\\:")
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code < 32 or code > 126:
            if code <= 0xFFFF:
                out.append(f"\\u{code:04x}")
            else:
                out.append("?")
        else:
            out.append(ch)
    return "".join(out)


def update_server_properties(
    info: ServerInfo, updates: dict[str, Any] | None = None
) -> None:
    path = info.path / "server.properties"
    info.path.mkdir(parents=True, exist_ok=True)
    values = {k: str(v) for k, v in DEFAULT_PROPERTIES.items()}
    values.update(
        {
            "server-port": str(info.port),
            "online-mode": "true" if info.online_mode else "false",
        }
    )
    seed = str(getattr(info, "seed", "") or "").strip()
    if seed:
        values["level-seed"] = seed
    for key, value in (updates or {}).items():
        values[str(key)] = str(value)

    lines: list[str] = []
    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
    existing: dict[str, int] = {}
    for index, line in enumerate(lines):
        raw = line.strip()
        if not raw or raw.startswith("#") or raw.startswith("!") or "=" not in raw:
            continue
        key = raw.split("=", 1)[0].strip()
        existing[key] = index
    for key, value in values.items():
        encoded = f"{key}={_properties_escape(value)}"
        if key in existing:
            lines[existing[key]] = encoded
        else:
            lines.append(encoded)
    if not lines:
        lines = ["#Minecraft server properties"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def check_port(port: int, host: str = "") -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def required_java_major(mc_version: str) -> int:
    from .java import required_java_major as _required_java_major

    return _required_java_major(mc_version)


def send_to_recycle_bin(path: Path) -> tuple[bool, str]:
    """优先移动到 Windows 回收站，失败时移入启动器内 .trash 目录。"""
    target = Path(path)
    if not target.exists():
        return False, "文件夹不存在"
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _SHFileOpStructW(ctypes.Structure):
                _fields_ = [
                    ("hwnd", wintypes.HWND),
                    ("wFunc", wintypes.UINT),
                    ("pFrom", ctypes.c_wchar_p),
                    ("pTo", ctypes.c_wchar_p),
                    ("fFlags", wintypes.USHORT),
                    ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p),
                    ("lpszProgressTitle", ctypes.c_wchar_p),
                ]

            buffer = ctypes.create_unicode_buffer(str(target.resolve()) + "\0")
            op = _SHFileOpStructW()
            op.hwnd = None
            op.wFunc = 3  # FO_DELETE
            op.pFrom = ctypes.cast(buffer, ctypes.c_wchar_p)
            op.pTo = None
            op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO | NOCONFIRM | SILENT | NOERRORUI
            op.fAnyOperationsAborted = False
            op.hNameMappings = None
            op.lpszProgressTitle = None
            shell = ctypes.windll.shell32
            shell.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFileOpStructW)]
            shell.SHFileOperationW.restype = ctypes.c_int
            code = shell.SHFileOperationW(ctypes.byref(op))
            if code == 0 and not op.fAnyOperationsAborted:
                return True, "已移动到回收站"
        except Exception:
            pass
    try:
        trash = APP_DIR / ".trash" / "servers"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        destination = trash / f"{stamp}-{target.name}"
        index = 2
        while destination.exists():
            destination = trash / f"{stamp}-{target.name}-{index}"
            index += 1
        shutil.move(str(target), str(destination))
        return True, f"已移入启动器回收目录：{destination}"
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# 基础工具


def _get_json(url: str, timeout: int = 45) -> Any:
    with _http_open(
        url,
        timeout=timeout,
        headers={"Accept": "application/json"},
    ) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _find_git() -> str:
    found = shutil.which("git")
    if found:
        return found
    candidates = [
        Path("C:/Program Files/Git/cmd/git.exe"),
        Path("C:/Program Files/Git/bin/git.exe"),
        Path("C:/Program Files (x86)/Git/cmd/git.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Git/cmd/git.exe",
    ]
    for item in candidates:
        try:
            if item.exists():
                return str(item)
        except OSError:
            continue
    raise ServerError("没有找到 Git。Spigot 的 BuildTools 需要 Git，请先安装 Git 后重试。")


def _run_process(
    cmd: list[str],
    cwd: Path,
    *,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
    process_cb: ProcessCallback | None,
    env: dict[str, str] | None = None,
) -> int:
    log_cb("运行：" + subprocess.list2cmdline(cmd))
    startupinfo = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=CREATE_NO_WINDOW,
            startupinfo=startupinfo,
            env=env,
        )
    except Exception as exc:
        raise ServerError(f"无法启动安装进程：{exc}") from exc

    if process_cb:
        process_cb(proc)
    cancelled = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                try:
                    proc.terminate()
                except Exception:
                    pass
                break
            text = line.rstrip("\r\n")
            if text:
                log_cb(text)
        try:
            code = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
            except Exception:
                pass
            code = proc.wait(timeout=10)
    finally:
        if process_cb:
            process_cb(None)

    if cancelled or (cancel_event is not None and cancel_event.is_set()):
        raise InstallCancelled()
    return int(code)


# ---------------------------------------------------------------------------
# 安装服务端


def _vanilla_server_jar(
    info: ServerInfo,
    *,
    source: str,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> Path:
    dest = info.path / "server.jar"
    progress_cb(60, "获取 Minecraft 服务端文件…")
    manifest = get_manifest(source, log=log_cb)
    entry = next(
        (
            item
            for item in manifest.get("versions") or []
            if isinstance(item, dict) and item.get("id") == info.mc_version
        ),
        None,
    )
    if not entry or not entry.get("url"):
        raise ServerError(f"版本清单里没有 Minecraft {info.mc_version}")

    version_data: dict[str, Any] | None = None
    errors: list[str] = []
    for version_url in (
        str(entry.get("url") or ""),
        f"https://bmclapi2.bangbang93.com/version/{urllib.parse.quote(info.mc_version)}/json",
    ):
        if not version_url:
            continue
        try:
            data = fetch_json(version_url)
            if isinstance(data.get("downloads"), dict):
                version_data = data
                break
        except Exception as exc:
            errors.append(str(exc))
    if version_data is None:
        raise ServerError(f"无法读取 Minecraft {info.mc_version} 的版本信息：{errors[-1] if errors else '未知错误'}")

    server = (version_data.get("downloads") or {}).get("server") or {}
    if not server.get("url"):
        raise ServerError(f"Minecraft {info.mc_version} 没有可用的服务端下载地址")
    urls = [
        f"https://bmclapi2.bangbang93.com/version/{urllib.parse.quote(info.mc_version)}/server",
        str(server["url"]),
    ]
    log_cb(f"下载 Minecraft {info.mc_version} 服务端")
    _download(
        urls,
        dest,
        sha1=str(server.get("sha1") or ""),
        size=int(server.get("size") or 0),
        label="Minecraft 服务端",
        cancel_event=cancel_event,
    )
    if not zipfile.is_zipfile(dest):
        raise ServerError("下载到的 Minecraft 服务端不是有效的 jar 文件")
    return dest


def _install_paper(
    info: ServerInfo,
    *,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> None:
    progress_cb(3, f"查询 Paper {info.mc_version} 构建…")
    mc = urllib.parse.quote(info.mc_version, safe="")
    url = f"{PAPER_API}/versions/{mc}/builds"
    try:
        data = _get_json(url, timeout=60)
    except Exception as exc:
        raise ServerError(f"无法获取 Paper 构建列表：{exc}") from exc
    builds = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    if not builds:
        raise ServerError(
            f"Paper 没有 Minecraft {info.mc_version} 的构建，"
            "请换一个版本，或改用 Spigot。"
        )
    stable = [item for item in builds if str(item.get("channel")).upper() == "STABLE"]
    candidates = stable or builds
    try:
        build = max(candidates, key=lambda item: int(item.get("id") or 0))
    except Exception:
        build = candidates[0]
    downloads = build.get("downloads") or {}
    download = downloads.get("server:default")
    if not isinstance(download, dict):
        download = next(
            (
                item
                for item in downloads.values()
                if isinstance(item, dict) and item.get("url")
            ),
            None,
        )
    if not isinstance(download, dict) or not download.get("url"):
        raise ServerError("Paper 构建里没有服务端下载地址")

    build_id = int(build.get("id") or 0)
    filename = str(download.get("name") or f"paper-{info.mc_version}-{build_id}.jar")
    size = int(download.get("size") or 0)
    sha256 = str((download.get("checksums") or {}).get("sha256") or "")
    log_cb(f"Paper 构建 #{build_id} · {filename} · {size / 1024 / 1024:.1f} MB")
    progress_cb(8, f"下载 Paper #{build_id}…")

    dest = info.path / "server.jar"
    last_error = ""
    for attempt in range(2):
        _download(
            [str(download["url"])],
            dest,
            size=size,
            label=f"Paper #{build_id}",
            cancel_event=cancel_event,
        )
        if not sha256 or _sha256_file(dest).lower() == sha256.lower():
            break
        last_error = "SHA256 校验失败"
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        raise ServerError(f"Paper 服务端下载失败：{last_error}")
    if not zipfile.is_zipfile(dest):
        raise ServerError("Paper 服务端不是有效的 jar 文件")

    info.paper_build = build_id
    info.launch_kind = "jar"
    info.launch_target = "server.jar"
    progress_cb(92, "Paper 服务端已就绪")
    _preseed_paper_cache(
        info,
        dest,
        progress_cb=progress_cb,
        log_cb=log_cb,
        cancel_event=cancel_event,
    )


def _paper_download_contexts(jar_path: Path) -> list[tuple[str, str, str]]:
    try:
        with zipfile.ZipFile(jar_path) as jar:
            try:
                raw = jar.read("META-INF/download-context").decode("utf-8", "replace")
            except KeyError:
                return []
    except (OSError, zipfile.BadZipFile):
        return []
    contexts: list[tuple[str, str, str]] = []
    for line in raw.splitlines():
        parts = line.strip().split("\t")
        if len(parts) != 3:
            continue
        digest, url, filename = (part.strip() for part in parts)
        if digest and url and filename and "/" not in filename and "\\" not in filename:
            contexts.append((digest.lower(), url, filename))
    return contexts


def _preseed_paper_cache(
    info: ServerInfo,
    jar_path: Path,
    *,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None = None,
) -> None:
    """预先下载 Paperclip 需要的 Mojang 服务端缓存，避免首次启动卡在官方源。

    同一批文件用 2～3 路并发下载：这些缓存来自同一个 Mojang 源，
    串行时每条线路的首字节等待会完整叠加。文件数量与总容量上限保持
    不变，连接数仍由 downloader 的全局调度器统一收口。
    """
    contexts = _paper_download_contexts(jar_path)
    if not contexts:
        return
    cache_dir = info.path / "cache"
    seeded_bytes = 0
    tasks: list[tuple[str, str, str]] = []
    for index, (digest, url, filename) in enumerate(contexts):
        if index >= PAPER_PRESEED_MAX_FILES:
            log_cb(
                f"Paper 启动缓存超过 {PAPER_PRESEED_MAX_FILES} 个文件，"
                "其余文件交给 Paperclip 首次启动时按需下载。"
            )
            break
        if seeded_bytes >= PAPER_PRESEED_MAX_BYTES:
            log_cb(
                "Paper 启动缓存已达到 256 MB 预下载上限，"
                "其余文件交给 Paperclip 首次启动时按需下载。"
            )
            break
        cache_file = cache_dir / filename
        if cache_file.exists() and _sha256_file(cache_file).lower() == digest:
            try:
                seeded_bytes += max(0, cache_file.stat().st_size)
            except OSError:
                pass
            continue
        if cache_file.exists():
            try:
                cache_file.unlink()
            except OSError:
                pass
        tasks.append((digest, url, filename))

    if not tasks:
        progress_cb(97, "Paper 启动缓存已准备")
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    workers = max(1, min(PAPER_PRESEED_WORKERS, len(tasks)))
    log_cb(
        f"并行预下载 {len(tasks)} 个 Paper 启动缓存文件（{workers} 路）"
    )
    counter_lock = threading.Lock()
    completed = [0]

    def seed_one(digest: str, url: str, filename: str) -> int:
        cache_file = cache_dir / filename
        candidates: list[str] = []
        if filename.startswith("mojang_"):
            candidates.append(
                "https://bmclapi2.bangbang93.com/version/"
                + urllib.parse.quote(info.mc_version, safe="")
                + "/server"
            )
        candidates.append(url)
        log_cb(f"预下载 Paper 启动缓存：{filename}")
        seeded = False
        for candidate in dict.fromkeys(candidates):
            _check_cancel(cancel_event)
            try:
                _download(
                    [candidate],
                    cache_file,
                    label=filename,
                    cancel_event=cancel_event,
                )
            except InstallCancelled:
                raise
            except Exception:
                continue
            if cache_file.exists() and _sha256_file(cache_file).lower() == digest:
                seeded = True
                break
            try:
                cache_file.unlink()
            except OSError:
                pass
        if seeded:
            log_cb(f"Paper 启动缓存已准备：{filename}")
            try:
                return max(0, cache_file.stat().st_size)
            except OSError:
                return 0
        log_cb(
            "无法预下载 Paper 启动缓存，首次启动时 Paperclip 会自行下载；"
            "如果官方源不可用，启动可能失败。"
        )
        return 0

    pool = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="dkl-paper-cache"
    )
    futures = {pool.submit(seed_one, *task): task for task in tasks}
    try:
        for future in as_completed(futures):
            size = future.result()
            with counter_lock:
                completed[0] += 1
                done = completed[0]
            seeded_bytes += size
            progress_cb(
                94 + min(2, done),
                f"预下载 Paper 启动缓存（{done}/{len(tasks)}）…",
            )
    except InstallCancelled:
        for future in futures:
            future.cancel()
        raise
    except Exception:
        for future in futures:
            future.cancel()
        raise
    finally:
        pool.shutdown(wait=True)
    progress_cb(97, "Paper 启动缓存已准备")


def _install_spigot(
    info: ServerInfo,
    *,
    java_path: str,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
    process_cb: ProcessCallback | None,
) -> None:
    # 先试现成构建：hub.spigotmc.org 已对匿名用户关闭源码 Git（BuildTools
    # 编译必然失败），getbukkit 上还有官方构建的 jar，秒级就能拿到。
    if _install_spigot_prebuilt(info, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event):
        return
    log_cb("没有找到现成的 Spigot 构建，改用 BuildTools 现场编译（耗时较长）。")
    _build_spigot(
        info,
        java_path=java_path,
        progress_cb=progress_cb,
        log_cb=log_cb,
        cancel_event=cancel_event,
        process_cb=process_cb,
    )


def _install_spigot_prebuilt(
    info: ServerInfo,
    *,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> bool:
    """从 getbukkit 下载现成的 Spigot jar，成功返回 True。"""
    version = str(info.mc_version or "").strip()
    if not version:
        return False
    dest = info.path / "server.jar"
    urls = spigot_build_urls(version)
    for url in urls:
        progress_cb(6, f"正在下载 Spigot {version}（现成构建，约 70 MB）…")
        # getbukkit 会不定时掐断连接，但下载器会保留 .part 分段和元数据，
        # 对同一地址重试能接着上次的进度继续，不会从头再来。换地址则会
        # 因为 URL 变化丢弃断点，所以先把同一个地址试满再换。
        for attempt in range(4):
            try:
                download_to_file(
                    url,
                    dest,
                    cancel_event=cancel_event,
                    progress_cb=lambda done, total: progress_cb(
                        _spigot_percent(done, total),
                        f"正在下载 Spigot {version} · "
                        f"{done / 1048576:.1f}/{total / 1048576:.1f} MB",
                    )
                    if total
                    else None,
                    # getbukkit 单连接只有几 KB/s，分段并发能跑到 100-200 KB/s；
                    # 连接开太多会被限流，8 是实测的平衡点。
                    connections=8,
                    timeout=30,
                )
            except DownloadCancelled:
                raise
            except Exception as exc:
                log_cb(f"下载中断（第 {attempt + 1}/4 次）：{exc}")
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled() from exc
                continue
            break
        if dest.is_file() and _is_server_jar(dest):
            info.launch_kind = "jar"
            info.launch_target = "server.jar"
            progress_cb(92, "Spigot 服务端已就绪")
            log_cb(f"Spigot 服务端：官方构建 {version}")
            return True
        if dest.is_file():
            log_cb(f"{url} 下载的内容不是有效的 jar，已丢弃")
            try:
                dest.unlink()
            except OSError:
                pass
        for leftover in dest.parent.glob(dest.name + ".part*"):
            try:
                leftover.unlink()
            except OSError:
                pass
    return False


def _is_server_jar(path: Path) -> bool:
    """确认下载到的是真正的 jar，而不是 CDN 的错误页。"""
    try:
        if path.stat().st_size < 1024:
            return False
        with zipfile.ZipFile(path) as archive:
            return "META-INF/MANIFEST.MF" in archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def _spigot_percent(done: int, total: int) -> int:
    if not total:
        return 6
    return max(6, min(90, 6 + int(done * 84 / total)))


def spigot_build_urls(mc_version: str) -> list[str]:
    """getbukkit 的 Spigot 构建地址；两个 CDN 都试一遍。"""
    version = str(mc_version or "").strip()
    if not version:
        return []
    return [
        f"https://download.getbukkit.org/spigot/spigot-{version}.jar",
        f"https://cdn.getbukkit.org/spigot/spigot-{version}.jar",
    ]


def _build_spigot(
    info: ServerInfo,
    *,
    java_path: str,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
    process_cb: ProcessCallback | None,
) -> None:
    git = _find_git()
    build_dir = SERVER_CACHE / "spigot" / _safe_folder(info.mc_version)
    build_dir.mkdir(parents=True, exist_ok=True)
    buildtools = build_dir / "BuildTools.jar"

    progress_cb(4, "下载 Spigot BuildTools…")
    _download(
        [BUILDTOOLS_URL],
        buildtools,
        label="Spigot BuildTools",
        cancel_event=cancel_event,
    )

    def find_jar() -> Path | None:
        candidates = []
        for item in build_dir.glob("spigot-*.jar"):
            name = item.name.lower()
            if any(
                part in name
                for part in ("-sources", "-javadoc", "-original", "-deprecated")
            ):
                continue
            candidates.append(item)
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.stat().st_mtime)

    existing = find_jar()
    if existing:
        log_cb(f"复用缓存中的 {existing.name}")
    else:
        log_cb(
            "Spigot 首次构建需要 Git 和较长时间（通常 10-30 分钟）；"
            "如果官方源码 Git 拒绝匿名访问，构建会失败，这时建议改用 Paper。"
        )
        env = os.environ.copy()
        env["PATH"] = str(Path(git).parent) + os.pathsep + env.get("PATH", "")
        progress_cb(10, "BuildTools 正在编译 Spigot（耗时较长）…")
        network_error = False

        def build_log(message: str) -> None:
            nonlocal network_error
            if any(
                token in message
                for token in (
                    "ConnectException",
                    "UnknownHostException",
                    "Connection timed out",
                    "Network is unreachable",
                )
            ):
                network_error = True
            log_cb(message)

        code = _run_process(
            [java_path, "-jar", "BuildTools.jar", "--rev", info.mc_version, "--compile", "spigot"],
            build_dir,
            log_cb=build_log,
            cancel_event=cancel_event,
            process_cb=process_cb,
            env=env,
        )
        if code != 0:
            if network_error:
                raise ServerError(
                    "Spigot BuildTools 无法访问 hub.spigotmc.org"
                    "（官方源码 Git 已不再对匿名用户开放，或当前网络受限）。"
                    "建议改用 Paper 服务端，它可以直接兼容 Spigot 插件；"
                    "也可以检查网络或代理后重试。"
                )
            raise ServerError(f"Spigot BuildTools 退出代码 {code}，请查看日志")
        existing = find_jar()
    if not existing:
        raise ServerError("BuildTools 已结束，但没有找到生成的 Spigot jar")

    progress_cb(90, "复制 Spigot 服务端…")
    dest = info.path / "server.jar"
    shutil.copy2(existing, dest)
    info.launch_kind = "jar"
    info.launch_target = "server.jar"
    log_cb(f"Spigot 服务端：{existing.name}")


def _install_fabric(
    info: ServerInfo,
    *,
    source: str,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> None:
    progress_cb(3, "读取 Fabric 服务端配置…")
    meta: dict[str, Any] | None = None
    errors: list[str] = []
    for url in (
        f"{FABRIC_META_BMCL}/versions/loader/{info.mc_version}/{info.loader_version}/server/json",
        f"{FABRIC_META}/versions/loader/{info.mc_version}/{info.loader_version}/server/json",
    ):
        try:
            data = _get_json(url, timeout=45)
            if isinstance(data, dict) and data.get("libraries"):
                meta = data
                break
        except Exception as exc:
            errors.append(str(exc))
    if meta is None:
        raise ServerError(
            "无法获取 Fabric 服务端配置："
            + (errors[-1] if errors else "Fabric 返回内容为空")
        )

    libraries = [lib for lib in meta.get("libraries") or [] if isinstance(lib, dict)]
    if not libraries:
        raise ServerError("Fabric 服务端配置缺少依赖库")
    log_cb(f"Fabric 服务端依赖 {len(libraries)} 个")

    classpath: list[str] = []
    total = len(libraries)
    for index, lib in enumerate(libraries, start=1):
        _check_cancel(cancel_event)
        path = maven_path(str(lib.get("name") or ""))
        if not path:
            continue
        dest = info.path / "libraries" / Path(path)
        base = str(lib.get("url") or "https://maven.fabricmc.net/")
        if not base.endswith("/"):
            base += "/"
        encoded = urllib.parse.quote(path, safe="/")
        urls = [
            BMCL_MAVEN + encoded,
            BMCL_MAVEN + path,
            CENTRAL_MAVEN + path,
            base + path,
        ]
        _download(
            urls,
            dest,
            sha1=str(lib.get("sha1") or ""),
            size=int(lib.get("size") or 0),
            label=str(lib.get("name") or path),
            cancel_event=cancel_event,
        )
        classpath.append(str(Path("libraries") / Path(path)))
        progress_cb(
            6 + int(45 * index / max(1, total)),
            f"下载 Fabric 依赖 {index}/{total}",
        )

    _vanilla_server_jar(
        info,
        source=source,
        progress_cb=progress_cb,
        log_cb=log_cb,
        cancel_event=cancel_event,
    )
    classpath.append("server.jar")

    info.launch_kind = "classpath"
    info.launch_target = str(
        meta.get("mainClass")
        or "net.fabricmc.loader.impl.launch.knot.KnotServer"
    )
    info.launch_classpath = classpath
    progress_cb(94, "Fabric 服务端已就绪")


def _read_install_profile(jar_path: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(jar_path) as jar:
            try:
                raw = jar.read("install_profile.json")
            except KeyError:
                return {}
    except (OSError, zipfile.BadZipFile):
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _preseed_forge_server_jar(
    info: ServerInfo,
    installer: Path,
    *,
    source: str,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> None:
    """Forge/NeoForge 安装器会从 Mojang 官网下载原版服务端，这里提前放到它期望的路径。"""
    profile = _read_install_profile(installer)
    template = str(profile.get("serverJarPath") or "")
    if not template:
        return
    relative = (
        template.replace("{LIBRARY_DIR}", "libraries")
        .replace("{MINECRAFT_VERSION}", info.mc_version)
        .replace("\\", "/")
        .lstrip("/")
    )
    target = (info.path / relative).resolve()
    try:
        target.relative_to(info.path.resolve())
    except ValueError:
        return
    if target.exists() and zipfile.is_zipfile(target):
        log_cb(f"原版服务端已存在：{target.name}")
        return
    target.parent.mkdir(parents=True, exist_ok=True)

    server: dict[str, Any] = {}
    try:
        manifest = get_manifest(source, log=log_cb)
        entry = next(
            (
                item
                for item in manifest.get("versions") or []
                if isinstance(item, dict) and item.get("id") == info.mc_version
            ),
            None,
        )
        if entry and entry.get("url"):
            data = fetch_json(str(entry["url"]))
            server = (data.get("downloads") or {}).get("server") or {}
    except Exception as exc:
        log_cb(f"读取 Mojang 服务端信息失败：{exc}")
    if not server.get("url"):
        try:
            data = _get_json(
                "https://bmclapi2.bangbang93.com/version/"
                + urllib.parse.quote(info.mc_version, safe="")
                + "/json",
                timeout=30,
            )
            if isinstance(data, dict):
                server = (data.get("downloads") or {}).get("server") or {}
        except Exception as exc:
            log_cb(f"读取 BMCL 服务端信息失败：{exc}")

    urls = [
        "https://bmclapi2.bangbang93.com/version/"
        + urllib.parse.quote(info.mc_version, safe="")
        + "/server"
    ]
    if server.get("url"):
        urls.append(str(server["url"]))
    progress_cb(44, f"预下载 {SERVER_NAMES[info.kind]} 需要的原版服务端…")
    log_cb(f"预下载 Minecraft {info.mc_version} 原版服务端：{relative}")
    _download(
        urls,
        target,
        sha1=str(server.get("sha1") or ""),
        size=int(server.get("size") or 0),
        label="Minecraft 服务端",
        cancel_event=cancel_event,
    )
    if not zipfile.is_zipfile(target):
        try:
            target.unlink()
        except OSError:
            pass
        raise ServerError("预下载的原版服务端不是有效的 jar 文件")


_PROGUARD_CLASS = re.compile(r"^(\S+) -> (\S+):$")
_PROGUARD_FIELD = re.compile(r"^\s+(\S+) ([^\s(]+) -> (\S+)$")
_PROGUARD_METHOD = re.compile(
    r"^\s+(?:\d+:\d+:)?(\S+) ([^\s(]+)\((.*)\) -> (\S+)$"
)
_JAVA_PRIMITIVES = {
    "void": "V",
    "boolean": "Z",
    "byte": "B",
    "char": "C",
    "short": "S",
    "int": "I",
    "long": "J",
    "float": "F",
    "double": "D",
}


def _proguard_type(value: str) -> str:
    dims = ""
    while value.endswith("[]"):
        dims += "["
        value = value[:-2]
    if value in _JAVA_PRIMITIVES:
        return dims + _JAVA_PRIMITIVES[value]
    return dims + "L" + value.replace(".", "/") + ";"


def _proguard_descriptor(return_type: str, args: str) -> str:
    parts: list[str] = []
    depth = 0
    current = ""
    for char in args:
        if char == "<":
            depth += 1
        elif char == ">":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    if current.strip():
        parts.append(current)
    params = "".join(_proguard_type(part.strip()) for part in parts if part.strip())
    return f"({params}){_proguard_type(return_type)}"


def _java_string_hash(value: str) -> int:
    result = 0
    for char in value:
        result = (31 * result + ord(char)) & 0xFFFFFFFF
    return result


def _hashmap_iteration_order(keys: list[str]) -> dict[str, int]:
    """复刻 Java HashMap 的桶遍历顺序，srgutils 输出同名字方法时依赖这个顺序。"""
    unique = list(dict.fromkeys(keys))
    capacity = 16
    while len(unique) > capacity * 0.75:
        capacity *= 2
    buckets: dict[int, list[str]] = {}
    for key in unique:
        h = _java_string_hash(key)
        index = ((h ^ (h >> 16)) & 0xFFFFFFFF) & (capacity - 1)
        buckets.setdefault(index, []).append(key)
    order: dict[str, int] = {}
    for index in range(capacity):
        for key in buckets.get(index, []):
            order[key] = len(order)
    return order


def _proguard_to_tsrg(raw: bytes) -> bytes:
    """把 Mojang ProGuard 映射转换成 srgutils 生成的 TSRG 文本。"""
    classes: list[tuple[str, str, list[tuple[int, str, str, str]]]] = []
    current: list[tuple[str, str, list[tuple[int, str, str, str]]]] | None = None
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line or line.startswith("#"):
            continue
        if not line[0].isspace():
            match = _PROGUARD_CLASS.match(line)
            if match:
                current = (match.group(1), match.group(2), [])
                classes.append(current)
            continue
        if current is None:
            continue
        match = _PROGUARD_METHOD.match(line)
        if match:
            return_type, name, args, mapped = match.groups()
            current[2].append(
                (1, name, mapped, _proguard_descriptor(return_type, args))
            )
            continue
        match = _PROGUARD_FIELD.match(line)
        if match:
            field_type, name, mapped = match.groups()
            current[2].append((0, name, mapped, _proguard_type(field_type)))

    classes.sort(key=lambda item: item[0])
    lines: list[str] = []
    for original, mapped, members in classes:
        lines.append(original.replace(".", "/") + " " + mapped.replace(".", "/"))
        fields = sorted((item for item in members if item[0] == 0), key=lambda x: x[1])
        methods = [item for item in members if item[0] == 1]
        order = _hashmap_iteration_order([item[1] + item[3] for item in methods])
        methods.sort(key=lambda item: (item[1], order.get(item[1] + item[3], 0)))
        for _, name, mapped_name, _ in fields:
            lines.append(f"\t{name} {mapped_name}")
        for _, name, mapped_name, descriptor in methods:
            lines.append(f"\t{name} {descriptor} {mapped_name}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _preseed_forge_mappings(
    info: ServerInfo,
    installer: Path,
    *,
    source: str,
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> None:
    """提前生成 Forge/NeoForge 安装器需要的 Mojang 映射，避开它写死的官网地址。"""
    profile = _read_install_profile(installer)
    data = profile.get("data") or {}
    coordinate = data.get("MOJMAPS")
    expected = data.get("MOJMAPS_SHA")
    if isinstance(coordinate, dict):
        coordinate = coordinate.get("server")
    if isinstance(expected, dict):
        expected = expected.get("server")
    coordinate = str(coordinate or "").strip().strip("[]")
    expected = str(expected or "").strip().strip("'\"")
    if not coordinate or not expected:
        return
    name = coordinate.split("@", 1)[0]
    parts = name.split(":")
    if len(parts) < 3:
        return
    classifier = parts[3] if len(parts) > 3 else ""
    filename = f"{parts[1]}-{parts[2]}"
    if classifier:
        filename += f"-{classifier}"
    filename += ".tsrg"
    relative = "/".join(parts[0].split(".") + [parts[1], parts[2], filename])
    target = (info.path / "libraries" / relative).resolve()
    try:
        target.relative_to(info.path.resolve())
    except ValueError:
        return
    if target.exists() and _sha1_file_bytes(target.read_bytes()) == expected.lower():
        return

    server_mappings: dict[str, Any] = {}
    try:
        manifest = get_manifest(source, log=log_cb)
        entry = next(
            (
                item
                for item in manifest.get("versions") or []
                if isinstance(item, dict) and item.get("id") == info.mc_version
            ),
            None,
        )
        if entry and entry.get("url"):
            version_data = fetch_json(str(entry["url"]))
            server_mappings = (version_data.get("downloads") or {}).get(
                "server_mappings"
            ) or {}
    except Exception as exc:
        log_cb(f"读取 Mojang 映射信息失败：{exc}")
    if not server_mappings.get("url"):
        log_cb("没有找到 Mojang 映射下载地址，安装器会尝试自行下载")
        return

    cache_file = SERVER_CACHE / "mappings" / f"server-{info.mc_version}.txt"
    progress_cb(45, "准备 Mojang 映射文件…")
    log_cb(f"预生成 Mojang 映射：{filename}")
    _download(
        [str(server_mappings["url"])],
        cache_file,
        sha1=str(server_mappings.get("sha1") or ""),
        size=int(server_mappings.get("size") or 0),
        label="Mojang 映射",
        cancel_event=cancel_event,
    )
    try:
        converted = _proguard_to_tsrg(cache_file.read_bytes())
    except Exception as exc:
        log_cb(f"转换 Mojang 映射失败：{exc}")
        return
    actual = _sha1_file_bytes(converted)
    if actual != expected.lower():
        log_cb(
            f"Mojang 映射校验不一致（期望 {expected[:8]}，实际 {actual[:8]}），"
            "仍写入文件供安装器尝试"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(converted)


def _sha1_file_bytes(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _patch_class_string(data: bytes, old: bytes, new: bytes) -> bytes:
    """替换 class 常量池里的 UTF-8 字符串，允许新字符串长度不同。"""
    if data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("不是有效的 class 文件")
    count = int.from_bytes(data[8:10], "big")
    pos = 10
    output = bytearray(data[:10])
    patched = 0
    index = 1
    while index < count:
        tag = data[pos]
        start = pos
        pos += 1
        if tag == 1:
            length = int.from_bytes(data[pos : pos + 2], "big")
            pos += 2
            raw = data[pos : pos + length]
            pos += length
            if raw == old:
                raw = new
                patched += 1
            output.append(tag)
            output += len(raw).to_bytes(2, "big")
            output += raw
        elif tag in (7, 8, 16, 19, 20):
            output.append(tag)
            output += data[pos : pos + 2]
            pos += 2
        elif tag == 15:
            output.append(tag)
            output += data[pos : pos + 3]
            pos += 3
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            output.append(tag)
            output += data[pos : pos + 4]
            pos += 4
        elif tag in (5, 6):
            output.append(tag)
            output += data[pos : pos + 8]
            pos += 8
            index += 1
        else:
            raise ValueError(f"未知常量池标签：{tag}（偏移 {start}）")
        index += 1
    output += data[pos:]
    if not patched:
        raise ValueError("class 里没有找到目标字符串")
    return bytes(output)


def _class_utf8_strings(data: bytes) -> list[bytes]:
    if data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("不是有效的 class 文件")
    count = int.from_bytes(data[8:10], "big")
    pos = 10
    index = 1
    strings: list[bytes] = []
    while index < count:
        tag = data[pos]
        pos += 1
        if tag == 1:
            length = int.from_bytes(data[pos : pos + 2], "big")
            pos += 2
            strings.append(data[pos : pos + length])
            pos += length
        elif tag in (7, 8, 16, 19, 20):
            pos += 2
        elif tag == 15:
            pos += 3
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            pos += 4
        elif tag in (5, 6):
            pos += 8
            index += 1
        else:
            raise ValueError(f"未知常量池标签：{tag}")
        index += 1
    return strings


def _patch_jar_manifest_url(
    jar_path: Path,
    class_suffix: str,
    new_url: bytes,
) -> bool:
    """把 class 里任意指向版本清单的 URL 常量替换成 new_url。"""
    changed = False
    temp = jar_path.with_name(jar_path.name + ".patchtmp")
    with zipfile.ZipFile(jar_path) as src, zipfile.ZipFile(
        temp, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.endswith(class_suffix):
                try:
                    strings = _class_utf8_strings(data)
                except ValueError:
                    strings = []
                old = next(
                    (
                        value
                        for value in strings
                        if b"version_manifest" in value
                        and value.startswith((b"http://", b"https://", b"file:"))
                    ),
                    None,
                )
                if old is not None and old != new_url:
                    data = _patch_class_string(data, old, new_url)
                    changed = True
            dst.writestr(item, data)
    if changed:
        os.replace(temp, jar_path)
    else:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return changed


def _rewrite_installer_profile(jar_path: Path, profile: dict[str, Any]) -> None:
    temp = jar_path.with_name(jar_path.name + ".profiletmp")
    with zipfile.ZipFile(jar_path) as src, zipfile.ZipFile(
        temp, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "install_profile.json":
                data = json.dumps(profile, ensure_ascii=False).encode("utf-8")
            dst.writestr(item, data)
    os.replace(temp, jar_path)


def _prepare_neoforge_local_manifest(
    info: ServerInfo,
    *,
    source: str,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
) -> Path | None:
    """生成本地版本清单与版本 JSON，让 NeoForge 映射下载器完全离线读取。"""
    version_data: dict[str, Any] = {}
    try:
        manifest = get_manifest(source, log=log_cb)
        entry = next(
            (
                item
                for item in manifest.get("versions") or []
                if isinstance(item, dict) and item.get("id") == info.mc_version
            ),
            None,
        )
        if entry and entry.get("url"):
            version_data = fetch_json(str(entry["url"]))
    except Exception as exc:
        log_cb(f"读取 Mojang 版本信息失败：{exc}")
        return None

    mappings = (version_data.get("downloads") or {}).get("server_mappings") or {}
    if not mappings.get("url"):
        log_cb("没有找到 Mojang 服务端映射地址，安装器会尝试自行下载")
        return None

    raw_file = SERVER_CACHE / "mappings" / f"server-{info.mc_version}.txt"
    try:
        _download(
            [str(mappings["url"])],
            raw_file,
            sha1=str(mappings.get("sha1") or ""),
            size=int(mappings.get("size") or 0),
            label="Mojang 服务端映射",
            cancel_event=cancel_event,
        )
    except Exception as exc:
        log_cb(f"下载 Mojang 服务端映射失败：{exc}")
        return None

    folder = SERVER_CACHE / "neoforge-local" / _safe_folder(info.mc_version)
    folder.mkdir(parents=True, exist_ok=True)
    version_file = folder / "version.json"
    manifest_file = folder / "version_manifest_v2.json"
    raw_bytes = raw_file.read_bytes()
    version_payload = {
        "id": info.mc_version,
        "downloads": {
            "server_mappings": {
                "sha1": _sha1_file_bytes(raw_bytes),
                "size": len(raw_bytes),
                "url": raw_file.resolve().as_uri(),
            }
        },
    }
    version_file.write_text(
        json.dumps(version_payload, ensure_ascii=False), encoding="utf-8"
    )
    manifest_payload = {
        "latest": {"release": info.mc_version, "snapshot": info.mc_version},
        "versions": [
            {
                "id": info.mc_version,
                "type": "release",
                "url": version_file.resolve().as_uri(),
            }
        ],
    }
    manifest_file.write_text(
        json.dumps(manifest_payload, ensure_ascii=False), encoding="utf-8"
    )
    log_cb(f"已生成离线映射清单：{manifest_file.name}")
    return manifest_file


def _patch_neoforge_mojmaps(
    info: ServerInfo,
    installer: Path,
    manifest_file: Path,
    *,
    log_cb: LogCallback,
) -> None:
    """把 NeoForge 映射下载器的清单地址改成刚生成的本地 file: 地址。"""
    profile = _read_install_profile(installer)
    libraries = [item for item in profile.get("libraries") or [] if isinstance(item, dict)]
    target_lib = None
    for item in libraries:
        if str(item.get("name") or "").startswith(
            "net.neoforged.installertools:installertools:"
        ):
            target_lib = item
            break
    if target_lib is None:
        log_cb("没有找到 NeoForge installertools 依赖")
        return
    artifact = (target_lib.get("downloads") or {}).get("artifact") or {}
    relative = str(artifact.get("path") or "")
    if not relative:
        return
    jar_path = info.path / "libraries" / relative
    if not jar_path.exists():
        log_cb("NeoForge installertools 尚未下载，跳过映射下载器补丁")
        return
    new_url = manifest_file.resolve().as_uri().encode("utf-8")
    try:
        changed = _patch_jar_manifest_url(
            jar_path,
            "net/neoforged/installertools/DownloadMojmaps.class",
            new_url,
        )
    except Exception as exc:
        log_cb(f"修补 NeoForge 映射下载器失败：{exc}")
        return
    actual_sha = _sha1_file_bytes(jar_path.read_bytes())
    if not changed and str(artifact.get("sha1") or "").lower() == actual_sha:
        log_cb("NeoForge 映射下载器已使用本地清单")
        return
    artifact["sha1"] = actual_sha
    artifact["size"] = jar_path.stat().st_size
    _rewrite_installer_profile(installer, profile)
    log_cb("已将 NeoForge 映射下载器切换到本地清单")


def _find_forge_args(info: ServerInfo) -> Path | None:
    files = list(info.path.glob("libraries/**/win_args.txt"))
    if sys.platform != "win32":
        files.extend(info.path.glob("libraries/**/unix_args.txt"))
    if not files:
        return None
    keywords = ("forge", "neoforge")
    preferred = [
        item
        for item in files
        if any(word in str(item).lower() for word in keywords)
    ]
    pool = preferred or files
    return max(pool, key=lambda item: item.stat().st_mtime)


def _find_forge_jar(info: ServerInfo) -> Path | None:
    prefixes = ("forge-", "neoforge-")
    candidates = []
    for item in info.path.glob("*.jar"):
        name = item.name.lower()
        if not name.startswith(prefixes):
            continue
        if any(part in name for part in ("installer", "sources", "javadoc", "shim")):
            continue
        candidates.append(item)
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.stat().st_mtime)


def _install_forge_family(
    info: ServerInfo,
    *,
    java_path: str,
    source: str = "official",
    progress_cb: ProgressCallback,
    log_cb: LogCallback,
    cancel_event: threading.Event | None,
    process_cb: ProcessCallback | None,
) -> None:
    kind = info.kind
    name = SERVER_NAMES[kind]
    SERVER_CACHE.mkdir(parents=True, exist_ok=True)
    urls, filename = _installer_urls(kind, info.mc_version, info.loader_version)
    raw = SERVER_CACHE / f"{kind}-{info.mc_version}-{info.loader_version}-installer.jar"
    patched = SERVER_CACHE / f"{kind}-{info.mc_version}-{info.loader_version}-bmcl.jar"

    progress_cb(3, f"下载 {name} 安装器…")
    log_cb(f"下载 {name} 安装器 {info.loader_version}")
    _download(
        urls,
        raw,
        label=f"{name} 安装器",
        cancel_event=cancel_event,
    )
    _patch_installer(raw, patched, kind)
    log_cb(f"已将 {name} 安装器切换到 BMCLAPI 镜像")

    def preseed_progress(percent: int, message: str) -> None:
        progress_cb(8 + int(max(0, min(100, percent)) * 0.35), message)

    _preseed_libraries(
        info.path,
        patched,
        progress_cb=preseed_progress,
        log_cb=log_cb,
        cancel_event=cancel_event,
    )
    if kind == "neoforge":
        local_manifest = _prepare_neoforge_local_manifest(
            info,
            source=source,
            log_cb=log_cb,
            cancel_event=cancel_event,
        )
        if local_manifest is not None:
            _patch_neoforge_mojmaps(
                info, patched, local_manifest, log_cb=log_cb
            )
    _preseed_forge_server_jar(
        info,
        patched,
        source=source,
        progress_cb=progress_cb,
        log_cb=log_cb,
        cancel_event=cancel_event,
    )
    _preseed_forge_mappings(
        info,
        patched,
        source=source,
        progress_cb=progress_cb,
        log_cb=log_cb,
        cancel_event=cancel_event,
    )

    progress_cb(48, f"运行 {name} 服务端安装器…")
    code = _run_process(
        [
            java_path,
            "-jar",
            str(patched),
            "--installServer",
            str(info.path),
        ],
        info.path,
        log_cb=log_cb,
        cancel_event=cancel_event,
        process_cb=process_cb,
    )
    if code != 0:
        raise ServerError(f"{name} 安装器退出代码 {code}，请查看日志")

    progress_cb(90, "检查服务端启动文件…")
    args_file = _find_forge_args(info)
    if args_file is not None:
        info.launch_kind = "args"
        info.launch_target = str(args_file.relative_to(info.path))
        log_cb(f"服务端启动参数：{info.launch_target}")
    else:
        jar = _find_forge_jar(info)
        if jar is None:
            raise ServerError(
                f"{name} 安装器已结束，但没有找到 win_args.txt 或服务端 jar，"
                "请查看日志了解安装器失败原因。"
            )
        info.launch_kind = "jar"
        info.launch_target = jar.name
        log_cb(f"服务端启动文件：{jar.name}")


def install_server(
    info: ServerInfo,
    *,
    java_path: str = "",
    accept_eula: bool = False,
    source: str = "official",
    progress_cb: ProgressCallback | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
    process_cb: ProcessCallback | None = None,
) -> None:
    progress = progress_cb or (lambda p, m: None)
    log = log_cb or (lambda m: None)
    info.kind = info.kind if info.kind in SERVER_NAMES else "paper"
    info.installed = False
    info.install_error = ""
    info.path.mkdir(parents=True, exist_ok=True)
    save_server(info)
    update_server_properties(info)
    if accept_eula:
        write_eula(info)

    try:
        if info.kind == "paper":
            _install_paper(
                info,
                progress_cb=progress,
                log_cb=log,
                cancel_event=cancel_event,
            )
        elif info.kind == "spigot":
            if not java_path:
                raise ServerError("编译 Spigot 需要 Java")
            _install_spigot(
                info,
                java_path=java_path,
                progress_cb=progress,
                log_cb=log,
                cancel_event=cancel_event,
                process_cb=process_cb,
            )
        elif info.kind == "fabric":
            _install_fabric(
                info,
                source=source,
                progress_cb=progress,
                log_cb=log,
                cancel_event=cancel_event,
            )
        else:
            if not java_path:
                raise ServerError(f"安装 {SERVER_NAMES[info.kind]} 需要 Java")
            _install_forge_family(
                info,
                java_path=java_path,
                source=source,
                progress_cb=progress,
                log_cb=log,
                cancel_event=cancel_event,
                process_cb=process_cb,
            )
    except InstallCancelled:
        info.install_error = "安装已取消"
        save_server(info)
        raise
    except Exception as exc:
        info.install_error = str(exc)
        save_server(info)
        raise

    info.installed = True
    info.install_error = ""
    info.installed_at = _now()
    save_server(info)
    update_server_properties(info)
    if accept_eula:
        write_eula(info)
    progress(100, "安装完成")
    log(f"{info.type_name} 服务端安装完成")


# ---------------------------------------------------------------------------
# 目录 / 插件文件


@dataclass
class AddonFile:
    path: Path
    name: str
    filename: str
    size: int
    enabled: bool
    version: str = ""
    loader: str = ""
    project_id: str = ""
    source: str = ""
    source_label: str = ""
    project_url: str = ""
    description: str = ""
    description_zh: str = ""
    icon_bytes: bytes = b""
    sha1: str = ""

    @property
    def intro(self) -> str:
        return self.description_zh or self.description

    @property
    def size_text(self) -> str:
        if self.size >= 1024 * 1024:
            return f"{self.size / 1024 / 1024:.1f} MB"
        if self.size >= 1024:
            return f"{self.size / 1024:.0f} KB"
        return f"{self.size} B"


def list_addons(info: ServerInfo) -> list[AddonFile]:
    from .mods import read_mod

    directory = addons_dir(info)
    if not directory.exists():
        return []
    result: list[AddonFile] = []
    try:
        files = [p for p in directory.iterdir() if p.is_file()]
    except OSError:
        return []
    for path in files:
        name = path.name
        lower = name.lower()
        if not (lower.endswith(".jar") or lower.endswith(".jar.disabled")):
            continue
        try:
            mod = read_mod(path)
        except Exception:  # noqa: BLE001 - 损坏的 jar 退回文件名
            mod = None
        if mod is None:
            enabled = lower.endswith(".jar")
            display = name[:-4] if enabled else name[: -len(".jar.disabled")]
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            result.append(
                AddonFile(
                    path=path,
                    name=display,
                    filename=name,
                    size=size,
                    enabled=enabled,
                )
            )
            continue
        result.append(
            AddonFile(
                path=path,
                name=mod.name or name,
                filename=name,
                size=mod.size,
                enabled=mod.enabled,
                version=mod.version,
                loader=mod.loader,
                project_id=mod.project_id,
                source=mod.source,
                source_label=mod.source_label,
                project_url=mod.project_url,
                description=mod.description,
                description_zh=mod.description_zh,
                icon_bytes=mod.icon_bytes,
                sha1=mod.sha1,
            )
        )
    result.sort(key=lambda item: (not item.enabled, item.name.lower()))
    return result


def toggle_addon(addon: AddonFile) -> Path:
    if addon.enabled:
        dest = addon.path.with_name(addon.path.name + ".disabled")
    else:
        if addon.path.name.lower().endswith(".jar.disabled"):
            dest = addon.path.with_name(addon.path.name[: -len(".disabled")])
        else:
            dest = addon.path.with_suffix(".jar")
    if dest.exists():
        raise ServerError(f"目标文件已存在：{dest.name}")
    os.replace(addon.path, dest)
    return dest


def delete_addon(addon: AddonFile) -> tuple[bool, str]:
    """把插件/Mod 文件移入回收站，并清理对应的下载元数据。"""
    path = Path(addon.path)
    if not path.is_file():
        return False, "文件不存在"
    ok, message = send_to_recycle_bin(path)
    if not ok:
        return False, message
    try:
        names = [path.name]
        if path.name.lower().endswith(".disabled"):
            names.append(path.name[: -len(".disabled")])
        for name in names:
            for meta in (
                mod_meta_json_path(path.parent, name),
                mod_meta_icon_path(path.parent, name),
            ):
                try:
                    if meta.is_file():
                        meta.unlink()
                except OSError:
                    pass
    except Exception:  # noqa: BLE001 - 元数据清理失败不影响卸载
        pass
    return True, message


ADDON_SUFFIXES = (".jar", ".jar.disabled")


def is_addon_path(path: Path) -> bool:
    return Path(path).name.lower().endswith(ADDON_SUFFIXES)


ADDON_SCAN_MAX_DEPTH = 3
ADDON_SCAN_SKIP_DIRS = {
    "logs",
    "cache",
    ".cache",
    "world",
    "world_nether",
    "world_the_end",
    "backups",
    "__pycache__",
    ".git",
}


def _expand_addon_folder(folder: Path, limit: int = 2000) -> list[Path]:
    """把文件夹里的 jar / jar.disabled 递归收集出来（限制深度）。"""
    result: list[Path] = []
    if not folder.is_dir():
        return result
    for current, dirs, names in os.walk(folder, followlinks=False):
        current_path = Path(current)
        try:
            depth = len(current_path.relative_to(folder).parts)
        except ValueError:
            depth = 0
        dirs[:] = [
            name
            for name in dirs
            if name.lower() not in ADDON_SCAN_SKIP_DIRS and not name.startswith(".")
        ]
        if depth >= ADDON_SCAN_MAX_DEPTH:
            dirs[:] = []
        for name in names:
            lower = name.lower()
            if lower.endswith((".jar", ".jar.disabled", ".litemod", ".litemod.disabled")):
                result.append(current_path / name)
        if len(result) >= limit:
            break
    return result


def scan_addon_paths(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    """从选中的路径里挑出可以直接导入的 jar 文件。

    文件直接判定；文件夹会递归收集里面的 jar / jar.disabled
    （最多三层），其余文件放进 ignored 交给界面提示。
    """
    found: list[Path] = []
    ignored: list[Path] = []
    seen: set[str] = set()

    def remember(path: Path) -> None:
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key in seen:
            return
        seen.add(key)
        if is_addon_path(path):
            found.append(path)
        else:
            ignored.append(path)

    for raw in paths:
        path = Path(raw)
        try:
            is_dir = path.is_dir()
            is_file = path.is_file()
        except OSError:
            ignored.append(path)
            continue
        if is_dir:
            collected = _expand_addon_folder(path)
            if not collected:
                ignored.append(path)
            for item in collected:
                remember(item)
            continue
        if not is_file:
            ignored.append(path)
            continue
        remember(path)
    found.sort(key=lambda p: str(p).lower())
    return found, ignored


def _addon_sha1(path: Path) -> str:
    digest = hashlib.sha1()
    try:
        with Path(path).open("rb") as fp:
            while True:
                chunk = fp.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _same_addon_content(left: Path, right: Path) -> bool:
    try:
        if Path(left).stat().st_size != Path(right).stat().st_size:
            return False
    except OSError:
        return False
    return _addon_sha1(left) == _addon_sha1(right)


@dataclass
class AddonImportResult:
    imported: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    replaced: list[Path] = field(default_factory=list)


def addon_import_conflicts(sources: list[Path], target_dir: Path) -> list[Path]:
    """返回会覆盖目标目录里同名且内容不同的源文件。"""
    target_dir = Path(target_dir)
    conflicts: list[Path] = []
    seen: set[str] = set()
    for raw in sources:
        source = Path(raw)
        dest = target_dir / source.name
        key = dest.name.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if not dest.is_file():
                continue
            if source.resolve() == dest.resolve():
                continue
            if _same_addon_content(source, dest):
                continue
        except OSError:
            continue
        conflicts.append(source)
    return conflicts


def _backup_addon_file(path: Path, backup_root: Path) -> Path:
    backup_root.mkdir(parents=True, exist_ok=True)
    target = backup_root / path.name
    index = 2
    while target.exists():
        target = backup_root / f"{path.stem}-{index}{path.suffix}"
        index += 1
    shutil.move(str(path), str(target))
    return target


def import_addon_files(
    sources: list[Path],
    target_dir: Path,
    *,
    overwrite: bool = False,
) -> AddonImportResult:
    """把 jar 复制进服务端的 mods/plugins 目录。

    overwrite=False 时同名且内容不同的文件会被跳过；overwrite=True
    时旧文件先移到 .dkl-meta/backups/addons/<时间>，再复制新文件。
    源目录里的 .dkl-meta 下载记录会一并带过来，方便继续检查更新。
    """
    target_dir = Path(target_dir)
    result = AddonImportResult()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.errors.append(f"无法创建目录：{exc}")
        return result
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_root = target_dir / META_DIR_NAME / "backups" / "addons" / stamp
    for raw in sources:
        source = Path(raw)
        dest = target_dir / source.name
        try:
            if dest.exists():
                if source.resolve() == dest.resolve():
                    result.skipped.append((source, "已在目标目录中"))
                    continue
                if _same_addon_content(source, dest):
                    result.skipped.append((source, "文件内容相同"))
                    continue
                if not overwrite:
                    result.skipped.append((source, "同名文件已存在"))
                    continue
                result.replaced.append(_backup_addon_file(dest, backup_root))
            shutil.copy2(source, dest)
        except OSError as exc:
            result.errors.append(f"{source.name}：{exc}")
            continue

        meta = load_mod_meta(source.parent, source.name)
        if meta:
            icon = b""
            try:
                icon_path = mod_meta_icon_path(source.parent, source.name)
                if icon_path.is_file():
                    icon = icon_path.read_bytes()
            except OSError:
                icon = b""
            try:
                write_mod_meta(target_dir, dest.name, dict(meta), icon)
            except OSError:
                pass
        result.imported.append(dest)
    return result


# ---------------------------------------------------------------------------
# 启动


def build_server_command(info: ServerInfo, java_path: str = "") -> list[str]:
    java = str(java_path or info.java_path or "").strip()
    if not java:
        raise ServerError("没有可用的 Java，请先在设置中选择 Java。")
    info.path.mkdir(parents=True, exist_ok=True)
    memory = max(512, min(65536, int(info.memory_mb or 4096)))
    initial = min(memory, 1024)
    command = [
        java,
        f"-Xms{initial}M",
        f"-Xmx{memory}M",
    ]
    extra = str(info.jvm_args or "").strip()
    if extra:
        try:
            command.extend(shlex.split(extra))
        except ValueError:
            command.extend(extra.split())
    command.extend(["-Dfile.encoding=UTF-8", "-Dterminal.jline=false"])
    if info.launch_kind == "args":
        target = info.launch_target
        if not target or not (info.path / target).exists():
            raise ServerError("服务端启动参数文件缺失，请重新安装服务端。")
        command.append("@" + target)
        try:
            text = (info.path / target).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if "nogui" not in text.lower():
            command.append("nogui")
    elif info.launch_kind == "classpath":
        if not info.launch_classpath or not info.launch_target:
            raise ServerError("Fabric 启动信息不完整，请重新安装服务端。")
        command.extend(
            [
                "-cp",
                os.pathsep.join(info.launch_classpath),
                info.launch_target,
                "nogui",
            ]
        )
    else:
        target = info.launch_target or "server.jar"
        if not (info.path / target).exists():
            raise ServerError(f"服务端文件不存在：{target}")
        command.extend(["-jar", target, "nogui"])
    return command


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# 服务端日志里能拿到的两类确定性指标：启动完成耗时与“服务器跟不上”
# 的卡顿警告。TPS / MSPT 只从服务端自己的命令输出读取：tick query
# （1.20.3+）、Paper/Spigot 的 tps、Forge/NeoForge 的 tps 命令；
# 命令不可用时保持不可用，不从日志或进程 CPU 推断。
_DONE_RE = re.compile(r"Done \(([\d.]+)s\)!")
_LAG_MARK = "Can't keep up!"
_TICK_AVG_RE = re.compile(r"Average time per tick:\s*([0-9.]+)\s*ms", re.I)
_TICK_TARGET_RE = re.compile(
    r"Target tick rate:\s*([0-9.]+)\s*per second", re.I
)
_FORGE_TPS_RE = re.compile(
    r"Mean tick time:\s*([0-9.]+)\s*ms.*?Mean TPS:\s*([0-9.]+)", re.I
)
_PAPER_TPS_RE = re.compile(
    r"TPS from last 1m, 5m, 15m:\s*"
    r"([0-9.]+),\s*([0-9.]+),\s*([0-9.]+)",
    re.I,
)
_SECTION_CODE_RE = re.compile(r"§[0-9A-FK-OR]", re.I)
# 指标每 15 秒查询一次；超过三个周期没有新结果就算过期，
# 避免服务端停止响应后界面一直显示最后一次的 TPS/MSPT。
_METRICS_STALE_SECONDS = 45.0


def _version_tuple(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def _mc_at_least(version: str, target: tuple[int, int, int]) -> bool:
    value = _version_tuple(version)
    return value is not None and value >= target


def server_metric_command(kind: str, mc_version: str) -> str:
    """选择服务端自带的 TPS/MSPT 查询命令；没有可用命令返回空串。"""
    key = str(kind or "").strip().lower()
    if key in ("paper", "spigot"):
        if _mc_at_least(mc_version, (1, 20, 3)):
            return "tick query"
        return "tps"
    if key == "forge":
        return "forge tps"
    if key == "neoforge":
        return "neoforge tps"
    if _mc_at_least(mc_version, (1, 20, 3)):
        return "tick query"
    return ""


def parse_server_metrics(text: str, *, target_tps: float = 0.0) -> dict:
    """解析服务端自身命令输出，返回 tps/mspt/source。

    Paper 的 tick query 会把目标 tick 率和平均耗时分成两行输出，
    调用方可把上一行的目标值通过 ``target_tps`` 传进来。目标值
    未知时按默认 20 估算，并在结果里标记 ``estimated``。
    解析不到返回空字典；不根据日志文本或 CPU 占用推算任何数值。
    """
    line = _SECTION_CODE_RE.sub("", str(text or ""))
    match = _FORGE_TPS_RE.search(line)
    if match:
        try:
            mspt = float(match.group(1))
            tps = float(match.group(2))
        except ValueError:
            return {}
        return {
            "tps": round(max(0.0, min(tps, 1000.0)), 1),
            "mspt": round(max(0.0, mspt), 2),
            "source": "forge tps",
        }
    match = _TICK_AVG_RE.search(line)
    if match:
        try:
            mspt = float(match.group(1))
        except ValueError:
            return {}
        target_match = _TICK_TARGET_RE.search(line)
        estimated = False
        try:
            target = (
                float(target_match.group(1))
                if target_match
                else float(target_tps or 0)
            )
        except ValueError:
            target = float(target_tps or 0)
        if target <= 0:
            # 服务端没有给出目标 tick 率时只能按常见的 20 估算。
            target = 20.0
            estimated = True
        target = max(1.0, min(target, 1000.0))
        tps = min(target, 1000.0 / mspt) if mspt > 0 else 0.0
        result = {
            "tps": round(max(0.0, tps), 1),
            "mspt": round(max(0.0, mspt), 2),
            "source": "tick query",
        }
        if estimated:
            result["estimated"] = True
        return result
    match = _PAPER_TPS_RE.search(line)
    if match:
        try:
            tps = float(match.group(1))
        except ValueError:
            return {}
        return {
            "tps": round(max(0.0, min(tps, 1000.0)), 1),
            "mspt": 0.0,
            "source": "tps",
        }
    return {}


class ServerProcess(QObject):
    """仅管理本启动器创建的服务端进程。"""

    output = Signal(str)
    started = Signal(int)
    ready = Signal()
    stopped = Signal(int)
    state_changed = Signal(str)

    def __init__(
        self,
        info: ServerInfo,
        java_path: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.info = info
        self.java_path = java_path
        self.process: subprocess.Popen | None = None
        self.state = "stopped"
        self.buffer: list[str] = []
        self._thread: threading.Thread | None = None
        self._ready = False
        self._stopping = False
        self._force_timer: threading.Timer | None = None
        self._perf_sampler: game_perf.SessionSampler | None = None
        self._started_at = 0.0
        # 每次启动递增。旧的输出/指标线程只清理自己那一代的状态，
        # 避免重启后旧线程把新进程的采样器、状态或停止事件清掉。
        self._session = 0
        self.startup_seconds = 0.0
        self.lag_events = 0
        # TPS / MSPT 只来自服务端命令输出，拿不到就保持 0。
        self.tps = 0.0
        self.mspt = 0.0
        self.metrics_source = ""
        self.metrics_note = ""
        self.metrics_estimated = False
        self._metric_command = ""
        self._metric_target = 0.0
        self._metric_pending_at = 0.0
        self._metrics_started_at = 0.0
        self._metrics_last_ok = 0.0
        self._metrics_supported = False
        self._metrics_stop = threading.Event()
        self._metrics_thread: threading.Thread | None = None
        self._stdin_lock = threading.Lock()
        # 服务端退出时的性能汇总（运行时长、峰值内存、平均 CPU 等）。
        self.perf: dict = {}

    def start(self) -> None:
        if self.process is not None and self.process.poll() is None:
            raise ServerError("服务端已经在运行")
        if not eula_path(self.info).exists():
            raise ServerError("还没有同意 Minecraft EULA")
        # 上一局的强制停止计时器如果还在，不能再让它对新进程下手。
        self._cancel_force_timer()
        command = build_server_command(self.info, self.java_path)
        startupinfo = None
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
        env = os.environ.copy()
        env.pop("JAVA_TOOL_OPTIONS", None)
        # 与客户端启动保持一致：服务端模组也要能找到 OC 桥与游戏事件文件。
        env["DARKITTEN_OC_BRIDGE"] = str(APP_DIR / "oc_bridge.json")
        env["DARKITTEN_OC_EVENTS"] = str(APP_DIR / "oc_game_events.jsonl")
        try:
            self.process = subprocess.Popen(
                command,
                cwd=str(self.info.path),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
                startupinfo=startupinfo,
                env=env,
            )
        except Exception as exc:
            self.process = None
            raise ServerError(f"无法启动服务端：{exc}") from exc
        self._session += 1
        self._ready = False
        self._stopping = False
        self.state = "starting"
        self.buffer.clear()
        self.startup_seconds = 0.0
        self.lag_events = 0
        self.tps = 0.0
        self.mspt = 0.0
        self.metrics_source = ""
        self.metrics_note = ""
        self.metrics_estimated = False
        self._metric_command = ""
        self._metric_target = 0.0
        self._metric_pending_at = 0.0
        self._metrics_started_at = 0.0
        self._metrics_last_ok = 0.0
        self._metrics_supported = False
        old_stop = self._metrics_stop
        if old_stop is not None:
            old_stop.set()
        self._metrics_stop = threading.Event()
        self._metrics_thread = None
        self.perf = {}
        self._started_at = time.monotonic()
        old_sampler = self._perf_sampler
        self._perf_sampler = None
        if old_sampler is not None:
            # 旧输出线程可能还停在读取上；先停掉旧采样器，
            # 新一局重新开一个，别把两局的采样混在一起。
            try:
                old_sampler.stop()
            except Exception:
                pass
        try:
            self._perf_sampler = game_perf.SessionSampler(
                int(self.process.pid)
            )
            self._perf_sampler.start()
        except Exception:
            self._perf_sampler = None
        self.state_changed.emit(self.state)
        self.started.emit(int(self.process.pid))
        self._thread = threading.Thread(
            target=self._read_output,
            args=(
                self.process,
                self._session,
                self._started_at,
                self._perf_sampler,
                self._metrics_stop,
            ),
            daemon=True,
        )
        self._thread.start()

    def _read_output(
        self,
        proc: subprocess.Popen,
        session: int,
        started_at: float,
        sampler: game_perf.SessionSampler | None,
        metrics_stop: threading.Event,
    ) -> None:
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                if session != self._session:
                    # 这一局已经被新启动取代，旧输出不再影响界面状态。
                    return
                line = _ANSI_RE.sub("", raw.rstrip("\r\n"))
                if not line:
                    continue
                self.buffer.append(line)
                if len(self.buffer) > 3000:
                    del self.buffer[:500]
                done = _DONE_RE.search(line)
                if done:
                    try:
                        self.startup_seconds = max(
                            self.startup_seconds, float(done.group(1))
                        )
                    except ValueError:
                        pass
                if _LAG_MARK in line:
                    self.lag_events += 1
                # 自己发出的指标查询只更新状态，不把命令回显刷到控制台；
                # 用户手动执行同一命令时仍然正常显示输出。
                if not self._consume_metric_line(line):
                    self.output.emit(line)
                if not self._ready and (
                    "Done (" in line or 'For help, type "help"' in line
                ):
                    self._ready = True
                    self.state = "running"
                    self.state_changed.emit(self.state)
                    self.ready.emit()
                    self._start_metrics_probe()
        except Exception:
            pass
        try:
            code = proc.wait(timeout=10)
        except Exception:
            code = -1
        try:
            metrics_stop.set()
        except Exception:
            pass
        runtime = (
            max(0.0, time.monotonic() - started_at) if started_at else 0.0
        )
        if sampler is not None:
            try:
                summary = sampler.stop()
            except Exception:
                summary = {}
        else:
            summary = {}
        if session != self._session:
            # 停止采样可能要等几秒；期间又重启过一局时，
            # 旧线程到此为止，不能清理新进程的状态。
            return
        if self._perf_sampler is sampler:
            self._perf_sampler = None
        self.perf = {
            "runtime": runtime,
            "exit_code": int(code),
            "peak_ram_mb": int(summary.get("peak_ram_mb") or 0),
            "avg_cpu_percent": float(summary.get("avg_cpu_percent") or 0),
            "samples": int(summary.get("samples") or 0),
            "startup_seconds": float(self.startup_seconds or 0),
            "lag_events": int(self.lag_events or 0),
            "tps": round(float(self.tps or 0), 1),
            "mspt": round(float(self.mspt or 0), 2),
        }
        try:
            game_perf.record_session("server:" + self.info.folder, **self.perf)
        except Exception:
            pass
        try:
            perf_line = game_perf.format_perf(self.perf)
        except Exception:
            perf_line = ""
        if perf_line:
            self.output.emit("服务端性能：" + perf_line)
        self.state = "stopped"
        self.process = None
        self._cancel_force_timer()
        self.state_changed.emit(self.state)
        self.stopped.emit(int(code))

    @property
    def is_running(self) -> bool:
        proc = self.process
        return proc is not None and proc.poll() is None

    def live_metrics(self) -> dict:
        """运行中的轻量指标，供界面定时刷新；只读采样线程的汇总值。"""
        sampler = self._perf_sampler
        metrics = sampler.summary() if sampler is not None else {}
        metrics["current_ram_mb"] = (
            int(getattr(sampler, "current_ram_mb", 0) or 0)
            if sampler is not None
            else 0
        )
        metrics["runtime"] = (
            max(0.0, time.monotonic() - self._started_at)
            if self._started_at and self.is_running
            else 0.0
        )
        metrics["startup_seconds"] = float(self.startup_seconds or 0)
        metrics["lag_events"] = int(self.lag_events or 0)
        now = time.monotonic()
        tps = round(float(self.tps or 0), 1)
        mspt = round(float(self.mspt or 0), 2)
        note = self.metrics_note
        stale = False
        if (
            (tps > 0 or mspt > 0)
            and self._metrics_last_ok
            and now - self._metrics_last_ok > _METRICS_STALE_SECONDS
        ):
            # 服务端还在跑但查询不再有回应：不要继续展示最后一次的数值。
            tps = 0.0
            mspt = 0.0
            stale = True
            note = "TPS/MSPT 数据已过期（服务端未响应查询）"
        elif (
            tps <= 0
            and mspt <= 0
            and note == "读取中"
            and self._metrics_started_at
            and now - self._metrics_started_at > 30.0
        ):
            note = "服务端未返回 TPS/MSPT 数据"
        metrics["tps"] = tps
        metrics["mspt"] = mspt
        metrics["metrics_stale"] = stale
        metrics["metrics_estimated"] = bool(self.metrics_estimated)
        metrics["metrics_source"] = self.metrics_source
        metrics["metrics_note"] = note
        return metrics

    def _start_metrics_probe(self) -> None:
        """服务端就绪后每 15 秒查询一次 TPS/MSPT。"""
        if self._metrics_thread is not None and self._metrics_thread.is_alive():
            return
        command = server_metric_command(self.info.kind, self.info.mc_version)
        self._metric_command = command
        self._metrics_supported = bool(command)
        if not command:
            self.metrics_note = "当前服务端没有可用的 TPS/MSPT 查询命令"
            return
        self.metrics_note = "读取中"
        self._metrics_started_at = time.monotonic()
        self._metrics_thread = threading.Thread(
            target=self._metrics_loop,
            args=(self._session, self._metrics_stop, command),
            name="dkl-server-metrics",
            daemon=True,
        )
        self._metrics_thread.start()

    def _metrics_loop(
        self, session: int, stop: threading.Event, command: str
    ) -> None:
        # 先等 5 秒，让服务端把启动阶段的日志吐完。
        if stop.wait(5.0):
            return
        while not stop.is_set():
            if session != self._session:
                return
            if (
                not self._metrics_supported
                or not self.is_running
                or not self._ready
                or self._stopping
            ):
                return
            self._metric_pending_at = time.monotonic()
            try:
                self.send(command)
            except ServerError:
                return
            if stop.wait(15.0):
                return

    def _consume_metric_line(self, line: str) -> bool:
        """解析指标输出；返回 True 表示这行是自动查询的回应，不再显示。"""
        pending = self._metric_pending_at
        if pending and time.monotonic() - pending > 10.0:
            self._metric_pending_at = 0.0
            pending = 0.0
        lowered = str(line or "").lower()
        if pending and (
            "unknown command" in lowered
            or "unknown or incomplete command" in lowered
        ):
            self._metrics_supported = False
            self._metric_pending_at = 0.0
            self.metrics_note = "服务端不支持自动 TPS/MSPT 查询"
            return True
        target_match = _TICK_TARGET_RE.search(line)
        if target_match:
            try:
                target = float(target_match.group(1))
            except ValueError:
                target = 0.0
            if target > 0:
                self._metric_target = max(1.0, min(target, 1000.0))
        parsed = parse_server_metrics(line, target_tps=self._metric_target)
        if not parsed:
            # 目标 tick 率单独成行时先记下来；自动查询的回显不再刷屏。
            return bool(target_match and pending)
        tps = float(parsed.get("tps") or 0)
        mspt = float(parsed.get("mspt") or 0)
        if tps > 0:
            self.tps = tps
        if mspt > 0:
            self.mspt = mspt
        if tps > 0 or mspt > 0:
            self._metrics_last_ok = time.monotonic()
        source = str(parsed.get("source") or "")
        if source:
            self.metrics_source = source
        self.metrics_estimated = bool(parsed.get("estimated"))
        if self.metrics_note == "读取中":
            self.metrics_note = ""
        if self.metrics_estimated:
            self.metrics_note = "TPS 为估算值（服务端未给出目标 tick 率）"
        elif self.metrics_note.startswith("TPS 为估算值"):
            self.metrics_note = ""
        if pending:
            self._metric_pending_at = 0.0
            return True
        return False

    def send(self, command: str) -> None:
        text = str(command or "").rstrip("\r\n")
        if not text:
            return
        proc = self.process
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise ServerError("服务端未在运行")
        try:
            with self._stdin_lock:
                proc.stdin.write(text + "\n")
                proc.stdin.flush()
        except Exception as exc:
            raise ServerError(f"发送命令失败：{exc}") from exc

    def stop(self, wait_seconds: int = 20) -> None:
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        self._stopping = True
        self.state = "stopping"
        self.state_changed.emit(self.state)
        self._metrics_stop.set()
        try:
            self.send("stop")
        except ServerError:
            pass
        self._cancel_force_timer()
        timer = threading.Timer(
            max(3, wait_seconds), self._force_stop, args=(self._session,)
        )
        timer.daemon = True
        self._force_timer = timer
        timer.start()

    def force_stop(self) -> None:
        self._force_stop(self._session)

    def _force_stop(self, session: int | None = None) -> None:
        if session is not None and session != self._session:
            # 上一局的停止计时器不能误杀刚重启的新进程。
            return
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        time.sleep(3)
        if session is not None and session != self._session:
            return
        proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def _cancel_force_timer(self) -> None:
        timer = self._force_timer
        self._force_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def wait(self, timeout: float = 10) -> int | None:
        proc = self.process
        if proc is None:
            return 0
        try:
            return proc.wait(timeout=timeout)
        except Exception:
            return None
