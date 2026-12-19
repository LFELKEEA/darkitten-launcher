from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import mod_install, modrinth, net_tune
from .game_context import (
    LOADER_NAMES,
    LoaderContext,
    all_mod_files,
    enabled_mod_files,
    file_sha1,
    filename_matches,
    installed_meta_keys,
    loader_candidates,
    normalize_token,
    resolve_context,
)

ProgressCallback = Callable[[int, str], None]
OptimizeProgress = Callable[[int, str], None]

STATE_DIR_NAME = ".dkl-optimize"
STATE_FILE_NAME = "state.json"
OPTIONS_BACKUP_NAME = "options-backup.txt"
IRIS_BACKUP_NAME = "iris-backup.properties"


class OptimizeError(Exception):
    pass


# ---------------------------------------------------------------------------
# 硬件探测与推荐


@dataclass(frozen=True)
class GpuInfo:
    name: str
    vram_mb: int = 0
    kind: str = "other"

    @property
    def label(self) -> str:
        memory = f" · {self.vram_mb // 1024} GB" if self.vram_mb >= 1024 else ""
        return f"{self.name}{memory}"


_TOTAL_RAM: int | None = None
_GPU_CACHE: list[GpuInfo] | None = None
_SYSTEM_CACHE: dict[str, Any] = {}


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def system_memory_mb() -> int:
    """读取物理内存；失败时退回 8 GB，保证推荐值永远可用。"""
    global _TOTAL_RAM
    if _TOTAL_RAM is not None:
        return _TOTAL_RAM
    total = 0
    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            total = int(status.ullTotalPhys // (1024 * 1024))
    except Exception:
        total = 0
    if not total:
        try:
            total = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024))
        except Exception:
            total = 0
    _TOTAL_RAM = total if total > 0 else 8192
    return _TOTAL_RAM


def _gpu_kind(name: str) -> str:
    low = name.lower()
    if "nvidia" in low or "geforce" in low or "rtx" in low or "gtx" in low:
        return "nvidia"
    if "amd" in low or "radeon" in low or "rx " in low:
        return "amd"
    if "intel" in low or "arc" in low or "iris xe" in low or "uhd" in low:
        return "intel"
    return "other"


def detect_gpus(refresh: bool = False) -> list[GpuInfo]:
    """通过 PowerShell 读取显卡名称与显存；结果在进程内缓存。"""
    global _GPU_CACHE
    if _GPU_CACHE is not None and not refresh:
        return _GPU_CACHE
    if sys.platform != "win32":
        _GPU_CACHE = []
        return _GPU_CACHE
    command = (
        "Get-CimInstance Win32_VideoController | "
        "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            timeout=12,
            creationflags=flags,
            check=False,
        )
        raw = completed.stdout.decode("utf-8", errors="ignore").strip()
        if not raw:
            raw = completed.stdout.decode("gbk", errors="ignore").strip()
        data = json.loads(raw) if raw else []
    except Exception:
        data = []
    if isinstance(data, dict):
        data = [data]
    gpus: list[GpuInfo] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("Name") or "").strip()
            if not name:
                continue
            try:
                vram = max(0, int(item.get("AdapterRAM") or 0) // (1024 * 1024))
            except Exception:
                vram = 0
            gpus.append(GpuInfo(name=name, vram_mb=vram, kind=_gpu_kind(name)))
    _GPU_CACHE = gpus
    return gpus


def recommend_memory_mb(
    total_ram_mb: int, mod_count: int = 0, loader: str = ""
) -> int:
    total = max(2048, int(total_ram_mb or 8192))
    if total <= 4096:
        budget = max(1536, int(total * 0.55))
    elif total <= 8192:
        budget = int(total * 0.50)
    elif total <= 16384:
        budget = int(total * 0.45)
    else:
        budget = int(total * 0.40)
    base = 3072 if loader else 2048
    mods_bonus = min(4096, (max(0, int(mod_count)) // 20) * 512) if loader else 0
    target = max(base + mods_bonus, base)
    target = min(target, budget, 16384)
    target = int(round(target / 512.0) * 512)
    return max(1024, min(target, total - 1024))


def recommended_jvm_args() -> str:
    """面向客户端的 G1 参数。

    这里刻意不用 Aikar 那套服务端参数：AlwaysPreTouch 会在启动时把整个
    堆的页一次性摸一遍，堆开得越大启动越慢、常驻内存越高，低内存机器上
    还会把别的程序挤到页面文件里去；MaxTenuringThreshold=1、SurvivorRatio=32
    这些也是服务端长跑调优，客户端反而更容易因为年轻代过小产生频繁 GC。
    客户端要的是"帧停顿短"和"进世界不卡"，所以压低 MaxGCPauseMillis，
    给年轻代留够空间，其余交给 G1 自己调。
    """
    return (
        "-XX:+UseG1GC -XX:MaxGCPauseMillis=50 -XX:+ParallelRefProcEnabled "
        "-XX:+UnlockExperimentalVMOptions -XX:+DisableExplicitGC "
        "-XX:G1NewSizePercent=20 -XX:G1MaxNewSizePercent=40 "
        "-XX:G1HeapRegionSize=8M -XX:G1ReservePercent=15 "
        "-XX:G1MixedGCCountTarget=8 -XX:InitiatingHeapOccupancyPercent=25 "
        "-XX:G1MixedGCLiveThresholdPercent=90 "
        "-XX:G1RSetUpdatingPauseTimePercent=5 -XX:SurvivorRatio=24 "
        "-XX:+PerfDisableSharedMem"
    )


def suggest_graphics_profile(gpus: Iterable[GpuInfo], total_ram_mb: int = 0) -> str:
    items = list(gpus or [])
    names = " ".join(item.name.lower() for item in items)
    if not items:
        return "balanced"
    if any(keyword in names for keyword in ("rtx", "rx 6", "rx 7", "rx 9")):
        return "quality"
    if any(
        keyword in names
        for keyword in ("gtx 16", "gtx 10", "rx 5", "arc a", "rtx")
    ):
        return "quality"
    if any(item.kind in ("nvidia", "amd") for item in items):
        return "balanced"
    if "intel" in names:
        return "performance"
    if total_ram_mb and total_ram_mb <= 8192:
        return "performance"
    return "balanced"


# ---------------------------------------------------------------------------
# 优化 Mod 目录


@dataclass(frozen=True)
class OptimizationMod:
    slug: str
    title: str
    note: str
    group: str = ""
    tokens: tuple[str, ...] = ()
    # 按 Modrinth 实际发布记录标注的可用区间；空表示不设限制。
    mc_min: str = ""
    mc_max: str = ""

    @property
    def is_renderer(self) -> bool:
        return self.group == "renderer"


_FABRIC_MODS = (
    OptimizationMod(
        "sodium",
        "Sodium",
        "重写渲染管线，大幅提升帧率，是 Fabric 端最核心的优化 Mod。",
        group="renderer",
        tokens=("sodium",),
    ),
    OptimizationMod("lithium", "Lithium", "优化服务端与客户端逻辑刻，减少卡顿。", tokens=("lithium",)),
    OptimizationMod(
        "ferrite-core",
        "FerriteCore",
        "降低模型与方块状态的内存占用，适合大型整合包。",
        tokens=("ferrite",),
    ),
    OptimizationMod(
        "modernfix",
        "ModernFix",
        "缩短启动时间并修复部分内存泄漏，兼容性较好。",
        tokens=("modernfix",),
    ),
    OptimizationMod(
        "immediatelyfast",
        "ImmediatelyFast",
        "优化界面、实体与粒子渲染的提交路径，提升低配机帧率。",
        tokens=("immediatelyfast",),
    ),
    OptimizationMod(
        "entityculling",
        "Entity Culling",
        "跳过视野外实体的渲染计算，大型场景收益明显。",
        tokens=("entityculling", "entitycull"),
    ),
)

_FORGE_MODS = (
    OptimizationMod(
        "embeddium",
        "Embeddium",
        "Forge 端的 Sodium 移植，重写渲染管线提升帧率。",
        group="renderer",
        tokens=("embeddium",),
        mc_max="1.20.2",
    ),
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
        "immediatelyfast",
        "ImmediatelyFast",
        "优化界面与实体渲染提交路径。",
        tokens=("immediatelyfast",),
        mc_max="1.21.4",
    ),
    OptimizationMod(
        "entityculling",
        "Entity Culling",
        "跳过视野外实体的渲染计算。",
        tokens=("entityculling", "entitycull"),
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

_NEOFORGE_MODS = (
    OptimizationMod(
        "embeddium",
        "Embeddium",
        "NeoForge 端的 Sodium 移植，重写渲染管线提升帧率。",
        group="renderer",
        tokens=("embeddium",),
        mc_max="1.21.4",
    ),
    OptimizationMod(
        "sodium",
        "Sodium",
        "NeoForge 新版由 Sodium 官方接续渲染优化，大幅提升帧率。",
        group="renderer",
        tokens=("sodium",),
        mc_min="1.21.1",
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
        "immediatelyfast",
        "ImmediatelyFast",
        "优化界面与实体渲染提交路径。",
        tokens=("immediatelyfast",),
    ),
    OptimizationMod(
        "entityculling",
        "Entity Culling",
        "跳过视野外实体的渲染计算。",
        tokens=("entityculling", "entitycull"),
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

CATALOG: dict[str, tuple[OptimizationMod, ...]] = {
    "fabric": _FABRIC_MODS,
    "quilt": _FABRIC_MODS,
    "neoforge": _NEOFORGE_MODS,
    "forge": _FORGE_MODS,
    "": (),
}


def _mc_tuple(value: str) -> tuple[int, ...] | None:
    """把 1.21.1 / 26.1 这类版本号转成可比较的元组；快照返回 None。"""
    match = re.match(r"^\s*(\d+(?:\.\d+)+)", str(value or ""))
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def mc_in_range(mc_version: str, mod: OptimizationMod) -> bool:
    current = _mc_tuple(mc_version)
    if current is None:
        return True
    if mod.mc_min:
        low = _mc_tuple(mod.mc_min)
        if low is not None and current < low:
            return False
    if mod.mc_max:
        high = _mc_tuple(mod.mc_max)
        if high is not None and current > high:
            return False
    return True


def catalog_for(loader: str, mc_version: str = "") -> tuple[OptimizationMod, ...]:
    from .game_context import loader_key

    mods = CATALOG.get(loader_key(loader), ())
    if not mc_version:
        return mods
    return tuple(mod for mod in mods if mc_in_range(mc_version, mod))


def is_optifine_installed(mods_dir: Path) -> bool:
    for path in all_mod_files(mods_dir):
        if "optifine" in normalize_token(path.name):
            return True
    return False


def _present_mods(
    mods_dir: Path,
    catalog: Iterable[OptimizationMod],
) -> tuple[list[OptimizationMod], list[Path]]:
    files = all_mod_files(mods_dir)
    keys = installed_meta_keys(mods_dir)
    present: list[OptimizationMod] = []
    for mod in catalog:
        hit = any(key in keys for key in (mod.slug.lower(),))
        if not hit:
            tokens = mod.tokens or (mod.slug,)
            hit = any(filename_matches(path.name, *tokens) for path in files)
        if hit:
            present.append(mod)
    return present, files


# ---------------------------------------------------------------------------
# 优化计划与执行


@dataclass
class OptimizationPlan:
    context: LoaderContext
    total_ram_mb: int
    gpus: list[GpuInfo]
    mod_count: int
    optifine: bool
    present: list[OptimizationMod]
    missing: list[OptimizationMod]
    warnings: list[str]
    current_memory_mb: int
    recommended_memory_mb: int
    current_jvm_args: str
    recommended_jvm_args: str

    @property
    def loader_label(self) -> str:
        return self.context.loader_label

    @property
    def mc_version(self) -> str:
        return self.context.mc_version

    @property
    def game_dir(self) -> Path:
        return self.context.game_dir

    @property
    def mods_dir(self) -> Path:
        return self.context.mods_dir

    @property
    def has_loader(self) -> bool:
        return self.context.has_loader


@dataclass
class InstalledOptimization:
    kind: str
    slug: str
    title: str
    filename: str
    sha1: str = ""
    version_id: str = ""
    project_id: str = ""


@dataclass
class OptimizationResult:
    memory_mb: int = 0
    jvm_args: str = ""
    installed: list[InstalledOptimization] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False


def build_optimization_plan(
    version_id: str,
    config,
    versions: Iterable,
    *,
    total_ram_mb: int | None = None,
    gpus: list[GpuInfo] | None = None,
) -> OptimizationPlan:
    context = resolve_context(version_id, versions, config)
    mods = enabled_mod_files(context.mods_dir)
    optifine = is_optifine_installed(context.mods_dir)
    catalog = catalog_for(context.loader, context.mc_version)
    present, _files = _present_mods(context.mods_dir, catalog)

    warnings: list[str] = []
    if not context.has_loader:
        warnings.append("原版客户端没有可安装的优化 Mod，只会调整内存与 JVM 参数。")
    elif not catalog:
        warnings.append(f"{context.loader_label} 暂未提供自动优化 Mod。")

    missing: list[OptimizationMod] = []
    # 同一时间只装一个渲染优化：OptiFine、Sodium、Embeddium 三选一。
    renderer_present = any(item.is_renderer for item in present)
    renderer_planned = False
    optifine_warned = False
    for mod in catalog:
        if mod in present:
            continue
        if mod.is_renderer:
            if optifine:
                if not optifine_warned:
                    warnings.append(
                        "检测到 OptiFine，已跳过 Sodium/Embeddium 渲染优化，避免冲突。"
                    )
                    optifine_warned = True
                continue
            if renderer_present or renderer_planned:
                continue
            renderer_planned = True
        missing.append(mod)

    if optifine:
        warnings.append("OptiFine 与部分优化 Mod 可能冲突；启动器不会卸载或改动 OptiFine。")
    if context.loader_key == "forge" and missing:
        current = _mc_tuple(context.mc_version)
        if current is not None and current >= (1, 21):
            warnings.append(
                "Forge 1.21 之后可用的优化 Mod 很少，已按实际适配版本过滤；"
                "如果追求完整优化，建议改用 NeoForge。"
            )
        else:
            warnings.append("Forge 的优化 Mod 适配版本较少，安装时会自动跳过不兼容项。")

    total = int(total_ram_mb or system_memory_mb())
    gpu_list = list(gpus if gpus is not None else detect_gpus())
    current_memory = int(config.memory_for(version_id))
    return OptimizationPlan(
        context=context,
        total_ram_mb=total,
        gpus=gpu_list,
        mod_count=len(mods),
        optifine=optifine,
        present=present,
        missing=missing,
        warnings=_dedupe(warnings),
        current_memory_mb=current_memory,
        recommended_memory_mb=recommend_memory_mb(
            total, len(mods), context.loader
        ),
        current_jvm_args=str(config.jvm_args_for(version_id) or ""),
        recommended_jvm_args=recommended_jvm_args(),
    )


def _dedupe(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _state_dir(game_dir: Path) -> Path:
    return Path(game_dir) / STATE_DIR_NAME


def _state_path(game_dir: Path) -> Path:
    return _state_dir(game_dir) / STATE_FILE_NAME


def load_state(game_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(game_dir).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(game_dir: Path, state: dict[str, Any]) -> None:
    directory = _state_dir(game_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / STATE_FILE_NAME
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temp.replace(target)


def _ensure_state(game_dir: Path, version_id: str) -> dict[str, Any]:
    state = load_state(game_dir)
    if state.get("active"):
        return state
    return {
        "version": 1,
        "active": True,
        "version_id": version_id,
        "created_at": time.time(),
        "installed": [],
    }


def _snapshot_settings(
    state: dict[str, Any], config, version_id: str
) -> None:
    if isinstance(state.get("settings"), dict):
        return
    memory_exists = version_id in config.version_memory
    jvm_exists = version_id in config.version_jvm_args
    state["settings"] = {
        "memory": {
            "existed": memory_exists,
            "value": int(config.version_memory.get(version_id, config.memory_mb)),
        },
        "jvm_args": {
            "existed": jvm_exists,
            "value": str(config.version_jvm_args.get(version_id, config.jvm_args)),
        },
    }


def metadata_for(
    project: dict[str, Any],
    version: dict[str, Any],
    path: Path,
    context: LoaderContext,
    content_type: str,
) -> dict[str, Any]:
    file = modrinth.primary_file(version) or {}
    hashes = file.get("hashes") if isinstance(file.get("hashes"), dict) else {}
    slug = str(project.get("slug") or project.get("id") or "")
    kind = "shader" if content_type == "shader" else "resourcepack" if content_type == "resourcepack" else "mod"
    page_kind = "shader" if kind == "shader" else "resourcepack" if kind == "resourcepack" else "mod"
    return {
        "title": str(project.get("title") or path.stem),
        "project_id": str(project.get("id") or ""),
        "slug": slug,
        "source": "modrinth",
        "source_label": "Modrinth",
        "version_id": str(version.get("id") or ""),
        "file_id": str(version.get("id") or ""),
        "file_name": path.name,
        "sha1": str(hashes.get("sha1") or ""),
        "content_type": kind,
        "icon_url": str(project.get("icon_url") or ""),
        "author": "",
        "categories": project.get("categories") or [],
        "loaders": version.get("loaders") or [],
        "game_versions": version.get("game_versions") or [],
        "downloads": project.get("downloads") or 0,
        "description": str(project.get("description") or ""),
        "project_url": f"https://modrinth.com/{page_kind}/{slug}",
        "game_version": context.mc_version,
        "loader": context.loader,
    }


def _sibling_mod_dirs(game_dir: Path) -> list[Path]:
    """其他实例的 mods 目录，供下载失败前复用同名同哈希的本地文件。"""
    game_dir = Path(game_dir)
    try:
        root = game_dir.parent
        if not root.is_dir():
            return []
        current = game_dir.resolve()
        result: list[Path] = []
        for item in root.iterdir():
            try:
                if not item.is_dir() or item.resolve() == current:
                    continue
            except OSError:
                continue
            mods = item / "mods"
            if mods.is_dir():
                result.append(mods)
        return result
    except OSError:
        return []


class _ModInstaller:
    """串行安装 Mod 与其前置依赖，重复项目只下载一次。"""

    def __init__(
        self,
        context: LoaderContext,
        *,
        threads: int = 8,
        cancel_event=None,
        progress_cb: ProgressCallback | None = None,
    ) -> None:
        self.context = context
        self.threads = max(1, min(64, int(threads or 8)))
        self.cancel = cancel_event
        self.progress = progress_cb or (lambda p, m: None)
        self.known = installed_meta_keys(context.mods_dir)
        self.local_mod_dirs = _sibling_mod_dirs(context.game_dir)
        self.claimed: set[str] = set()
        self.installed: list[InstalledOptimization] = []
        self.errors: list[str] = []
        self._count = 0
        self._limit = 28
        # 优化 Mod 现在会并行安装，共享状态统一加锁；文件名列表只扫
        # 一次，装完再追加，避免每个项目都重新遍历整个 mods 目录。
        self._lock = threading.RLock()
        self._filenames = [
            path.name.lower() for path in all_mod_files(context.mods_dir)
        ]

    # ------------------------------------------------------------------
    def _cancelled(self) -> bool:
        return bool(self.cancel is not None and self.cancel.is_set())

    def _error(self, message: str) -> None:
        if not message:
            return
        with self._lock:
            if message not in self.errors:
                self.errors.append(message)

    def record_error(self, message: str) -> None:
        self._error(message)

    def _reserve(self, project: dict[str, Any]) -> bool:
        """原子地占用项目；并发安装时同一个前置只会下载一次。"""
        values = [
            str(project.get("id") or "").strip().lower(),
            str(project.get("slug") or "").strip().lower(),
        ]
        values = [value for value in values if value]
        with self._lock:
            if any(value in self.claimed for value in values):
                return False
            for value in values:
                self.claimed.add(value)
                self.known.add(value)
            return True

    def _project_known(self, project: dict[str, Any]) -> bool:
        values = [
            str(project.get("id") or "").lower(),
            str(project.get("slug") or "").lower(),
        ]
        tokens = [value for value in values if value]
        with self._lock:
            if any(value and value in self.known for value in values):
                return True
            for name in self._filenames:
                if filename_matches(name, *tokens):
                    self.known.add(name)
                    return True
            return False

    def _pick_versions(
        self,
        project: dict[str, Any],
        content_type: str,
        preferred_version_id: str = "",
    ) -> list[dict[str, Any]]:
        project_id = str(project.get("id") or "")
        if content_type in ("shader", "resourcepack"):
            versions = modrinth.fetch_mod_versions(
                project_id, "", self.context.mc_version, content_type
            )
            if not versions:
                versions = modrinth.fetch_mod_versions(
                    project_id, "", "", content_type
                )
        else:
            versions = []
            for key in loader_candidates(self.context.loader):
                loader_name = LOADER_NAMES.get(key, key)
                found = modrinth.fetch_mod_versions(
                    project_id,
                    loader_name,
                    self.context.mc_version,
                    "mod",
                )
                if found:
                    versions = found
                    break
        if preferred_version_id:
            exact = [
                item
                for item in versions
                if str(item.get("id") or "") == str(preferred_version_id)
            ]
            if exact:
                return exact + [item for item in versions if item not in exact]
        return versions

    def _search_fallback(
        self, title: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """官方 slug 没有适配版本时，复用模组页的按名称搜索找兼容项目。

        Modrinth 上有些项目在新版本由分支维护（例如 ModernFix 与
        ModernFix-mVUS）。优化目录只写官方 slug 时，直接查 project/version
        会得到空列表；这里走 mod_install 的同一套搜索逻辑，让优化安装和
        模组页搜索结果保持一致。
        """
        title = str(title or "").strip()
        if not title:
            return None
        from .mod_install import resolve_mod_project

        found = resolve_mod_project(
            title,
            game_version=self.context.mc_version,
            loader=self.context.loader,
        )
        if found is None:
            return None
        version, slug = found
        project_id = str(version.get("project_id") or slug or "").strip()
        if not project_id:
            return None
        try:
            project = modrinth.fetch_project(project_id)
        except Exception:
            return None
        return project, [version]

    def install_project(
        self,
        ident: str,
        *,
        title: str = "",
        content_type: str = "mod",
        preferred_version_id: str = "",
        depth: int = 0,
        progress_cb: ProgressCallback | None = None,
    ) -> Path | None:
        if self._cancelled():
            return None
        # 并行安装时每个项目携带自己的进度回调，避免互相覆盖
        # installer.progress 导致进度跳动或丢失。
        emit = progress_cb or self.progress
        ident = str(ident or "").strip()
        if not ident:
            return None
        with self._lock:
            if ident.lower() in self.claimed:
                return None
        if self._count >= self._limit:
            self._error("依赖数量超过上限，已停止继续安装前置 Mod")
            return None
        project: dict[str, Any] | None = None
        lookup_error: Exception | None = None
        try:
            project = modrinth.fetch_project(ident)
        except Exception as exc:
            lookup_error = exc

        searched_versions: list[dict[str, Any]] | None = None
        if project is None and title:
            fallback = self._search_fallback(title)
            if fallback is not None:
                project, searched_versions = fallback

        if project is None:
            self._error(f"{title or ident} 查询失败：{lookup_error}")
            return None

        slug = str(project.get("slug") or ident)
        name = str(title or project.get("title") or slug)
        # 先查重再登记：登记会把项目写进 known，写在前面会让每次安装都误判为“已安装”。
        if content_type == "mod" and self._project_known(project):
            emit(100, f"{name} 已安装")
            return None

        if searched_versions is not None:
            versions = searched_versions
        else:
            try:
                versions = self._pick_versions(
                    project, content_type, preferred_version_id
                )
            except Exception as exc:
                self._error(f"{name} 版本列表读取失败：{exc}")
                return None

        if not versions and title and searched_versions is None:
            # 官方项目没有当前加载器/版本的构建时，退回模组页同款按名称搜索。
            fallback = self._search_fallback(title)
            if fallback is not None:
                project, versions = fallback
                slug = str(project.get("slug") or ident)
                name = str(title or project.get("title") or slug)
                if content_type == "mod" and self._project_known(project):
                    emit(100, f"{name} 已安装")
                    return None

        if not versions:
            self._error(
                f"{name} 没有适配 {self.context.loader_label} "
                f"{self.context.mc_version} 的文件，已跳过"
            )
            return None

        # 版本确定后再原子占用；并发安装同一依赖时只有第一个线程
        # 占用成功，其余线程直接返回，不会重复下载。
        if not self._reserve(project):
            emit(100, f"{name} 已安装")
            return None
        version = versions[0]
        version_id = str(version.get("id") or "")

        if content_type == "mod":
            target_dir = self.context.mods_dir
        elif content_type == "shader":
            target_dir = self.context.shaderpacks_dir
        else:
            target_dir = self.context.resourcepacks_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            # 与 Mod 页 / 插件页共用同一条安装入口，下载线路、
            # 镜像回退和本地复用都由 mod_install 统一处理。
            path = mod_install.install_version(
                version,
                target_dir,
                progress_cb=emit,
                cancel_event=self.cancel,
                threads=self.threads,
                search_dirs=(
                    self.local_mod_dirs if content_type == "mod" else None
                ),
            )
        except Exception as exc:
            if self._cancelled():
                return None
            self._error(f"{name} 下载失败：{exc}")
            return None

        with self._lock:
            self._count += 1
            # 并行安装时其他线程也要立刻看到新文件名，避免把同一
            # 个前置 Mod 重复排队下载。
            self._filenames.append(path.name.lower())
        metadata = metadata_for(project, version, path, self.context, content_type)
        sha1 = str(metadata.get("sha1") or "")
        expected = str(sha1 or "").lower()
        if expected and file_sha1(path).lower() != expected:
            self._error(f"{name} 文件校验失败，已保留下载文件")
        if content_type == "mod":
            try:
                from .mods import remember_downloaded_mod

                remember_downloaded_mod(target_dir, path, metadata)
            except Exception:
                pass
        with self._lock:
            self.installed.append(
                InstalledOptimization(
                    kind=content_type,
                    slug=slug,
                    title=name,
                    filename=path.name,
                    sha1=sha1 or file_sha1(path),
                    version_id=version_id,
                    project_id=str(project.get("id") or ""),
                )
            )
        emit(100, f"{name} 安装完成")

        if content_type == "mod" and depth < 2:
            for dep in modrinth.required_dependencies(version):
                if self._cancelled():
                    break
                dep_id = str(dep.get("project_id") or "").strip()
                if not dep_id:
                    continue
                try:
                    self.install_project(
                        dep_id,
                        content_type="mod",
                        preferred_version_id=str(dep.get("version_id") or ""),
                        depth=depth + 1,
                        progress_cb=emit,
                    )
                except Exception as exc:
                    self._error(f"{name} 的前置 Mod 安装失败：{exc}")
        return path


def install_optimization_mods(
    installer: _ModInstaller,
    mods: Iterable[Any],
    *,
    base: int,
    progress: ProgressCallback,
    cancel_event=None,
) -> None:
    """并行安装顶层优化 Mod，按完成个数聚合总进度。

    单个文件内部仍由 mod_install 的分片下载负责提速；这里把“查元数据、
    等响应、等落盘”的串行空档重叠起来。并发数跟随网络档位：良好网络
    4 个，弱网 2~3 个，离线 1 个，避免多条线路互相抢带宽。
    """
    items = list(mods)
    total = len(items)
    if not total:
        return
    base = max(0, min(100, int(base)))
    span = max(1, 100 - base)
    state = {"done": 0, "shown": base}
    lock = threading.Lock()

    def overall(done: int, inner: float, message: str) -> None:
        value = min(float(total), float(done) + max(0.0, min(1.0, inner)))
        percent = min(99, base + int(value / total * span))
        # 多个线程交替上报时进度只许前进，不能因为另一个文件刚开始
        # 就从 80% 掉回 10%，否则界面看起来像卡住了。
        with lock:
            if percent < state["shown"]:
                percent = state["shown"]
            else:
                state["shown"] = percent
        progress(percent, message)

    def work(index: int, mod: Any) -> None:
        if cancel_event is not None and cancel_event.is_set():
            return
        title = str(getattr(mod, "title", "") or getattr(mod, "slug", ""))
        with lock:
            done = state["done"]
        overall(done, 0.0, f"[{index + 1}/{total}] 正在准备 {title}…")

        def on_progress(percent: int, message: str) -> None:
            with lock:
                done_now = state["done"]
            inner = max(0, min(100, int(percent))) / 100.0
            overall(done_now, inner, f"[{index + 1}/{total}] {message}")

        try:
            installer.install_project(
                str(getattr(mod, "slug", "")),
                title=str(getattr(mod, "title", "")),
                content_type="mod",
                progress_cb=on_progress,
            )
        except Exception as exc:
            installer.record_error(f"{title} 安装失败：{exc}")
        finally:
            with lock:
                state["done"] += 1
                done_now = state["done"]
            overall(done_now, 0.0, f"{title} 已处理")

    count = max(1, min(net_tune.workers(4), total))
    if count == 1:
        for index, mod in enumerate(items):
            work(index, mod)
        return
    with ThreadPoolExecutor(
        max_workers=count, thread_name_prefix="dkl-opt"
    ) as pool:
        futures = [
            pool.submit(work, index, mod) for index, mod in enumerate(items)
        ]
        for future in futures:
            future.result()


def apply_optimization(
    plan: OptimizationPlan,
    config,
    *,
    install_mods: bool = True,
    apply_memory: bool = True,
    apply_jvm: bool = True,
    threads: int = 8,
    progress_cb: OptimizeProgress | None = None,
    cancel_event=None,
) -> OptimizationResult:
    progress = progress_cb or (lambda p, m: None)
    context = plan.context
    state = _ensure_state(context.game_dir, context.version_id)
    result = OptimizationResult()

    settings_applied = False
    if apply_memory or apply_jvm:
        _snapshot_settings(state, config, context.version_id)
    if apply_memory:
        progress(
            2,
            f"正在写入推荐内存 {plan.recommended_memory_mb} MB…",
        )
        config.version_memory[context.version_id] = int(plan.recommended_memory_mb)
        result.memory_mb = int(plan.recommended_memory_mb)
    if apply_jvm:
        progress(5, "正在写入推荐 JVM 参数…")
        config.version_jvm_args[context.version_id] = plan.recommended_jvm_args
        result.jvm_args = plan.recommended_jvm_args
    if apply_memory or apply_jvm:
        config.save()
        settings_applied = True
        progress(8, "内存与 JVM 参数已写入，重启游戏后生效")

    base = 8 if settings_applied else 0
    if install_mods and plan.has_loader and plan.missing:
        installer = _ModInstaller(
            context,
            threads=threads,
            cancel_event=cancel_event,
            progress_cb=None,
        )
        install_optimization_mods(
            installer,
            plan.missing,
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
    elif install_mods and not plan.has_loader:
        progress(100, "原版客户端无需安装优化 Mod")
    elif install_mods:
        progress(100, "优化 Mod 已经齐全")

    if not apply_memory and not apply_jvm and not result.installed:
        progress(100, "没有需要应用的优化")
        return result
    state["updated_at"] = time.time()
    _save_state(context.game_dir, state)
    if result.cancelled:
        progress(100, "性能优化已取消")
    elif result.installed:
        progress(100, "性能优化完成")
    elif apply_memory and apply_jvm:
        progress(100, "内存与 JVM 参数已应用，重启游戏后生效")
    elif apply_memory:
        progress(100, "推荐内存已应用，重启游戏后生效")
    elif apply_jvm:
        progress(100, "推荐 JVM 参数已应用，重启游戏后生效")
    else:
        progress(100, "没有需要应用的优化")
    return result


def _dedupe_installed(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in reversed(list(items)):
        if not isinstance(item, dict):
            continue
        key = (str(item.get("kind") or ""), str(item.get("filename") or ""))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        result.append(item)
    result.reverse()
    return result


# ---------------------------------------------------------------------------
# 画面一键升级


@dataclass(frozen=True)
class GraphicsProfile:
    key: str
    title: str
    subtitle: str
    options: dict[str, str]
    color: str = "green"


GRAPHICS_PROFILES: tuple[GraphicsProfile, ...] = (
    GraphicsProfile(
        key="performance",
        title="流畅",
        subtitle="优先帧率，适合核显与老显卡",
        options={
            "graphics": "fast",
            "renderDistance": "6",
            "simulationDistance": "5",
            "maxFps": "120",
            "particles": "minimal",
            "ao": "false",
            "entityShadows": "false",
            "mipmapLevels": "2",
            "biomeBlendRadius": "0",
            "clouds": "false",
            "enableVsync": "false",
        },
        color="orange",
    ),
    GraphicsProfile(
        key="balanced",
        title="均衡",
        subtitle="画质与帧率的折中，大多数电脑推荐",
        options={
            "graphics": "fancy",
            "renderDistance": "10",
            "simulationDistance": "8",
            "maxFps": "144",
            "particles": "decreased",
            "ao": "true",
            "entityShadows": "true",
            "mipmapLevels": "4",
            "biomeBlendRadius": "2",
            "clouds": "true",
            "enableVsync": "false",
        },
        color="green",
    ),
    GraphicsProfile(
        key="quality",
        title="精美",
        subtitle="更远视野与完整特效，适合独显",
        options={
            "graphics": "fancy",
            "renderDistance": "16",
            "simulationDistance": "12",
            "maxFps": "0",
            "particles": "all",
            "ao": "true",
            "entityShadows": "true",
            "mipmapLevels": "4",
            "biomeBlendRadius": "4",
            "clouds": "true",
            "enableVsync": "false",
        },
        color="purple",
    ),
)

SHADER_SLUG = "complementary-reimagined"
SHADER_TITLE = "Complementary Reimagined"
IRIS_SLUG = "iris"


def graphics_profile(key: str) -> GraphicsProfile:
    for profile in GRAPHICS_PROFILES:
        if profile.key == key:
            return profile
    return GRAPHICS_PROFILES[1]


def read_options(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return values
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            values[key] = value.strip()
    return values


def write_options(path: Path, updates: dict[str, str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        lines = []
    pending = dict(updates)
    output: list[str] = []
    for line in lines:
        if ":" in line:
            key = line.split(":", 1)[0].strip()
            if key in pending:
                output.append(f"{key}:{pending.pop(key)}")
                continue
        output.append(line)
    for key, value in pending.items():
        output.append(f"{key}:{value}")
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


@dataclass
class GraphicsPlan:
    context: LoaderContext
    profile: GraphicsProfile
    current_options: dict[str, str]
    recommended_profile: str
    gpus: list[GpuInfo]
    optifine: bool
    iris_installed: bool
    shader_installed: bool
    can_install_iris: bool
    warnings: list[str]

    @property
    def loader_label(self) -> str:
        return self.context.loader_label

    @property
    def mc_version(self) -> str:
        return self.context.mc_version

    @property
    def game_dir(self) -> Path:
        return self.context.game_dir

    @property
    def shaderpacks_dir(self) -> Path:
        return self.context.shaderpacks_dir


@dataclass
class GraphicsResult:
    profile: str = ""
    options_written: bool = False
    installed: list[InstalledOptimization] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    shader_file: str = ""
    iris_ready: bool = False
    cancelled: bool = False


def _has_file(directory: Path, *tokens: str) -> bool:
    try:
        files = [
            path
            for path in Path(directory).iterdir()
            if path.is_file()
        ]
    except OSError:
        return False
    return any(filename_matches(path.name, *tokens) for path in files)


def build_graphics_plan(
    version_id: str,
    config,
    versions: Iterable,
    profile_key: str = "",
    *,
    gpus: list[GpuInfo] | None = None,
) -> GraphicsPlan:
    context = resolve_context(version_id, versions, config)
    gpu_list = list(gpus if gpus is not None else detect_gpus())
    recommended = suggest_graphics_profile(gpu_list, system_memory_mb())
    profile = graphics_profile(profile_key or recommended)
    optifine = is_optifine_installed(context.mods_dir)
    iris = _has_file(context.mods_dir, "iris")
    shader = _has_file(context.shaderpacks_dir, "complementary", "reimagined")
    can_iris = context.loader_key in ("fabric", "quilt", "neoforge") and not optifine
    warnings: list[str] = []
    if not context.has_loader:
        warnings.append("原版客户端只能调整画面参数；光影需要 Iris，而 Iris 需要 Fabric/Quilt/NeoForge。")
    elif context.loader_key == "forge":
        warnings.append("Forge 暂不自动安装 Iris。画面参数仍会生效，光影请手动使用 OptiFine 或改用 NeoForge。")
    if optifine:
        warnings.append("检测到 OptiFine，已保留它作为光影加载方案，不安装 Iris。")
    if not gpu_list:
        warnings.append("没有读取到显卡信息，已按均衡档推荐。")
    return GraphicsPlan(
        context=context,
        profile=profile,
        current_options=read_options(context.options_path),
        recommended_profile=recommended,
        gpus=gpu_list,
        optifine=optifine,
        iris_installed=iris,
        shader_installed=shader,
        can_install_iris=can_iris,
        warnings=_dedupe(warnings),
    )


def _backup_options(state: dict[str, Any], context: LoaderContext) -> None:
    if "options_backup" in state:
        return
    directory = _state_dir(context.game_dir)
    directory.mkdir(parents=True, exist_ok=True)
    existed = context.options_path.is_file()
    state["options_existed"] = existed
    if existed:
        backup = directory / OPTIONS_BACKUP_NAME
        shutil.copy2(context.options_path, backup)
        state["options_backup"] = str(backup)


def _backup_iris(state: dict[str, Any], path: Path) -> None:
    if "iris_backup" in state:
        return
    directory = _state_dir(path.parent.parent)
    directory.mkdir(parents=True, exist_ok=True)
    existed = path.is_file()
    state["iris_existed"] = existed
    if existed:
        backup = directory / IRIS_BACKUP_NAME
        shutil.copy2(path, backup)
        state["iris_backup"] = str(backup)


def _write_iris_selection(game_dir: Path, shader_file: str) -> None:
    path = Path(game_dir) / "config" / "iris.properties"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        lines = []
    updates = {
        "shaderPack": shader_file,
        "enableShaders": "true",
    }
    output: list[str] = []
    pending = dict(updates)
    for line in lines:
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in pending:
                output.append(f"{key}={pending.pop(key)}")
                continue
        output.append(line)
    for key, value in pending.items():
        output.append(f"{key}={value}")
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


def apply_graphics(
    plan: GraphicsPlan,
    config,
    *,
    apply_options: bool = True,
    install_iris: bool = True,
    install_shader: bool = True,
    threads: int = 8,
    progress_cb: OptimizeProgress | None = None,
    cancel_event=None,
) -> GraphicsResult:
    progress = progress_cb or (lambda p, m: None)
    context = plan.context
    state = _ensure_state(context.game_dir, context.version_id)
    result = GraphicsResult(profile=plan.profile.key)

    if apply_options:
        progress(5, "正在备份并写入画面参数…")
        _backup_options(state, context)
        write_options(context.options_path, plan.profile.options)
        result.options_written = True
        progress(20, f"已应用「{plan.profile.title}」画面参数")

    installer = _ModInstaller(
        context,
        threads=threads,
        cancel_event=cancel_event,
        progress_cb=None,
    )
    iris_ready = plan.iris_installed
    if install_iris and plan.can_install_iris and not iris_ready:
        if cancel_event is not None and cancel_event.is_set():
            result.cancelled = True
        else:
            def iris_progress(percent: int, message: str) -> None:
                progress(20 + int(max(0, min(100, percent)) * 0.45), message)

            installer.progress = iris_progress
            progress(22, "正在安装 Iris 光影加载器…")
            installer.install_project(IRIS_SLUG, title="Iris Shaders", content_type="mod")
            iris_ready = bool(installer.installed) or _has_file(context.mods_dir, "iris")
    result.iris_ready = iris_ready

    shader_file = ""
    if install_shader and iris_ready:
        if cancel_event is not None and cancel_event.is_set():
            result.cancelled = True
        else:
            def shader_progress(percent: int, message: str) -> None:
                progress(68 + int(max(0, min(100, percent)) * 0.28), message)

            installer.progress = shader_progress
            progress(70, f"正在安装光影 {SHADER_TITLE}…")
            path = installer.install_project(
                SHADER_SLUG,
                title=SHADER_TITLE,
                content_type="shader",
            )
            if path is not None:
                shader_file = path.name
            else:
                existing = [
                    item
                    for item in _list_files(context.shaderpacks_dir)
                    if "complementary" in normalize_token(item.name)
                ]
                if existing:
                    shader_file = existing[0].name
            if shader_file:
                iris_path = context.game_dir / "config" / "iris.properties"
                _backup_iris(state, iris_path)
                _write_iris_selection(context.game_dir, shader_file)
                result.shader_file = shader_file

    result.installed = list(installer.installed)
    result.errors = list(installer.errors)
    if installer.installed:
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
    state["graphics_profile"] = plan.profile.key
    state["updated_at"] = time.time()
    _save_state(context.game_dir, state)
    progress(100, "画面升级完成" if not result.cancelled else "画面升级已取消")
    return result


def _list_files(directory: Path) -> list[Path]:
    try:
        return [path for path in Path(directory).iterdir() if path.is_file()]
    except OSError:
        return []


# ---------------------------------------------------------------------------
# 回滚


@dataclass
class RestoreResult:
    settings_restored: bool = False
    options_restored: bool = False
    iris_restored: bool = False
    moved_files: list[str] = field(default_factory=list)
    kept_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def restore_optimization(version_id: str, config) -> RestoreResult:
    game_dir = Path(config.version_game_path(version_id))
    state = load_state(game_dir)
    if not state.get("active"):
        raise OptimizeError("这个版本没有可恢复的优化记录。")
    result = RestoreResult()

    settings = state.get("settings")
    if isinstance(settings, dict):
        memory = settings.get("memory") if isinstance(settings.get("memory"), dict) else {}
        jvm = settings.get("jvm_args") if isinstance(settings.get("jvm_args"), dict) else {}
        if memory:
            if memory.get("existed"):
                try:
                    config.version_memory[version_id] = int(memory.get("value") or 0)
                except Exception:
                    pass
            else:
                config.version_memory.pop(version_id, None)
        if jvm:
            if jvm.get("existed"):
                config.version_jvm_args[version_id] = str(jvm.get("value") or "")
            else:
                config.version_jvm_args.pop(version_id, None)
        config.save()
        result.settings_restored = True

    options_backup = str(state.get("options_backup") or "")
    options_path = game_dir / "options.txt"
    if options_backup and Path(options_backup).is_file():
        try:
            shutil.copy2(options_backup, options_path)
            result.options_restored = True
        except OSError as exc:
            result.errors.append(f"恢复 options.txt 失败：{exc}")
    elif state.get("options_existed") is False and options_path.is_file():
        target_dir = _state_dir(game_dir) / "restored"
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(options_path), str(target_dir / "options-after-optimize.txt"))
            result.options_restored = True
        except OSError as exc:
            result.errors.append(f"移走生成的 options.txt 失败：{exc}")

    iris_backup = str(state.get("iris_backup") or "")
    iris_path = game_dir / "config" / "iris.properties"
    if iris_backup and Path(iris_backup).is_file():
        try:
            iris_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(iris_backup, iris_path)
            result.iris_restored = True
        except OSError as exc:
            result.errors.append(f"恢复 iris.properties 失败：{exc}")
    elif state.get("iris_existed") is False and iris_path.is_file():
        target_dir = _state_dir(game_dir) / "restored"
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(
                str(iris_path), str(target_dir / "iris-after-optimize.properties")
            )
            result.iris_restored = True
        except OSError as exc:
            result.errors.append(f"移走生成的 iris.properties 失败：{exc}")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    for item in state.get("installed") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "mod")
        directory = (
            game_dir / "shaderpacks"
            if kind == "shader"
            else game_dir / "resourcepacks"
            if kind == "resourcepack"
            else game_dir / "mods"
        )
        filename = Path(str(item.get("filename") or "")).name
        if not filename:
            continue
        target = directory / filename
        if not target.is_file():
            continue
        expected = str(item.get("sha1") or "").lower()
        if expected and file_sha1(target).lower() != expected:
            result.kept_files.append(filename)
            continue
        backup_dir = _state_dir(game_dir) / "restored" / stamp / directory.name
        backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(target), str(backup_dir / filename))
            result.moved_files.append(filename)
        except OSError as exc:
            result.errors.append(f"移走 {filename} 失败：{exc}")

    state["active"] = False
    state["restored_at"] = time.time()
    _save_state(game_dir, state)
    return result


def state_summary(version_id: str, config) -> dict[str, Any]:
    game_dir = Path(config.version_game_path(version_id))
    state = load_state(game_dir)
    if not state.get("active"):
        return {}
    return state
