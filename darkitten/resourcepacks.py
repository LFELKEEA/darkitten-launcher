from __future__ import annotations

import json
import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

DISABLED_DIR = ".dkl-disabled"
META_NAME = "pack.mcmeta"
ICON_NAME = "pack.png"
MAX_META_BYTES = 256 * 1024
MAX_ICON_BYTES = 4 * 1024 * 1024
_JUNK_PARTS = {"__MACOSX", ".ds_store", "thumbs.db", "desktop.ini"}

ProgressCallback = Callable[[int, int], None]


class ResourcePackError(Exception):
    pass


@dataclass
class ResourcePack:
    path: Path
    name: str
    description: str = ""
    pack_format: int | None = None
    icon_bytes: bytes | None = None
    enabled: bool = True
    is_dir: bool = False
    size_bytes: int = 0
    error: str = ""

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def size_text(self) -> str:
        value = max(0, int(self.size_bytes))
        if value >= 1024 * 1024:
            return f"{value / 1024 / 1024:.1f} MB"
        if value >= 1024:
            return f"{value / 1024:.0f} KB"
        return f"{value} B"

    @property
    def format_text(self) -> str:
        if self.pack_format is None:
            return ""
        return f"格式 {self.pack_format}"


def _clean_name(value: str) -> str:
    return " ".join(str(value or "").split())


def _display_name(path: Path) -> str:
    name = path.name
    lowered = name.lower()
    if lowered.endswith(".zip.disabled"):
        name = name[: -len(".zip.disabled")]
    elif lowered.endswith(".zip"):
        name = name[: -len(".zip")]
    return name.strip() or path.name


def _describe(value) -> str:
    """把 pack.mcmeta 里的 description 统一成一行纯文本。"""
    if isinstance(value, str):
        return _clean_name(value)
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        for key in ("text", "translate", "fallback", "key"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return _clean_name(text)
        extra = value.get("extra")
        if extra is not None:
            return _describe(extra)
        return ""
    if isinstance(value, list):
        parts = [_describe(item) for item in value]
        return _clean_name(" ".join(part for part in parts if part))
    return ""


def _parse_meta(data: bytes) -> tuple[int | None, str]:
    try:
        payload = json.loads(data.decode("utf-8-sig", errors="replace"))
    except (ValueError, UnicodeError):
        return None, ""
    pack = payload.get("pack") if isinstance(payload, dict) else None
    if not isinstance(pack, dict):
        return None, ""
    raw_format = pack.get("pack_format")
    pack_format = None
    try:
        pack_format = int(raw_format)
    except (TypeError, ValueError):
        match = re.search(r"\d+", str(raw_format or ""))
        if match:
            pack_format = int(match.group(0))
    return pack_format, _describe(pack.get("description"))


def _zip_prefix(zf: zipfile.ZipFile) -> str:
    """返回 pack.mcmeta 所在前缀：根目录为空串，单层包装目录带斜杠。"""
    names = [info.filename for info in zf.infolist() if not info.is_dir()]
    lowered = {name.lower() for name in names}
    if META_NAME in lowered:
        return ""
    tops = {
        PurePosixPath(name).parts[0]
        for name in names
        if PurePosixPath(name).parts
    }
    if len(tops) == 1:
        folder = next(iter(tops))
        prefix = folder + "/"
        if f"{prefix}{META_NAME}".lower() in lowered:
            return prefix
    return ""


def _read_zip(path: Path, enabled: bool) -> ResourcePack:
    pack = ResourcePack(
        path=path,
        name=_display_name(path),
        enabled=enabled,
        is_dir=False,
    )
    try:
        pack.size_bytes = path.stat().st_size
    except OSError:
        pass
    try:
        with zipfile.ZipFile(path) as zf:
            prefix = _zip_prefix(zf)
            if not prefix and not _zip_find(zf, META_NAME):
                pack.error = "ZIP 里没有 pack.mcmeta，游戏不会识别"
                return pack
            meta_info = _zip_find(zf, prefix + META_NAME)
            if meta_info is not None and meta_info.file_size <= MAX_META_BYTES:
                pack.pack_format, pack.description = _parse_meta(
                    zf.read(meta_info)
                )
            icon_info = _zip_find(zf, prefix + ICON_NAME)
            if icon_info is not None and 0 < icon_info.file_size <= MAX_ICON_BYTES:
                pack.icon_bytes = zf.read(icon_info)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        pack.error = f"无法读取 ZIP：{exc}"
    return pack


def _zip_find(zf: zipfile.ZipFile, name: str) -> zipfile.ZipInfo | None:
    target = name.lower()
    for info in zf.infolist():
        if not info.is_dir() and info.filename.lower() == target:
            return info
    return None


def _read_dir(path: Path, enabled: bool) -> ResourcePack:
    pack = ResourcePack(
        path=path,
        name=_display_name(path),
        enabled=enabled,
        is_dir=True,
    )
    meta = path / META_NAME
    if not meta.is_file():
        pack.error = "文件夹里没有 pack.mcmeta，游戏不会识别"
        return pack
    try:
        if meta.stat().st_size <= MAX_META_BYTES:
            pack.pack_format, pack.description = _parse_meta(meta.read_bytes())
        icon = path / ICON_NAME
        if icon.is_file() and 0 < icon.stat().st_size <= MAX_ICON_BYTES:
            pack.icon_bytes = icon.read_bytes()
        total = 0
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
        pack.size_bytes = total
    except OSError as exc:
        pack.error = f"读取失败：{exc}"
    return pack


def list_resource_packs(directory: Path | str) -> list[ResourcePack]:
    root = Path(directory)
    if not root.is_dir():
        return []
    result: list[ResourcePack] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return result
    for path in entries:
        if path == root / DISABLED_DIR:
            continue
        lowered = path.name.lower()
        try:
            if path.is_file() and lowered.endswith(".zip"):
                result.append(_read_zip(path, True))
            elif path.is_file() and lowered.endswith(".zip.disabled"):
                result.append(_read_zip(path, False))
            elif path.is_dir() and not path.name.startswith("."):
                result.append(_read_dir(path, True))
        except OSError:
            continue
    disabled_root = root / DISABLED_DIR
    if disabled_root.is_dir():
        try:
            disabled_entries = list(disabled_root.iterdir())
        except OSError:
            disabled_entries = []
        for path in disabled_entries:
            try:
                if path.is_dir():
                    result.append(_read_dir(path, False))
                elif path.name.lower().endswith(".zip"):
                    result.append(_read_zip(path, False))
            except OSError:
                continue
    result.sort(key=lambda item: (not item.enabled, item.name.lower()))
    return result


def toggle_resource_pack(pack: ResourcePack) -> Path:
    path = pack.path
    if pack.is_dir:
        if pack.enabled:
            if path.parent.name == DISABLED_DIR:
                raise ResourcePackError("这个文件夹已经在禁用目录里")
            disabled_root = path.parent / DISABLED_DIR
            target = disabled_root / path.name
            disabled_root.mkdir(parents=True, exist_ok=True)
        else:
            if path.parent.name != DISABLED_DIR:
                raise ResourcePackError("这个文件夹不在禁用目录里")
            target = path.parent.parent / path.name
    else:
        lowered = path.name.lower()
        if lowered.endswith(".zip.disabled"):
            target = path.with_name(path.name[: -len(".disabled")])
        elif lowered.endswith(".zip"):
            target = path.with_name(path.name + ".disabled")
        else:
            raise ResourcePackError("不支持的文件类型")
    if target.exists():
        raise FileExistsError(f"目标已存在：{target.name}")
    path.rename(target)
    return target


def _unique_path(path: Path, reserved: set[str] | None = None) -> Path:
    reserved = reserved if reserved is not None else set()

    def taken(candidate: Path) -> bool:
        return candidate.exists() or candidate.name.lower() in reserved

    if not taken(path):
        reserved.add(path.name.lower())
        return path
    suffix = path.suffix if path.suffix else ""
    stem = path.name[: -len(suffix)] if suffix else path.name
    for index in range(2, 1000):
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not taken(candidate):
            reserved.add(candidate.name.lower())
            return candidate
    raise ResourcePackError("同名材质包太多了，请先整理一下")


def _safe_members(zf: zipfile.ZipFile, prefix: str) -> list[tuple[zipfile.ZipInfo, str]]:
    items: list[tuple[zipfile.ZipInfo, str]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename
        if prefix:
            if not name.startswith(prefix):
                continue
            name = name[len(prefix) :]
        parts = PurePosixPath(name).parts
        if not parts or any(part in ("..", "") for part in parts):
            continue
        # 反斜杠和盘符在 Windows 上会被当成路径分隔符，必须拒绝，
        # 否则 "sub\\..\\..\\evil" 这类条目能写到目标目录之外。
        if name.startswith("/") or "\\" in name or ":" in parts[0]:
            continue
        if any(part.lower() in _JUNK_PARTS for part in parts):
            continue
        items.append((info, name))
    return items


def _copy_zip_pack(
    source: Path,
    dest_dir: Path,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    with zipfile.ZipFile(source) as zf:
        prefix = _zip_prefix(zf)
        meta = _zip_find(zf, prefix + META_NAME)
        if meta is None:
            raise ResourcePackError(
                f"{source.name} 里没有 pack.mcmeta，不是材质包"
            )
        if not prefix:
            target = _unique_path(dest_dir / source.name)
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if progress_cb:
                size = max(1, target.stat().st_size)
                progress_cb(size, size)
            return target
        # 外层多包了一层文件夹：拆出来放成材质包文件夹，游戏才认。
        members = _safe_members(zf, prefix)
        if not members:
            raise ResourcePackError(f"{source.name} 里没有可导入的文件")
        folder_name = prefix.rstrip("/").split("/")[-1] or source.stem
        target = _unique_path(dest_dir / folder_name)
        target.mkdir(parents=True, exist_ok=True)
        total = max(1, sum(info.file_size for info, _name in members))
        done = 0
        try:
            for info, name in members:
                destination = target / PurePosixPath(name)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(destination, "wb") as out:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                done += info.file_size
                if progress_cb:
                    progress_cb(done, total)
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            raise
        return target


def _copy_folder_pack(
    source: Path,
    dest_dir: Path,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    if not (source / META_NAME).is_file():
        raise ResourcePackError(f"{source.name} 里没有 pack.mcmeta，不是材质包")
    target = _unique_path(dest_dir / source.name)
    files = [
        item
        for item in source.rglob("*")
        if item.is_file()
        and not any(part.lower() in _JUNK_PARTS for part in item.relative_to(source).parts)
    ]
    total = max(1, sum(max(0, item.stat().st_size) for item in files))
    dest_dir.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    done = 0
    try:
        for item in files:
            relative = item.relative_to(source)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
            done += max(0, item.stat().st_size)
            if progress_cb:
                progress_cb(done, total)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target


def import_resource_pack(
    source: Path | str,
    dest_dir: Path | str,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    src = Path(source)
    dest = Path(dest_dir)
    if not src.exists():
        raise ResourcePackError(f"找不到 {src.name}")
    dest.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        return _copy_folder_pack(src, dest, progress_cb)
    lowered = src.name.lower()
    if not lowered.endswith(".zip"):
        raise ResourcePackError("只支持 .zip 或材质包文件夹")
    try:
        return _copy_zip_pack(src, dest, progress_cb)
    except zipfile.BadZipFile as exc:
        raise ResourcePackError(f"{src.name} 不是有效的 ZIP") from exc


def import_resource_packs(
    sources: list[Path | str],
    dest_dir: Path | str,
    progress_cb: ProgressCallback | None = None,
    cancel_event=None,
) -> tuple[list[Path], list[str]]:
    imported: list[Path] = []
    errors: list[str] = []
    for index, source in enumerate(sources):
        if cancel_event is not None and cancel_event.is_set():
            break
        def pack_progress(done: int, total: int, i=index) -> None:
            if progress_cb:
                overall = (i + min(1.0, done / max(1, total))) / max(1, len(sources))
                progress_cb(int(overall * 1000), 1000)
        try:
            imported.append(import_resource_pack(source, dest_dir, pack_progress))
        except Exception as exc:
            errors.append(f"{Path(source).name}：{exc}")
    if progress_cb:
        progress_cb(1000, 1000)
    return imported, errors
