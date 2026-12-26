"""汇总启动器产生的所有备份，并提供还原与删除能力。

启动器的备份分散在多个目录里：

* ``.dkl-backups/snapshots/*.zip``          世界与配置快照
* ``.dkl-optimize``                          一键优化的还原记录与移出的文件
* ``.dkl-mod-backups``                       Mod 修复备份与 AI 诊断移出的文件
* ``mods/.dkl-meta/backups/mods``            Mod 更新前的旧版本
* ``plugins|mods/.dkl-meta/backups/addons``  服务端插件/Mod 更新前的旧版本
* ``.dkl-server-backups``                    服务端健康检查与 AI 诊断移出的文件
* ``servers/<名字>/**/*.bak``                保存服务端/插件配置前的旧文件
* ``updates/backup-*``                       启动器自身更新前的代码
* ``updates/DKL-*-update.zip``               启动器更新包
* ``config.json.bak``                        启动器配置备份
* ``*.bak-*``                                世界/维度导入前的旧存档

这里的删除一律走系统回收站，不做永久删除。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from .fsops import recycle_path
from .mod_repair import BACKUP_DIR_NAME as MOD_BACKUP_DIR_NAME
from .mod_repair import MANIFEST_NAME as REPAIR_MANIFEST
from .mod_repair import load_repair, restore_repair
from .snapshots import SNAPSHOT_DIR_NAME, read_snapshot_info, restore_snapshot

KIND_LABELS = {
    "snapshot": "世界快照",
    "optimize": "一键优化",
    "optimize_restored": "优化残留",
    "mod_repair": "Mod 修复",
    "ai_game": "AI 诊断",
    "ai_server": "AI 诊断",
    "mod_update": "Mod 更新",
    "addon_update": "插件更新",
    "server_health": "服务端检查",
    "server_config": "服务端配置",
    "launcher_update": "启动器更新",
    "launcher_config": "启动器配置",
    "launcher_package": "启动器安装包",
    "launcher_staging": "更新残留",
    "world_import": "世界导入",
}

REPAIR_STATE_LABELS = {
    "pending": "等待验证",
    "launched": "已启动待验证",
    "verified": "已验证",
    "failed": "上次启动异常",
    "partial": "部分还原",
    "restored": "已还原",
}

_STAMP_RE = re.compile(r"(\d{8}-\d{6})")
_BAK_RE = re.compile(r"^(.*)\.bak-(\d{8}-\d{6})(?:-\d+)?$")


class BackupError(RuntimeError):
    pass


@dataclass
class BackupEntry:
    kind: str
    path: Path
    title: str
    target: str
    created_at: float
    size_bytes: int = 0
    files: int = 0
    restorable: bool = True
    note: str = ""
    version_id: str = ""
    server_folder: str = ""
    game_dir: Path | None = None
    target_dir: Path | None = None
    payload: dict = field(default_factory=dict)

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, "备份")

    @property
    def created_text(self) -> str:
        if not self.created_at:
            return "时间未知"
        return time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(self.created_at)
        )

    @property
    def size_text(self) -> str:
        return _size_text(self.size_bytes)


def _size_text(value: int) -> str:
    size = float(max(0, int(value or 0)))
    if size >= 1024 * 1024 * 1024:
        return f"{size / 1024 / 1024 / 1024:.2f} GB"
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{int(size)} B"


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _time_from_name(name: str, fallback: float = 0.0) -> float:
    match = _STAMP_RE.search(str(name or ""))
    if match:
        try:
            return datetime.strptime(
                match.group(1), "%Y%m%d-%H%M%S"
            ).timestamp()
        except ValueError:
            pass
    return fallback


def _iso_time(value: str, fallback: float = 0.0) -> float:
    text = str(value or "").strip()
    if not text:
        return fallback
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return _time_from_name(text, fallback)


def _path_stats(
    path: Path | str, *, skip_names: Iterable[str] = ()
) -> tuple[int, int]:
    """统计文件数与总字节；单个文件直接返回自身大小。"""
    target = Path(path)
    skip = {str(name) for name in skip_names}
    try:
        if target.is_file():
            return target.stat().st_size, 1
        if not target.is_dir():
            return 0, 0
    except OSError:
        return 0, 0
    total = 0
    files = 0
    stack = [target]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if entry.name in skip:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# 扫描


def _version_roots(config, version_ids: Iterable[str] | None) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    if config is None:
        return roots
    base = Path(config.game_path)
    for version_id in version_ids or []:
        version_id = str(version_id or "").strip()
        if version_id:
            roots[version_id] = Path(config.version_game_path(version_id))
    versions_dir = base / "versions"
    if versions_dir.is_dir():
        try:
            children = [item for item in versions_dir.iterdir() if item.is_dir()]
        except OSError:
            children = []
        for child in children:
            if child.name not in roots:
                roots[child.name] = child
    if not bool(getattr(config, "version_isolation", True)):
        roots.setdefault("", base)
    elif base.is_dir() and _has_any_backup(base):
        roots.setdefault("", base)
    return roots


def _has_any_backup(game_dir: Path) -> bool:
    return any(
        (game_dir / name).exists()
        for name in (
            SNAPSHOT_DIR_NAME,
            ".dkl-optimize",
            MOD_BACKUP_DIR_NAME,
            Path("mods") / ".dkl-meta",
        )
    )


def _scan_game_dir(
    game_dir: Path, version_id: str, with_stats: bool
) -> list[BackupEntry]:
    entries: list[BackupEntry] = []
    label = f"版本 {version_id}" if version_id else "默认游戏目录"

    # 世界与配置快照
    snap_root = game_dir / SNAPSHOT_DIR_NAME / "snapshots"
    if snap_root.is_dir():
        for path in snap_root.glob("*.zip"):
            try:
                info = read_snapshot_info(path)
            except Exception:
                continue
            size = 0
            files = 0
            if with_stats:
                size = _mtime_size(path)
                files = info.files
            entries.append(
                BackupEntry(
                    kind="snapshot",
                    path=path,
                    title="世界与配置快照",
                    target=label,
                    created_at=info.created_at or _mtime(path),
                    size_bytes=size,
                    files=files,
                    restorable=True,
                    note=info.note,
                    version_id=version_id,
                    game_dir=game_dir,
                )
            )

    # 一键优化：还原记录与还原时移出的文件
    state_dir = game_dir / ".dkl-optimize"
    state = _read_json(state_dir / "state.json")
    if state.get("active"):
        size, files = (
            _path_stats(state_dir, skip_names=("restored",))
            if with_stats
            else (0, 0)
        )
        try:
            created = float(state.get("created_at") or 0.0)
        except (TypeError, ValueError):
            created = 0.0
        entries.append(
            BackupEntry(
                kind="optimize",
                path=state_dir,
                title="一键优化还原记录",
                target=label,
                created_at=created or _mtime(state_dir),
                size_bytes=size,
                files=files,
                restorable=True,
                version_id=version_id,
                game_dir=game_dir,
                payload={"state": state},
            )
        )
    restored_root = state_dir / "restored"
    if restored_root.is_dir():
        try:
            children = [item for item in restored_root.iterdir() if item.is_dir()]
        except OSError:
            children = []
        for child in children:
            size, files = _path_stats(child) if with_stats else (0, 0)
            entries.append(
                BackupEntry(
                    kind="optimize_restored",
                    path=child,
                    title="优化还原时移出的文件",
                    target=label,
                    created_at=_time_from_name(child.name, _mtime(child)),
                    size_bytes=size,
                    files=files,
                    restorable=True,
                    version_id=version_id,
                    game_dir=game_dir,
                )
            )

    # Mod 修复备份与 AI 诊断移出的文件
    mod_root = game_dir / MOD_BACKUP_DIR_NAME
    if mod_root.is_dir():
        try:
            children = sorted(
                (item for item in mod_root.iterdir() if item.is_dir()),
                key=lambda item: item.name,
            )
        except OSError:
            children = []
        for child in children:
            if (child / REPAIR_MANIFEST).is_file():
                backup = load_repair(child)
                size, files = _path_stats(child) if with_stats else (0, 0)
                if backup is None:
                    entries.append(
                        BackupEntry(
                            kind="mod_repair",
                            path=child,
                            title="Mod 修复备份",
                            target=label,
                            created_at=_mtime(child),
                            size_bytes=size,
                            files=files,
                            restorable=False,
                            note="修复清单损坏",
                            version_id=version_id,
                            game_dir=game_dir,
                        )
                    )
                    continue
                entries.append(
                    BackupEntry(
                        kind="mod_repair",
                        path=child,
                        title="Mod 修复备份",
                        target=label,
                        created_at=_iso_time(backup.created_at, _mtime(child)),
                        size_bytes=size,
                        files=len(backup.files),
                        restorable=bool(backup.files),
                        note=REPAIR_STATE_LABELS.get(backup.state, backup.state),
                        version_id=version_id,
                        game_dir=game_dir,
                        target_dir=backup.mods_dir,
                        payload={"state": backup.state},
                    )
                )
            elif child.name.startswith("ai-"):
                size, files = _path_stats(child) if with_stats else (0, 0)
                entries.append(
                    BackupEntry(
                        kind="ai_game",
                        path=child,
                        title="AI 诊断移出的文件",
                        target=label,
                        created_at=_time_from_name(child.name, _mtime(child)),
                        size_bytes=size,
                        files=files,
                        restorable=True,
                        version_id=version_id,
                        game_dir=game_dir,
                        target_dir=game_dir / "mods",
                    )
                )

    # Mod 更新前的旧版本
    update_root = game_dir / "mods" / ".dkl-meta" / "backups" / "mods"
    if update_root.is_dir():
        try:
            children = [item for item in update_root.iterdir() if item.is_dir()]
        except OSError:
            children = []
        for child in children:
            size, files = _path_stats(child) if with_stats else (0, 0)
            entries.append(
                BackupEntry(
                    kind="mod_update",
                    path=child,
                    title="Mod 更新前的旧版本",
                    target=label,
                    created_at=_time_from_name(child.name, _mtime(child)),
                    size_bytes=size,
                    files=files,
                    restorable=True,
                    version_id=version_id,
                    game_dir=game_dir,
                    target_dir=game_dir / "mods",
                )
            )

    # 世界/维度导入前的旧存档
    entries.extend(
        _scan_world_backups(
            game_dir / "saves",
            label,
            with_stats=with_stats,
            version_id=version_id,
            server_folder="",
        )
    )
    return entries


def _mtime_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _scan_world_backups(
    root: Path,
    label: str,
    *,
    with_stats: bool,
    version_id: str = "",
    server_folder: str = "",
) -> list[BackupEntry]:
    if not root.is_dir():
        return []
    entries: list[BackupEntry] = []

    def add(path: Path) -> None:
        match = _BAK_RE.match(path.name)
        original = match.group(1) if match else path.name.split(".bak-")[0]
        size, files = _path_stats(path) if with_stats else (0, 0)
        entries.append(
            BackupEntry(
                kind="world_import",
                path=path,
                title=f"{original} 的导入前备份",
                target=label,
                created_at=_time_from_name(path.name, _mtime(path)),
                size_bytes=size,
                files=files,
                restorable=True,
                version_id=version_id,
                server_folder=server_folder,
                payload={"target_path": path.with_name(original)},
            )
        )

    try:
        children = list(root.iterdir())
    except OSError:
        return []
    for child in children:
        if ".bak-" in child.name:
            add(child)
            continue
        if child.is_dir() and not child.name.startswith("."):
            try:
                nested = list(child.iterdir())
            except OSError:
                continue
            for item in nested:
                if ".bak-" in item.name:
                    add(item)
    return entries


def _scan_server(server, with_stats: bool) -> list[BackupEntry]:
    entries: list[BackupEntry] = []
    path = Path(server.path)
    label = f"服务端 {server.name}"
    addons = path / server.addon_dir_name

    # 插件/Mod 更新前的旧版本
    update_root = addons / ".dkl-meta" / "backups" / "addons"
    if update_root.is_dir():
        try:
            children = [item for item in update_root.iterdir() if item.is_dir()]
        except OSError:
            children = []
        for child in children:
            size, files = _path_stats(child) if with_stats else (0, 0)
            entries.append(
                BackupEntry(
                    kind="addon_update",
                    path=child,
                    title=f"{server.addon_label}更新前的旧版本",
                    target=label,
                    created_at=_time_from_name(child.name, _mtime(child)),
                    size_bytes=size,
                    files=files,
                    restorable=True,
                    server_folder=server.folder,
                    target_dir=addons,
                )
            )

    # 服务端健康检查与 AI 诊断移出的文件
    backup_root = path / ".dkl-server-backups"
    if backup_root.is_dir():
        try:
            children = [item for item in backup_root.iterdir() if item.is_dir()]
        except OSError:
            children = []
        for child in children:
            size, files = _path_stats(child) if with_stats else (0, 0)
            is_ai = child.name.startswith("ai-")
            entries.append(
                BackupEntry(
                    kind="ai_server" if is_ai else "server_health",
                    path=child,
                    title=(
                        "AI 诊断移出的文件" if is_ai else "服务端检查移出的文件"
                    ),
                    target=label,
                    created_at=_time_from_name(child.name, _mtime(child)),
                    size_bytes=size,
                    files=files,
                    restorable=True,
                    server_folder=server.folder,
                    target_dir=addons,
                )
            )

    # 服务端世界/维度导入前的旧存档
    entries.extend(
        _scan_world_backups(
            path,
            label,
            with_stats=with_stats,
            server_folder=server.folder,
        )
    )
    # 保存服务端/插件配置时留下的 .bak
    entries.extend(
        _scan_server_config_backups(server, with_stats)
    )
    return entries


def _scan_server_config_backups(server, with_stats: bool) -> list[BackupEntry]:
    """服务端根目录、config 和 plugins 下的 ``*.bak`` 配置备份。"""
    from .server_config import SKIP_DIRS

    base = Path(server.path)
    if not base.is_dir():
        return []
    label = f"服务端 {server.name}"
    roots = [base / "config", base / "plugins"]
    paths: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = str(path)
        if key in seen:
            return
        seen.add(key)
        paths.append(path)

    try:
        for child in base.iterdir():
            if child.is_file() and child.name.endswith(".bak"):
                add(child)
    except OSError:
        pass
    for root in roots:
        if not root.is_dir():
            continue
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                depth = len(current.relative_to(root).parts)
                with os.scandir(current) as it:
                    for item in it:
                        try:
                            if item.is_dir(follow_symlinks=False):
                                if (
                                    depth < 4
                                    and not item.name.startswith(".")
                                    and item.name.lower() not in SKIP_DIRS
                                ):
                                    stack.append(Path(item.path))
                            elif (
                                item.is_file(follow_symlinks=False)
                                and item.name.endswith(".bak")
                            ):
                                add(Path(item.path))
                        except OSError:
                            continue
            except OSError:
                continue

    entries: list[BackupEntry] = []
    for path in paths:
        original = path.with_name(path.name[: -len(".bak")])
        size, files = _path_stats(path) if with_stats else (0, 0)
        try:
            relative = original.relative_to(base).as_posix()
        except ValueError:
            relative = original.name
        entries.append(
            BackupEntry(
                kind="server_config",
                path=path,
                title=f"{original.name} 的配置备份",
                target=label,
                created_at=_mtime(path),
                size_bytes=size,
                files=files,
                restorable=True,
                note=relative,
                server_folder=server.folder,
                payload={"target_path": original},
            )
        )
    return entries


def _scan_launcher(with_stats: bool) -> list[BackupEntry]:
    from .config import APP_DIR

    app_dir = Path(APP_DIR)
    root = app_dir / "updates"
    entries: list[BackupEntry] = []

    # 启动器配置：写入新配置前保留的上一份可用配置。
    config_backup = app_dir / "config.json.bak"
    if config_backup.is_file():
        size, files = _path_stats(config_backup) if with_stats else (0, 0)
        entries.append(
            BackupEntry(
                kind="launcher_config",
                path=config_backup,
                title="启动器配置备份",
                target="启动器",
                created_at=_mtime(config_backup),
                size_bytes=size,
                files=files,
                restorable=True,
                note="上一份可用设置",
                target_dir=app_dir,
                payload={"target_path": app_dir / "config.json"},
            )
        )

    if not root.is_dir():
        return entries
    try:
        children = [item for item in root.iterdir()]
    except OSError:
        return entries

    for child in children:
        if child.is_dir() and child.name.startswith("backup-"):
            version = child.name[len("backup-") :]
            version = _STAMP_RE.sub("", version).strip("-")
            size, files = _path_stats(child) if with_stats else (0, 0)
            entries.append(
                BackupEntry(
                    kind="launcher_update",
                    path=child,
                    title="启动器更新前的代码备份",
                    target=f"版本 {version}" if version else "启动器",
                    created_at=_time_from_name(child.name, _mtime(child)),
                    size_bytes=size,
                    files=files,
                    restorable=True,
                    target_dir=app_dir,
                    payload={"install_dir": app_dir},
                )
            )
        elif child.is_file() and child.name.startswith("DKL-") and child.name.endswith(
            "-update.zip"
        ):
            version = child.name[len("DKL-") : -len("-update.zip")]
            size = _mtime_size(child) if with_stats else 0
            entries.append(
                BackupEntry(
                    kind="launcher_package",
                    path=child,
                    title="启动器更新包",
                    target=f"版本 {version}" if version else "启动器",
                    created_at=_mtime(child),
                    size_bytes=size,
                    files=1,
                    restorable=False,
                    note="删除后下次更新会重新下载",
                    target_dir=app_dir,
                )
            )
        elif child.is_dir() and child.name.startswith("staging-"):
            size, files = _path_stats(child) if with_stats else (0, 0)
            if not files:
                continue
            entries.append(
                BackupEntry(
                    kind="launcher_staging",
                    path=child,
                    title="启动器更新残留",
                    target=child.name,
                    created_at=_mtime(child),
                    size_bytes=size,
                    files=files,
                    restorable=False,
                    note="更新中断留下的临时文件，可删除",
                    target_dir=app_dir,
                )
            )
    return entries


def scan_backups(
    config=None,
    version_ids: Iterable[str] | None = None,
    *,
    servers: Iterable | None = None,
    include_launcher: bool = True,
    with_stats: bool = True,
) -> list[BackupEntry]:
    """扫描全部备份；``with_stats=False`` 时跳过体积统计以加快启动。"""
    entries: list[BackupEntry] = []
    roots = _version_roots(config, version_ids)
    for version_id, game_dir in roots.items():
        if game_dir.is_dir():
            entries.extend(
                _scan_game_dir(game_dir, version_id, with_stats)
            )
    if servers is None:
        try:
            from .servers import scan_servers

            servers = scan_servers()
        except Exception:
            servers = []
    for server in servers:
        try:
            entries.extend(_scan_server(server, with_stats))
        except Exception:
            continue
    if include_launcher:
        try:
            entries.extend(_scan_launcher(with_stats))
        except Exception:
            pass
    entries.sort(key=lambda item: (item.created_at, str(item.path)), reverse=True)
    return entries


def summarize(entries: Iterable[BackupEntry]) -> tuple[int, int]:
    count = 0
    total = 0
    for entry in entries:
        count += 1
        total += max(0, int(entry.size_bytes or 0))
    return count, total


def size_text(value: int) -> str:
    return _size_text(value)


# ---------------------------------------------------------------------------
# 还原


def _restore_flat_files(backup_dir: Path, target_dir: Path) -> tuple[int, list[str]]:
    """把备份目录里的文件移回目标目录；同名文件先移进备份的 conflicts 目录。"""
    backup_dir = Path(backup_dir)
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    conflict_root = backup_dir / f"conflicts-{time.strftime('%Y%m%d-%H%M%S')}"
    restored = 0
    conflicts: list[str] = []
    try:
        children = sorted(backup_dir.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise BackupError(f"无法读取备份目录：{exc}") from exc
    for source in children:
        if not source.is_file():
            continue
        target = target_dir / source.name
        try:
            if target.exists():
                conflict_root.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(conflict_root / source.name))
                conflicts.append(source.name)
            shutil.move(str(source), str(target))
            restored += 1
        except OSError as exc:
            raise BackupError(f"还原 {source.name} 失败：{exc}") from exc
    if not restored and not conflicts:
        raise BackupError("备份目录里没有可还原的文件")
    return restored, conflicts


def _restore_optimized_mods(backup_dir: Path, game_dir: Path) -> tuple[int, list[str]]:
    """把一键优化还原时移出的 Mod/光影/材质移回对应目录。"""
    restored = 0
    conflicts: list[str] = []
    for name in ("mods", "shaderpacks", "resourcepacks"):
        source_dir = backup_dir / name
        if not source_dir.is_dir():
            continue
        count, skipped = _restore_flat_files(source_dir, game_dir / name)
        restored += count
        conflicts.extend(skipped)
    if not restored:
        raise BackupError("备份目录里没有可还原的文件")
    return restored, conflicts


def _restore_launcher_code(backup_dir: Path, install_dir: Path) -> int:
    from .updater import CODE_PATHS

    copied = 0
    for relative in CODE_PATHS:
        source = backup_dir / relative
        if not source.exists():
            continue
        destination = install_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(
                source,
                destination,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            for _root, _dirs, files in os.walk(source):
                copied += len(files)
        else:
            shutil.copy2(source, destination)
            copied += 1
    if not copied:
        raise BackupError("备份里没有启动器代码文件")
    return copied


def restore_entry(entry: BackupEntry, config=None, log: Callable[[str], None] | None = None) -> str:
    """还原一个备份条目，返回给界面展示的结果说明。"""
    kind = entry.kind
    if kind == "snapshot":
        if entry.game_dir is None:
            raise BackupError("不知道这个快照属于哪个游戏目录")
        count = restore_snapshot(entry.path, entry.game_dir, log)
        return f"已恢复 {count} 个文件到 {entry.target}。"

    if kind == "optimize":
        if config is None or not entry.version_id:
            raise BackupError("缺少版本或配置信息，无法还原一键优化")
        from .optimize import restore_optimization

        result = restore_optimization(entry.version_id, config)
        parts: list[str] = []
        if result.settings_restored:
            parts.append("内存/JVM 设置")
        if result.options_restored:
            parts.append("画面参数")
        if result.iris_restored:
            parts.append("光影配置")
        if result.moved_files:
            parts.append(f"移出 {len(result.moved_files)} 个优化 Mod")
        if result.kept_files:
            parts.append(f"{len(result.kept_files)} 个文件校验不一致已保留")
        message = "已还原" + ("：" + "、".join(parts) if parts else "")
        if result.errors:
            message += "。注意：" + "；".join(result.errors)
        return message + "。"

    if kind == "optimize_restored":
        if entry.game_dir is None:
            raise BackupError("不知道这些文件属于哪个游戏目录")
        count, conflicts = _restore_optimized_mods(entry.path, entry.game_dir)
        message = f"已移回 {count} 个文件。"
        if conflicts:
            message += f"同名文件 {len(conflicts)} 个已保存在备份目录的 conflicts 子目录。"
        return message

    if kind == "mod_repair":
        backup = load_repair(entry.path)
        if backup is None:
            raise BackupError("修复备份的清单已损坏，无法自动还原")
        restored, conflicts = restore_repair(backup)
        if not restored and conflicts:
            raise BackupError(
                "所有文件都与现有文件同名，没有还原任何内容"
            )
        message = f"已还原 {len(restored)} 个文件。"
        if conflicts:
            message += f"以下文件因同名未还原：{'、'.join(conflicts[:6])}"
            if len(conflicts) > 6:
                message += " 等"
        return message

    if kind in ("ai_game", "ai_server", "server_health", "mod_update", "addon_update"):
        if entry.target_dir is None:
            raise BackupError("不知道这个备份应该还原到哪里")
        count, conflicts = _restore_flat_files(entry.path, entry.target_dir)
        message = f"已还原 {count} 个文件到 {entry.target_dir.name}。"
        if conflicts:
            message += f"同名文件 {len(conflicts)} 个已保存在备份目录的 conflicts 子目录。"
        return message

    if kind == "world_import":
        target = Path(entry.payload.get("target_path") or "")
        if not target.name:
            raise BackupError("备份缺少目标路径")
        if target.exists():
            recycle_path(target)
        try:
            shutil.move(str(entry.path), str(target))
        except OSError as exc:
            raise BackupError(f"还原世界失败：{exc}") from exc
        return f"已恢复到 {target.name}（原同名内容已移入回收站）。"

    if kind == "launcher_update":
        install_dir = Path(
            entry.payload.get("install_dir") or entry.target_dir or ""
        )
        if not install_dir or not install_dir.is_dir():
            raise BackupError("找不到启动器安装目录")
        count = _restore_launcher_code(entry.path, install_dir)
        return f"已还原 {count} 个启动器代码文件，重启启动器后生效。"

    if kind == "server_config":
        target = Path(entry.payload.get("target_path") or "")
        if not target.name:
            raise BackupError("备份缺少目标路径")
        if target.exists():
            recycle_path(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(entry.path), str(target))
        except OSError as exc:
            raise BackupError(f"还原服务端配置失败：{exc}") from exc
        return (
            f"已恢复 {target.name}；"
            "如果服务端正在运行，请重启服务端后再确认效果。"
        )

    if kind == "launcher_config":
        target = Path(entry.payload.get("target_path") or "")
        if not target.name:
            raise BackupError("备份缺少目标路径")
        if target.exists():
            recycle_path(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(entry.path), str(target))
        except OSError as exc:
            raise BackupError(f"还原启动器配置失败：{exc}") from exc
        return f"已恢复启动器配置到 {target.name}，重启启动器后生效。"

    raise BackupError("这个备份不能自动还原，请打开目录手动处理")


# ---------------------------------------------------------------------------
# 删除


def delete_entry(entry: BackupEntry, recycle: Callable[[Path], None] = recycle_path) -> bool:
    """把备份移入回收站；路径已经不存在时视为成功。"""
    path = Path(entry.path)
    if not path.exists():
        return False
    recycle(path)
    if path.exists():
        raise BackupError(
            f"「{entry.title}」没有真正移入回收站，可能正被其他程序占用"
        )
    return True


def delete_entries(
    entries: Iterable[BackupEntry],
    recycle: Callable[[Path], None] = recycle_path,
) -> tuple[int, list[str]]:
    deleted = 0
    errors: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        key = str(Path(entry.path))
        if key in seen:
            continue
        seen.add(key)
        try:
            if delete_entry(entry, recycle):
                deleted += 1
        except Exception as exc:
            errors.append(f"{entry.title}（{entry.target}）：{exc}")
    return deleted, errors
