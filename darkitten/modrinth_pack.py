from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from urllib.parse import urlparse

from .downloader import (
    BatchDownload,
    DownloadCancelled,
    download_batch,
    download_to_file,
    http_open,
)
from .installer import Installer
from .loaders import install_loader
from .modrinth import download_candidates
from .paths import version_game_dir
from .packs import loader_stage_percent, normalize_version_id
from .stage_timing import StageTimer
from .versions import version_json_path
from .zip_extract import (
    DEFAULT_EXTRACT_THREADS,
    ExtractJob,
    ZipExtractCancelled,
    ZipExtractError,
    extract_zip_entries,
)

MODRINTH_MANIFEST = "modrinth.index.json"
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_TOTAL_FILES = 100_000
MAX_TOTAL_BYTES = 64 * 1024**3
MODRINTH_API = "https://api.modrinth.com/v2"

CONTENT_DIRS = (
    "mods",
    "config",
    "defaultconfigs",
    "resourcepacks",
    "shaderpacks",
    "saves",
)
_RESERVED_OVERRIDE_DIRS = {"versions", "libraries", "assets", "logs", "crash-reports"}
_RESERVED_DOWNLOAD_DIRS = {"versions", "libraries", "assets"}
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_LOADER_KEYS = {
    "fabric-loader": ("fabric", "Fabric"),
    "forge": ("forge", "Forge"),
    "neoforge": ("neoforge", "NeoForge"),
    "quilt-loader": ("quilt", "Quilt"),
}

ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str], None]


class ModrinthPackError(Exception):
    pass


@dataclass
class ModrinthFile:
    path: str
    sha1: str
    size: int
    urls: list[str]
    client: str = "required"


@dataclass
class ModrinthOverride:
    member: str
    relative: str
    size: int
    client_only: bool = False


@dataclass
class ModrinthPackInfo:
    path: Path
    manifest: dict[str, Any]
    files: list[ModrinthFile]
    overrides: list[ModrinthOverride]
    counts: dict[str, int]
    total_files: int
    total_bytes: int
    archive_bytes: int

    @property
    def name(self) -> str:
        return str(self.manifest.get("name") or self.path.stem or "Modrinth 整合包")

    @property
    def description(self) -> str:
        return str(self.manifest.get("summary") or "")

    @property
    def version_id(self) -> str:
        return str(self.manifest.get("versionId") or "")

    @property
    def created_at(self) -> str:
        return ""

    @property
    def created_with(self) -> str:
        return "Modrinth"

    @property
    def minecraft_version(self) -> str:
        dependencies = self.manifest.get("dependencies") or {}
        return str(dependencies.get("minecraft") or "")

    @property
    def loader_key(self) -> str:
        dependencies = self.manifest.get("dependencies") or {}
        for key in _LOADER_KEYS:
            if dependencies.get(key):
                return key
        return ""

    @property
    def loader(self) -> str:
        key = self.loader_key
        return _LOADER_KEYS.get(key, ("", ""))[1]

    @property
    def loader_version(self) -> str:
        key = self.loader_key
        if not key:
            return ""
        dependencies = self.manifest.get("dependencies") or {}
        return str(dependencies.get(key) or "")

    @property
    def loader_kind(self) -> str:
        return _LOADER_KEYS.get(self.loader_key, ("", ""))[0]


@dataclass
class ModrinthImportResult:
    version_id: str
    imported_files: int
    skipped_files: int
    imported_bytes: int
    downloaded_files: int
    reused_files: int = 0


def looks_like_modrinth_pack(path: Path | str) -> bool:
    archive = Path(path)
    if not archive.is_file():
        return False
    try:
        with zipfile.ZipFile(archive) as zf:
            return any(
                name.replace("\\", "/").lower() == MODRINTH_MANIFEST
                for name in zf.namelist()
            )
    except Exception:
        return False


def _safe_path(name: str, label: str = "整合包") -> str:
    value = str(name or "").replace("\\", "/")
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ModrinthPackError(f"{label}内包含非法路径：{name}")
    parts = PurePosixPath(value).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ModrinthPackError(f"{label}内包含越界路径：{name}")
    for part in parts:
        if (
            re.search(r'[<>:"|?*\x00-\x1f]', part)
            or part.endswith((" ", "."))
            or part.split(".", 1)[0].upper() in _WINDOWS_RESERVED
        ):
            raise ModrinthPackError(f"{label}内包含 Windows 无法使用的路径：{name}")
    return "/".join(parts)


def _read_manifest(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> dict[str, Any]:
    if info.file_size > MAX_MANIFEST_BYTES:
        raise ModrinthPackError("modrinth.index.json 过大，已拒绝读取")
    if info.flag_bits & 0x1:
        raise ModrinthPackError("整合包中的文件被加密，无法读取")
    try:
        raw = zf.read(info)
    except Exception as exc:
        raise ModrinthPackError(f"读取 Modrinth 清单失败：{exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:
        raise ModrinthPackError("modrinth.index.json 不是有效的 JSON") from exc
    if not isinstance(data, dict):
        raise ModrinthPackError("modrinth.index.json 格式不正确")
    return data


def _parse_files(manifest: dict[str, Any]) -> list[ModrinthFile]:
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list):
        raise ModrinthPackError("Modrinth 清单缺少 files 列表")
    result: list[ModrinthFile] = []
    seen: set[str] = set()
    for item in raw_files:
        if not isinstance(item, dict):
            raise ModrinthPackError("Modrinth 清单里的文件条目格式不正确")
        path = _safe_path(str(item.get("path") or ""), "整合包")
        if path.lower() == MODRINTH_MANIFEST or path.startswith(
            ("overrides/", "client-overrides/")
        ):
            raise ModrinthPackError(f"下载文件路径占用了保留目录：{path}")
        if path.split("/", 1)[0].lower() in _RESERVED_DOWNLOAD_DIRS:
            raise ModrinthPackError(f"下载文件路径写入了保留目录：{path}")
        key = path.lower()
        if key in seen:
            raise ModrinthPackError(f"整合包内存在重复文件：{path}")
        seen.add(key)

        env = item.get("env") or {}
        client = str(env.get("client") or "required").lower()
        if client == "unsupported":
            continue

        hashes = item.get("hashes") or {}
        sha1 = str(hashes.get("sha1") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha1):
            raise ModrinthPackError(f"文件 {path} 缺少有效的 SHA1 校验值")
        try:
            size = int(item.get("fileSize") or 0)
        except Exception:
            size = 0
        if size < 0:
            size = 0
        downloads: list[str] = []
        for url in item.get("downloads") or []:
            text = str(url or "").strip()
            if text.startswith(("http://", "https://")):
                downloads.append(text)
        if not downloads:
            raise ModrinthPackError(f"文件 {path} 没有可用的下载地址")
        result.append(
            ModrinthFile(
                path=path,
                sha1=sha1,
                size=size,
                urls=downloads,
                client=client,
            )
        )
    return result


def inspect_modrinth_pack(path: Path | str) -> ModrinthPackInfo:
    archive = Path(path)
    if not archive.is_file():
        raise ModrinthPackError("整合包文件不存在")
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_TOTAL_FILES:
                raise ModrinthPackError("整合包内文件数量过多，已拒绝读取")
            seen: set[str] = set()
            total = 0
            manifest_info: zipfile.ZipInfo | None = None
            overrides: list[ModrinthOverride] = []
            for info in infos:
                name = _safe_path(info.filename, "整合包")
                key = name.lower()
                if key in seen:
                    raise ModrinthPackError(f"整合包内存在重复文件：{name}")
                seen.add(key)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise ModrinthPackError(f"整合包内不允许符号链接：{name}")
                if info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    raise ModrinthPackError("整合包中的文件被加密，无法导入")
                total += max(0, int(info.file_size))
                if total > MAX_TOTAL_BYTES:
                    raise ModrinthPackError("整合包解压后体积超过 64 GB，已拒绝导入")
                if name.lower() == MODRINTH_MANIFEST:
                    manifest_info = info
                    continue
                if name.startswith("overrides/"):
                    relative = name[len("overrides/") :]
                    overrides.append(
                        ModrinthOverride(
                            member=info.filename,
                            relative=_safe_path(relative, "整合包"),
                            size=max(0, int(info.file_size)),
                        )
                    )
                elif name.startswith("client-overrides/"):
                    relative = name[len("client-overrides/") :]
                    overrides.append(
                        ModrinthOverride(
                            member=info.filename,
                            relative=_safe_path(relative, "整合包"),
                            size=max(0, int(info.file_size)),
                            client_only=True,
                        )
                    )
            for item in overrides:
                if item.relative.split("/", 1)[0].lower() in _RESERVED_OVERRIDE_DIRS:
                    raise ModrinthPackError(
                        f"整合包覆盖文件写入了保留目录：{item.relative}"
                    )
            if manifest_info is None:
                raise ModrinthPackError(
                    "这不是 Modrinth 整合包：缺少 modrinth.index.json"
                )
            manifest = _read_manifest(zf, manifest_info)
    except ModrinthPackError:
        raise
    except zipfile.BadZipFile as exc:
        raise ModrinthPackError("文件不是有效的 ZIP / mrpack 压缩包") from exc
    except OSError as exc:
        raise ModrinthPackError(f"无法打开整合包：{exc}") from exc

    if str(manifest.get("game") or "") != "minecraft":
        raise ModrinthPackError("这个 Modrinth 包不是 Minecraft 整合包")
    try:
        format_version = int(manifest.get("formatVersion") or 0)
    except Exception:
        format_version = 0
    if format_version != 1:
        raise ModrinthPackError(
            f"Modrinth 整合包格式版本 {format_version or '未知'} 不受支持"
        )
    dependencies = manifest.get("dependencies") or {}
    if not isinstance(dependencies, dict) or not dependencies.get("minecraft"):
        raise ModrinthPackError("Modrinth 清单没有指定 Minecraft 版本")
    mc_version = str(dependencies.get("minecraft") or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z._-]{1,40}", mc_version):
        raise ModrinthPackError(f"Minecraft 版本号不正确：{mc_version}")
    loader_key = ""
    for key in _LOADER_KEYS:
        if dependencies.get(key):
            loader_key = key
            break
    if loader_key:
        loader_version = str(dependencies.get(loader_key) or "").strip()
        if not re.fullmatch(r"[0-9A-Za-z._+-]{1,80}", loader_version):
            raise ModrinthPackError(f"加载器版本号不正确：{loader_version}")
        if loader_key == "quilt-loader":
            raise ModrinthPackError(
                "这个整合包使用 Quilt 加载器，当前启动器还不支持 Quilt。"
                "可以尝试让整合包作者导出 Fabric 版本，或使用 Prism 等启动器。"
            )

    files = _parse_files(manifest)
    if not files and not overrides:
        raise ModrinthPackError("整合包里没有任何需要导入的内容")
    counts = {name: 0 for name in CONTENT_DIRS}
    for item in files:
        first = item.path.split("/", 1)[0]
        if first in counts:
            counts[first] += 1
    for item in overrides:
        first = item.relative.split("/", 1)[0]
        if first in counts:
            counts[first] += 1

    return ModrinthPackInfo(
        path=archive,
        manifest=manifest,
        files=files,
        overrides=overrides,
        counts=counts,
        total_files=len(files) + len(overrides),
        total_bytes=sum(item.size for item in files)
        + sum(item.size for item in overrides),
        archive_bytes=archive.stat().st_size,
    )


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _file_matches(path: Path, sha1: str, size: int) -> bool:
    try:
        if not path.is_file():
            return False
        if size and path.stat().st_size != size:
            return False
        return _sha1_file(path) == sha1
    except OSError:
        return False


# 本地复用扫描时跳过的目录：这些都是缓存、日志或与整合包内容无关的大目录。
_LOCAL_SCAN_SKIP_DIRS = {
    ".git",
    "__pycache__",
    "logs",
    "crash-reports",
    "cache",
    ".cache",
    "natives",
    ".fabric",
    ".mixin.out",
    "screenshots",
    "backups",
    "libraries",
    "assets",
    "runtime",
    "installer",
}
_LOCAL_SCAN_MAX_DEPTH = 3
_LOCAL_SCAN_MAX_FILES = 40000


def _local_scan_roots(game_dir: Path, pack_path: Path) -> list[Path]:
    """整合包导入时可能藏着可复用文件的位置。"""
    roots: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        try:
            if not path.is_dir():
                return
            key = str(path.resolve()).lower()
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        roots.append(path)

    for name in ("mods", "resourcepacks", "shaderpacks"):
        add(game_dir / name)
    try:
        for child in (game_dir / "versions").iterdir():
            if child.is_dir():
                for name in ("mods", "resourcepacks", "shaderpacks"):
                    add(child / name)
    except OSError:
        pass
    # 整合包旁边经常就是之前解压出来的实例文件夹，一并找一找。
    add(pack_path.parent)
    return roots


def _index_local_candidates(
    roots: list[Path],
    wanted: dict[str, set[int]],
    max_depth: int = _LOCAL_SCAN_MAX_DEPTH,
    max_files: int = _LOCAL_SCAN_MAX_FILES,
) -> dict[str, list[Path]]:
    """按文件名与大小粗筛本地文件，返回 文件名小写 -> 候选路径列表。"""
    found: dict[str, list[Path]] = {}
    visited: set[str] = set()
    scanned = 0
    for root in roots:
        base_parts = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            depth = len(Path(dirpath).parts) - base_parts
            if depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = sorted(
                    name
                    for name in dirnames
                    if name.lower() not in _LOCAL_SCAN_SKIP_DIRS
                )
            for name in filenames:
                key = name.lower()
                sizes = wanted.get(key)
                if sizes is None:
                    continue
                if scanned >= max_files:
                    return found
                scanned += 1
                path = Path(dirpath) / name
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if 0 not in sizes and stat.st_size not in sizes:
                    continue
                marker = str(path).lower()
                if marker in visited:
                    continue
                visited.add(marker)
                found.setdefault(key, []).append(path)
    return found


def _reuse_candidate(
    item: ModrinthFile,
    candidates: dict[str, list[Path]],
    verified: dict[str, str],
) -> Path | None:
    """在本地候选里找一个 SHA1 完全一致的文件。"""
    key = PurePosixPath(item.path).name.lower()
    for path in candidates.get(key, []):
        marker = str(path).lower()
        digest = verified.get(marker)
        if digest is None:
            try:
                if item.size and path.stat().st_size != item.size:
                    continue
                digest = _sha1_file(path)
            except OSError:
                continue
            verified[marker] = digest
        if digest == item.sha1:
            return path
    return None


def _modrinth_fallback_urls(sha1: str) -> list[str]:
    """用 SHA1 向 Modrinth 查询同一个文件的 CDN 地址。"""
    try:
        with http_open(
            f"{MODRINTH_API}/version_file/{sha1}?algorithm=sha1",
            timeout=12,
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    result: list[str] = []
    for item in data.get("files") or []:
        if not isinstance(item, dict):
            continue
        item_sha1 = str((item.get("hashes") or {}).get("sha1") or "").lower()
        if item_sha1 and item_sha1 != sha1:
            continue
        url = str(item.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            result.append(url)
    return list(dict.fromkeys(result))


def _with_mirrors(urls: list[str]) -> list[str]:
    """给每个 Modrinth 地址展开候选线路。

    实测 MCIM 与 cdn-raw 对文件只回 301/302 跳转到官方 CDN，不代理
    字节，因此不再加入候选；保留这个入口方便以后接入真正可用的镜像。
    """
    expanded: list[str] = []
    for url in urls:
        expanded.extend(download_candidates(url))
    return list(dict.fromkeys(expanded))


def _preferred_urls(item: ModrinthFile) -> list[str]:
    """ForgeCDN 在部分网络下不可达时，优先换成 Modrinth CDN。"""
    cdn = [
        url
        for url in item.urls
        if (urlparse(url).hostname or "").lower() == "cdn.modrinth.com"
    ]
    if cdn:
        return _with_mirrors(cdn + item.urls)
    return _with_mirrors(_modrinth_fallback_urls(item.sha1) + item.urls)


def _inside(root: Path, path: Path) -> Path:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise ModrinthPackError(f"整合包路径越界：{path}") from exc
    return path


def _write_version_wrapper(
    game_dir: Path, version_id: str, inherits_from: str
) -> Path:
    path = version_json_path(game_dir, version_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "id": version_id,
        "inheritsFrom": inherits_from,
        "type": "release",
        "name": version_id,
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def import_modrinth_pack(
    pack_path: Path | str,
    game_dir: Path | str,
    version_id: str,
    *,
    java_path: str = "",
    overwrite: bool = False,
    resume: bool = False,
    isolated: bool = True,
    source: str = "official",
    threads: int = 8,
    progress_cb: ProgressCallback | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
    loader_installer: Callable[..., str] | None = None,
    download_func: Callable[..., int] | None = None,
    installer: Any | None = None,
    url_resolver: Callable[[ModrinthFile], list[str]] | None = None,
) -> ModrinthImportResult:
    game_dir = Path(game_dir)
    inspect_started = time.perf_counter()
    info = inspect_modrinth_pack(pack_path)
    version_id = normalize_version_id(version_id)
    version_dir = game_dir / "versions" / version_id
    if version_dir.exists() and not resume:
        raise ModrinthPackError(f"版本 {version_id} 已经存在，请换一个导入名称")
    if resume and not version_dir.exists():
        # 上次取消得早，目标目录还没建出来；按全新导入继续即可。
        resume = False

    progress = progress_cb or (lambda _p, _m: None)
    log = log_cb or (lambda _m: None)
    cancel = cancel_event or threading.Event()
    loader_installer = loader_installer or install_loader
    download_func = download_func or download_to_file
    connections = min(8, max(2, max(1, int(threads)) // 2))
    timer = StageTimer(log, "Modrinth 整合包")
    timer.add("元数据", time.perf_counter() - inspect_started)

    def check_cancel() -> None:
        if cancel.is_set():
            raise ModrinthPackError("导入已取消")

    mc_version = info.minecraft_version
    loader_kind = info.loader_kind
    log(
        f"Modrinth 整合包：{info.name} · Minecraft {mc_version} · "
        f"{info.loader or '原版'}"
        + (f" {info.loader_version}" if info.loader_version else "")
    )
    progress(2, "检查整合包与加载器…")
    check_cancel()

    run_dir = version_game_dir(game_dir, version_id, isolated)
    run_dir.mkdir(parents=True, exist_ok=True)
    imported = 0
    skipped = 0
    imported_bytes = 0
    downloaded = 0
    reused = 0

    # 先把整合包自带的 config / 地图 / 资源包直接解压到本地目标目录，
    # 这一步不联网。即使后面的 Mod 下载中断或取消，本地内容也已经就位。
    progress(3, "解压整合包自带文件…")
    override_total = sum(max(0, item.size) for item in info.overrides) or 1
    jobs: list[ExtractJob] = []
    groups: dict[str, list[int]] = {}
    try:
        with zipfile.ZipFile(info.path) as zf:
            ordered = sorted(info.overrides, key=lambda item: item.client_only)
            indexes: dict[str, int] = {}
            for item in ordered:
                check_cancel()
                destination = _inside(run_dir, run_dir / item.relative)
                reserved = item.relative.split("/", 1)[0].lower()
                if reserved in _RESERVED_OVERRIDE_DIRS:
                    raise ModrinthPackError(
                        f"整合包覆盖文件写入了保留目录：{item.relative}"
                    )
                if item.relative.lower() == f"{version_id}.json".lower():
                    raise ModrinthPackError(
                        "整合包覆盖文件试图替换版本 JSON，已拒绝导入"
                    )
                try:
                    entry = zf.getinfo(item.member)
                except KeyError as exc:
                    raise ModrinthPackError(
                        f"整合包里找不到覆盖文件：{item.relative}"
                    ) from exc
                job = ExtractJob(entry, destination, item.relative)
                key = item.relative.lower()
                if key in indexes:
                    jobs[indexes[key]] = job
                    groups[key][0] += 1
                    groups[key][1] += max(0, item.size)
                else:
                    indexes[key] = len(jobs)
                    groups[key] = [
                        1,
                        max(0, item.size),
                        1 if destination.exists() else 0,
                    ]
                    jobs.append(job)
    except ModrinthPackError:
        raise
    except zipfile.BadZipFile as exc:
        raise ModrinthPackError("整合包在导入过程中损坏") from exc
    except OSError as exc:
        raise ModrinthPackError(f"读取整合包文件失败：{exc}") from exc

    check_cancel()

    def override_progress(done_bytes: int, _files: int, label: str) -> None:
        if label:
            progress(
                min(11, 3 + int(8 * done_bytes / override_total)),
                f"放入 {label}",
            )

    extract_threads = max(
        1, min(DEFAULT_EXTRACT_THREADS, int(threads or DEFAULT_EXTRACT_THREADS))
    )
    try:
        stats = extract_zip_entries(
            info.path,
            jobs,
            threads=extract_threads,
            overwrite=overwrite,
            cancel_event=cancel,
            progress_cb=override_progress,
        )
    except ZipExtractCancelled as exc:
        raise ModrinthPackError("导入已取消") from exc
    except ZipExtractError as exc:
        raise ModrinthPackError(f"解压覆盖文件失败：{exc}") from exc
    imported += stats.added
    skipped += stats.skipped
    imported_bytes += stats.bytes_written
    for count, size, existed in groups.values():
        if count <= 1:
            continue
        if existed and not overwrite:
            skipped += count - 1
        else:
            imported += count - 1
            imported_bytes += size
    if stats.added:
        log(f"整合包自带文件已解压：{stats.added} 个")
    timer.mark("解压自带文件")
    check_cancel()

    # 加载器安装与文件下载同时推进，共用一个总进度：
    # 加载器占 11%–46%，文件占 46%–92%，两边都完成才走到 92%。
    stage_lock = threading.Lock()
    loader_ratio = 0.0
    files_ratio = 0.0

    def combined_progress(message: str) -> None:
        with stage_lock:
            value = int(11 + 0.35 * loader_ratio + 0.46 * files_ratio)
        progress(max(11, min(92, value)), message)

    def loader_progress(percent: int, message: str) -> None:
        nonlocal loader_ratio
        check_cancel()
        # 与旧版观感一致：加载器自身 0–100% 映射到总进度的 11%–46%。
        value = 11 + int(loader_stage_percent(percent) * 0.78)
        with stage_lock:
            loader_ratio = max(0.0, min(1.0, (value - 11) / 35.0))
        combined_progress(message)

    # 先把要下载的文件清单整理出来。随后 Mod 下载与 Minecraft/加载器安装
    # 同时进行：客户端 jar 很大时，Mod 小文件可以先把带宽用起来。
    wanted: dict[str, set[int]] = {}
    for item in info.files:
        wanted.setdefault(PurePosixPath(item.path).name.lower(), set()).add(
            max(0, int(item.size))
        )
    hash_started = time.perf_counter()
    local_candidates = (
        _index_local_candidates(_local_scan_roots(game_dir, info.path), wanted)
        if wanted
        else {}
    )
    verified_sources: dict[str, str] = {}
    if local_candidates:
        log(
            "本地找到同名候选文件 "
            f"{sum(len(paths) for paths in local_candidates.values())} 个，先按哈希核对"
        )

    pending: list[BatchDownload] = []
    seen_paths: set[str] = set()
    for item in info.files:
        check_cancel()
        destination = _inside(run_dir, run_dir / item.path)
        key = str(destination).lower()
        if key in seen_paths:
            skipped += 1
            continue
        seen_paths.add(key)
        if _file_matches(destination, item.sha1, item.size):
            skipped += 1
            continue

        reuse_source = _reuse_candidate(item, local_candidates, verified_sources)
        if reuse_source is not None:
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(reuse_source, destination)
            except OSError as exc:
                log(f"复用本地文件失败，改为下载：{item.path}（{exc}）")
            else:
                reused += 1
                imported += 1
                imported_bytes += max(0, int(item.size))
                combined_progress(f"复用本地文件：{Path(item.path).name}")
                log(f"复用本地文件：{reuse_source} → {item.path}")
                continue

        item_urls = list(item.urls or [])

        def candidates(
            item: ModrinthFile = item, item_urls: list[str] = item_urls
        ) -> list[str]:
            if url_resolver is not None:
                urls = list(url_resolver(item) or item_urls)
            else:
                urls = _preferred_urls(item)
            return list(dict.fromkeys(urls + item_urls))

        def fallback(
            item: ModrinthFile = item, item_urls: list[str] = item_urls
        ) -> list[str]:
            if url_resolver is not None:
                return []
            if any(
                (urlparse(url).hostname or "").lower() == "cdn.modrinth.com"
                for url in item_urls
            ):
                return []
            return _with_mirrors(_modrinth_fallback_urls(item.sha1))

        pending.append(
            BatchDownload(
                dest=destination,
                urls=candidates,
                sha1=item.sha1,
                size=item.size,
                label=item.path,
                fallback=fallback,
                # 官方 CDN 与镜像线路交给下载器轮转：某条线路中断时
                # 已下载的分段仍可复用，不必整文件从头再来。
                parallel_urls=True,
            )
        )
    timer.add("本地哈希与复用检查", time.perf_counter() - hash_started)

    files_result: dict[str, Any] = {}
    files_cancel = threading.Event()
    files_started = 0.0
    files_finished = 0.0

    def run_files() -> None:
        nonlocal files_ratio, files_finished
        try:
            if pending:
                downloaded_count, failures = download_batch(
                    pending,
                    cancel_event=files_cancel,
                    connections=connections,
                    max_workers=min(24, max(6, int(threads) * 2)),
                    progress_cb=lambda percent, message: (
                        _set_files_ratio(percent, message)
                    ),
                    percent_range=(0, 100),
                    log_cb=log,
                    label="下载整合包文件",
                    download_func=download_func,
                )
                files_result["downloaded"] = downloaded_count
                files_result["failures"] = failures
            else:
                files_result["downloaded"] = 0
                files_result["failures"] = []
        except BaseException as exc:
            files_result["error"] = exc
        finally:
            files_finished = time.perf_counter()
            with stage_lock:
                if not files_result.get("error") and not files_result.get("failures"):
                    files_ratio = 1.0
            combined_progress("整合包文件下载结束")

    def _set_files_ratio(percent: int, message: str) -> None:
        nonlocal files_ratio
        with stage_lock:
            files_ratio = max(0.0, min(1.0, float(percent) / 100.0))
        combined_progress(message)

    def watch_cancel() -> None:
        while not files_cancel.is_set():
            if cancel.is_set():
                files_cancel.set()
                return
            if files_result or not files_thread.is_alive():
                return
            time.sleep(0.1)

    files_thread = threading.Thread(target=run_files, daemon=True)
    watcher = threading.Thread(target=watch_cancel, daemon=True)
    files_started = time.perf_counter()
    files_thread.start()
    watcher.start()

    inherits_from = ""
    try:
        if loader_kind:
            combined_progress(f"安装 Minecraft {mc_version} + {info.loader}…")
            inherits_from = loader_installer(
                game_dir,
                mc_version,
                loader_kind,
                info.loader_version,
                java_path=java_path,
                source=source,
                progress_cb=loader_progress,
                log_cb=log,
                cancel_event=cancel,
            )
            check_cancel()
        else:
            combined_progress(f"安装 Minecraft {mc_version}…")
            target_installer = installer or Installer(
                game_dir,
                source=source,
                progress_cb=loader_progress,
                log_cb=log,
                cancel_event=cancel,
                threads=threads,
            )
            target_installer.install(mc_version)
            check_cancel()
            inherits_from = mc_version
    except BaseException:
        # 加载器安装失败或取消时先停掉并行下载，避免函数退出后
        # 后台线程仍继续往版本目录里写文件。
        files_cancel.set()
        files_thread.join()
        raise
    timer.mark("加载器/原版安装")

    if inherits_from == version_id:
        files_cancel.set()
        files_thread.join()
        raise ModrinthPackError("导入名称不能和加载器版本名称相同，请换一个名称")
    combined_progress("写入版本骨架…")
    try:
        _write_version_wrapper(game_dir, version_id, inherits_from)
    except BaseException:
        files_cancel.set()
        files_thread.join()
        raise
    log(f"已创建版本 {version_id}，继承 {inherits_from}")

    # 文件下载从加载器安装开始就已在后台跑，这里等它收尾。
    if cancel.is_set():
        files_cancel.set()
    files_thread.join()
    if files_started and files_finished >= files_started:
        timer.add("文件传输(并行)", files_finished - files_started)
    error = files_result.get("error")
    if isinstance(error, DownloadCancelled):
        raise ModrinthPackError("导入已取消") from error
    if error is not None:
        if isinstance(error, ModrinthPackError):
            raise error
        raise ModrinthPackError(f"下载整合包文件失败：{error}") from error
    check_cancel()
    failures = list(files_result.get("failures") or [])
    downloaded = int(files_result.get("downloaded") or 0)
    imported += downloaded
    imported_bytes += sum(max(0, int(task.size)) for task in pending)
    if failures:
        detail = failures[0]
        raise ModrinthPackError(f"{len(failures)} 个文件下载失败：{detail}")

    progress(100, "猫猫已经把 Modrinth 整合包搬进猫窝")
    log(
        f"导入完成：{version_id} · 下载 {downloaded} 个文件 · "
        f"新增 {imported} 个文件"
        + (f" · 复用本地 {reused} 个文件" if reused else "")
        + (f" · 跳过 {skipped} 个已存在文件" if skipped else "")
    )
    timer.log_summary(
        f"下载 {downloaded} · 复用 {reused} · 跳过 {skipped} · "
        f"总计 {timer.total():.0f} s"
    )
    return ModrinthImportResult(
        version_id=version_id,
        imported_files=imported,
        skipped_files=skipped,
        imported_bytes=imported_bytes,
        downloaded_files=downloaded,
        reused_files=reused,
    )
