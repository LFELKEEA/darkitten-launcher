from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .fsops import recycle_path
from .mod_conflicts import (
    LOADER_FAMILIES,
    PLATFORM_IDS,
    ModDescriptor,
    _owner_conflicts,
    _owner_dependencies,
    version_in_range,
)

BACKUP_DIR_NAME = ".dkl-mod-backups"
MANIFEST_NAME = "repair.json"
ACTIVE_STATES = ("pending", "launched", "verified", "failed", "partial")


class RepairError(RuntimeError):
    pass


@dataclass
class RepairAction:
    path: Path
    reason: str


@dataclass
class RepairBlocked:
    """无法靠移出文件解决的问题。能用 Modrinth 补的会带上 modid 与版本要求。"""

    message: str
    modid: str = ""
    version_range: str = ""
    owner: str = ""
    updatable: bool = False
    installable: bool = False


@dataclass
class RepairPlan:
    mods_dir: Path
    actions: list[RepairAction] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    blocked: list[RepairBlocked] = field(default_factory=list)
    updatable: list[str] = field(default_factory=list)

    @property
    def files(self) -> list[str]:
        return [item.path.name for item in self.actions]

    @property
    def installable(self) -> list[RepairBlocked]:
        return [item for item in self.blocked if item.installable]

    @property
    def manual(self) -> list[RepairBlocked]:
        return [
            item
            for item in self.blocked
            if not item.installable and not item.updatable
        ]

    @property
    def auto_count(self) -> int:
        """一键解决实际能处理的项数：移出文件 + 补装前置 + 更新前置。"""
        return len(self.actions) + len(self.installable) + len(self.updatable)


@dataclass
class RepairFile:
    name: str
    backup_name: str
    size: int
    sha1: str
    reason: str


@dataclass
class RepairBackup:
    directory: Path
    mods_dir: Path
    created_at: str
    state: str = "pending"
    files: list[RepairFile] = field(default_factory=list)
    launched_at: str = ""
    finished_at: str = ""
    exit_code: int | None = None
    runtime_seconds: float | None = None
    note: str = ""

    @property
    def manifest_path(self) -> Path:
        return self.directory / MANIFEST_NAME


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _backup_root(mods_dir: Path) -> Path:
    return Path(mods_dir).parent / BACKUP_DIR_NAME


def _sha1(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_manifest(backup: RepairBackup) -> None:
    data = {
        "version": 1,
        "mods_dir": str(backup.mods_dir),
        "created_at": backup.created_at,
        "state": backup.state,
        "launched_at": backup.launched_at,
        "finished_at": backup.finished_at,
        "exit_code": backup.exit_code,
        "runtime_seconds": backup.runtime_seconds,
        "note": backup.note,
        "files": [
            {
                "name": item.name,
                "backup_name": item.backup_name,
                "size": item.size,
                "sha1": item.sha1,
                "reason": item.reason,
            }
            for item in backup.files
        ],
    }
    backup.directory.mkdir(parents=True, exist_ok=True)
    temp = backup.manifest_path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temp.replace(backup.manifest_path)


def load_repair(backup_dir: Path) -> RepairBackup | None:
    backup_dir = Path(backup_dir)
    manifest = backup_dir / MANIFEST_NAME
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        files = [
            RepairFile(
                name=str(item.get("name") or ""),
                backup_name=str(item.get("backup_name") or ""),
                size=int(item.get("size") or 0),
                sha1=str(item.get("sha1") or ""),
                reason=str(item.get("reason") or ""),
            )
            for item in data.get("files") or []
            if isinstance(item, dict)
        ]
        return RepairBackup(
            directory=backup_dir,
            mods_dir=Path(str(data.get("mods_dir") or "")),
            created_at=str(data.get("created_at") or ""),
            state=str(data.get("state") or "pending"),
            files=files,
            launched_at=str(data.get("launched_at") or ""),
            finished_at=str(data.get("finished_at") or ""),
            exit_code=(
                int(data["exit_code"])
                if data.get("exit_code") is not None
                else None
            ),
            runtime_seconds=(
                float(data["runtime_seconds"])
                if data.get("runtime_seconds") is not None
                else None
            ),
            note=str(data.get("note") or ""),
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def latest_repair(mods_dir: Path) -> RepairBackup | None:
    mods_dir = Path(mods_dir)
    root = _backup_root(mods_dir)
    if not root.is_dir():
        return None
    target = mods_dir.resolve()
    found: list[RepairBackup] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        backup = load_repair(child)
        if backup is None or backup.state not in ACTIVE_STATES:
            continue
        try:
            if backup.mods_dir.resolve() != target:
                continue
        except OSError:
            continue
        found.append(backup)
    if not found:
        return None
    found.sort(key=lambda item: item.created_at, reverse=True)
    return found[0]


def _version_key(desc: ModDescriptor, path: Path) -> tuple:
    parts = tuple(
        int(item) for item in re.findall(r"\d+", desc.version)[:4]
    )
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (parts, len(desc.modids), mtime)


def _loader_compatible(desc: ModDescriptor, compatible: set[str]) -> bool:
    supported = {item.lower() for item in desc.loaders}
    return bool(supported & compatible)


def _add_action(
    actions: dict[Path, RepairAction], path: Path, reason: str
) -> None:
    existing = actions.get(path)
    if existing is None:
        actions[path] = RepairAction(path=path, reason=reason)
    elif reason not in existing.reason:
        existing.reason = f"{existing.reason}；{reason}"


def build_repair_plan(
    mods_dir: Path,
    descriptors: list[ModDescriptor],
    target_loader: str = "",
) -> RepairPlan:
    """根据检查结果生成“移出文件”的修复计划，不执行任何写操作。"""
    mods_dir = Path(mods_dir)
    plan = RepairPlan(mods_dir=mods_dir)
    actions: dict[Path, RepairAction] = {}
    valid: list[ModDescriptor] = []

    for desc in descriptors:
        if not desc.path.exists():
            continue
        if not desc.valid:
            _add_action(actions, desc.path, "无法读取 Mod 元数据")
            continue
        valid.append(desc)

    wanted = target_loader.strip().lower()
    compatible = LOADER_FAMILIES.get(wanted)
    if compatible:
        for desc in valid:
            if desc.loaders and not _loader_compatible(desc, compatible):
                _add_action(
                    actions,
                    desc.path,
                    f"加载器不匹配：当前 {target_loader}，文件是 {desc.loader or '未知'}",
                )
    else:
        if not wanted:
            families = {
                "fabric"
                for desc in valid
                if any(item in ("Fabric", "Quilt") for item in desc.loaders)
            }
            if families and any(
                item in ("Forge", "NeoForge")
                for desc in valid
                for item in desc.loaders
            ):
                plan.skipped.append(
                    "同时存在 Fabric 与 Forge 系 Mod，但当前版本没有识别到加载器，"
                    "无法判断该保留哪一边；请先在加载器页面完成配置。"
                )

    remaining = [item for item in valid if item.path not in actions]

    # 重复 modId：保留版本号最高（同版本则文件更新）的一个。
    provider_files: dict[str, list[ModDescriptor]] = {}
    for desc in remaining:
        for modid in desc.modids:
            provider_files.setdefault(modid.lower(), []).append(desc)
    keepers: dict[str, ModDescriptor] = {}
    duplicates = {
        modid: group
        for modid, group in provider_files.items()
        if len(group) > 1
    }
    for modid, group in duplicates.items():
        keeper = max(group, key=lambda item: _version_key(item, item.path))
        keepers[modid] = keeper
        for desc in group:
            if desc is keeper:
                continue
            _add_action(
                actions,
                desc.path,
                f"重复提供 modId「{modid}」，保留 {keeper.path.name}",
            )

    # 如果某个文件被判定移出，却是另一组重复 ID 的保留项，就不动它，
    # 避免修好一个冲突又拆掉另一个。
    marked = set(actions)
    protected: set[Path] = set()
    for desc in remaining:
        if desc.path not in marked:
            continue
        if any(
            keepers.get(modid.lower()) is desc for modid in desc.modids
        ):
            protected.add(desc.path)
    for path in protected:
        actions.pop(path, None)
        plan.skipped.append(
            f"{path.name} 同时参与多组重复 modId，自动处理可能破坏另一组，"
            "已跳过；请在列表里手动选择保留版本。"
        )

    remaining = [item for item in valid if item.path not in actions]

    # 重建“谁提供了什么”，并记录哪些文件被别的 Mod 强制依赖。
    provided: dict[str, tuple[ModDescriptor, str]] = {}
    for desc in remaining:
        for modid in desc.modids:
            provided.setdefault(modid.lower(), (desc, desc.version))
    for desc in remaining:
        for modid, version in desc.nested_provides.items():
            provided.setdefault(modid.lower(), (desc, version))
    required_by: dict[str, set[Path]] = {}
    for desc in remaining:
        for dep in _owner_dependencies(desc, target_loader):
            if not dep.mandatory:
                continue
            key = dep.modid.lower()
            if key in PLATFORM_IDS:
                continue
            required_by.setdefault(key, set()).add(desc.path)

    def needed(desc: ModDescriptor) -> bool:
        keys = [item.lower() for item in desc.modids]
        keys.extend(item.lower() for item in desc.nested_provides)
        return any(
            required_by.get(key, set()) - {desc.path} for key in keys
        )

    seen_pairs: set[tuple[str, str]] = set()
    for owner in remaining:
        for conflict in _owner_conflicts(owner, target_loader):
            key = str(conflict.modid or "").strip().lower()
            if not key or key in PLATFORM_IDS:
                continue
            entry = provided.get(key)
            if entry is None or entry[0] is owner:
                continue
            provider, provider_version = entry
            if not version_in_range(provider_version, conflict.version_range):
                continue
            pair = (owner.path.name.lower(), provider.path.name.lower())
            if pair in seen_pairs or (pair[1], pair[0]) in seen_pairs:
                continue
            seen_pairs.add(pair)
            range_text = (
                f" {conflict.version_range}" if conflict.version_range else ""
            )
            if needed(provider) and needed(owner):
                plan.skipped.append(
                    f"{owner.name} 与 {provider.name} 互相被其他 Mod 依赖，"
                    f"冲突「{conflict.modid}」{range_text} 需要手动取舍。"
                )
                continue
            target = owner if needed(provider) else provider
            other = provider if target is owner else owner
            _add_action(
                actions,
                target.path,
                f"解决冲突：{owner.name} 声明与「{conflict.modid}」"
                f"{range_text} 不兼容，移出 {target.path.name}（保留 {other.name}）",
            )

    # 缺前置 / 前置版本不符无法靠“移出文件”解决，明确告诉用户。
    for desc in remaining:
        for dep in _owner_dependencies(desc, target_loader):
            if not dep.mandatory or dep.modid.lower() in PLATFORM_IDS:
                continue
            entry = provided.get(dep.modid.lower())
            if entry is None:
                message = (
                    f"{desc.name} 缺少前置「{dep.modid}」，需要下载安装，"
                    "不能通过移出文件解决。"
                )
                plan.skipped.append(message)
                plan.blocked.append(
                    RepairBlocked(
                        message=message,
                        modid=dep.modid,
                        version_range=dep.version_range,
                        owner=desc.path.name,
                        installable=True,
                    )
                )
                continue
            provider, provider_version = entry
            if (
                dep.version_range
                and provider_version
                and not version_in_range(provider_version, dep.version_range)
            ):
                message = (
                    f"{desc.name} 要求 {dep.modid} {dep.version_range}，"
                    f"当前是 {provider_version}；请更新前置而不是移出文件。"
                )
                plan.skipped.append(message)
                plan.blocked.append(
                    RepairBlocked(
                        message=message,
                        modid=dep.modid,
                        version_range=dep.version_range,
                        owner=provider.path.name,
                        updatable=True,
                    )
                )
                if provider.path.name not in plan.updatable:
                    plan.updatable.append(provider.path.name)

    plan.actions = list(actions.values())
    plan.actions.sort(key=lambda item: item.path.name.lower())
    return plan


def apply_repair(mods_dir: Path, actions: list[RepairAction]) -> RepairBackup:
    mods_dir = Path(mods_dir)
    actions = [item for item in actions if item.path.exists()]
    if not actions:
        raise RepairError("没有可以自动修复的文件")

    root = _backup_root(mods_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = root / f"{stamp}-{uuid.uuid4().hex[:6]}"
    backup = RepairBackup(
        directory=backup_dir,
        mods_dir=mods_dir,
        created_at=_now(),
    )
    moved: list[tuple[Path, Path]] = []
    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
        used_names: set[str] = set()
        for action in actions:
            source = action.path
            try:
                source.resolve().relative_to(mods_dir.resolve())
            except (OSError, ValueError):
                continue
            name = source.name
            backup_name = name
            counter = 1
            while backup_name.lower() in used_names:
                backup_name = f"{source.stem}-{counter}{source.suffix}"
                counter += 1
            used_names.add(backup_name.lower())
            size = source.stat().st_size
            sha1 = _sha1(source)
            destination = backup_dir / backup_name
            shutil.move(str(source), str(destination))
            moved.append((source, destination))
            backup.files.append(
                RepairFile(
                    name=name,
                    backup_name=backup_name,
                    size=size,
                    sha1=sha1,
                    reason=action.reason,
                )
            )
        if not backup.files:
            raise RepairError("没有文件被移入备份")
        backup.state = "pending"
        _write_manifest(backup)
        return backup
    except Exception:
        for source, destination in reversed(moved):
            try:
                if destination.exists() and not source.exists():
                    shutil.move(str(destination), str(source))
            except OSError:
                pass
        try:
            if backup_dir.exists():
                shutil.rmtree(backup_dir)
        except OSError:
            pass
        raise


@dataclass
class DependencyFix:
    modid: str
    version_label: str = ""
    path: Path | None = None
    message: str = ""


def resolve_dependencies(
    mods_dir: Path,
    plan: RepairPlan,
    game_version: str = "",
    loader: str = "",
    *,
    progress_cb=None,
    cancel_event=None,
) -> tuple[list[DependencyFix], list[str]]:
    """按检查结果补齐缺失的前置、升级版本不符的前置。

    只在能明确找到与当前游戏版本和加载器都匹配的文件时才下载；找不准就
    原样保留提示，交给用户手动处理，绝不猜一个文件塞进 mods。
    """
    from .mod_updates import check_mod_update, apply_mod_update
    from . import modrinth

    mods_dir = Path(mods_dir)
    progress = progress_cb or (lambda percent, message: None)
    done: list[DependencyFix] = []
    errors: list[str] = []
    if cancel_event is not None and cancel_event.is_set():
        return done, ["已取消"]

    missing: dict[str, RepairBlocked] = {}
    for item in plan.installable:
        missing.setdefault(item.modid.lower(), item)
    upgradable = set(plan.updatable)

    # 1) 更新版本不符的前置：复用已有的更新检查，它本身就会校验加载器与版本。
    if upgradable:
        from .mods import list_mods

        targets = [
            mod
            for mod in list_mods(mods_dir)
            if mod.filename in upgradable or mod.name in upgradable
        ]
        total = len(targets)
        for index, mod in enumerate(targets):
            if cancel_event is not None and cancel_event.is_set():
                errors.append("已取消")
                break
            progress(
                int(index * 50 / max(1, total)),
                f"检查 {mod.name} 的新版本",
            )
            try:
                update = check_mod_update(mod, game_version, loader)
            except Exception as exc:
                errors.append(f"{mod.name}：{exc}")
                continue
            if update is None:
                errors.append(
                    f"{mod.name} 没有找到适配 {game_version} 的更新，请手动更换"
                )
                continue
            try:
                path = apply_mod_update(update, mods_dir)
            except Exception as exc:
                errors.append(f"{mod.name} 更新失败：{exc}")
                continue
            done.append(
                DependencyFix(
                    modid=update.mod.name,
                    version_label=update.version_label,
                    path=path,
                    message=f"{update.mod.name} 已更新到 {update.version_label}",
                )
            )

    # 2) 补装缺失的前置。
    installed_ids = {item.lower() for item in _installed_modids(mods_dir)}
    for index, (key, item) in enumerate(missing.items()):
        if cancel_event is not None and cancel_event.is_set():
            errors.append("已取消")
            break
        if key in installed_ids:
            continue
        progress(
            50 + int(index * 50 / max(1, len(missing))),
            f"查找前置 {item.modid}",
        )
        try:
            version = _best_dependency_version(item.modid, game_version, loader)
        except Exception as exc:
            errors.append(f"{item.modid}：{exc}")
            continue
        if version is None:
            errors.append(
                f"没有找到适配 {game_version or '当前版本'} 的「{item.modid}」，"
                "请在 Mod 搜索页手动安装"
            )
            continue
        try:
            path = modrinth.download_mod_file(version, mods_dir)
        except Exception as exc:
            errors.append(f"{item.modid} 下载失败：{exc}")
            continue
        done.append(
            DependencyFix(
                modid=item.modid,
                version_label=str(
                    version.get("version_number") or version.get("id") or ""
                ),
                path=path,
                message=f"已安装前置「{item.modid}」",
            )
        )
    progress(100, "前置处理完成")
    return done, errors


def _installed_modids(mods_dir: Path) -> list[str]:
    from .mod_conflicts import scan_mod_issues

    try:
        _issues, descriptors = scan_mod_issues(mods_dir)
    except Exception:
        return []
    result: list[str] = []
    for desc in descriptors:
        result.extend(desc.modids)
        result.extend(desc.nested_provides)
    return result


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _match_project(hits: list, query: str) -> dict | None:
    """先找完全同名，再接受明显的包含关系；其余一律不猜。"""
    target = _normalize_name(query)
    if not target:
        return None
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        if _normalize_name(hit.get("slug")) == target or _normalize_name(
            hit.get("title")
        ) == target:
            return hit
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = _normalize_name(hit.get("title"))
        slug = _normalize_name(hit.get("slug"))
        if target in title or target in slug or title in target or slug in target:
            return hit
    return None


def _best_plugin_version(
    name: str, server_type: str, game_version: str
) -> dict | None:
    from . import modrinth

    try:
        data = modrinth.search_server_addons(
            name,
            server_type=server_type,
            game_version=game_version,
            limit=8,
        )
    except Exception:
        return None
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return None
    hit = _match_project(hits, name)
    if hit is None:
        return None
    project_id = str(hit.get("project_id") or hit.get("slug") or "")
    if not project_id:
        return None
    try:
        versions = modrinth.fetch_server_addon_versions(
            project_id, server_type, game_version
        )
    except Exception:
        return None
    server = str(server_type or "").lower()
    for version in versions:
        loaders = {
            str(item).lower() for item in version.get("loaders") or []
        }
        if server in ("paper", "spigot") and not (
            loaders & {"paper", "spigot", "bukkit", "folia", "purpur"}
        ):
            continue
        if game_version and game_version not in {
            str(item) for item in version.get("game_versions") or []
        }:
            continue
        return version
    return None


def _best_dependency_version(
    modid: str, game_version: str, loader: str
) -> dict | None:
    """先按 modId 反查 Modrinth 项目，再挑一个同时满足版本与加载器的文件。"""
    from . import modrinth

    key = str(loader or "").lower()
    if key in ("paper", "spigot"):
        return _best_plugin_version(modid, key, game_version)
    try:
        data = modrinth.search_mods(
            modid, loader=loader, game_version=game_version, limit=8
        )
    except Exception:
        return None
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return None
    hit = _match_project(hits, modid)
    if hit is None:
        return None
    project_id = str(hit.get("project_id") or hit.get("slug") or "")
    if not project_id:
        return None
    try:
        versions = modrinth.fetch_mod_versions(
            project_id, loader, game_version
        )
    except Exception:
        return None
    for version in versions:
        if modrinth.version_supports(version, loader, game_version):
            return version
    return versions[0] if versions else None


def restore_repair(
    backup: RepairBackup,
) -> tuple[list[str], list[str]]:
    """把备份文件移回 mods 目录；遇到同名文件绝不覆盖。"""
    restored: list[str] = []
    conflicts: list[str] = []
    backup_root = backup.directory.resolve()
    mods_root = backup.mods_dir.resolve()
    for item in backup.files:
        source = backup.directory / item.backup_name
        target = backup.mods_dir / item.name
        try:
            if source.resolve().parent != backup_root:
                continue
            if target.resolve().parent != mods_root:
                continue
        except OSError:
            continue
        if not source.exists():
            continue
        if target.exists():
            conflicts.append(item.name)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            restored.append(item.name)
        except OSError:
            conflicts.append(item.name)
    if conflicts:
        backup.state = "partial"
        backup.note = "以下文件因同名而未还原：" + "、".join(conflicts)
    else:
        backup.state = "restored"
        backup.note = ""
    try:
        _write_manifest(backup)
    except OSError:
        pass
    return restored, conflicts


def mark_repair_launched(mods_dir: Path) -> None:
    backup = latest_repair(mods_dir)
    if backup is None or backup.state == "verified":
        return
    backup.state = "launched"
    backup.launched_at = _now()
    try:
        _write_manifest(backup)
    except OSError:
        pass


def mark_repair_finished(
    mods_dir: Path, exit_code: int, runtime_seconds: float
) -> None:
    backup = latest_repair(mods_dir)
    if backup is None or backup.state not in ("pending", "launched", "failed"):
        return
    backup.finished_at = _now()
    backup.exit_code = int(exit_code)
    backup.runtime_seconds = round(float(runtime_seconds), 1)
    if exit_code != 0:
        backup.state = "failed"
        backup.note = "上次启动异常退出，建议还原备份后排查。"
    elif runtime_seconds >= 20:
        backup.state = "verified"
        backup.note = "游戏已正常运行，备份可以删除了。"
    else:
        backup.state = "launched"
        backup.note = "这次运行时间较短，请再启动一次确认。"
    try:
        _write_manifest(backup)
    except OSError:
        pass


def delete_repair_backup(
    backup: RepairBackup, recycle=recycle_path
) -> None:
    if backup.state != "verified":
        raise RepairError("请先启动一次游戏，确认没有问题后再删除备份")
    if not backup.directory.exists():
        return
    recycle(backup.directory)
