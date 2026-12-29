from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from . import content_cache, disk_tune, hash_cache
from .config import APP_NAME, APP_VERSION
from .installer import Installer
from .paths import version_game_dir
from .stage_timing import StageTimer
from .versions import (
    active_library_artifacts,
    active_natives,
    asset_index_path,
    assets_dir,
    client_jar_path,
    find_version_json,
    installation_ready,
    libraries_dir,
    natives_dir,
    read_asset_index,
    resolve_version,
    version_json_path,
)
from .zip_extract import (
    DEFAULT_EXTRACT_THREADS,
    ExtractJob,
    ZipExtractCancelled,
    ZipExtractError,
    extract_zip_entries,
)

PACK_FORMAT = "dklpack"
PACK_FORMAT_VERSION = 2
PACK_EXTENSION = ".dklpack"
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_TOTAL_FILES = 100_000
MAX_TOTAL_BYTES = 64 * 1024**3

OFFLINE_LIGHT = "light"
OFFLINE_FULL = "full"
RUNTIME_PREFIX = "runtime/"
RUNTIME_ROOTS = ("versions", "libraries", "assets")

CONTENT_LABELS = {
    "mods": "Mod",
    "config": "配置",
    "defaultconfigs": "默认配置",
    "resourcepacks": "资源包",
    "shaderpacks": "光影包",
    "saves": "存档",
}
CONTENT_DIRS = tuple(CONTENT_LABELS)
ALWAYS_INCLUDED = ("mods",)
DEFAULT_OPTIONS = {
    "config": True,
    "defaultconfigs": True,
    "resourcepacks": False,
    "shaderpacks": False,
    "saves": False,
}
_SKIP_SUFFIXES = (".part", ".tmp", ".download")
_SKIP_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}
_STORE_SUFFIXES = {
    ".jar",
    ".zip",
    ".png",
    ".jpg",
    ".jpeg",
    ".ogg",
    ".wav",
    ".mp3",
    ".7z",
}

ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str], None]


class PackError(Exception):
    pass


RUNTIME_LABELS = {
    "client_jar": "客户端 jar",
    "version_json": "继承版本 JSON",
    "library": "依赖库",
    "native": "原生库",
    "asset_index": "资源索引",
    "asset_object": "资源文件",
    "log_config": "日志配置",
}


@dataclass
class RuntimeCheck:
    """完整离线包需要的版本文件清单与缺失结果。"""

    present: list[tuple[Path, str]] = field(default_factory=list)
    missing: list[tuple[str, str]] = field(default_factory=list)
    total: int = 0

    @property
    def complete(self) -> bool:
        return not self.missing

    def missing_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for category, _relative in self.missing:
            counts[category] = counts.get(category, 0) + 1
        return counts

    def summary(self) -> str:
        if self.complete:
            return f"完整离线所需 {self.total} 个文件齐全"
        counts = self.missing_counts()
        parts = [
            f"{RUNTIME_LABELS.get(key, key)} {counts[key]} 个"
            for key in RUNTIME_LABELS
            if key in counts
        ]
        return f"缺少 {len(self.missing)} 个文件：" + "、".join(parts)

    def detail_lines(self, limit: int = 10) -> list[str]:
        lines = [
            f"{RUNTIME_LABELS.get(category, category)}：{relative}"
            for category, relative in self.missing[: max(0, int(limit))]
        ]
        if len(self.missing) > limit:
            lines.append(f"……另有 {len(self.missing) - limit} 个文件未列出")
        return lines


class PackIncompleteError(PackError):
    """完整离线包缺少运行文件，不能标记为完整包。"""

    def __init__(self, report: RuntimeCheck) -> None:
        self.report = report
        super().__init__(
            "完整离线检查未通过，"
            + report.summary()
            + "。请先补齐文件，或改用轻量包。"
        )


@dataclass
class PackOptions:
    config: bool = DEFAULT_OPTIONS["config"]
    defaultconfigs: bool = DEFAULT_OPTIONS["defaultconfigs"]
    resourcepacks: bool = DEFAULT_OPTIONS["resourcepacks"]
    shaderpacks: bool = DEFAULT_OPTIONS["shaderpacks"]
    saves: bool = DEFAULT_OPTIONS["saves"]
    # light：只带整合包内容，导入时联网补齐原版依赖；
    # full：额外带客户端 jar、依赖库、资源与日志配置，导入无需联网。
    offline: str = OFFLINE_LIGHT

    def enabled_dirs(self) -> list[str]:
        dirs = list(ALWAYS_INCLUDED)
        for key in ("config", "defaultconfigs", "resourcepacks", "shaderpacks", "saves"):
            if bool(getattr(self, key)):
                dirs.append(key)
        return dirs

    def offline_mode(self) -> str:
        return OFFLINE_FULL if str(self.offline) == OFFLINE_FULL else OFFLINE_LIGHT


@dataclass
class PackInfo:
    path: Path
    manifest: dict[str, Any]
    version_json: dict[str, Any]
    counts: dict[str, int]
    total_files: int
    total_bytes: int
    archive_bytes: int
    files: list[dict[str, Any]] = field(default_factory=list)
    files_sha256: str = ""
    runtime_files: int = 0
    runtime_bytes: int = 0
    base: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return str(self.manifest.get("name") or self.version_id or "DKL 整合包")

    @property
    def format_version(self) -> int:
        try:
            return int(self.manifest.get("format_version") or 1)
        except (TypeError, ValueError):
            return 1

    @property
    def offline_mode(self) -> str:
        raw = str(self.manifest.get("offline") or "")
        if raw in (OFFLINE_LIGHT, OFFLINE_FULL):
            return raw
        return OFFLINE_FULL if self.runtime_files else OFFLINE_LIGHT

    @property
    def is_full_offline(self) -> bool:
        return self.offline_mode == OFFLINE_FULL

    @property
    def requires_base(self) -> bool:
        return bool(self.base)

    @property
    def base_name(self) -> str:
        return str(self.base.get("name") or "")

    @property
    def version_id(self) -> str:
        return str(self.manifest.get("version_id") or "")

    @property
    def minecraft_version(self) -> str:
        return str(self.manifest.get("minecraft_version") or "")

    @property
    def loader(self) -> str:
        return str(self.manifest.get("loader") or "")

    @property
    def loader_version(self) -> str:
        return str(self.manifest.get("loader_version") or "")

    @property
    def description(self) -> str:
        return str(self.manifest.get("description") or "")

    @property
    def created_at(self) -> str:
        return str(self.manifest.get("created_at") or "")

    @property
    def created_with(self) -> str:
        return str(self.manifest.get("created_with") or "")



@dataclass
class PackImportResult:
    version_id: str
    imported_files: int
    skipped_files: int
    imported_bytes: int
    runtime_files: int = 0
    cache_files: int = 0


def human_size(value: int) -> str:
    size = float(max(0, int(value)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def loader_stage_percent(percent: int) -> int:
    """加载器安装阶段占整合包总进度的 3%–45%。"""
    return 3 + int(max(0, min(100, int(percent))) * 0.42)


def normalize_version_id(value: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in (".", ".."):
        text = "DKL-Pack"
    return text[:64].rstrip(" .") or "DKL-Pack"


def unique_version_id(game_dir: Path | str, base: str) -> str:
    versions = Path(game_dir) / "versions"
    candidate = normalize_version_id(base)
    if not (versions / candidate).exists() and not version_json_path(
        Path(game_dir), candidate
    ).exists():
        return candidate
    index = 2
    while True:
        suffix = f"-{index}"
        trimmed = candidate[: 64 - len(suffix)].rstrip(" .") or "DKL-Pack"
        value = trimmed + suffix
        if not (versions / value).exists() and not version_json_path(
            Path(game_dir), value
        ).exists():
            return value
        index += 1
        if index > 9999:
            raise PackError("无法生成不重复的版本名称")


def _loader_version(version_id: str, loader: str) -> str:
    text = str(version_id)
    lowered = text.lower()
    if loader == "NeoForge":
        for marker in ("-neoforge-", "-forge-"):
            if marker in lowered:
                return text[lowered.index(marker) + len(marker):]
    if loader == "Forge" and "-forge-" in lowered:
        return text[lowered.index("-forge-") + len("-forge-"):]
    if loader in ("Fabric", "Quilt"):
        match = re.search(r"(?:fabric|quilt)-loader-([^/]+)", text, re.I)
        if match:
            value = match.group(1)
            return re.sub(r"-\d+\.\d+(?:\.\d+)?$", "", value) or value
    return ""


def _hash_file(path: Path) -> tuple[str, str, int]:
    """返回 (sha1, sha256, size)，一次读取同时算两种摘要。"""
    sha1 = hashlib.sha1()
    sha256 = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
    return sha1.hexdigest(), sha256.hexdigest(), size


def _hash_cached(path: Path) -> tuple[str, str, int]:
    """优先复用大小与修改时间未变的哈希结果。"""
    cached = hash_cache.lookup(path)
    if cached is not None:
        return cached
    sha1, sha256, size = _hash_file(path)
    hash_cache.remember(path, sha1, sha256, size=size)
    return sha1, sha256, size


def _runtime_path_allowed(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return bool(parts) and len(parts) >= 2 and parts[0] in RUNTIME_ROOTS


def runtime_specs(
    game_dir: Path, resolved: Any
) -> list[tuple[str, Path, str, int]]:
    """列出完整离线模式需要的全部文件，不检查是否存在。

    每项附带元数据里的大小（未知为 0），用于识别存在但被截断的文件。
    """
    game_dir = Path(game_dir)
    specs: list[tuple[str, Path, str, int]] = []
    seen: set[str] = set()

    def add(
        category: str,
        path: Path,
        relative: str = "",
        expected_size: int = 0,
    ) -> None:
        path = Path(path)
        try:
            rel = (
                relative or path.relative_to(game_dir).as_posix()
            ).replace("\\", "/")
        except (OSError, ValueError):
            rel = str(path).replace("\\", "/")
        if rel in seen:
            return
        seen.add(rel)
        try:
            expected = max(0, int(expected_size or 0))
        except (TypeError, ValueError):
            expected = 0
        specs.append((category, path, rel, expected))

    for vid in resolved.chain:
        if vid == resolved.id:
            # 顶层版本 JSON 会以 version/version.json 写入包里，
            # 导入时按新版本名重写。
            continue
        path = find_version_json(game_dir, vid)
        add(
            "version_json",
            path or version_json_path(game_dir, vid),
            f"versions/{vid}/{vid}.json",
        )

    client_size = int((resolved.client_download or {}).get("size") or 0)
    add("client_jar", client_jar_path(game_dir, resolved), expected_size=client_size)
    for artifact in active_library_artifacts(resolved):
        add(
            "library",
            libraries_dir(game_dir) / artifact.path,
            expected_size=artifact.size,
        )
    for native in active_natives(resolved):
        add(
            "native",
            libraries_dir(game_dir) / native.artifact.path,
            expected_size=native.artifact.size,
        )

    index_path = asset_index_path(game_dir, resolved)
    add(
        "asset_index",
        index_path,
        expected_size=resolved.asset_index_size,
    )
    objects, _index_error = read_asset_index(index_path)
    objects_root = assets_dir(game_dir) / "objects"
    for obj in objects.values():
        digest = str(obj.get("hash") or "")
        if digest:
            add(
                "asset_object",
                objects_root / digest[:2] / digest,
                expected_size=int(obj.get("size") or 0),
            )

    log_file = ((resolved.logging or {}).get("client") or {}).get("file") or {}
    log_id = str(log_file.get("id") or "")
    if log_id:
        add(
            "log_config",
            assets_dir(game_dir) / "log_configs" / log_id,
            expected_size=int(log_file.get("size") or 0),
        )

    # 已经解压出来的 native 目录不是导入必需文件，但导出时顺手带上，
    # 这里不参与完整性判定。
    return specs


def check_runtime_files(
    game_dir: Path, resolved: Any | None = None, version_id: str = ""
) -> RuntimeCheck:
    """检查完整离线包所需的文件，返回缺失类别与数量。"""
    if resolved is None:
        if not version_id:
            raise PackError("检查完整离线包需要版本号")
        resolved = resolve_version(Path(game_dir), version_id)
    specs = runtime_specs(Path(game_dir), resolved)

    def ready(spec: tuple[str, Path, str, int]) -> bool:
        _category, path, _relative, expected = spec
        try:
            if not path.is_file():
                return False
            if expected > 0 and path.stat().st_size != expected:
                return False
        except OSError:
            return False
        return True

    flags: list[bool] = []
    if len(specs) >= 512:
        workers = min(8, max(2, len(specs) // 512))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            flags = list(pool.map(ready, specs))
    else:
        flags = [ready(spec) for spec in specs]
    report = RuntimeCheck(total=len(specs))
    index_present = False
    for spec, exists in zip(specs, flags):
        category, path, relative, _expected = spec
        if exists:
            report.present.append((path, relative))
            if category == "asset_index":
                index_present = True
        else:
            report.missing.append((category, relative))
    index_path = asset_index_path(Path(game_dir), resolved)
    if index_present:
        _objects, index_error = read_asset_index(index_path)
        if index_error:
            # 索引文件在但内容不可用，等同于缺索引；否则坏索引会被
            # 当成“零个资源对象”，完整离线包带着坏索引出门。
            try:
                relative = index_path.relative_to(game_dir).as_posix()
            except ValueError:
                relative = str(index_path)
            report.missing.append(
                ("asset_index", f"{relative}（{index_error}）")
            )
    report.present.extend(_extra_natives(game_dir, resolved))
    return report


def _extra_natives(
    game_dir: Path, resolved: Any
) -> list[tuple[Path, str]]:
    """已解压的 native 文件；有就打包，但没有也不影响完整离线。"""
    files: list[tuple[Path, str]] = []
    root = natives_dir(Path(game_dir), resolved)
    if not root.is_dir():
        return files
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            path = Path(dirpath) / filename
            try:
                relative = path.relative_to(game_dir).as_posix()
            except ValueError:
                continue
            files.append((path, relative))
    return files


def _collect_runtime_files(
    game_dir: Path, resolved: Any
) -> list[tuple[Path, str]]:
    """完整离线模式实际要打包的版本文件。"""
    return check_runtime_files(game_dir, resolved).present


def _read_files_index(
    zf: zipfile.ZipFile, manifest: dict[str, Any]
) -> tuple[list[dict[str, Any]], str]:
    name = str(manifest.get("files_index") or "files.json")
    if _safe_archive_name(name) != "files.json":
        raise PackError("整合包文件索引名称不合法")
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise PackError("整合包缺少文件索引 files.json") from exc
    if info.file_size > MAX_INDEX_BYTES:
        raise PackError("整合包文件索引过大，已拒绝读取")
    if info.flag_bits & 0x1:
        raise PackError("整合包中的文件被加密，无法读取")
    try:
        raw = zf.read(info)
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:
        raise PackError(f"读取文件索引失败：{exc}") from exc
    if isinstance(data, dict):
        records = data.get("files")
    else:
        records = data
    if not isinstance(records, list):
        raise PackError("整合包文件索引格式不正确")
    if len(records) > MAX_TOTAL_FILES:
        raise PackError("整合包内文件数量过多，已拒绝读取")

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in records:
        if not isinstance(item, dict):
            raise PackError("整合包文件索引里有无效记录")
        path = _safe_archive_name(str(item.get("path") or ""))
        archive = _safe_archive_name(str(item.get("archive") or path))
        if path in seen:
            raise PackError(f"整合包文件索引里有重复文件：{path}")
        seen.add(path)
        runtime = bool(item.get("runtime"))
        if runtime:
            if not _runtime_path_allowed(path):
                raise PackError(f"整合包里有越界的版本文件：{path}")
            expected = RUNTIME_PREFIX + path
        else:
            if not _allowed_content_name(path):
                raise PackError(f"整合包里有不支持的目录：{path}")
            expected = path
        if archive != expected:
            raise PackError(f"整合包文件位置不正确：{path}")
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size < 0:
            size = 0
        sha256 = str(item.get("sha256") or "").lower()
        sha1 = str(item.get("sha1") or "").lower()
        carry = bool(item.get("carry"))
        result.append(
            {
                "path": path,
                "archive": archive,
                "runtime": runtime,
                "size": size,
                "sha1": sha1 if len(sha1) == 40 else "",
                "sha256": sha256 if len(sha256) == 64 else "",
                "carry": carry,
            }
        )
    return result, hashlib.sha256(raw).hexdigest()


def _files_bytes(records: list[dict[str, Any]]) -> bytes:
    payload = {
        "format": PACK_FORMAT,
        "format_version": PACK_FORMAT_VERSION,
        "files": records,
    }
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def _remap_runtime_path(path: str, source_id: str, version_id: str) -> str:
    if not source_id or source_id == version_id:
        return path
    prefix = f"versions/{source_id}/"
    if not path.startswith(prefix):
        return path
    rest = path[len(prefix) :]
    if rest == f"{source_id}.jar":
        return f"versions/{version_id}/{version_id}.jar"
    if rest.startswith("natives/"):
        return f"versions/{version_id}/{rest}"
    return path


def _skip_name(name: str) -> bool:
    lowered = name.lower()
    return (
        lowered in _SKIP_NAMES
        or lowered.endswith(_SKIP_SUFFIXES)
        or lowered.startswith("~")
    )


def _iter_tree(root: Path, relative: str) -> list[tuple[Path, str]]:
    base = root / relative
    if not base.is_dir():
        return []
    files: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            name for name in dirnames if not (Path(dirpath) / name).is_symlink()
        )
        for filename in sorted(filenames):
            if _skip_name(filename):
                continue
            path = Path(dirpath) / filename
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                resolved = path.resolve()
                resolved.relative_to(base.resolve())
            except (OSError, ValueError):
                continue
            files.append((path, path.relative_to(root).as_posix()))
    return files


def _read_json_member(zf: zipfile.ZipFile, name: str, label: str) -> dict[str, Any]:
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise PackError(f"整合包缺少 {label}") from exc
    if info.file_size > MAX_MANIFEST_BYTES:
        raise PackError(f"{label} 过大，已拒绝读取")
    if info.flag_bits & 0x1:
        raise PackError("整合包中的文件被加密，无法读取")
    try:
        raw = zf.read(info)
    except Exception as exc:
        raise PackError(f"读取 {label} 失败：{exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception as exc:
        raise PackError(f"{label} 不是有效的 JSON") from exc
    if not isinstance(data, dict):
        raise PackError(f"{label} 格式不正确")
    return data


def _safe_archive_name(name: str) -> str:
    value = str(name or "").replace("\\", "/")
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise PackError(f"整合包内包含非法路径：{name}")
    parts = PurePosixPath(value).parts
    if any(part in ("", ".", "..") for part in parts):
        raise PackError(f"整合包内包含越界路径：{name}")
    return "/".join(parts)


def _allowed_content_name(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return bool(parts) and parts[0] in CONTENT_DIRS and len(parts) >= 2


def _validate_archive(zf: zipfile.ZipFile) -> dict[str, Any]:
    if zf.infolist() and len(zf.infolist()) > MAX_TOTAL_FILES + 16:
        raise PackError("整合包内文件数量过多，已拒绝读取")
    seen: set[str] = set()
    total = 0
    runtime = 0
    counts = {name: 0 for name in CONTENT_DIRS}
    for info in zf.infolist():
        name = _safe_archive_name(info.filename)
        if name in seen:
            raise PackError(f"整合包内存在重复文件：{name}")
        seen.add(name)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise PackError(f"整合包内不允许符号链接：{name}")
        if info.is_dir():
            continue
        if info.flag_bits & 0x1:
            raise PackError("整合包中的文件被加密，无法导入")
        total += max(0, int(info.file_size))
        if total > MAX_TOTAL_BYTES:
            raise PackError("整合包解压后体积超过 64 GB，已拒绝导入")
        if _allowed_content_name(name):
            counts[name.split("/", 1)[0]] += 1
        elif name.startswith(RUNTIME_PREFIX):
            runtime += 1
    if "manifest.json" not in seen:
        raise PackError("这不是 DKL 整合包：缺少 manifest.json")
    if "version/version.json" not in seen:
        raise PackError("整合包缺少版本信息 version/version.json")
    return {"counts": counts, "total": total, "runtime": runtime}


def inspect_pack(path: Path | str) -> PackInfo:
    pack_path = Path(path)
    if not pack_path.is_file():
        raise PackError("整合包文件不存在")
    try:
        with zipfile.ZipFile(pack_path) as zf:
            validation = _validate_archive(zf)
            manifest = _read_json_member(zf, "manifest.json", "manifest.json")
            version_json = _read_json_member(
                zf, "version/version.json", "version/version.json"
            )
    except PackError:
        raise
    except zipfile.BadZipFile as exc:
        raise PackError("文件不是有效的 DKL 整合包（ZIP 结构损坏）") from exc
    except OSError as exc:
        raise PackError(f"无法打开整合包：{exc}") from exc

    if str(manifest.get("format") or "") != PACK_FORMAT:
        raise PackError(
            "这不是 Darkitten Launcher 整合包。请选择由 DKL 导出的 .dklpack 文件。"
        )
    try:
        format_version = int(manifest.get("format_version") or 0)
    except Exception:
        format_version = 0
    if format_version <= 0 or format_version > PACK_FORMAT_VERSION:
        raise PackError(
            f"整合包格式版本 {format_version or '未知'} 不受支持，请更新启动器。"
        )

    version_id = str(manifest.get("version_id") or "").strip()
    if not version_id:
        raise PackError("整合包没有记录原版本名称")
    if "id" not in version_json:
        version_json["id"] = version_id

    files: list[dict[str, Any]] = []
    files_sha256 = ""
    runtime_files = 0
    runtime_bytes = 0
    if format_version >= 2:
        try:
            with zipfile.ZipFile(pack_path) as zf:
                files, files_sha256 = _read_files_index(zf, manifest)
        except PackError:
            raise
        except Exception as exc:
            raise PackError(f"读取整合包文件索引失败：{exc}") from exc
        expected_digest = str(manifest.get("files_sha256") or "").lower()
        if expected_digest and expected_digest != files_sha256:
            raise PackError("整合包文件索引校验失败，文件可能已损坏")
        for record in files:
            if record["runtime"]:
                runtime_files += 1
                runtime_bytes += int(record["size"] or 0)

    base = manifest.get("base") if isinstance(manifest.get("base"), dict) else {}
    total_files = int(manifest.get("total_files") or 0) or (
        sum(validation["counts"].values()) + 1
    )
    total_bytes = int(manifest.get("total_bytes") or 0) or validation["total"]
    if files:
        total_files = max(total_files, len(files) + 2)
        total_bytes = max(total_bytes, sum(int(item["size"] or 0) for item in files))
    return PackInfo(
        path=pack_path,
        manifest=manifest,
        version_json=version_json,
        counts=validation["counts"],
        total_files=total_files,
        total_bytes=total_bytes,
        archive_bytes=pack_path.stat().st_size,
        files=files,
        files_sha256=files_sha256,
        runtime_files=runtime_files,
        runtime_bytes=runtime_bytes,
        base=dict(base),
    )


def export_pack(
    game_dir: Path | str,
    version_id: str,
    output_path: Path | str,
    *,
    name: str = "",
    description: str = "",
    options: PackOptions | None = None,
    isolated: bool = True,
    base_pack: Path | str | None = None,
    progress_cb: ProgressCallback | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    game_dir = Path(game_dir)
    output_path = Path(output_path)
    if output_path.suffix.lower() != PACK_EXTENSION:
        output_path = output_path.with_suffix(PACK_EXTENSION)
    progress = progress_cb or (lambda _p, _m: None)
    log = log_cb or (lambda _m: None)
    cancel = cancel_event or threading.Event()
    options = options or PackOptions()
    offline = options.offline_mode()
    timer = StageTimer(log, "DKL 整合包导出")

    json_path = version_json_path(game_dir, version_id)
    if not json_path.is_file():
        raise PackError(f"找不到版本 {version_id} 的 JSON 文件")
    try:
        version_json = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise PackError(f"版本 JSON 无法读取：{exc}") from exc
    if not isinstance(version_json, dict):
        raise PackError("版本 JSON 格式不正确")

    try:
        resolved = resolve_version(game_dir, version_id)
    except Exception as exc:
        raise PackError(f"版本无法解析：{exc}") from exc

    run_dir = version_game_dir(game_dir, version_id, isolated)
    enabled = options.enabled_dirs()
    sources: list[tuple[Path, str, bool]] = []  # (文件, 包内路径, 是否版本文件)
    counts: dict[str, int] = {}
    for content in enabled:
        files = _iter_tree(run_dir, content)
        counts[content] = len(files)
        for path, arcname in files:
            sources.append((path, arcname, False))
        if files:
            log(f"{content}：{len(files)} 个文件")

    runtime_files: list[tuple[Path, str]] = []
    if offline == OFFLINE_FULL:
        progress(1, "检查版本依赖是否齐全…")
        report = check_runtime_files(game_dir, resolved)
        if not report.complete:
            raise PackIncompleteError(report)
        runtime_files = report.present
        for path, relative in runtime_files:
            if cancel.is_set():
                raise PackError("打包已取消")
            sources.append((path, relative, True))
        runtime_bytes = sum(path.stat().st_size for path, _rel in runtime_files)
        log(
            f"完整离线检查通过：{report.total} 个版本文件齐全，"
            f"额外打包 {len(runtime_files)} 个 · {human_size(runtime_bytes)}"
        )

    if len(sources) > MAX_TOTAL_FILES:
        raise PackError("要打包的文件超过 10 万个，请减少内容后重试")
    timer.mark("扫描文件")

    # 先算哈希再写 ZIP：文件清单里有每个文件的大小和 SHA-256，
    # 导入端可以校验包内文件和本地缓存是否真的可用。大量文件按磁盘
    # 实测读速并行，机械盘不会被十几路随机读拖慢。
    total = len(sources)
    hash_workers = disk_tune.plan_hash_workers(
        run_dir,
        8 if total >= 512 else 4 if total >= 64 else 2,
        files=total,
    )
    hashed: dict[str, tuple[str, str, int]] = {}
    if sources:
        progress(2, f"校验 {total} 个文件…")
        with ThreadPoolExecutor(max_workers=hash_workers) as pool:
            futures = {
                pool.submit(_hash_cached, path): (path, relative)
                for path, relative, _runtime in sources
            }
            try:
                for index, future in enumerate(as_completed(futures), 1):
                    if cancel.is_set():
                        for pending in futures:
                            pending.cancel()
                        raise PackError("打包已取消")
                    path, relative = futures[future]
                    try:
                        hashed[relative] = future.result()
                    except OSError as exc:
                        raise PackError(f"读取 {relative} 失败：{exc}") from exc
                    progress(
                        min(34, int(2 + 32 * index / max(1, total))),
                        f"校验 {relative}（{index}/{total}）",
                    )
            finally:
                hash_cache.flush()

    records_by_path: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for path, relative, runtime in sources:
        sha1, sha256, size = hashed[relative]
        record = {
            "path": relative,
            "archive": (RUNTIME_PREFIX + relative) if runtime else relative,
            "runtime": runtime,
            "size": size,
            "sha1": sha1,
            "sha256": sha256,
        }
        records_by_path[relative] = record
        total_bytes += size
    timer.mark("校验文件")

    base_info = None
    base_meta: dict[str, Any] = {}
    base_records: dict[str, dict[str, Any]] = {}
    if base_pack:
        base_path = Path(base_pack)
        if not base_path.is_file():
            raise PackError("基础整合包不存在")
        same_path = os.path.normcase(
            os.path.abspath(base_path)
        ) == os.path.normcase(os.path.abspath(output_path))
        if same_path:
            # 增量包要先算基础包摘要再写入，同名输出会把基础包本身换掉，
            # 增量包从此找不到依赖。
            raise PackError(
                "增量导出的输出路径不能与基础包相同，请换一个文件名"
            )
        progress(35, "读取基础整合包…")
        base_info = inspect_pack(base_path)
        if not base_info.files:
            raise PackError("基础整合包格式太旧，请先用当前版本重新导出完整包")
        if base_info.requires_base:
            raise PackError("基础整合包本身也是增量包，请改用完整的 DKL 整合包")
        for record in base_info.files:
            base_records[str(record["path"])] = record
        try:
            _sha1, base_digest, _size = _hash_file(base_path)
        except OSError as exc:
            raise PackError(f"读取基础整合包失败：{exc}") from exc
        base_meta = {
            "name": base_path.name,
            "sha256": base_digest,
            "version_id": base_info.version_id,
            "files_sha256": base_info.files_sha256,
            "created_at": base_info.created_at,
        }
        log(f"增量基础包：{base_path.name}")

    records = list(records_by_path.values())
    for record in records:
        base_record = base_records.get(str(record["path"]))
        if (
            base_record
            and str(base_record.get("sha256") or "") == record["sha256"]
            and int(base_record.get("size") or 0) == int(record["size"])
        ):
            record["carry"] = True
    carried = sum(1 for record in records if record.get("carry"))
    written = len(records) - carried

    json_bytes = json.dumps(version_json, ensure_ascii=False, indent=2).encode("utf-8")
    files_bytes = _files_bytes(records)
    files_digest = hashlib.sha256(files_bytes).hexdigest()
    total_files = len(records) + 2
    total_bytes += len(json_bytes) + len(files_bytes)
    if total_bytes > MAX_TOTAL_BYTES:
        raise PackError("整合包超过 64 GB，请取消部分内容后重试")

    manifest = {
        "format": PACK_FORMAT,
        "format_version": PACK_FORMAT_VERSION,
        "name": str(name or f"{version_id} 的猫猫整合包").strip()[:80],
        "description": str(description or "").strip()[:500],
        "version_id": version_id,
        "minecraft_version": resolved.jar_id,
        "loader": resolved.loader,
        "loader_version": _loader_version(version_id, resolved.loader),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "created_with": f"{APP_NAME} {APP_VERSION}",
        "offline": offline,
        "runtime_checked": offline == OFFLINE_FULL,
        "contents": enabled,
        "counts": counts,
        "runtime_files": len(runtime_files),
        "files_index": "files.json",
        "files_sha256": files_digest,
        "total_files": total_files,
        "total_bytes": total_bytes,
    }
    if base_meta:
        manifest["base"] = base_meta

    written_bytes = sum(
        int(record["size"]) for record in records if not record.get("carry")
    )
    try:
        disk_tune.require_space(
            output_path.parent,
            written_bytes + len(json_bytes) + len(files_bytes),
            label="导出整合包",
        )
    except disk_tune.DiskSpaceError as exc:
        raise PackError(str(exc)) from exc
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_name(
        f".{output_path.name}.{uuid.uuid4().hex[:8]}.part"
    )
    done_bytes = 0
    try:
        with zipfile.ZipFile(
            temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as zf:
            progress(36, "写入整合包清单…")
            zf.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
            zf.writestr(
                "version/version.json",
                json_bytes,
                compress_type=zipfile.ZIP_DEFLATED,
            )
            zf.writestr(
                "files.json",
                files_bytes,
                compress_type=zipfile.ZIP_DEFLATED,
            )
            source_map = {
                relative: path for path, relative, _runtime in sources
            }
            for record in records:
                if record.get("carry"):
                    continue
                if cancel.is_set():
                    raise PackError("打包已取消")
                relative = str(record["path"])
                path = source_map[relative]
                done_bytes += int(record["size"])
                percent = min(100, int(100 * done_bytes / max(1, written_bytes)))
                progress(
                    min(99, int(37 + 62 * done_bytes / max(1, written_bytes))),
                    f"打包 {relative}（{percent}%）",
                )
                compress = (
                    zipfile.ZIP_STORED
                    if path.suffix.lower() in _STORE_SUFFIXES
                    else zipfile.ZIP_DEFLATED
                )
                zf.write(path, str(record["archive"]), compress_type=compress)
        if cancel.is_set():
            raise PackError("打包已取消")
        os.replace(temp_path, output_path)
        timer.mark("写入压缩包")
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    progress(100, f"整合包已保存（{human_size(output_path.stat().st_size)}）")
    mode_text = "完整离线" if offline == OFFLINE_FULL else "轻量"
    extra = f" · 增量 {written} 个 / 沿用 {carried} 个" if base_meta else ""
    log(
        f"整合包已保存：{output_path} · {mode_text} · {len(records)} 个文件 · "
        f"{human_size(total_bytes)}{extra}"
    )
    timer.log_summary(f"校验线程 {hash_workers} · 总计 {timer.total():.0f} s")
    return output_path


def _write_version_json(
    game_dir: Path,
    version_id: str,
    version_json: dict[str, Any],
    source_id: str = "",
) -> Path:
    path = version_json_path(game_dir, version_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(version_json)
    data["id"] = version_id
    jar = str(data.get("jar") or "")
    if source_id and jar == source_id:
        data["jar"] = version_id
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def _resolve_base_pack(
    info: PackInfo, base_pack: Path | str | None
) -> tuple[Path | None, PackInfo | None]:
    if not info.requires_base:
        return None, None
    name = info.base_name
    expected = str(info.base.get("sha256") or "").lower()
    candidates: list[Path] = []
    if base_pack:
        candidates.append(Path(base_pack))
    if name:
        candidates.append(info.path.parent / name)
    for candidate in dict.fromkeys(candidates):
        if not candidate.is_file():
            continue
        try:
            if candidate.resolve() == info.path.resolve():
                continue
            _sha1, digest, _size = _hash_file(candidate)
        except OSError:
            continue
        if expected and digest != expected:
            continue
        try:
            base_info = inspect_pack(candidate)
        except PackError:
            continue
        if not base_info.files:
            continue
        if base_info.requires_base:
            raise PackError("基础整合包本身也是增量包，请改用完整的 DKL 整合包")
        return candidate, base_info
    hint = f"“{name}”" if name else "基础整合包"
    raise PackError(
        f"这是增量整合包，需要先准备它基于的完整包 {hint}，"
        "并放在同一个文件夹里再导入。"
    )


def import_pack(
    pack_path: Path | str,
    game_dir: Path | str,
    version_id: str,
    *,
    overwrite: bool = False,
    resume: bool = False,
    isolated: bool = True,
    source: str = "official",
    threads: int = 8,
    installer: Any | None = None,
    base_pack: Path | str | None = None,
    progress_cb: ProgressCallback | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> PackImportResult:
    game_dir = Path(game_dir)
    inspect_started = time.perf_counter()
    info = inspect_pack(pack_path)
    version_id = normalize_version_id(version_id)
    version_dir = game_dir / "versions" / version_id
    if version_dir.exists() and not resume:
        raise PackError(f"版本 {version_id} 已经存在，请换一个导入名称")
    if resume and not version_dir.exists():
        # 上次取消得早，目录还没建出来；按全新导入继续即可。
        resume = False
    progress = progress_cb or (lambda _p, _m: None)
    log = log_cb or (lambda _m: None)
    cancel = cancel_event or threading.Event()
    timer = StageTimer(log, "DKL 整合包")
    timer.add("清单解析", time.perf_counter() - inspect_started)
    if not resume:
        # 先按清单的未压缩大小估算目标盘需求，别等解压到一半才报磁盘满。
        # 导入过程还会往内容缓存复制一份，这里只检查游戏目录本身。
        needed = int(getattr(info, "total_bytes", 0) or 0)
        if needed <= 0 and info.files:
            needed = sum(int(record.get("size") or 0) for record in info.files)
        try:
            disk_tune.require_space(game_dir, needed, label="导入整合包")
        except disk_tune.DiskSpaceError as exc:
            raise PackError(str(exc)) from exc

    base_path: Path | None = None
    base_info: PackInfo | None = None
    if info.requires_base:
        base_path, base_info = _resolve_base_pack(info, base_pack)
        log(f"使用基础包：{base_path.name}")

    progress(2, "解包版本信息…")
    fresh_version_dir = not version_dir.exists()
    _write_version_json(
        game_dir, version_id, info.version_json, source_id=info.version_id
    )
    log(f"已写入版本骨架：{version_id}")

    run_dir = version_game_dir(game_dir, version_id, isolated)
    run_dir.mkdir(parents=True, exist_ok=True)
    extract_threads = max(
        1,
        min(DEFAULT_EXTRACT_THREADS, int(threads or DEFAULT_EXTRACT_THREADS)),
    )
    imported = skipped = imported_bytes = 0
    runtime_imported = 0
    cache_files = 0
    pre_existing: set[str] = set()
    cache_records: list[dict[str, Any]] = []

    if not info.files:
        # 旧版 v1 包没有文件索引，沿用按目录扫描的方式导入。
        jobs: list[ExtractJob] = []
        seen_destinations: dict[str, int] = {}
        total = 1
        with zipfile.ZipFile(Path(pack_path)) as zf:
            for entry in zf.infolist():
                if entry.is_dir():
                    continue
                name = entry.filename.replace("\\", "/")
                if not _allowed_content_name(name):
                    continue
                safe_name = _safe_archive_name(entry.filename)
                destination = run_dir / safe_name
                try:
                    destination.resolve().relative_to(run_dir.resolve())
                except ValueError as exc:
                    raise PackError(f"整合包路径越界：{safe_name}") from exc
                job = ExtractJob(
                    entry,
                    destination,
                    safe_name,
                    check_exists=not (
                        fresh_version_dir
                        and isolated
                        and version_dir in destination.parents
                    ),
                )
                key = str(destination).lower()
                if key in seen_destinations:
                    jobs[seen_destinations[key]] = job
                else:
                    seen_destinations[key] = len(jobs)
                    jobs.append(job)
            total = max(1, sum(max(0, int(entry.info.file_size)) for entry in jobs))

        def legacy_progress(done_bytes: int, _files: int, label: str) -> None:
            if cancel.is_set():
                return
            percent = min(100, int(100 * done_bytes / total))
            progress(
                min(66, 5 + int(60 * done_bytes / total)),
                (
                    f"放入 {label}（{percent}%）"
                    if label
                    else f"放入整合包内容…（{percent}%）"
                ),
            )

        try:
            stats = extract_zip_entries(
                pack_path,
                jobs,
                threads=extract_threads,
                overwrite=overwrite,
                cancel_event=cancel,
                progress_cb=legacy_progress,
            )
        except ZipExtractCancelled as exc:
            raise PackError("导入已取消") from exc
        except ZipExtractError as exc:
            raise PackError(f"解压失败：{exc}") from exc
        if cancel.is_set():
            raise PackError("导入已取消")
        imported = stats.added
        skipped = stats.skipped
        imported_bytes = stats.bytes_written
        log(
            f"整合包内容已放入版本文件夹：新增 {imported} 个文件"
            + (f"，跳过 {skipped} 个已存在文件" if skipped else "")
        )
        timer.mark("解压自带文件")
    else:
        jobs_pack: list[ExtractJob] = []
        jobs_base: list[ExtractJob] = []
        runtime_pack: set[str] = set()
        runtime_base: set[str] = set()
        source_bytes = 0
        with zipfile.ZipFile(Path(pack_path)) as zf:
            pack_names = {
                item.filename.replace("\\", "/")
                for item in zf.infolist()
                if not item.is_dir()
            }
            base_names: set[str] = set()
            base_zf = None
            try:
                if base_path is not None:
                    base_zf = zipfile.ZipFile(base_path)
                    base_names = {
                        item.filename.replace("\\", "/")
                        for item in base_zf.infolist()
                        if not item.is_dir()
                    }
                for record in info.files:
                    if cancel.is_set():
                        raise PackError("导入已取消")
                    relative = str(record["path"])
                    runtime = bool(record["runtime"])
                    if runtime:
                        mapped = _remap_runtime_path(
                            relative, info.version_id, version_id
                        )
                        destination = game_dir / mapped
                        try:
                            destination.resolve().relative_to(game_dir.resolve())
                        except ValueError as exc:
                            raise PackError(f"整合包路径越界：{relative}") from exc
                        label = mapped
                    else:
                        destination = run_dir / relative
                        try:
                            destination.resolve().relative_to(run_dir.resolve())
                        except ValueError as exc:
                            raise PackError(f"整合包路径越界：{relative}") from exc
                        label = relative
                    archive_name = str(record["archive"])
                    carry = bool(record.get("carry"))
                    source_zip = base_zf if carry else zf
                    names = base_names if carry else pack_names
                    if archive_name in names:
                        entry = source_zip.getinfo(archive_name)
                        check_exists = not (
                            fresh_version_dir
                            and isolated
                            and version_dir in destination.parents
                        )
                        if check_exists and destination.exists():
                            pre_existing.add(str(destination).lower())
                        source_bytes += max(0, int(record["size"]))
                        job = ExtractJob(
                            entry,
                            destination,
                            label,
                            check_exists=check_exists,
                            # 运行文件动辄几百 MB，按大小判定即可；
                            # 整合包内容用清单摘要核对，避免同大小
                            # 的损坏文件被当成“已存在”跳过。
                            expected_sha256=(
                                ""
                                if runtime
                                else str(record.get("sha256") or "")
                            ),
                        )
                        (jobs_base if carry else jobs_pack).append(job)
                        if runtime:
                            (runtime_base if carry else runtime_pack).add(
                                str(destination).lower()
                            )
                        continue
                    # 增量包里沿用基础包的文件应该都在；万一缺失，
                    # 先试本地内容缓存，避免一个文件就让整个导入失败。
                    if destination.exists() and not overwrite:
                        skipped += 1
                        pre_existing.add(str(destination).lower())
                        continue
                    if record.get("sha1") and content_cache.materialize(
                        str(record["sha1"]),
                        destination,
                        int(record["size"]),
                    ):
                        cache_records.append(record)
                        imported += 1
                        imported_bytes += int(record["size"])
                        if runtime:
                            runtime_imported += 1
                        continue
                    raise PackError(f"整合包里缺少文件：{relative}")
            finally:
                if base_zf is not None:
                    base_zf.close()

        total = max(1, source_bytes)
        pack_done = 0

        def mapped_content_progress(
            done_bytes: int, _files: int, label: str
        ) -> None:
            nonlocal pack_done
            pack_done = max(0, int(done_bytes))
            if cancel.is_set():
                return
            percent = min(100, int(100 * pack_done / total))
            progress(
                min(66, 5 + int(60 * pack_done / total)),
                (
                    f"放入 {label}（{percent}%）"
                    if label
                    else f"放入整合包内容…（{percent}%）"
                ),
            )

        def base_progress(done_bytes: int, files: int, label: str) -> None:
            if cancel.is_set():
                return
            combined = pack_done + int(done_bytes)
            percent = min(100, int(100 * combined / total))
            progress(
                min(66, 5 + int(60 * combined / total)),
                (
                    f"从基础包放入 {label}（{percent}%）"
                    if label
                    else f"从基础包复制文件…（{percent}%）"
                ),
            )

        try:
            stats = extract_zip_entries(
                pack_path,
                jobs_pack,
                threads=extract_threads,
                overwrite=overwrite,
                cancel_event=cancel,
                progress_cb=mapped_content_progress,
            )
            imported += stats.added
            skipped += stats.skipped
            imported_bytes += stats.bytes_written
            runtime_imported += sum(
                1
                for job in jobs_pack
                if str(job.destination).lower() in runtime_pack
                and str(job.destination).lower() not in pre_existing
            )
            if jobs_base:
                if base_path is None:
                    raise PackError("增量整合包缺少基础包")
                progress(50, "从基础包复制未变化的文件…")
                base_stats = extract_zip_entries(
                    base_path,
                    jobs_base,
                    threads=extract_threads,
                    overwrite=overwrite,
                    cancel_event=cancel,
                    progress_cb=base_progress,
                )
                imported += base_stats.added
                skipped += base_stats.skipped
                imported_bytes += base_stats.bytes_written
                runtime_imported += sum(
                    1
                    for job in jobs_base
                    if str(job.destination).lower() in runtime_base
                    and str(job.destination).lower() not in pre_existing
                )
        except ZipExtractCancelled as exc:
            raise PackError("导入已取消") from exc
        except ZipExtractError as exc:
            raise PackError(f"解压失败：{exc}") from exc
        if cancel.is_set():
            raise PackError("导入已取消")
        log(
            f"整合包文件已放入：新增 {imported} 个文件"
            + (f"，跳过 {skipped} 个已存在文件" if skipped else "")
            + (f"，从缓存复用 {len(cache_records)} 个" if cache_records else "")
        )
        timer.mark("解压自带文件")

        # 从缓存取出的文件必须逐字节校验；包内文件由 ZIP CRC 保证，
        # 这里再核对一次大小，避免异常解压留下半个文件。
        cache_keys = {str(record["path"]) for record in cache_records}
        for record in info.files:
            relative = str(record["path"])
            if relative not in cache_keys:
                continue
            if record["runtime"]:
                destination = game_dir / _remap_runtime_path(
                    relative, info.version_id, version_id
                )
            else:
                destination = run_dir / relative
            try:
                if destination.stat().st_size != int(record["size"]):
                    raise PackError(f"缓存文件大小不匹配：{relative}")
                if record.get("sha256"):
                    _sha1, digest, _size = _hash_file(destination)
                    if digest != record["sha256"]:
                        raise PackError(f"缓存文件校验失败：{relative}")
            except OSError as exc:
                raise PackError(f"缓存文件无法读取：{relative}") from exc
        cache_files = len(cache_records)

        # 把这次解出来的大文件放进内容缓存，下次别的整合包可以直接复用。
        for record in info.files:
            if cancel.is_set():
                break
            if str(record["path"]) in cache_keys or not record.get("sha1"):
                continue
            if record["runtime"]:
                destination = game_dir / _remap_runtime_path(
                    str(record["path"]), info.version_id, version_id
                )
            else:
                destination = run_dir / str(record["path"])
            if not destination.is_file():
                continue
            content_cache.ingest(
                destination,
                str(record["sha1"]),
                sha256=str(record.get("sha256") or ""),
                size=int(record.get("size") or 0),
            )
        timer.mark("缓存写入")

    def mapped_progress(percent: int, message: str) -> None:
        if cancel.is_set():
            raise PackError("导入已取消")
        progress(76 + int(max(0, min(100, percent)) * 0.23), message)

    if installer is None:
        installer = Installer(
            game_dir,
            source=source,
            progress_cb=mapped_progress,
            log_cb=log,
            cancel_event=cancel,
            threads=threads,
        )
    if info.files and installation_ready(game_dir, version_id, check_assets=True):
        progress(99, "版本文件已完整，无需联网补齐")
        log("包内已带齐原版、依赖库与资源文件，跳过联网补齐")
    else:
        progress(76, "补齐原版、依赖库与资源文件…")
        installer.install(version_id)
    if cancel.is_set():
        raise PackError("导入已取消")
    timer.mark("补齐原版/依赖")

    progress(100, "猫猫已经把整合包搬进猫窝")
    log(
        f"导入完成：{version_id} · 新增 {imported} 个文件"
        + (f" · 跳过 {skipped} 个已存在文件" if skipped else "")
        + (f" · 版本文件 {runtime_imported} 个" if runtime_imported else "")
        + (f" · 缓存复用 {cache_files} 个" if cache_files else "")
    )
    timer.log_summary(f"总计 {timer.total():.0f} s")
    return PackImportResult(
        version_id=version_id,
        imported_files=imported,
        skipped_files=skipped,
        imported_bytes=imported_bytes,
        runtime_files=runtime_imported,
        cache_files=cache_files,
    )
