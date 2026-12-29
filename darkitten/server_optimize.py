"""服务端一键性能优化：推荐内存、服务端 JVM 参数与优化 Mod。

客户端优化只装渲染与客户端逻辑优化；服务端不装 Embeddium / Sodium /
ImmediatelyFast 这类客户端渲染 Mod，避免把纯客户端 Mod 塞进服务端。
Paper / Spigot 插件服务端不加载 Mod，只调整内存与 JVM 参数。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .game_context import file_sha1, loader_key
from .optimize import (
    InstalledOptimization,
    OptimizationMod,
    _ModInstaller,
    _dedupe_installed,
    _present_mods,
    _state_dir,
    _state_path,
    install_optimization_mods,
    mc_in_range,
    system_memory_mb,
    system_memory_status,
)
from .servers import SERVER_NAMES, ServerInfo, addons_dir, save_server

ProgressCallback = Callable[[int, str], None]

# Aikar 的服务端 G1 参数（MC 服务端社区长期使用的一套公开推荐）。
SERVER_JVM_ARGS = (
    "-XX:+UseG1GC -XX:+ParallelRefProcEnabled -XX:MaxGCPauseMillis=200 "
    "-XX:+UnlockExperimentalVMOptions -XX:+DisableExplicitGC -XX:+AlwaysPreTouch "
    "-XX:G1NewSizePercent=30 -XX:G1MaxNewSizePercent=40 -XX:G1HeapRegionSize=8M "
    "-XX:G1ReservePercent=20 -XX:G1HeapWastePercent=5 -XX:G1MixedGCCountTarget=4 "
    "-XX:InitiatingHeapOccupancyPercent=15 -XX:G1MixedGCLiveThresholdPercent=90 "
    "-XX:G1RSetUpdatingPauseTimePercent=5 -XX:SurvivorRatio=32 "
    "-XX:+PerfDisableSharedMem -XX:MaxTenuringThreshold=1"
)

_FABRIC_SERVER_MODS = (
    OptimizationMod(
        "lithium",
        "Lithium",
        "优化服务端逻辑刻与实体、方块更新，减少 MSPT 抖动。",
        tokens=("lithium",),
    ),
    OptimizationMod(
        "ferrite-core",
        "FerriteCore",
        "降低模型与方块状态的内存占用。",
        tokens=("ferrite",),
    ),
    OptimizationMod(
        "modernfix",
        "ModernFix",
        "加快启动并处理部分内存泄漏；新版由社区分支接续。",
        tokens=("modernfix",),
    ),
    OptimizationMod(
        "ksyxis",
        "Ksyxis",
        "加速世界加载，减少启动时的区块开销。",
        tokens=("ksyxis",),
    ),
    OptimizationMod(
        "clumps",
        "Clumps",
        "合并经验球，降低大量掉落物时的实体开销。",
        tokens=("clumps",),
    ),
)

_FORGE_SERVER_MODS = (
    OptimizationMod(
        "ferrite-core",
        "FerriteCore",
        "降低模型与方块状态的内存占用。",
        tokens=("ferrite",),
        mc_max="1.20.1",
    ),
    OptimizationMod(
        "modernfix",
        "ModernFix",
        "加快启动并处理部分内存泄漏。",
        tokens=("modernfix",),
        mc_max="1.20.2",
    ),
    OptimizationMod(
        "canary",
        "Canary",
        "Forge 端的逻辑刻优化，减少不必要的方块与实体更新。",
        tokens=("canary",),
        mc_max="1.20.4",
    ),
    OptimizationMod(
        "radium",
        "Radium",
        "Lithium 的 Forge 移植，优化游戏逻辑刻。",
        tokens=("radium",),
        mc_min="1.20",
        mc_max="1.20.1",
    ),
    OptimizationMod(
        "saturn",
        "Saturn",
        "降低内存占用与分配压力。",
        tokens=("saturn",),
        mc_max="1.20.6",
    ),
    OptimizationMod(
        "ksyxis",
        "Ksyxis",
        "加速世界加载，减少启动时的区块开销。",
        tokens=("ksyxis",),
    ),
    OptimizationMod(
        "clumps",
        "Clumps",
        "合并经验球，降低大量掉落物时的实体开销。",
        tokens=("clumps",),
    ),
)

_NEOFORGE_SERVER_MODS = (
    OptimizationMod(
        "ferrite-core",
        "FerriteCore",
        "降低模型与方块状态的内存占用。",
        tokens=("ferrite",),
    ),
    OptimizationMod(
        "modernfix",
        "ModernFix",
        "加快启动并处理部分内存泄漏；新版由社区分支接续。",
        tokens=("modernfix",),
    ),
    OptimizationMod(
        "radium",
        "Radium",
        "Lithium 的 NeoForge 移植，优化游戏逻辑刻。",
        tokens=("radium",),
        mc_max="1.21.1",
    ),
    OptimizationMod(
        "saturn",
        "Saturn",
        "降低内存占用与分配压力。",
        tokens=("saturn",),
        mc_min="1.21.1",
        mc_max="1.21.1",
    ),
    OptimizationMod(
        "ksyxis",
        "Ksyxis",
        "加速世界加载，减少启动时的区块开销。",
        tokens=("ksyxis",),
    ),
    OptimizationMod(
        "clumps",
        "Clumps",
        "合并经验球，降低大量掉落物时的实体开销。",
        tokens=("clumps",),
    ),
)

SERVER_CATALOG: dict[str, tuple[OptimizationMod, ...]] = {
    "fabric": _FABRIC_SERVER_MODS,
    "forge": _FORGE_SERVER_MODS,
    "neoforge": _NEOFORGE_SERVER_MODS,
}


def server_catalog_for(kind: str, mc_version: str = "") -> tuple[OptimizationMod, ...]:
    mods = SERVER_CATALOG.get(str(kind or "").strip().lower(), ())
    if not mc_version:
        return mods
    return tuple(mod for mod in mods if mc_in_range(mc_version, mod))


def recommend_server_memory_mb(
    total_ram_mb: int,
    kind: str = "",
    addon_count: int = 0,
    *,
    available_ram_mb: int = 0,
) -> int:
    """服务端要同时给系统、客户端和其它程序留余量，比例比客户端更保守。"""
    total = max(2048, int(total_ram_mb or 8192))
    if total <= 4096:
        budget = int(total * 0.50)
    elif total <= 8192:
        budget = int(total * 0.45)
    elif total <= 16384:
        budget = int(total * 0.40)
    else:
        budget = int(total * 0.35)
    available = int(available_ram_mb or 0)
    if available > 0:
        # 服务端往往与客户端同时运行，可用内存里再留 2 GB 给系统与客户端。
        available_budget = max(1024, available - 2048)
        budget = min(budget, available_budget)
    if str(kind or "").strip().lower() in ("paper", "spigot"):
        base = 2048
        bonus = min(2048, (max(0, int(addon_count)) // 40) * 512)
    else:
        base = 3072
        bonus = min(4096, (max(0, int(addon_count)) // 20) * 512)
    target = min(base + bonus, budget, 16384)
    target = int(target / 512.0) * 512
    return max(1024, min(target, total - 1024))


@dataclass(frozen=True)
class ServerModContext:
    """只实现 _ModInstaller 需要的字段，让服务端复用同一套下载链路。"""

    version_id: str
    launch_id: str
    mc_version: str
    loader: str
    loader_key: str
    game_dir: Path
    mods_dir: Path
    resourcepacks_dir: Path
    shaderpacks_dir: Path
    options_path: Path

    @property
    def has_loader(self) -> bool:
        return bool(self.loader_key)

    @property
    def loader_label(self) -> str:
        return self.loader or "原版"


def server_context(info: ServerInfo) -> ServerModContext:
    path = Path(info.path)
    return ServerModContext(
        version_id=info.folder,
        launch_id=info.folder,
        mc_version=info.mc_version or "",
        loader=SERVER_NAMES.get(info.kind, info.kind or ""),
        loader_key=loader_key(info.kind),
        game_dir=path,
        mods_dir=addons_dir(info),
        resourcepacks_dir=path / "resourcepacks",
        shaderpacks_dir=path / "shaderpacks",
        options_path=path / "server.properties",
    )


@dataclass
class ServerOptimizePlan:
    info: ServerInfo
    total_ram_mb: int
    running: bool
    addon_count: int
    present: list[OptimizationMod]
    missing: list[OptimizationMod]
    warnings: list[str]
    current_memory_mb: int
    recommended_memory_mb: int
    current_jvm_args: str
    recommended_jvm_args: str
    available_ram_mb: int = 0

    @property
    def type_name(self) -> str:
        return self.info.type_name

    @property
    def mc_version(self) -> str:
        return self.info.mc_version

    @property
    def is_plugin_server(self) -> bool:
        return self.info.is_plugin_server


def build_server_plan(
    info: ServerInfo,
    *,
    total_ram_mb: int | None = None,
    running: bool | None = None,
    available_ram_mb: int | None = None,
) -> ServerOptimizePlan:
    directory = addons_dir(info)
    catalog = server_catalog_for(info.kind, info.mc_version)
    present, files = _present_mods(directory, catalog)
    missing = [mod for mod in catalog if mod not in present]
    addon_count = len(files)

    warnings: list[str] = []
    if info.is_plugin_server:
        warnings.append("Paper / Spigot 服务端不加载 Mod，本次只调整内存与 JVM 参数。")
    elif not catalog:
        warnings.append(f"{info.type_name} 服务端暂未提供自动优化 Mod。")
    if not info.installed:
        warnings.append("这个服务端还没有安装完成，建议先完成安装再做优化。")
    if running:
        warnings.append("服务端正在运行，内存与 JVM 参数会在下次启动后生效。")
    if info.kind == "forge" and missing:
        warnings.append("Forge 可用的服务端优化 Mod 较少，会按实际适配版本安装。")

    detected_total, detected_available = system_memory_status()
    total = int(total_ram_mb) if total_ram_mb is not None else detected_total
    if available_ram_mb is not None:
        available = max(0, int(available_ram_mb))
    elif total_ram_mb is not None:
        available = 0
    else:
        available = detected_available
    if available and available < max(2048, int(total * 0.25)):
        warnings.append(
            f"当前可用内存只有 {available} MB，推荐值已按可用内存收紧。"
        )
    return ServerOptimizePlan(
        info=info,
        total_ram_mb=total,
        running=bool(running),
        addon_count=addon_count,
        present=present,
        missing=missing,
        warnings=list(dict.fromkeys(warnings)),
        current_memory_mb=int(info.memory_mb or 0),
        recommended_memory_mb=recommend_server_memory_mb(
            total,
            info.kind,
            addon_count,
            available_ram_mb=available,
        ),
        current_jvm_args=str(info.jvm_args or ""),
        recommended_jvm_args=SERVER_JVM_ARGS,
        available_ram_mb=available,
    )


@dataclass
class ServerOptimizeResult:
    memory_mb: int = 0
    jvm_args: str = ""
    installed: list[InstalledOptimization] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False


def _load_state(server_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(Path(server_dir)).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(server_dir: Path, state: dict[str, Any]) -> None:
    directory = _state_dir(Path(server_dir))
    directory.mkdir(parents=True, exist_ok=True)
    target = _state_path(Path(server_dir))
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temp.replace(target)


def _ensure_state(server_dir: Path, folder: str) -> dict[str, Any]:
    state = _load_state(server_dir)
    if state.get("active"):
        return state
    return {
        "version": 1,
        "active": True,
        "folder": folder,
        "created_at": time.time(),
        "installed": [],
    }


def _snapshot_settings(state: dict[str, Any], info: ServerInfo) -> None:
    if isinstance(state.get("settings"), dict):
        return
    state["settings"] = {
        "memory": int(info.memory_mb or 0),
        "jvm_args": str(info.jvm_args or ""),
    }


def apply_server_optimization(
    plan: ServerOptimizePlan,
    *,
    install_mods: bool = True,
    apply_memory: bool = True,
    apply_jvm: bool = True,
    threads: int = 8,
    progress_cb: ProgressCallback | None = None,
    cancel_event=None,
) -> ServerOptimizeResult:
    progress = progress_cb or (lambda p, m: None)
    info = plan.info
    directory = Path(info.path)
    state = _ensure_state(directory, info.folder)
    result = ServerOptimizeResult()

    settings_applied = False
    if apply_memory or apply_jvm:
        _snapshot_settings(state, info)
        # 先把回滚快照落盘，再改服务端设置：如果设置已经保存而快照
        # 还只在内存里就退出，恢复时找不到原始内存/JVM 参数。
        _save_state(directory, state)
    if apply_memory:
        progress(
            2,
            f"正在写入推荐内存 {plan.recommended_memory_mb} MB…",
        )
        info.memory_mb = int(plan.recommended_memory_mb)
        result.memory_mb = int(plan.recommended_memory_mb)
    if apply_jvm:
        progress(5, "正在写入推荐服务端 JVM 参数…")
        info.jvm_args = plan.recommended_jvm_args
        result.jvm_args = plan.recommended_jvm_args
    if apply_memory or apply_jvm:
        save_server(info)
        settings_applied = True
        progress(8, "内存与 JVM 参数已写入，重启服务端后生效")

    base = 8 if settings_applied else 0
    missing = list(plan.missing) if install_mods and not info.is_plugin_server else []
    if missing:
        context = server_context(info)
        state_lock = threading.Lock()

        def record_installed(item: InstalledOptimization) -> None:
            # 并行安装时每完成一个就落盘一次，取消或崩溃后
            # 已经装好的文件仍然出现在恢复记录里。
            with state_lock:
                state.setdefault("installed", []).append(
                    {
                        "kind": item.kind,
                        "slug": item.slug,
                        "title": item.title,
                        "filename": item.filename,
                        "sha1": item.sha1,
                        "version_id": item.version_id,
                        "project_id": item.project_id,
                    }
                )
                state["installed"] = _dedupe_installed(state["installed"])
                state["updated_at"] = time.time()
                try:
                    _save_state(directory, state)
                except Exception:
                    # 单次增量落盘失败不打断安装，结束时还会整体保存。
                    pass

        installer = _ModInstaller(
            context,
            threads=threads,
            cancel_event=cancel_event,
            progress_cb=None,
            on_installed=record_installed,
        )
        install_optimization_mods(
            installer,
            missing,
            base=base,
            progress=progress,
            cancel_event=cancel_event,
        )
        result.cancelled = bool(
            cancel_event is not None and cancel_event.is_set()
        )
        result.installed = list(installer.installed)
        result.errors = list(installer.errors)
        if installer.installed:
            with state_lock:
                state.setdefault("installed", []).extend(
                    {
                        "kind": item.kind,
                        "slug": item.slug,
                        "title": item.title,
                        "filename": item.filename,
                        "sha1": item.sha1,
                        "version_id": item.version_id,
                        "project_id": item.project_id,
                    }
                    for item in installer.installed
                )
                state["installed"] = _dedupe_installed(state["installed"])
    elif install_mods and info.is_plugin_server:
        progress(100, "插件服务端无需安装 Mod")

    if not apply_memory and not apply_jvm and not result.installed:
        progress(100, "没有需要应用的优化")
        return result
    state["updated_at"] = time.time()
    _save_state(directory, state)
    if result.cancelled:
        progress(100, "服务端优化已取消")
    elif result.installed:
        progress(100, "服务端优化完成")
    elif apply_memory and apply_jvm:
        progress(100, "内存与 JVM 参数已应用，重启服务端后生效")
    elif apply_memory:
        progress(100, "推荐内存已应用，重启服务端后生效")
    elif apply_jvm:
        progress(100, "推荐 JVM 参数已应用，重启服务端后生效")
    else:
        progress(100, "没有需要应用的优化")
    return result


@dataclass
class ServerRestoreResult:
    settings_restored: bool = False
    moved_files: list[str] = field(default_factory=list)
    kept_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def restore_server_optimization(info: ServerInfo) -> ServerRestoreResult:
    directory = Path(info.path)
    state = _load_state(directory)
    if not state.get("active"):
        raise ValueError("这个服务端没有可恢复的优化记录。")
    result = ServerRestoreResult()

    settings = state.get("settings")
    if isinstance(settings, dict):
        try:
            info.memory_mb = max(
                512, min(65536, int(settings.get("memory") or info.memory_mb))
            )
            info.jvm_args = str(settings.get("jvm_args") or "")
            save_server(info)
            result.settings_restored = True
        except Exception as exc:
            result.errors.append(f"恢复服务端设置失败：{exc}")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    for item in state.get("installed") or []:
        if not isinstance(item, dict):
            continue
        filename = Path(str(item.get("filename") or "")).name
        if not filename:
            continue
        target = addons_dir(info) / filename
        if not target.is_file():
            continue
        expected = str(item.get("sha1") or "").lower()
        if expected and file_sha1(target).lower() != expected:
            result.kept_files.append(filename)
            continue
        backup_dir = _state_dir(directory) / "restored" / stamp / "mods"
        backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            target.replace(backup_dir / filename)
            result.moved_files.append(filename)
        except OSError as exc:
            result.errors.append(f"移走 {filename} 失败：{exc}")

    state["active"] = False
    state["restored_at"] = time.time()
    _save_state(directory, state)
    return result


def state_summary(info: ServerInfo) -> dict[str, Any]:
    state = _load_state(Path(info.path))
    if not state.get("active"):
        return {}
    return state
