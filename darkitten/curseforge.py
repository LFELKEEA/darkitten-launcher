"""CurseForge 模组数据适配层。

官方 CurseForge API 需要申请 API Key。为了开箱即用，这里默认通过
MCIM 镜像访问 CurseForge API；如果设置了环境变量 CURSEFORGE_API_KEY
（或 DKL_CURSEFORGE_API_KEY），则优先直连官方 API。

下载文件时优先走 MCIM 文件镜像，失败后回退到 CurseForge CDN。
所有返回结构都尽量贴近 Modrinth 的字段，便于现有界面复用。
"""

from __future__ import annotations

import gzip
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .config import APP_DIR, APP_VERSION
from .downloader import DownloadCancelled, _sha1_file, download_to_file, http_open
from . import search_zh

CURSEFORGE_API = "https://api.curseforge.com/v1"
MCIM_CURSEFORGE_API = "https://mod.mcimirror.top/curseforge/v1"
MCIM_CDN_HOST = "mod.mcimirror.top"
FORGE_CDN_HOSTS = ("mediafilez.forgecdn.net", "media.forgecdn.net")
GAME_ID = 432
CLASS_ID_MODS = 6
CLASS_ID_PLUGINS = 5
CLASS_IDS = {
    "mod": CLASS_ID_MODS,
    "plugin": CLASS_ID_PLUGINS,
    "modpack": 4471,
    "resourcepack": 12,
    "shader": 6552,
    "world": 17,
}
CONTENT_PATHS = {
    CLASS_ID_MODS: "mc-mods",
    CLASS_ID_PLUGINS: "bukkit-plugins",
    4471: "modpacks",
    12: "texture-packs",
    6552: "shaders",
    17: "worlds",
}
PAGE_SIZE_MAX = 100

LOADER_TYPES = {
    "fabric": 4,
    "forge": 1,
    "neoforge": 6,
    "quilt": 5,
}
LOADER_NAMES = {
    1: "Forge",
    2: "LiteLoader",
    3: "CraftBukkit",
    4: "Fabric",
    5: "Quilt",
    6: "NeoForge",
}
_RELEASE_TYPES = {1: "release", 2: "beta", 3: "alpha"}
_MC_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*(?:[-+].*)?$")
ProgressCallback = Callable[[int, str], None]


class CurseForgeError(Exception):
    pass


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _loader_key(loader: str) -> str:
    text = str(loader or "").strip().lower()
    return text if text in LOADER_TYPES else ""


def _loader_type(loader: str) -> int | None:
    return LOADER_TYPES.get(_loader_key(loader))


def _class_id(content_type: str) -> int:
    kind = str(content_type or "mod").strip().lower()
    return CLASS_IDS.get(kind, CLASS_ID_MODS)


def _content_type(class_id: Any) -> str:
    value = _as_int(class_id, CLASS_ID_MODS)
    for key, known in CLASS_IDS.items():
        if known == value:
            return key
    return "mod"


def _api_sources() -> list[tuple[str, dict[str, str]]]:
    key = (
        os.environ.get("CURSEFORGE_API_KEY")
        or os.environ.get("DKL_CURSEFORGE_API_KEY")
        or ""
    ).strip()
    sources: list[tuple[str, dict[str, str]]] = []
    if key:
        sources.append((CURSEFORGE_API, {"x-api-key": key}))
    sources.append((MCIM_CURSEFORGE_API, {}))
    return sources


_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = {"search": 180.0, "detail": 600.0}
_CACHE_MAX = 240


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def warm_up() -> None:
    """提前建立到镜像的 TLS 连接，省掉首次搜索的握手等待。

    镜像的握手要 1.5-2 秒，比取数据本身还久。后台起一个线程把连接
    放进下载器连接池，用户真正搜索时就能直接复用。
    """
    def run() -> None:
        try:
            with http_open(
                f"{MCIM_CURSEFORGE_API}/mods/search"
                f"?gameId={GAME_ID}&classId={CLASS_ID_MODS}&index=0&pageSize=1",
                timeout=15,
                headers={"Accept": "application/json", "Accept-Encoding": "gzip"},
            ) as resp:
                resp.read(4096)
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()


def _cache_get(url: str, ttl: float) -> Any:
    with _CACHE_LOCK:
        entry = _CACHE.get(url)
        if entry is None:
            return None
        stamped, value = entry
        if time.monotonic() - stamped > ttl:
            _CACHE.pop(url, None)
            return None
        return value


def _cache_put(url: str, value: Any) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            # 简单淘汰最旧的一条，避免无限增长。
            oldest = min(_CACHE.items(), key=lambda item: item[1][0])[0]
            _CACHE.pop(oldest, None)
        _CACHE[url] = (time.monotonic(), value)


def _decode_body(raw: bytes, encoding: str) -> bytes:
    encoding = str(encoding or "").strip().lower()
    try:
        if "gzip" in encoding:
            return gzip.decompress(raw)
        if "deflate" in encoding:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, EOFError, zlib.error):
        pass
    return raw


def _request_json(
    path: str,
    params: dict[str, Any] | None = None,
    timeout: int = 20,
    cache_ttl: float = 0.0,
) -> Any:
    query = urllib.parse.urlencode(
        {
            key: value
            for key, value in (params or {}).items()
            if value not in (None, "")
        }
    )
    suffix = f"?{query}" if query else ""
    cache_key = f"{path}{suffix}"
    if cache_ttl:
        cached = _cache_get(cache_key, cache_ttl)
        if cached is not None:
            return cached
    errors: list[str] = []
    for base, headers in _api_sources():
        url = f"{base}{path}{suffix}"
        request_headers = {
            "Accept": "application/json",
            # MCIM 镜像的带宽有限，gzip 能把搜索结果从十几秒压到两秒左右。
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": f"DarkittenLauncher/{APP_VERSION} CurseForge",
        }
        request_headers.update(headers)
        for attempt in range(2):
            try:
                with http_open(url, timeout=timeout, headers=request_headers) as resp:
                    raw = _decode_body(
                        resp.read(), resp.headers.get("Content-Encoding", "")
                    )
                data = json.loads(raw.decode("utf-8"))
                if cache_ttl:
                    _cache_put(cache_key, data)
                return data
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read(300).decode("utf-8", "replace")
                except Exception:
                    pass
                errors.append(f"HTTP {exc.code}{(' ' + detail) if detail else ''}")
                # 4xx 通常重试也无用，5xx / 429 再试一次。
                if exc.code < 500 and exc.code != 429:
                    break
            except Exception as exc:
                errors.append(str(exc))
                if attempt == 0:
                    continue
                break
    message = "；".join(item for item in errors if item) or "未知错误"
    raise CurseForgeError(f"无法连接 CurseForge：{message}")


def _extract_data(payload: Any) -> Any:
    if not isinstance(payload, dict):
        raise CurseForgeError("CurseForge 返回了无法识别的数据")
    return payload.get("data")


def _logo_url(data: dict) -> str:
    logo = data.get("logo") or {}
    if isinstance(logo, dict):
        return str(logo.get("thumbnailUrl") or logo.get("url") or "")
    return str(logo or "")


def _project_url(data: dict) -> str:
    links = data.get("links") or {}
    url = ""
    if isinstance(links, dict):
        url = str(links.get("websiteUrl") or "")
    if not url and data.get("slug"):
        path = CONTENT_PATHS.get(_as_int(data.get("classId"), CLASS_ID_MODS), "mc-mods")
        url = (
            f"https://www.curseforge.com/minecraft/{path}/"
            + urllib.parse.quote(str(data.get("slug")), safe="")
        )
    return url


def _author_name(data: dict) -> str:
    authors = data.get("authors") or []
    if isinstance(authors, list) and authors:
        first = authors[0]
        if isinstance(first, dict):
            return str(first.get("name") or "")
        return str(first or "")
    return ""


def _category_names(data: dict) -> list[str]:
    names: list[str] = []
    for item in data.get("categories") or []:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
    return names


def _game_versions(data: dict) -> list[str]:
    versions: list[str] = []
    for item in data.get("latestFilesIndexes") or []:
        if not isinstance(item, dict):
            continue
        version = str(item.get("gameVersion") or "").strip()
        if version and version not in versions:
            versions.append(version)
    if not versions:
        for file in data.get("latestFiles") or []:
            if not isinstance(file, dict):
                continue
            for version in file.get("gameVersions") or []:
                text = str(version or "").strip()
                if _MC_VERSION_RE.match(text) and text not in versions:
                    versions.append(text)
    return versions


def _project_loaders(data: dict) -> list[str]:
    names: list[str] = []
    for item in data.get("latestFilesIndexes") or []:
        if not isinstance(item, dict):
            continue
        name = LOADER_NAMES.get(_as_int(item.get("modLoader")), "")
        if name and name not in names:
            names.append(name)
    if not names:
        for file in data.get("latestFiles") or []:
            if not isinstance(file, dict):
                continue
            for version in file.get("gameVersions") or []:
                name = str(version or "")
                if name in LOADER_NAMES.values() and name not in names:
                    names.append(name)
    return names


def _gallery(data: dict) -> list[dict[str, str]]:
    gallery: list[dict[str, str]] = []
    for item in data.get("screenshots") or []:
        if not isinstance(item, dict):
            continue
        full = str(item.get("url") or "")
        preview = str(item.get("thumbnailUrl") or full)
        if not preview:
            continue
        gallery.append(
            {
                "url": preview,
                "full_url": full or preview,
                "title": str(item.get("title") or ""),
                "description": str(item.get("description") or ""),
            }
        )
    return gallery


def normalize_hit(data: dict) -> dict[str, Any]:
    """把 CurseForge 搜索结果转成界面使用的摘要结构。"""
    kind = _content_type(data.get("classId"))
    return {
        "project_id": str(data.get("id") or ""),
        "slug": str(data.get("slug") or ""),
        "title": str(data.get("name") or data.get("slug") or "未知项目"),
        "description": str(data.get("summary") or ""),
        "author": _author_name(data),
        "downloads": data.get("downloadCount") or 0,
        "categories": _category_names(data),
        "icon_url": _logo_url(data),
        "project_url": _project_url(data),
        "date_modified": str(data.get("dateModified") or ""),
        "content_type": kind,
        "source": "curseforge",
        "source_label": "CurseForge",
    }


def normalize_project(data: dict) -> dict[str, Any]:
    """把 CurseForge 项目详情转成界面使用的结构。"""
    links = data.get("links") if isinstance(data.get("links"), dict) else {}
    project = normalize_hit(data)
    project.update(
        {
            "id": str(data.get("id") or ""),
            "body": str(data.get("description") or data.get("summary") or ""),
            "followers": data.get("favoriteCount") or 0,
            "updated": str(data.get("dateModified") or data.get("dateReleased") or ""),
            "loaders": _project_loaders(data),
            "game_versions": _game_versions(data),
            "license": "",
            "gallery": _gallery(data),
            "source_url": str(links.get("sourceUrl") or ""),
            "issues_url": str(links.get("issuesUrl") or ""),
            "wiki_url": str(links.get("wikiUrl") or ""),
            "discord_url": str(links.get("discordUrl") or ""),
            "allow_mod_distribution": bool(data.get("allowModDistribution", True)),
        }
    )
    return project


def _file_hashes(file: dict) -> dict[str, str]:
    hashes: dict[str, str] = {}
    raw = file.get("hashes")
    if isinstance(raw, dict):
        for key, value in raw.items():
            if value:
                hashes[str(key).lower()] = str(value)
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            algo = _as_int(item.get("algo"))
            value = str(item.get("value") or "")
            if not value:
                continue
            if algo == 1:
                hashes["sha1"] = value
            elif algo == 2:
                hashes["md5"] = value
    return hashes


def _file_game_versions(file: dict) -> list[str]:
    versions: list[str] = []
    for raw in file.get("gameVersions") or []:
        text = str(raw or "").strip()
        if _MC_VERSION_RE.match(text) and text not in versions:
            versions.append(text)
    return versions


def _file_loaders(file: dict) -> list[str]:
    loaders: list[str] = []
    for raw in file.get("gameVersions") or []:
        text = str(raw or "").strip()
        key = text.lower()
        if key in LOADER_TYPES and key not in loaders:
            loaders.append(key)
    return loaders


def _required_dependencies(file: dict) -> list[dict[str, Any]]:
    deps: list[dict[str, Any]] = []
    for item in file.get("dependencies") or []:
        if not isinstance(item, dict):
            continue
        if _as_int(item.get("relationType")) != 3:
            continue
        mod_id = str(item.get("modId") or "").strip()
        if not mod_id or mod_id == "0":
            continue
        deps.append(
            {
                "project_id": mod_id,
                "version_id": "",
                "dependency_type": "required",
            }
        )
    return deps


def normalize_file(
    file: dict,
    project_slug: str = "",
    project_url: str = "",
    content_type: str = "mod",
) -> dict[str, Any]:
    """把 CurseForge 文件转成 Modrinth 风格的版本字典。"""
    filename = Path(str(file.get("fileName") or "").replace("\\", "/")).name
    file_id = str(file.get("id") or "")
    display_name = str(
        file.get("displayName") or (filename[:-4] if filename.endswith(".jar") else filename)
    )
    download_url = str(file.get("downloadUrl") or "")
    page_url = project_url
    if project_slug and file_id:
        path = CONTENT_PATHS.get(_class_id(content_type), "mc-mods")
        page_url = (
            f"https://www.curseforge.com/minecraft/{path}/"
            f"{urllib.parse.quote(project_slug, safe='')}/files/{file_id}"
        )
    release_type = _as_int(file.get("releaseType"), 1)
    return {
        "id": file_id,
        "version_number": display_name,
        "version_type": _RELEASE_TYPES.get(release_type, "release"),
        "files": [
            {
                "primary": True,
                "url": download_url,
                "filename": filename,
                "size": _as_int(file.get("fileLength")),
                "hashes": _file_hashes(file),
            }
        ],
        "dependencies": _required_dependencies(file),
        "game_versions": _file_game_versions(file),
        "loaders": _file_loaders(file),
        "source": "curseforge",
        "source_label": "CurseForge",
        "content_type": str(content_type or "mod"),
        "page_url": page_url,
        "file_date": str(file.get("fileDate") or ""),
        "download_count": file.get("downloadCount") or 0,
    }


def search_mods(
    query: str,
    *,
    loader: str = "",
    game_version: str = "",
    limit: int = 20,
    offset: int = 0,
    content_type: str = "mod",
) -> dict[str, Any]:
    text = str(query or "").strip()
    kind = str(content_type or "mod").strip().lower()
    if kind not in CLASS_IDS:
        kind = "mod"
    page_size = max(1, min(PAGE_SIZE_MAX, int(limit)))
    index = max(0, int(offset))
    loader_type = _loader_type(loader) if kind == "mod" else None

    def search_once(
        search_text: str, page: int, size: int
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "gameId": GAME_ID,
            "classId": CLASS_IDS[kind],
            "sortField": 11 if search_text else 2,
        }
        if search_text:
            params["searchFilter"] = search_text
        else:
            # 空搜索时按总下载量展示热门 Mod；有搜索词时由 sortField=11
            # 交给 CurseForge 内部的相关度排序（不要传 sortOrder）。
            params["sortOrder"] = "desc"
        if game_version:
            params["gameVersion"] = str(game_version).strip()
        if loader_type is not None:
            params["modLoaderType"] = loader_type
        hits, total = _search_pages(params, page, size)
        return {
            "hits": hits,
            "total_hits": total or len(hits),
            "offset": page,
            "limit": size,
        }

    terms = search_zh.expand_query(text, kind=kind)
    if len(terms) > 1:
        # 镜像按请求限速，候选各取一页即可；页大小不超过一段时不拆分。
        fetch_size = min(
            search_zh.MERGE_FETCH_LIMIT, max(page_size, _SEGMENT_HITS)
        )
        pages: list[dict[str, Any]] = []
        error: Exception | None = None
        for term in terms:
            try:
                pages.append(search_once(term, 0, fetch_size))
            except CurseForgeError as exc:  # 单个候选失败不影响其余候选
                error = exc
        if not pages:
            raise error or CurseForgeError("CurseForge 搜索失败")
        merged = search_zh.merge_pages(pages, index, page_size)
        if merged["total_hits"]:
            return merged
        return search_once(text, index, page_size)
    if terms and terms[0] != text:
        data = search_once(terms[0], index, page_size)
        if not data["hits"] and index == 0:
            return search_once(text, index, page_size)
        return data
    return search_once(text, index, page_size)


# 镜像按单个请求限速（约 35 KB/s），把一页拆成几段并发拉取能叠加带宽。
# 每段不超过这个条数，既能摊薄单请求体积，又不会让请求数失控。
_SEGMENT_HITS = 20


def _search_pages(
    base_params: dict[str, Any], index: int, page_size: int
) -> tuple[list[dict[str, Any]], int]:
    """按段并发拉取搜索结果，再按原顺序合并。

    镜像的单连接带宽被限在 35 KB/s 左右，一页 40 条要 2 秒以上；拆成
    两段并发后时间取决于最慢的一段，实测 3.2 秒降到 1.3 秒。
    """
    if page_size <= _SEGMENT_HITS:
        chunks: list[tuple[int, int]] = [(index, page_size)]
    else:
        chunks = []
        remaining = page_size
        start = index
        while remaining > 0:
            take = min(_SEGMENT_HITS, remaining)
            chunks.append((start, take))
            start += take
            remaining -= take

    def load(chunk: tuple[int, int]) -> tuple[list[dict[str, Any]], int]:
        start, size = chunk
        params = dict(base_params, index=start, pageSize=size)
        payload = _request_json("/mods/search", params, cache_ttl=_CACHE_TTL["search"])
        data = _extract_data(payload)
        if not isinstance(data, list):
            raise CurseForgeError("CurseForge 搜索结果格式不正确")
        pagination = payload.get("pagination") if isinstance(payload, dict) else {}
        chunk_total = 0
        if isinstance(pagination, dict):
            chunk_total = _as_int(pagination.get("totalCount"))
        rows = [normalize_hit(item) for item in data if isinstance(item, dict)]
        return rows, chunk_total

    if len(chunks) == 1:
        return load(chunks[0])

    results: dict[int, tuple[list[dict[str, Any]], int]] = {}
    errors: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=min(len(chunks), 4)) as pool:
        futures = {pool.submit(load, chunk): i for i, chunk in enumerate(chunks)}
        for future, position in futures.items():
            try:
                results[position] = future.result()
            except BaseException as exc:  # noqa: BLE001 - 交回调用方统一处理
                errors.append(exc)

    if not results:
        raise errors[0] if errors else CurseForgeError("CurseForge 搜索失败")

    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for position in sorted(results):
        rows, chunk_total = results[position]
        total = total or chunk_total
        for row in rows:
            key = str(row.get("project_id") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            hits.append(row)
    return hits[:page_size], total


def search_server_addons(
    query: str,
    *,
    server_type: str,
    game_version: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """按服务端类型搜索 CurseForge 上的插件或 Mod。"""
    server = str(server_type or "").strip().lower()
    if server in ("paper", "spigot"):
        # Paper / Spigot 都运行 Bukkit 插件，对应 CurseForge 的 Bukkit Plugins。
        return search_mods(
            query,
            game_version=game_version,
            limit=limit,
            offset=offset,
            content_type="plugin",
        )
    if server in ("fabric", "forge", "neoforge"):
        return search_mods(
            query,
            loader=server,
            game_version=game_version,
            limit=limit,
            offset=offset,
            content_type="mod",
        )
    raise CurseForgeError("未知的服务端类型")


def fetch_project(project_id: str) -> dict[str, Any]:
    project_id = str(project_id or "").strip()
    if not project_id:
        raise CurseForgeError("缺少 CurseForge 项目 ID")
    payload = _request_json(
        f"/mods/{urllib.parse.quote(project_id, safe='')}",
        cache_ttl=_CACHE_TTL["detail"],
    )
    data = _extract_data(payload)
    if not isinstance(data, dict) or not data.get("id"):
        raise CurseForgeError("CurseForge 项目详情无法识别")
    return normalize_project(data)


def fetch_file(
    project_id: str, file_id: str, content_type: str = "mod"
) -> dict[str, Any]:
    """读取单个文件的下载地址与校验信息，供整合包导入使用。"""
    project_id = str(project_id or "").strip()
    file_id = str(file_id or "").strip()
    if not project_id or not file_id:
        raise CurseForgeError("缺少 CurseForge 文件 ID")
    payload = _request_json(
        f"/mods/{urllib.parse.quote(project_id, safe='')}/files/"
        f"{urllib.parse.quote(file_id, safe='')}"
    )
    data = _extract_data(payload)
    if not isinstance(data, dict) or not data.get("id"):
        raise CurseForgeError("CurseForge 文件详情无法识别")
    return normalize_file(data, content_type=content_type)


def fetch_projects(project_ids: list[str]) -> dict[str, dict[str, Any]]:
    """批量读取前置项目；单个失败不影响其他项目。"""
    ids = list(
        dict.fromkeys(
            str(item).strip() for item in project_ids if str(item).strip()
        )
    )
    if not ids:
        return {}

    def load(project_id: str) -> dict[str, Any] | None:
        try:
            return fetch_project(project_id)
        except Exception:
            return None

    result: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(ids))) as pool:
        for project in pool.map(load, ids):
            if not project:
                continue
            for key in (project.get("id"), project.get("slug")):
                if key:
                    result[str(key)] = project
    return result


def fetch_mod_versions(
    project_id: str,
    loader: str = "",
    game_version: str = "",
    content_type: str = "mod",
) -> list[dict[str, Any]]:
    project_id = str(project_id or "").strip()
    kind = str(content_type or "mod").strip().lower()
    if kind not in CLASS_IDS:
        kind = "mod"
    if not project_id:
        raise CurseForgeError("缺少 CurseForge 项目 ID")
    params: dict[str, Any] = {"index": 0, "pageSize": PAGE_SIZE_MAX}
    if game_version:
        params["gameVersion"] = str(game_version).strip()
    loader_type = _loader_type(loader) if kind == "mod" else None
    if loader_type is not None:
        params["modLoaderType"] = loader_type
    payload = _request_json(
        f"/mods/{urllib.parse.quote(project_id, safe='')}/files",
        params,
        cache_ttl=_CACHE_TTL["detail"],
    )
    data = _extract_data(payload)
    if not isinstance(data, list):
        raise CurseForgeError("CurseForge 文件列表格式不正确")

    key = _loader_key(loader)
    versions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for file in data:
        if not isinstance(file, dict) or file.get("isAvailable") is False:
            continue
        file_id = str(file.get("id") or "")
        if not file_id or file_id in seen:
            continue
        version = normalize_file(file, content_type=kind)
        if not version["files"][0]["filename"]:
            continue
        if game_version and game_version not in version["game_versions"]:
            continue
        if kind == "mod" and key and key not in version["loaders"]:
            continue
        seen.add(file_id)
        versions.append(version)
    return versions


def fetch_server_addon_versions(
    project_id: str,
    server_type: str,
    game_version: str = "",
) -> list[dict[str, Any]]:
    """按服务端类型读取可安装的文件列表。"""
    server = str(server_type or "").strip().lower()
    if server in ("paper", "spigot"):
        # 插件没有加载器字段，只按游戏版本筛选。
        return fetch_mod_versions(
            project_id, "", game_version, content_type="plugin"
        )
    if server in ("fabric", "forge", "neoforge"):
        return fetch_mod_versions(
            project_id, server, game_version, content_type="mod"
        )
    raise CurseForgeError("未知的服务端类型")


def candidate_download_urls(url: str) -> list[str]:
    """为 CurseForge CDN 地址生成回退地址。

    CurseForge 的文件实际存放在 S3/CloudFront 的 mediafilez / media 域名，
    edge.forgecdn.net 只是 302 跳转；MCIM 的文件地址同样只做跳转（实测
    Location 仍指向 CurseForge 原站），放在第一位只会多一次往返。这里
    直接按实测吞吐排序：mediafilez 最快，其次 media，最后原地址兜底。
    """
    url = str(url or "").strip()
    if not url:
        return []
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    candidates: list[str] = []
    known_host = host.endswith("forgecdn.net") or host == MCIM_CDN_HOST
    if known_host and parts.path.startswith("/files/"):
        for cdn_host in FORGE_CDN_HOSTS:
            if cdn_host != host:
                candidates.append(
                    urllib.parse.urlunsplit(
                        ("https", cdn_host, parts.path, parts.query, "")
                    )
                )
    candidates.append(url)
    result: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in result:
            result.append(candidate)
    return result


# ---------------------------------------------------------------------------
# 按 SHA-1 跨平台找文件
#
# Modrinth 的 cdn.modrinth.com 在国内经常只有 20-40 KB/s，而同一个文件
# 如果作者也发布在 CurseForge，CurseForge 的 mediafilez CDN 单流约
# 140 KB/s，分段可以到 1 MB/s 以上。两个平台的文件 SHA-1 完全一致，
# 因此可以按哈希精确匹配后改走 CurseForge，不改变文件内容。
# ---------------------------------------------------------------------------

_SHA1_LOOKUP_PATH = APP_DIR / "cache" / "curseforge_sha1.json"
_SHA1_LOOKUP_TTL_OK = 30 * 24 * 3600
_SHA1_LOOKUP_TTL_MISS = 7 * 24 * 3600
_SHA1_LOOKUP_MAX = 600
_SHA1_LOOKUP_MISSING = object()
_sha1_lookup_lock = threading.Lock()
_sha1_lookup_mem: dict[str, tuple[float, dict[str, Any] | None]] = {}
_sha1_lookup_loaded = False
_sha1_lookup_semaphore = threading.BoundedSemaphore(4)


def _sha1_lookup_load() -> None:
    global _sha1_lookup_loaded
    with _sha1_lookup_lock:
        if _sha1_lookup_loaded:
            return
        _sha1_lookup_loaded = True
        try:
            payload = json.loads(_SHA1_LOOKUP_PATH.read_text(encoding="utf-8"))
        except Exception:
            return
        entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(entries, dict):
            return
        for key, value in entries.items():
            if not isinstance(value, dict):
                continue
            try:
                stamp = float(value.get("at") or 0.0)
            except (TypeError, ValueError):
                continue
            if value.get("miss"):
                _sha1_lookup_mem[str(key).lower()] = (stamp, None)
            elif value.get("url"):
                _sha1_lookup_mem[str(key).lower()] = (
                    stamp,
                    {
                        "url": str(value.get("url") or ""),
                        "urls": [
                            str(item)
                            for item in value.get("urls") or []
                            if str(item or "").strip()
                        ],
                        "filename": str(value.get("filename") or ""),
                        "size": _as_int(value.get("size")),
                        "project_id": str(value.get("project_id") or ""),
                        "file_id": str(value.get("file_id") or ""),
                    },
                )


def _sha1_lookup_save() -> None:
    entries: dict[str, dict[str, Any]] = {}
    for key, (stamp, value) in _sha1_lookup_mem.items():
        if value is None:
            entries[key] = {"at": stamp, "miss": True}
        else:
            entries[key] = {
                "at": stamp,
                "url": value.get("url") or "",
                "urls": list(value.get("urls") or []),
                "filename": value.get("filename") or "",
                "size": value.get("size") or 0,
                "project_id": value.get("project_id") or "",
                "file_id": value.get("file_id") or "",
            }
    try:
        _SHA1_LOOKUP_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = _SHA1_LOOKUP_PATH.with_name(_SHA1_LOOKUP_PATH.name + ".tmp")
        temp.write_text(
            json.dumps({"version": 1, "entries": entries}, ensure_ascii=False),
            encoding="utf-8",
        )
        temp.replace(_SHA1_LOOKUP_PATH)
    except Exception:
        pass


def _sha1_lookup_get(sha1: str) -> Any:
    _sha1_lookup_load()
    now = time.time()
    with _sha1_lookup_lock:
        item = _sha1_lookup_mem.get(sha1)
        if item is None:
            return _SHA1_LOOKUP_MISSING
        stamp, value = item
        ttl = _SHA1_LOOKUP_TTL_MISS if value is None else _SHA1_LOOKUP_TTL_OK
        if now - stamp <= ttl:
            return value
        _sha1_lookup_mem.pop(sha1, None)
    return _SHA1_LOOKUP_MISSING


def _sha1_lookup_put(sha1: str, value: dict[str, Any] | None) -> None:
    now = time.time()
    with _sha1_lookup_lock:
        _sha1_lookup_mem[sha1] = (now, value)
        if len(_sha1_lookup_mem) > _SHA1_LOOKUP_MAX:
            oldest = sorted(
                _sha1_lookup_mem.items(), key=lambda item: item[1][0]
            )
            for key, _ in oldest[: max(1, len(oldest) // 4)]:
                _sha1_lookup_mem.pop(key, None)
        _sha1_lookup_save()


def _norm_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _search_projects(
    slug: str, title: str, class_id: int
) -> list[dict[str, Any]]:
    projects: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(items: Any, *, require_slug: str = "", require_title: str = "") -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            project_id = str(item.get("id"))
            if project_id in seen:
                continue
            if require_slug and str(item.get("slug") or "").lower() != require_slug:
                continue
            name = _norm_name(item.get("name"))
            if require_title and name != require_title and require_title not in name:
                continue
            seen.add(project_id)
            projects.append(item)

    if slug:
        try:
            payload = _request_json(
                "/mods/search",
                {
                    "gameId": GAME_ID,
                    "classId": class_id,
                    "slug": slug,
                    "index": 0,
                    "pageSize": 5,
                },
                cache_ttl=_CACHE_TTL["detail"],
            )
            add(_extract_data(payload), require_slug=slug.lower())
        except Exception:
            pass
    if not projects and title:
        wanted = _norm_name(title)
        if wanted:
            try:
                payload = _request_json(
                    "/mods/search",
                    {
                        "gameId": GAME_ID,
                        "classId": class_id,
                        "searchFilter": title,
                        "index": 0,
                        "pageSize": 10,
                    },
                    cache_ttl=_CACHE_TTL["detail"],
                )
                add(_extract_data(payload), require_title=wanted)
            except Exception:
                pass
    return projects[:3]


def _iter_project_files(
    project_id: str,
    game_version: str,
    loader: str,
    class_id: int,
):
    """先按游戏版本/加载器筛，找不到再退回全量文件列表。"""
    loader_type = _loader_type(loader) if class_id == CLASS_ID_MODS else None
    variants: list[tuple[str, int | None]] = []
    if game_version or loader_type:
        variants.append((game_version, loader_type))
    variants.append(("", None))
    for version_filter, loader_filter in variants:
        for page in range(4):
            params: dict[str, Any] = {
                "index": page * PAGE_SIZE_MAX,
                "pageSize": PAGE_SIZE_MAX,
            }
            if version_filter:
                params["gameVersion"] = version_filter
            if loader_filter is not None:
                params["modLoaderType"] = loader_filter
            try:
                payload = _request_json(
                    f"/mods/{urllib.parse.quote(project_id, safe='')}/files",
                    params,
                    cache_ttl=_CACHE_TTL["detail"],
                )
                data = _extract_data(payload)
            except Exception:
                break
            if not isinstance(data, list):
                break
            for file in data:
                if isinstance(file, dict):
                    yield file
            if len(data) < PAGE_SIZE_MAX:
                break


def _find_file_by_sha1_uncached(
    sha1: str,
    *,
    slug: str,
    title: str,
    game_version: str,
    loader: str,
    content_type: str,
) -> dict[str, Any] | None:
    class_id = _class_id(content_type)
    projects = _search_projects(slug, title, class_id)
    if not projects:
        return None
    for project in projects:
        project_id = str(project.get("id"))
        for file in _iter_project_files(
            project_id, game_version, loader, class_id
        ):
            hashes = _file_hashes(file)
            if str(hashes.get("sha1") or "").lower() != sha1:
                continue
            # 作者关闭第三方分发时 downloadUrl 为空，不能自己拼 CDN 地址绕过。
            if not str(file.get("downloadUrl") or "").strip():
                return None
            urls = candidate_download_urls(str(file.get("downloadUrl") or ""))
            if not urls:
                return None
            return {
                "url": urls[0],
                "urls": urls,
                "filename": Path(
                    str(file.get("fileName") or "").replace("\\", "/")
                ).name,
                "size": _as_int(file.get("fileLength") or file.get("size")),
                "project_id": project_id,
                "file_id": str(file.get("id") or ""),
            }
    return None


def find_file_by_sha1(
    sha1: str,
    *,
    slug: str = "",
    title: str = "",
    game_version: str = "",
    loader: str = "",
    content_type: str = "mod",
) -> dict[str, Any] | None:
    """在 CurseForge 按 SHA-1 精确查找同一个文件。

    返回 ``url/urls/filename/size``；没找到或作者禁止第三方分发时返回
    ``None``。结果带 30 天磁盘缓存，命中时不再发起网络请求。
    """
    digest = str(sha1 or "").strip().lower()
    if not digest:
        return None
    cached = _sha1_lookup_get(digest)
    if cached is not _SHA1_LOOKUP_MISSING:
        return cached
    with _sha1_lookup_semaphore:
        cached = _sha1_lookup_get(digest)
        if cached is not _SHA1_LOOKUP_MISSING:
            return cached
        try:
            result = _find_file_by_sha1_uncached(
                digest,
                slug=str(slug or "").strip(),
                title=str(title or "").strip(),
                game_version=str(game_version or "").strip(),
                loader=str(loader or "").strip(),
                content_type=content_type,
            )
        except Exception:
            result = None
        _sha1_lookup_put(digest, result)
        return result


def _primary_file(version: dict[str, Any]) -> dict[str, Any] | None:
    files = [f for f in version.get("files") or [] if isinstance(f, dict)]
    for item in files:
        if item.get("primary") and item.get("url"):
            return item
    for item in files:
        if item.get("url"):
            return item
    for item in files:
        if item.get("filename"):
            return item
    return None


def download_mod_file(
    version: dict[str, Any],
    mods_dir: Path,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 8,
) -> Path:
    progress = progress_cb or (lambda p, m: None)
    file = _primary_file(version)
    if not file:
        raise CurseForgeError("这个版本没有可下载的文件")
    filename = Path(str(file.get("filename") or "")).name
    if not filename:
        raise CurseForgeError("这个版本的文件名无效")
    url = str(file.get("url") or "")
    if not url:
        raise CurseForgeError(
            "作者未开放第三方下载，请点击 CurseForge 链接手动下载"
        )

    mods_dir = Path(mods_dir)
    mods_dir.mkdir(parents=True, exist_ok=True)
    dest = mods_dir / filename
    hashes = file.get("hashes") or {}
    sha1 = str(hashes.get("sha1") or "")
    size = _as_int(file.get("size"))

    if dest.exists():
        try:
            same_size = not size or dest.stat().st_size == size
        except OSError:
            same_size = False
        # 同名同大小不代表同一个文件，有 SHA-1 时必须校验后再跳过。
        if same_size and (
            not sha1 or _sha1_file(dest).lower() == sha1.lower()
        ):
            progress(100, f"{filename} 已存在")
            return dest

    progress(1, f"正在下载 {filename}")
    candidates = candidate_download_urls(url)

    def on_bytes(done: int, total: int) -> None:
        if total:
            percent = max(1, min(99, int(done * 100 / total)))
            progress(
                percent,
                f"{filename} · {done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB",
            )
        else:
            progress(50, f"正在下载 {filename}")

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            download_to_file(
                candidate,
                dest,
                sha1=sha1,
                size=size,
                cancel_event=cancel_event,
                progress_cb=on_bytes,
                connections=min(8, max(2, int(threads))),
            )
            last_error = None
            break
        except DownloadCancelled:
            raise
        except Exception as exc:
            last_error = exc
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled() from exc
    if last_error is not None:
        raise CurseForgeError(f"下载失败：{last_error}") from last_error
    progress(100, "下载完成")
    return dest
