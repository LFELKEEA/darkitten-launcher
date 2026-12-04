"""服务端 Mod / 插件环境检查。

客户端 Mod 有 fabric.mod.json / mods.toml 可以读，服务端插件则靠
plugin.yml（Paper 还支持 paper-plugin.yml）。之前的服务端页面只有
“检查更新”，缺前置、重复插件、API 版本不对都只能等开服报错。

这里的检查同样保守：只根据 jar 里的声明和日志下结论，能自动处理的
只有“重复文件移入备份”和“缺失前置从 Modrinth 补装”，其余保留提示。
"""

from __future__ import annotations

import re
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .game_health import scan_logs, server_log_paths
from .mod_conflicts import ModDescriptor, ModIssue, scan_mod_issues
from .servers import AddonFile, ServerInfo, addons_dir, list_addons

_PLATFORM_PLUGINS = {
    "minecraft",
    "java",
    "paper",
    "spigot",
    "bukkit",
    "folia",
    "purpur",
    "spigot-api",
    "paper-api",
}
_MARKERS = ("paper-plugin.yml", "plugin.yml", "bungee.yml")
_BLOCK_MARKERS = {"|", ">", "|-", ">-", "|+", ">+"}


@dataclass
class PluginMeta:
    path: Path
    filename: str
    name: str = ""
    version: str = ""
    main_class: str = ""
    api_version: str = ""
    depend: list[str] = field(default_factory=list)
    softdepend: list[str] = field(default_factory=list)
    loadbefore: list[str] = field(default_factory=list)
    description: str = ""
    enabled: bool = True
    valid: bool = True
    error: str = ""

    @property
    def display(self) -> str:
        return self.name or Path(self.filename).stem


@dataclass
class ServerHealth:
    info: ServerInfo
    issues: list[ModIssue]
    plugins: list[PluginMeta] = field(default_factory=list)
    descriptors: list[ModDescriptor] = field(default_factory=list)
    missing_plugins: list[str] = field(default_factory=list)
    missing_mods: list[str] = field(default_factory=list)
    duplicates: dict[str, list[Path]] = field(default_factory=dict)
    log_issues: list[ModIssue] = field(default_factory=list)
    logs_checked: list[str] = field(default_factory=list)

    @property
    def errors(self) -> int:
        return sum(1 for item in self.issues if item.severity == "error")

    @property
    def warnings(self) -> int:
        return sum(1 for item in self.issues if item.severity == "warning")

    @property
    def auto_count(self) -> int:
        # duplicates 里存的就是要移走的文件，保留项不在其中。
        removable = sum(len(items) for items in self.duplicates.values())
        return removable + len(self.missing_plugins)


# ----------------------------------------------------------------------
# 极简 YAML：只解析 plugin.yml / paper-plugin.yml 需要的映射、列表和标量，
# 不引入 PyYAML，避免打包体积和额外依赖。

def _scalar(text: str) -> Any:
    text = str(text or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_scalar(item) for item in inner.split(",") if item.strip()]
    return text


def parse_yaml_lite(text: str) -> dict[str, Any]:
    lines: list[tuple[int, str]] = []
    for raw in str(text or "").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, raw.strip()))

    def parse_block(index: int, indent: int) -> tuple[int, Any]:
        if index >= len(lines) or lines[index][0] != indent:
            return index, None
        if lines[index][1].startswith("-"):
            items: list[Any] = []
            while (
                index < len(lines)
                and lines[index][0] == indent
                and lines[index][1].startswith("-")
            ):
                content = lines[index][1][1:].strip()
                index += 1
                if not content:
                    index, nested = parse_block(index, indent + 2)
                    items.append(nested)
                    continue
                if ":" in content:
                    key, _, value = content.partition(":")
                    entry: dict[str, Any] = {}
                    if value.strip():
                        entry[key.strip()] = _scalar(value)
                    else:
                        index, nested = parse_block(index, indent + 2)
                        entry[key.strip()] = nested
                    # 同一个列表项里后续的键（required: true 等）。
                    while (
                        index < len(lines)
                        and lines[index][0] == indent + 2
                        and not lines[index][1].startswith("-")
                    ):
                        sub_key, _, sub_value = lines[index][1].partition(":")
                        index += 1
                        if sub_value.strip():
                            entry[sub_key.strip()] = _scalar(sub_value)
                        else:
                            index, nested = parse_block(index, indent + 4)
                            entry[sub_key.strip()] = nested
                    items.append(entry)
                else:
                    items.append(_scalar(content))
            return index, items

        mapping: dict[str, Any] = {}
        while (
            index < len(lines)
            and lines[index][0] == indent
            and not lines[index][1].startswith("-")
        ):
            content = lines[index][1]
            key, _, value = content.partition(":")
            key = key.strip()
            value = value.strip()
            index += 1
            if not key:
                continue
            if value in _BLOCK_MARKERS:
                # 多行说明直接跳过，插件检查不需要正文。
                while index < len(lines) and lines[index][0] > indent:
                    index += 1
                mapping[key] = ""
            elif value:
                mapping[key] = _scalar(value)
            elif index < len(lines) and lines[index][0] > indent:
                index, nested = parse_block(index, lines[index][0])
                mapping[key] = nested
            else:
                mapping[key] = ""
        return index, mapping

    _, data = parse_block(0, 0)
    return data if isinstance(data, dict) else {}


def _as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


def read_plugin_meta(path: Path) -> PluginMeta | None:
    """读取插件描述；不是插件 jar 时返回 None。"""
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            target = next((name for name in _MARKERS if name in names), "")
            if not target:
                return None
            raw = archive.read(target).decode("utf-8", errors="replace")
    except Exception as exc:
        return PluginMeta(
            path=path,
            filename=path.name,
            enabled=not path.name.lower().endswith(".disabled"),
            valid=False,
            error=str(exc),
        )
    data = parse_yaml_lite(raw)
    depend = _as_list(data.get("depend"))
    softdepend = _as_list(data.get("softdepend"))
    dependencies = data.get("dependencies")
    if isinstance(dependencies, dict):
        # paper-plugin.yml 的依赖结构：dependencies.server / bootstrap 列表。
        for section in ("server", "bootstrap"):
            entries = dependencies.get(section)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                required = str(entry.get("required", "true")).strip().lower()
                if required in ("false", "no", "0"):
                    if name not in softdepend:
                        softdepend.append(name)
                elif name not in depend:
                    depend.append(name)
    name = str(data.get("name") or "").strip()
    main_class = str(data.get("main") or "").strip()
    valid = bool(name and main_class)
    return PluginMeta(
        path=path,
        filename=path.name,
        name=name,
        version=str(data.get("version") or "").strip(),
        main_class=main_class,
        api_version=str(data.get("api-version") or "").strip(),
        depend=depend,
        softdepend=softdepend,
        loadbefore=_as_list(data.get("loadbefore")),
        description=str(data.get("description") or "").strip(),
        enabled=not path.name.lower().endswith(".disabled"),
        valid=valid,
        error="" if valid else "plugin.yml 缺少 name 或 main",
    )


def _api_tuple(value: str) -> tuple[int, int] | None:
    match = re.match(r"(\d+)\.(\d+)", str(value or "").strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))


def _mc_tuple(version: str) -> tuple[int, int] | None:
    return _api_tuple(version)


def _jar_looks_like_mod(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except Exception:
        return False
    return (
        "fabric.mod.json" in names
        or "quilt.mod.json" in names
        or "META-INF/mods.toml" in names
        or "META-INF/neoforge.mods.toml" in names
    )


def _scan_plugin_issues(
    info: ServerInfo,
    addons: list[AddonFile],
) -> tuple[list[ModIssue], list[PluginMeta], list[str], dict[str, list[Path]]]:
    issues: list[ModIssue] = []
    plugins: list[PluginMeta] = []
    missing: list[str] = []
    duplicates: dict[str, list[Path]] = {}
    by_name: dict[str, list[PluginMeta]] = {}

    for addon in addons:
        meta = read_plugin_meta(addon.path)
        if meta is None:
            if _jar_looks_like_mod(addon.path):
                issues.append(
                    ModIssue(
                        severity="error",
                        title="把 Mod 放进了插件目录",
                        message=(
                            f"「{addon.filename}」是 Fabric/Forge/NeoForge Mod，"
                            "Paper/Spigot 服务端不能加载它。"
                            "请删除该文件，改在客户端 mods 目录使用，"
                            "或换用对应的服务端插件。"
                        ),
                        filename=addon.filename,
                    )
                )
            else:
                issues.append(
                    ModIssue(
                        severity="warning",
                        title="无法识别的服务端内容",
                        message=(
                            f"「{addon.filename}」里没有 plugin.yml，"
                            "可能不是插件，也可能是需要解压安装的内容。"
                        ),
                        filename=addon.filename,
                    )
                )
            continue
        plugins.append(meta)
        if not meta.valid:
            issues.append(
                ModIssue(
                    severity="error",
                    title="插件描述文件不完整",
                    message=(
                        f"「{meta.filename}」的 plugin.yml 无法读取或缺少 "
                        f"name / main：{meta.error}。建议重新下载该插件。"
                    ),
                    filename=meta.filename,
                )
            )
            continue
        key = meta.name.lower()
        by_name.setdefault(key, []).append(meta)

    installed = set(by_name)
    # 同一插件放了多个版本：保留最新修改的一个，其余建议移入备份。
    for key, group in by_name.items():
        if len(group) <= 1:
            continue
        ordered = sorted(
            group,
            key=lambda item: item.path.stat().st_mtime
            if item.path.exists()
            else 0,
            reverse=True,
        )
        keep = ordered[0]
        duplicates[keep.name] = [item.path for item in ordered[1:]]
        issues.append(
            ModIssue(
                severity="error",
                title="插件重复安装",
                message=(
                    f"「{keep.name}」有 {len(group)} 个文件同时存在，"
                    "服务端可能会随机加载其中一个。"
                    f"建议保留「{keep.filename}」，其余移入备份。"
                ),
                filename=keep.filename,
                related=[item.filename for item in ordered[1:]],
            )
        )

    server_api = _mc_tuple(info.mc_version)
    for meta in plugins:
        if not meta.valid:
            continue
        api = _api_tuple(meta.api_version)
        if server_api and api and api > server_api:
            issues.append(
                ModIssue(
                    severity="warning",
                    title="插件 API 版本高于服务端",
                    message=(
                        f"「{meta.name}」声明 api-version {meta.api_version}，"
                        f"当前服务端是 {info.mc_version}。"
                        "请升级服务端，或换用适配当前版本的插件。"
                    ),
                    filename=meta.filename,
                )
            )
        for dep in meta.depend:
            key = dep.lower()
            if key in _PLATFORM_PLUGINS or key in installed:
                continue
            if dep not in missing:
                missing.append(dep)
            issues.append(
                ModIssue(
                    severity="error",
                    title="缺少前置插件",
                    message=(
                        f"「{meta.name}」必需前置「{dep}」没有安装。"
                        "一键修复会按当前服务端版本从 Modrinth 查找并补装；"
                        "找不到时保留提示，不会乱装。"
                    ),
                    filename=meta.filename,
                )
            )

    return issues, plugins, missing, duplicates


def check_server_health(info: ServerInfo) -> ServerHealth:
    info = info
    directory = addons_dir(info)
    addons = list_addons(info)
    issues: list[ModIssue] = []
    descriptors: list[ModDescriptor] = []
    plugins: list[PluginMeta] = []
    missing_plugins: list[str] = []
    missing_mods: list[str] = []
    duplicates: dict[str, list[Path]] = {}

    if info.is_plugin_server:
        issues, plugins, missing_plugins, duplicates = _scan_plugin_issues(
            info, addons
        )
    else:
        try:
            issues, descriptors = scan_mod_issues(
                directory, target_loader=info.kind
            )
        except Exception as exc:
            issues = [
                ModIssue(
                    severity="error",
                    title="读取 Mod 失败",
                    message=f"扫描 {directory} 时出错：{exc}",
                )
            ]

    log_issues, log_missing, checked = scan_logs(server_log_paths(info.path))
    for issue in log_issues:
        issues.append(issue)
    if info.is_plugin_server:
        installed = {
            item.name.lower()
            for item in plugins
            if item.valid and item.name
        }
        for name in log_missing:
            key = name.lower()
            if key in _PLATFORM_PLUGINS or key in installed:
                continue
            if name not in missing_plugins:
                missing_plugins.append(name)
    else:
        missing_mods = list(log_missing)

    return ServerHealth(
        info=info,
        issues=issues,
        plugins=plugins,
        descriptors=descriptors,
        missing_plugins=missing_plugins,
        missing_mods=missing_mods,
        duplicates=duplicates,
        log_issues=log_issues,
        logs_checked=checked,
    )


# ----------------------------------------------------------------------
# 自动修复：重复文件移入备份、缺失插件从 Modrinth 补装。

def backup_addon_files(paths: list[Path], directory: Path) -> tuple[Path, list[Path]]:
    """把文件移进 .dkl-server-backups，不直接删除。"""
    directory = Path(directory)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = directory / ".dkl-server-backups" / stamp
    backup.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    for path in paths:
        path = Path(path)
        if not path.is_file():
            continue
        dest = backup / path.name
        if dest.exists():
            dest = backup / f"{path.stem}-{len(moved)}{path.suffix}"
        try:
            shutil.move(str(path), str(dest))
        except Exception:
            continue
        moved.append(dest)
    return backup, moved


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _pick_project(hits: list[dict], name: str) -> dict | None:
    target = _normalize(name)
    if not target:
        return None
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        if _normalize(hit.get("slug")) == target or _normalize(
            hit.get("title")
        ) == target:
            return hit
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = _normalize(hit.get("title"))
        slug = _normalize(hit.get("slug"))
        if target in title or target in slug or title in target or slug in target:
            return hit
    return None


def resolve_server_plugin(
    name: str, server_type: str, game_version: str
) -> tuple[dict, str] | None:
    """按插件名在 Modrinth 找项目与适配版本；不精确时宁可不装。"""
    from . import modrinth

    try:
        data = modrinth.search_server_addons(
            name, server_type=server_type, game_version=game_version, limit=6
        )
    except Exception:
        return None
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return None
    hit = _pick_project(hits, name)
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
    for version in versions:
        # 服务端插件常见 loaders 为 paper/spigot/bukkit，任何一个都接受。
        loaders = {
            str(item).lower() for item in version.get("loaders") or []
        }
        server = str(server_type or "").lower()
        if server in ("paper", "spigot") and not (
            loaders & {"paper", "spigot", "bukkit", "folia", "purpur"}
        ):
            continue
        if game_version and game_version not in {
            str(item) for item in version.get("game_versions") or []
        }:
            continue
        return version, str(hit.get("slug") or project_id)
    return None


def install_server_plugins(
    info: ServerInfo,
    names: list[str],
    progress_cb=None,
    cancel_event=None,
) -> tuple[list[str], list[str]]:
    """补装缺失插件，返回（成功安装的名称，错误说明）。"""
    from . import modrinth

    progress = progress_cb or (lambda percent, message: None)
    installed: list[str] = []
    errors: list[str] = []
    directory = addons_dir(info)
    pending = list(dict.fromkeys(str(name).strip() for name in names if str(name).strip()))
    total = max(1, len(pending))
    for index, name in enumerate(pending):
        if cancel_event is not None and cancel_event.is_set():
            errors.append("已取消")
            break
        progress(int(index * 100 / total), f"查找插件 {name}")
        found = resolve_server_plugin(name, info.kind, info.mc_version)
        if found is None:
            errors.append(
                f"没有找到适配 {info.mc_version} 的「{name}」，请手动安装"
            )
            continue
        version, _slug = found
        try:
            modrinth.download_mod_file(version, directory)
        except Exception as exc:
            errors.append(f"{name} 下载失败：{exc}")
            continue
        installed.append(name)
    progress(100, "插件处理完成")
    return installed, errors
