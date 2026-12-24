from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from . import net_tune
from .downloader import (
    DownloadCancelled,
    RouteTooSlow,
    download_to_file,
    http_open as _http_open,
)

MODRINTH_API = "https://api.modrinth.com/v2"
ProgressCallback = Callable[[int, str], None]

LOADER_KEYS = {"Fabric": "fabric", "Forge": "forge", "NeoForge": "neoforge"}
PROJECT_TYPES = {"mod", "modpack", "resourcepack", "shader"}


class ModrinthError(Exception):
    pass


# 优化安装、模组页和插件页会对同一批项目反复查询 project / version，
# 每次都要一个完整的网络往返。这里缓存原始响应 5 分钟，直接消除串行
# 安装时“等元数据”的固定开销；解析仍在每次调用时进行，返回给调用方
# 的始终是全新对象，调用方修改结果不会污染缓存。
_CACHE_TTL = 300.0
_CACHE_LIMIT = 128
_cache: dict[str, tuple[float, bytes]] = {}
_cache_lock = threading.Lock()


def _cache_get(url: str) -> bytes | None:
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(url)
        if entry is None:
            return None
        stamp, raw = entry
        if now - stamp > _CACHE_TTL:
            _cache.pop(url, None)
            return None
        return raw


def _cache_put(url: str, raw: bytes) -> None:
    now = time.monotonic()
    with _cache_lock:
        if len(_cache) >= _CACHE_LIMIT and url not in _cache:
            oldest = sorted(_cache.items(), key=lambda item: item[1][0])
            for key, _ in oldest[: max(1, len(oldest) // 2)]:
                _cache.pop(key, None)
        _cache[url] = (now, raw)


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _get_json(url: str, timeout: int = 30) -> Any:
    raw = _cache_get(url)
    if raw is None:
        try:
            with _http_open(url, timeout=timeout) as resp:
                raw = resp.read()
        except Exception as exc:
            raise ModrinthError(f"无法连接 Modrinth：{exc}") from exc
        _cache_put(url, raw)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ModrinthError(f"无法连接 Modrinth：{exc}") from exc


def _loader_key(loader: str) -> str:
    if not loader:
        return ""
    if loader in LOADER_KEYS:
        return LOADER_KEYS[loader]
    return loader.strip().lower()


def search_mods(
    query: str,
    *,
    loader: str = "",
    game_version: str = "",
    limit: int = 20,
    offset: int = 0,
    project_type: str = "mod",
) -> dict[str, Any]:
    kind = str(project_type or "mod").strip().lower()
    if kind not in PROJECT_TYPES:
        kind = "mod"
    facets: list[list[str]] = [[f"project_type:{kind}"]]
    # 只有 Mod 受加载器约束；材质、光影和整合包不按加载器过滤。
    key = _loader_key(loader) if kind == "mod" else ""
    if key:
        facets.append([f"categories:{key}"])
    if game_version:
        facets.append([f"versions:{game_version}"])
    params = {
        "query": query.strip(),
        "limit": max(1, min(50, int(limit))),
        "offset": max(0, int(offset)),
        "index": "relevance" if query.strip() else "downloads",
        "facets": json.dumps(facets, separators=(",", ":")),
    }
    url = f"{MODRINTH_API}/search?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if not isinstance(data, dict):
        raise ModrinthError("Modrinth 返回了无法识别的数据")
    return data


def search_server_addons(
    query: str,
    *,
    server_type: str,
    game_version: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """搜索服务端插件（Paper/Spigot）或服务端 Mod。"""
    server = str(server_type or "").lower()
    if server in ("paper", "spigot"):
        facets: list[list[str]] = [
            ["project_type:plugin"],
            ["categories:paper", "categories:spigot", "categories:bukkit"],
        ]
    elif server in ("fabric", "forge", "neoforge"):
        facets = [
            ["project_type:mod"],
            [f"categories:{server}"],
            ["server_side:required", "server_side:optional"],
        ]
    else:
        raise ModrinthError("未知的服务端类型")
    if game_version:
        facets.append([f"versions:{game_version}"])
    params = {
        "query": query.strip(),
        "limit": max(1, min(50, int(limit))),
        "offset": max(0, int(offset)),
        "index": "relevance" if query.strip() else "downloads",
        "facets": json.dumps(facets, separators=(",", ":")),
    }
    url = f"{MODRINTH_API}/search?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if not isinstance(data, dict):
        raise ModrinthError("Modrinth 返回了无法识别的数据")
    return data


def fetch_server_addon_versions(
    project_id: str,
    server_type: str,
    game_version: str = "",
) -> list[dict[str, Any]]:
    server = str(server_type or "").lower()
    if server in ("paper", "spigot"):
        loaders = ["paper", "spigot", "bukkit"]
    elif server in ("fabric", "forge", "neoforge"):
        loaders = [server]
    else:
        raise ModrinthError("未知的服务端类型")
    params: dict[str, str] = {"loaders": json.dumps(loaders)}
    if game_version:
        params["game_versions"] = json.dumps([game_version])
    url = f"{MODRINTH_API}/project/{project_id}/version?" + urllib.parse.urlencode(
        params
    )
    data = _get_json(url)
    if not isinstance(data, list):
        raise ModrinthError("Modrinth 版本列表格式不正确")
    result = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        files = entry.get("files") or []
        if not isinstance(files, list) or not files:
            continue
        if not any(isinstance(f, dict) and f.get("url") for f in files):
            continue
        result.append(entry)
    return result


def fetch_projects(project_ids: list[str]) -> dict[str, dict[str, Any]]:
    """批量读取项目摘要，用于前置 Mod 按钮显示名称和图标。"""
    ids = list(dict.fromkeys(str(item).strip() for item in project_ids if str(item).strip()))
    if not ids:
        return {}
    params = {"ids": json.dumps(ids, separators=(",", ":"))}
    url = f"{MODRINTH_API}/projects?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if not isinstance(data, list):
        raise ModrinthError("Modrinth 返回的项目列表无法识别")
    result: dict[str, dict[str, Any]] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        for key in (item.get("id"), item.get("slug")):
            if key:
                result[str(key)] = item
    return result


def fetch_project(project_id: str) -> dict[str, Any]:
    """读取 Modrinth 项目详情（图标、画廊、统计、链接和正文）。"""
    project_id = (project_id or "").strip()
    if not project_id:
        raise ModrinthError("缺少 Mod 项目 ID")
    url = f"{MODRINTH_API}/project/{urllib.parse.quote(project_id, safe='')}"
    data = _get_json(url)
    if not isinstance(data, dict) or not data.get("id"):
        raise ModrinthError("Modrinth 返回的项目详情无法识别")
    gallery = []
    for item in data.get("gallery") or []:
        if isinstance(item, dict) and item.get("url"):
            gallery.append(item)
        elif isinstance(item, str) and item:
            gallery.append({"url": item})
    gallery.sort(key=lambda item: 0 if item.get("featured") else 1)
    data["gallery"] = gallery
    return data


def fetch_mod_versions(
    project_id: str,
    loader: str = "",
    game_version: str = "",
    content_type: str = "mod",
) -> list[dict[str, Any]]:
    params: dict[str, str] = {}
    # 材质与光影的版本文件不声明 Fabric/Forge 加载器，不能按加载器过滤。
    key = _loader_key(loader) if str(content_type or "mod") == "mod" else ""
    if key:
        params["loaders"] = json.dumps([key])
    if game_version:
        params["game_versions"] = json.dumps([game_version])
    url = f"{MODRINTH_API}/project/{project_id}/version"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if not isinstance(data, list):
        raise ModrinthError("Modrinth 版本列表格式不正确")
    result = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        files = entry.get("files") or []
        if not isinstance(files, list) or not files:
            continue
        if not any(isinstance(f, dict) and f.get("url") for f in files):
            continue
        result.append(entry)
    return result


def lookup_version_by_hash(sha1: str) -> dict[str, Any] | None:
    """按文件 SHA-1 反查 Modrinth 版本；未收录时返回 None。"""
    digest = str(sha1 or "").strip().lower()
    if not digest:
        return None
    url = f"{MODRINTH_API}/version_file/{digest}?algorithm=sha1"
    try:
        data = _get_json(url)
    except ModrinthError:
        return None
    return data if isinstance(data, dict) and data.get("id") else None


def version_supports(
    version: dict[str, Any], loader: str = "", game_version: str = ""
) -> bool:
    """判断 Modrinth 版本是否支持目标加载器与 MC 版本。"""
    if not isinstance(version, dict):
        return False
    key = _loader_key(loader)
    loaders = {str(item).lower() for item in version.get("loaders") or []}
    games = {str(item) for item in version.get("game_versions") or []}
    if key and key not in loaders:
        return False
    if game_version and game_version not in games:
        return False
    return True


def primary_file(version: dict[str, Any]) -> dict[str, Any] | None:
    files = [f for f in version.get("files") or [] if isinstance(f, dict)]
    for item in files:
        if item.get("primary") and item.get("url"):
            return item
    for item in files:
        if item.get("url"):
            return item
    return None


def required_dependencies(version: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        dep
        for dep in version.get("dependencies") or []
        if isinstance(dep, dict) and dep.get("dependency_type") == "required"
    ]


def _file_sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with Path(path).open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _mod_connections(size: int, threads: int) -> int:
    """按文件大小选择连接数。

    Mod 文件普遍只有几百 KB 到几 MB，对 CDN 同时开多条连接不但不会更快，
    反而容易触发限速和连接重置（表现为“下载失败/下载不全”）。小文件走
    单流，大一点的文件再逐级增加连接。
    """
    if size <= 0:
        return 1
    budget = max(1, min(8, int(threads or 8)))
    if size < 4 * 1024 * 1024:
        return 1
    if size < 16 * 1024 * 1024:
        return min(2, budget)
    if size < 64 * 1024 * 1024:
        return min(4, budget)
    return budget


MODRINTH_CDN_SUFFIX = "modrinth.com"
# 官方 CDN 之外的两条线路：MCIM 镜像对国内网络通常更快，cdn-raw 是
# Modrinth 的另一条 CDN 域名，官方被限速或重置时还能作为兜底。
MODRINTH_MIRROR_HOSTS = ("mod.mcimirror.top", "cdn-raw.modrinth.com")

# 本会话内的线路学习：官方 CDN 连续失败后，后面的文件直接先走镜像，
# 不再让每个 Mod 都为同一条坏线路等一次超时。
_OFFICIAL_FAILURE_LIMIT = 2
_route_lock = threading.Lock()
_official_failures = 0


def reset_route_state() -> None:
    global _official_failures
    with _route_lock:
        _official_failures = 0


def _prefer_mirror() -> bool:
    with _route_lock:
        return _official_failures >= _OFFICIAL_FAILURE_LIMIT


def _note_route(candidate: str, ok: bool) -> None:
    global _official_failures
    host = str(urllib.parse.urlsplit(candidate).hostname or "").lower()
    if not host.endswith(MODRINTH_CDN_SUFFIX):
        return
    with _route_lock:
        if ok:
            _official_failures = 0
        else:
            _official_failures += 1


_TRANSIENT_RETRY_DELAY = 0.8
_TRANSIENT_MARKERS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "connection refused",
    "remote end closed",
    "incompleteread",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "too many requests",
    "http error 429",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "连接超时",
    "连接被重置",
    "连接被中止",
    "连接速度过低",
    "部分数据",
    "大小不一致",
)


def _transient_failure(exc: BaseException) -> bool:
    """判断官方线路的错误是否值得原路重试一次。

    只覆盖瞬时网络问题与 5xx/429；403/404、不支持 Range、SHA1 校验
    失败这类确定性错误重试没有意义，直接换镜像更省时间。
    """
    # 滴流是线路本身的持续状态，原路重试只会再等两个窗口。
    if isinstance(exc, RouteTooSlow):
        return False
    text = str(exc).lower()
    if any(marker in text for marker in _TRANSIENT_MARKERS):
        return True
    for attr in ("code", "status"):
        code = getattr(exc, attr, None)
        if isinstance(code, int) and (code == 429 or code >= 500):
            return True
    return False


def download_candidates(url: str) -> list[str]:
    """为 Modrinth 文件地址生成候选线路，官方地址始终排第一。

    镜像沿用同一路径与查询串；非 Modrinth 域名的地址原样返回，避免把
    无关链接改写到镜像上。
    """
    text = str(url or "").strip()
    if not text:
        return []
    parts = urllib.parse.urlsplit(text)
    host = str(parts.hostname or "").lower()
    if not host or not host.endswith(MODRINTH_CDN_SUFFIX):
        return [text]
    tail = parts.path + (f"?{parts.query}" if parts.query else "")
    candidates = [text]
    for mirror in MODRINTH_MIRROR_HOSTS:
        candidate = f"{parts.scheme or 'https'}://{mirror}{tail}"
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _reuse_local_file(
    filename: str,
    sha1: str,
    size: int,
    dest: Path,
    search_dirs: list[Path] | None,
    progress: ProgressCallback,
) -> bool:
    """从其他实例的 mods 目录复用同名同哈希文件，省掉一次下载。"""
    if not sha1 or not search_dirs:
        return False
    dest_resolved = dest.resolve()
    for raw_dir in search_dirs:
        candidate = Path(raw_dir) / filename
        try:
            if not candidate.is_file():
                continue
            if candidate.resolve() == dest_resolved:
                continue
            if size and candidate.stat().st_size != size:
                continue
            if _file_sha1(candidate).lower() != sha1.lower():
                continue
            shutil.copyfile(candidate, dest)
        except OSError:
            continue
        progress(100, f"{filename} 已复用本地文件")
        return True
    return False


def download_mod_file(
    version: dict[str, Any],
    mods_dir: Path,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 8,
    search_dirs: list[Path] | None = None,
) -> Path:
    progress = progress_cb or (lambda p, m: None)
    file = primary_file(version)
    if not file:
        raise ModrinthError("这个版本没有可下载的文件")
    filename = Path(str(file.get("filename") or "")).name
    if not filename:
        filename = f"{version.get('id', 'mod')}.jar"
    mods_dir = Path(mods_dir)
    mods_dir.mkdir(parents=True, exist_ok=True)
    dest = mods_dir / filename
    hashes = file.get("hashes") or {}
    sha1 = str(hashes.get("sha1") or "")
    size = int(file.get("size") or 0)

    if dest.exists():
        try:
            same_size = not size or dest.stat().st_size == size
        except OSError:
            same_size = False
        if same_size:
            if not sha1:
                progress(100, f"{filename} 已存在")
                return dest
            try:
                existing_sha1 = _file_sha1(dest)
            except OSError:
                existing_sha1 = ""
            if existing_sha1.lower() == sha1.lower():
                progress(100, f"{filename} 已存在")
                return dest
        # 大小或哈希对不上：旧文件不可信（可能上次没下完），删掉重下。
        try:
            dest.unlink()
        except OSError:
            pass

    if _reuse_local_file(filename, sha1, size, dest, search_dirs, progress):
        return dest

    progress(1, f"正在下载 {filename}")

    def on_bytes(done: int, total: int) -> None:
        if total:
            percent = max(1, min(99, int(done * 100 / total)))
            progress(
                percent,
                f"{filename} · {done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB",
            )
        else:
            progress(50, f"正在下载 {filename}")

    connections = _mod_connections(size, threads)
    candidates = download_candidates(str(file["url"]))
    if _prefer_mirror() and len(candidates) > 1:
        # 官方 CDN 在本会话已连续失败，先走镜像，省掉每个文件的坏线路等待。
        candidates = candidates[1:] + candidates[:1]
    errors: list[str] = []
    last_index = len(candidates) - 1
    for index, candidate in enumerate(candidates):
        host = urllib.parse.urlsplit(candidate).hostname or candidate
        official = host.lower().endswith(MODRINTH_CDN_SUFFIX)
        # 前几条线路确认滴流就立刻换线；最后一条已经没有备选，
        # 改为耐心跑完，避免“所有线路都慢”时把本可完成的文件判失败。
        switch_on_slow = index < last_index
        # 官方 CDN 偶发 5xx / 连接重置，原路重试一次通常就能成功；
        # 镜像线路只试一次，避免在死线路上反复等待。
        max_tries = 2 if official else 1
        for try_index in range(max_tries):
            try:
                download_to_file(
                    candidate,
                    dest,
                    sha1=sha1,
                    size=size,
                    cancel_event=cancel_event,
                    progress_cb=on_bytes,
                    # 官方 CDN 允许分段加速；镜像线路单流更稳。
                    connections=connections if official else 1,
                    # 每条线路内最多两次（仅官方瞬时错误）；跨线路仍
                    # 只走一轮，单文件的等待时间有上界。
                    attempts=1,
                    # Modrinth CDN 会间歇性长时间不吐数据；官方线路在
                    # 正常网络下 20 秒无数据即视为卡死，尽快切镜像；
                    # 弱网镜像仍按档位保持更长的耐心。
                    timeout=30,
                    stall_timeout=(
                        min(net_tune.stall_timeout(), 20.0)
                        if official
                        else net_tune.stall_timeout()
                    ),
                    # 外层马上会试下一条线路；确认滴流后立即返回，
                    # 不要在同一条慢线路上反复重连把时间耗光。
                    switch_on_slow=switch_on_slow,
                    patient=not switch_on_slow,
                )
            except DownloadCancelled:
                raise
            except Exception as exc:
                if (
                    official
                    and try_index + 1 < max_tries
                    and _transient_failure(exc)
                ):
                    if cancel_event is not None:
                        cancel_event.wait(_TRANSIENT_RETRY_DELAY)
                    else:
                        time.sleep(_TRANSIENT_RETRY_DELAY)
                    continue
                _note_route(candidate, False)
                errors.append(f"{host}：{exc}")
                break
            _note_route(candidate, True)
            progress(100, "下载完成")
            return dest
    raise ModrinthError(
        "下载失败（已尝试官方与镜像线路）：" + "；".join(errors[-3:])
    )
