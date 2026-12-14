from __future__ import annotations

import hashlib
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .fsops import recycle_path
from .modrinth import (
    ModrinthError,
    download_mod_file,
    fetch_mod_versions,
    lookup_version_by_hash,
    primary_file,
    version_supports,
)
from .paths import version_game_dir
from .versions import ResolvedVersion, base_version, resolve_version

ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str], None]

CATEGORY_DIRS: dict[str, str] = {
    "saves": "saves",
    "config": "config",
    "resourcepacks": "resourcepacks",
    "shaderpacks": "shaderpacks",
}

CATEGORY_NAMES: dict[str, str] = {
    "saves": "存档",
    "config": "配置",
    "resourcepacks": "资源包",
    "shaderpacks": "光影",
    "mods": "模组",
    "options": "选项与服务器列表",
}

OPTION_FILES = ("options.txt", "optionsof.txt", "servers.dat")

DEFAULT_CATEGORIES = (
    "saves",
    "config",
    "resourcepacks",
    "shaderpacks",
    "mods",
    "options",
)


class MigrationError(Exception):
    pass


class MigrationCancelled(Exception):
    pass


@dataclass
class ModCandidate:
    path: Path
    filename: str
    disabled: bool
    size: int = 0
    sha1: str = ""

    @property
    def base_name(self) -> str:
        return self.filename[: -len(".disabled")] if self.disabled else self.filename

    @property
    def target_name(self) -> str:
        return self.base_name + (".disabled" if self.disabled else "")


@dataclass
class MigrationPlan:
    game_dir: Path
    source_id: str
    target_id: str
    source_mc: str
    target_mc: str
    source_loader: str
    target_loader: str
    source_dir: Path
    target_dir: Path
    categories: list[str]
    mods: list[ModCandidate] = field(default_factory=list)
    file_counts: dict[str, int] = field(default_factory=dict)
    total_files: int = 0
    total_bytes: int = 0
    conflicts: int = 0
    same_dir: bool = False
    content_id: str = ""


@dataclass
class MigrationReport:
    source_id: str
    target_id: str
    copied_files: int = 0
    skipped_files: int = 0
    matched_mods: int = 0
    copied_mods: int = 0
    skipped_mods: int = 0
    copied_bytes: int = 0
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"迁移 {self.copied_files} 个文件"]
        if self.matched_mods:
            parts.append(f"匹配 {self.matched_mods} 个 Mod")
        if self.copied_mods:
            parts.append(f"迁移 {self.copied_mods} 个 Mod")
        if self.skipped_files or self.skipped_mods:
            parts.append(f"跳过 {self.skipped_files + self.skipped_mods} 项")
        if self.warnings:
            parts.append(f"{len(self.warnings)} 条提醒")
        return "，".join(parts)


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise MigrationCancelled()


def _mc_version(resolved: ResolvedVersion) -> str:
    return base_version(resolved)


def _iter_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    result: list[Path] = []
    for path in root.rglob("*"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
        except OSError:
            continue
        result.append(path)
    return result


def _mod_candidates(source_dir: Path) -> list[ModCandidate]:
    mods_dir = source_dir / "mods"
    if not mods_dir.is_dir():
        return []
    result: list[ModCandidate] = []
    for path in sorted(mods_dir.iterdir(), key=lambda item: item.name.lower()):
        try:
            if path.is_symlink() or not path.is_file():
                continue
        except OSError:
            continue
        name = path.name
        disabled = name.lower().endswith(".jar.disabled")
        if not disabled and not name.lower().endswith(".jar"):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        result.append(
            ModCandidate(
                path=path,
                filename=name,
                disabled=disabled,
                size=size,
            )
        )
    return result


def _is_loader_profile(game_dir: Path, resolved: ResolvedVersion) -> bool:
    """该版本是否只描述加载器，自身没有游戏目录。"""
    if not resolved.loader:
        return False
    parent_id = str((resolved.raw or {}).get("inheritsFrom") or "")
    if not parent_id:
        return False
    try:
        parent = resolve_version(game_dir, parent_id)
    except Exception:
        return False
    return not parent.loader


def content_version_id(
    game_dir: Path, resolved: ResolvedVersion | None, fallback: str = ""
) -> str:
    """内容（存档/Mod/配置）实际所在的版本目录名。

    与 ``MainWindow.launch_profile`` 的 ``instance_id`` 同一套规则：纯加载器
    profile 自身不带游戏目录，内容在它继承的原版版本目录里；其余版本——包括
    PCL/HMCL 导出的全合并实例——游戏就跑在自己的目录里。用 ``base_version``
    反推会把全合并实例指向不存在的 ``versions/1.21.4``，迁移时扫到 0 个文件。
    """
    if resolved is None:
        return fallback
    if _is_loader_profile(game_dir, resolved):
        try:
            base = base_version(resolved)
        except Exception:
            base = ""
        return base or fallback
    return resolved.id or fallback


def _bound_loader(
    game_dir: Path,
    config,
    version_id: str,
    resolved: ResolvedVersion | None,
) -> str:
    """该版本实际会用的加载器名。

    原版版本自身没有加载器，加载器是通过 ``version_loaders`` 绑定上去的；
    迁移 Mod 时必须按绑定后的加载器去匹配，否则 A→B 会把源版本的 Mod
    原样丢进目标目录，游戏一启动就崩在加载阶段。
    """
    if resolved is not None and resolved.loader:
        return resolved.loader
    if config is None:
        return ""
    try:
        profile_id = config.loader_for(version_id)
    except Exception:
        return ""
    if not profile_id:
        return ""
    try:
        return resolve_version(game_dir, profile_id).loader
    except Exception:
        return ""


def collect_migration_plan(
    game_dir: Path,
    source_id: str,
    target_id: str = "",
    categories: list[str] | tuple[str, ...] | None = None,
    isolated: bool = True,
    content_id: str = "",
    config=None,
) -> MigrationPlan:
    game_dir = Path(game_dir)
    selected = [
        key
        for key in (categories or DEFAULT_CATEGORIES)
        if key in CATEGORY_DIRS or key in ("mods", "options")
    ]
    try:
        source_resolved = resolve_version(game_dir, source_id)
    except Exception as exc:
        raise MigrationError(f"无法读取源版本 {source_id}：{exc}") from exc

    target_resolved: ResolvedVersion | None = None
    if target_id:
        try:
            target_resolved = resolve_version(game_dir, target_id)
        except Exception as exc:
            raise MigrationError(f"无法读取目标版本 {target_id}：{exc}") from exc

    source_content = content_version_id(game_dir, source_resolved, source_id)
    if content_id:
        target_content = content_id
    elif target_resolved is not None:
        target_content = content_version_id(game_dir, target_resolved, target_id)
    else:
        target_content = source_content

    source_dir = version_game_dir(game_dir, source_content, isolated)
    target_dir = version_game_dir(game_dir, target_content, isolated)
    same_dir = bool(target_id or content_id) and (
        source_dir.resolve() == target_dir.resolve()
    )

    target_mc = _mc_version(target_resolved) if target_resolved else ""
    target_loader = (
        _bound_loader(game_dir, config, target_id, target_resolved)
        if target_id
        else ""
    )
    if content_id and not target_mc:
        # 加载器模式的预览阶段还没有 target_id，MC 版本取内容目录名。
        target_mc = target_content

    counts: dict[str, int] = {}
    total_bytes = 0
    total_files = 0
    conflicts = 0

    for key in selected:
        if key in CATEGORY_DIRS:
            files = _iter_files(source_dir / CATEGORY_DIRS[key])
            counts[key] = len(files)
            for path in files:
                try:
                    total_bytes += path.stat().st_size
                except OSError:
                    pass
                if target_id and not same_dir:
                    rel = path.relative_to(source_dir / CATEGORY_DIRS[key])
                    if (target_dir / CATEGORY_DIRS[key] / rel).exists():
                        conflicts += 1
            total_files += len(files)
        elif key == "options":
            files = [
                source_dir / name
                for name in OPTION_FILES
                if (source_dir / name).is_file()
            ]
            counts[key] = len(files)
            for path in files:
                try:
                    total_bytes += path.stat().st_size
                except OSError:
                    pass
                if target_id and not same_dir and (target_dir / path.name).exists():
                    conflicts += 1
            total_files += len(files)

    mods = _mod_candidates(source_dir) if "mods" in selected else []
    counts["mods"] = len(mods)
    total_files += len(mods)
    total_bytes += sum(mod.size for mod in mods)
    if target_id and not same_dir:
        target_mods = target_dir / "mods"
        conflicts += sum(1 for mod in mods if (target_mods / mod.target_name).exists())

    return MigrationPlan(
        game_dir=game_dir,
        source_id=source_id,
        target_id=target_id,
        source_mc=_mc_version(source_resolved),
        target_mc=target_mc,
        source_loader=_bound_loader(game_dir, config, source_id, source_resolved),
        target_loader=target_loader,
        source_dir=source_dir,
        target_dir=target_dir,
        categories=selected,
        mods=mods,
        file_counts=counts,
        total_files=total_files,
        total_bytes=total_bytes,
        conflicts=conflicts,
        same_dir=same_dir,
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


def _copy_file(source: Path, target: Path) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    try:
        return target.stat().st_size
    except OSError:
        return 0


def _copy_mod(mod: ModCandidate, target: Path) -> int:
    if target.exists():
        return 0
    return _copy_file(mod.path, target)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _matched_target_name(matched: dict, disabled: bool) -> str:
    """匹配到的 Modrinth 版本在目标目录里应使用的文件名。

    必须用下载件自己的文件名：Modrinth 的文件名里带具体的 MC/加载器版本
    （例如 ``xxx-1.21.4-fabric.jar``），改回源版本的名字会让游戏目录里
    出现一个名字与实际内容不符的 jar，用户会误以为没有迁移成功。
    """
    file = primary_file(matched) or {}
    name = Path(str(file.get("filename") or "")).name
    if not name:
        name = f"{matched.get('id', 'mod')}.jar"
    return name + (".disabled" if disabled else "")


def _source_is_matched_file(mod: ModCandidate, matched: dict) -> bool:
    """本地 jar 的 SHA-1 是否就是匹配版本的主文件。

    是的话不需要重新下载，直接复制/改名即可。很多 Mod 在升级加载器或
    MC 版本后，Modrinth 上匹配到的仍然是用户手里同一个文件。
    """
    file = primary_file(matched) or {}
    hashes = file.get("hashes") or {}
    sha1 = str(hashes.get("sha1") or "").strip().lower()
    if not sha1:
        return False
    if not mod.sha1:
        try:
            mod.sha1 = _sha1_file(mod.path)
        except OSError:
            return False
    return mod.sha1.lower() == sha1


def _find_compatible_mod(
    mod: ModCandidate,
    loader: str,
    mc_version: str,
    log: LogCallback,
) -> dict | None:
    if not loader or not mc_version:
        return None
    try:
        if not mod.sha1:
            mod.sha1 = _sha1_file(mod.path)
        cached = lookup_version_by_hash(mod.sha1)
    except Exception as exc:
        log(f"{mod.base_name}: 查询 Modrinth 失败（{exc}）")
        return None
    if isinstance(cached, dict) and version_supports(cached, loader, mc_version):
        return cached
    project_id = ""
    if isinstance(cached, dict):
        project_id = str(cached.get("project_id") or "")
        if not project_id:
            project_id = str(cached.get("projectId") or "")
    if not project_id:
        return None
    try:
        versions = fetch_mod_versions(project_id, loader, mc_version)
    except ModrinthError as exc:
        log(f"{mod.base_name}: 获取目标版本失败（{exc}）")
        return None
    if not versions:
        return None
    preferred = [version for version in versions if version_supports(version, loader, mc_version)]
    return preferred[0] if preferred else None


def _drop_source_mod(
    mod: ModCandidate,
    target_mods: Path,
    final: Path,
    log: LogCallback,
) -> None:
    """在源目录就是目标目录时，把被替换掉的旧 jar 收进回收站。

    不同目录迁移时源文件要保持不动（用户可能还要用原版本），所以只有
    ``mod.path`` 和目标落在同一个 mods 目录里才处理。否则游戏会同时读到
    带两个不同加载器标记的同一个 Mod，直接崩在加载阶段。
    """
    if _same_path(mod.path, final):
        return
    try:
        if mod.path.parent.resolve() != final.parent.resolve():
            return
    except OSError:
        return
    if not mod.path.exists():
        return
    try:
        recycle_path(mod.path)
        log(f"{mod.filename}: 已移入回收站（被 {final.name} 取代）")
    except Exception as exc:
        log(f"{mod.filename}: 旧文件未能移入回收站（{exc}），请手动删除")


def run_migration(
    plan: MigrationPlan,
    *,
    match_mods: bool = True,
    copy_unmatched: bool = True,
    overwrite: bool = False,
    progress_cb: ProgressCallback | None = None,
    log_cb: LogCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 8,
) -> MigrationReport:
    progress = progress_cb or (lambda p, m: None)
    log = log_cb or (lambda m: None)
    report = MigrationReport(source_id=plan.source_id, target_id=plan.target_id)

    # ---------------------------------------------------------------- 复制目录
    tasks: list[tuple[Path, Path, str]] = []
    if not plan.same_dir:
        for key in plan.categories:
            if key in CATEGORY_DIRS:
                root = plan.source_dir / CATEGORY_DIRS[key]
                for source in _iter_files(root):
                    rel = source.relative_to(root)
                    tasks.append(
                        (source, plan.target_dir / CATEGORY_DIRS[key] / rel, key)
                    )
            elif key == "options":
                for name in OPTION_FILES:
                    source = plan.source_dir / name
                    if source.is_file():
                        tasks.append((source, plan.target_dir / name, key))

    log(
        f"迁移计划：{plan.source_id}（MC {plan.source_mc}）→ "
        f"{plan.target_id or '（安装新加载器）'}"
        f" · {plan.total_files} 个文件 · {plan.total_bytes / 1024 / 1024:.1f} MB"
    )
    if plan.same_dir:
        log("源版本与目标版本共用同一个游戏目录，只重新匹配 Mod，不复制其他内容。")
    if plan.total_files == 0:
        log("没有找到可迁移的内容。")

    total_tasks = max(1, len(tasks))
    for index, (source, target, category) in enumerate(tasks):
        _check_cancel(cancel_event)
        progress(
            int(index * 60 / total_tasks),
            f"正在迁移{CATEGORY_NAMES.get(category, category)} "
            f"{index + 1}/{len(tasks)}",
        )
        try:
            if target.exists() and not overwrite:
                report.skipped_files += 1
                continue
            report.copied_bytes += _copy_file(source, target)
            report.copied_files += 1
        except Exception as exc:
            report.warnings.append(f"{source.name}: 复制失败（{exc}）")
            log(f"复制失败：{source}（{exc}）")

    progress(60, "内容复制完成，正在处理 Mod…")

    # ---------------------------------------------------------------- 迁移 Mod
    target_mods = plan.target_dir / "mods"
    mod_total = max(1, len(plan.mods))
    loader_key = str(plan.target_loader or "").strip().lower()
    for index, mod in enumerate(plan.mods):
        _check_cancel(cancel_event)
        percent = 60 + int(index * 36 / mod_total)
        progress(percent, f"正在处理 Mod {index + 1}/{len(plan.mods)} · {mod.base_name}")
        target = target_mods / mod.target_name

        matched: dict | None = None
        if match_mods:
            matched = _find_compatible_mod(mod, loader_key, plan.target_mc, log)

        if matched is not None:
            final_name = _matched_target_name(matched, mod.disabled)
            final = target_mods / final_name
            if final.exists() and not overwrite:
                report.matched_mods += 1
                report.skipped_mods += 1
                log(f"{mod.base_name}: 目标目录已有 {final_name}，跳过")
                continue
            try:
                log(
                    f"{mod.base_name}: 匹配到 MC {plan.target_mc} 的对应版本 "
                    f"{final_name}"
                )
                if _source_is_matched_file(mod, matched):
                    # 本地 jar 与匹配版本完全相同，直接复用，不再重新下载。
                    if _same_path(mod.path, final):
                        size = 0
                    else:
                        size = _copy_file(mod.path, final)
                    _drop_source_mod(mod, target_mods, final, log)
                    report.matched_mods += 1
                    report.copied_mods += 1
                    report.copied_bytes += size
                    log(f"{mod.base_name}: 本地文件已是目标版本，直接复用")
                    continue
                downloaded = download_mod_file(
                    matched,
                    target_mods,
                    progress_cb=lambda p, m, i=index: progress(
                        60 + int((i + p / 100.0) * 36 / mod_total), m
                    ),
                    cancel_event=cancel_event,
                    threads=threads,
                )
                if downloaded != final:
                    if _same_path(downloaded, mod.path):
                        # 极少数情况下匹配到的文件名与源文件同名，直接置位。
                        downloaded = downloaded.rename(final)
                    else:
                        if final.exists():
                            recycle_path(final)
                        downloaded = downloaded.rename(final)
                _drop_source_mod(mod, target_mods, final, log)
                report.matched_mods += 1
                report.copied_mods += 1
                continue
            except MigrationCancelled:
                raise
            except Exception as exc:
                message = f"{mod.base_name}: 下载匹配版本失败（{exc}）"
                report.warnings.append(message)
                log(message)

        if copy_unmatched:
            if target.exists() and not overwrite:
                report.skipped_mods += 1
                log(f"{mod.base_name}: 目标已有同名文件，跳过")
                continue
            if mod.disabled and (target_mods / mod.base_name).exists():
                # 目标里已有同名启用文件，不再额外放一个禁用副本。
                report.skipped_mods += 1
                log(f"{mod.base_name}: 目标已有启用版本，跳过禁用副本")
                continue
            try:
                size = _copy_mod(mod, target)
                report.copied_mods += 1
                report.copied_bytes += size
                reason = (
                    "未匹配到目标加载器/MC 版本"
                    if match_mods
                    else "未开启 Mod 匹配"
                )
                message = f"{mod.base_name}: {reason}，已保留原文件（可能不兼容）"
                report.warnings.append(message)
                log(message)
            except Exception as exc:
                report.warnings.append(f"{mod.base_name}: 复制失败（{exc}）")
                log(f"Mod 复制失败：{mod.base_name}（{exc}）")
        else:
            report.skipped_mods += 1
            message = f"{mod.base_name}: 未匹配到目标版本，已跳过"
            report.warnings.append(message)
            log(message)

    progress(100, "迁移完成")
    log(report.summary())
    return report
