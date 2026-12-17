"""把 LFELKEEA 伴侣模组装进 1.21.11 的 Fabric 实例。

伴侣模组本体（lfelkeea_core_addon）是 Core Companion 的附属，跟着我们自己的
发布清单走；Core Companion 和它的前置都在 Modrinth 上按官方接口取适配版本。
这里只做纯逻辑，不依赖 Qt，方便测试。
"""

from __future__ import annotations

import json
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from . import modrinth, versions
from .config import DEFAULT_UPDATE_URL
from .downloader import DownloadCancelled, download_with_mirrors
from .fsops import recycle_path
from .game_context import resolve_context
from .pet import is_newer
from .updater import fetch_manifest, sha256_file

TARGET_MC = "1.21.11"
TARGET_LOADER = "Fabric"
COMPANION_MOD_ID = "core_companion"
COMPANION_PROJECT = "core-companion"
COMPANION_MIN_VERSION = "2.6.0"
GECKOLIB_MOD_ID = "geckolib"
GECKOLIB_MIN_VERSION = "5.4.5"
ADDON_MOD_ID = "lfelkeea_core_addon"
ADDON_NAME = "LFELKEEA Core Addon"
ADDON_MANIFEST_NAME = "companion_release.json"
# Modrinth 项目 slug 与 fabric.mod.json 里的 mod id 不完全一致时在这里对齐。
# 键是 _norm_id(slug)（抹掉连字符、统一小写），因为 Modrinth 的 slug 本身
# 就有 "3dskinlayers" 这种无连字符写法，按原样匹配会漏。同一个模组不同
# 版本的 id 可能新旧并存，所以一个 slug 对应多个候选 id，只要有一个在
# mods 里就按已安装处理。
DEPENDENCY_MOD_IDS: dict[str, tuple[str, ...]] = {
    "fabricapi": ("fabric-api", "fabric"),
    # 新版 3D Skin Layers 把 fabric.mod.json 的 id 从 3dskinlayers
    # 改成了 skinlayers3d，两个名字都要认，否则装好了也显示缺失。
    "3dskinlayers": ("skinlayers3d", "3dskinlayers"),
}
# 好感度达到这个值（或打开开发者模式）才允许下载伴侣模组。
MIN_AFFINITY = 80

STATE_OK = "ok"
STATE_MISSING = "missing"
STATE_OUTDATED = "outdated"
STATE_UNKNOWN = "unknown"

ProgressCallback = Callable[[int, str], None]
MOD_META_MAX_BYTES = 2 * 1024 * 1024


class CompanionError(Exception):
    pass


# ----------------------------------------------------------------------
# 发布清单（gh-pages 上的 companion_release.json）


@dataclass
class CompanionRelease:
    version: str
    name: str = ADDON_NAME
    mc_version: str = TARGET_MC
    loader: str = "fabric"
    download_url: str = ""
    sha1: str = ""
    sha256: str = ""
    size: int = 0
    released: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def filename(self) -> str:
        return Path(str(self.download_url or "")).name


def manifest_url(update_url: str = DEFAULT_UPDATE_URL) -> str:
    base = str(update_url or "").strip() or DEFAULT_UPDATE_URL
    if base.rsplit("/", 1)[-1].lower().endswith(".json"):
        return urljoin(base, ADDON_MANIFEST_NAME)
    return base.rstrip("/") + "/" + ADDON_MANIFEST_NAME


def _normalize_notes(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = str(value).splitlines()
    elif isinstance(value, (list, tuple)):
        raw = [str(item) for item in value]
    else:
        return []
    notes: list[str] = []
    for line in raw:
        text = str(line).strip().lstrip("-*•").strip()
        if text:
            notes.append(text)
    return notes[:20]


def parse_companion_release(
    manifest: dict, base_url: str = DEFAULT_UPDATE_URL
) -> CompanionRelease | None:
    data = manifest if isinstance(manifest, dict) else None
    if not data:
        return None
    version = str(data.get("version") or "").strip().lstrip("vV")
    if not version:
        return None
    download_url = str(data.get("download_url") or data.get("url") or "").strip()
    if download_url:
        download_url = urljoin(base_url, download_url)
    return CompanionRelease(
        version=version,
        name=str(data.get("name") or ADDON_NAME),
        mc_version=str(data.get("mc_version") or TARGET_MC),
        loader=str(data.get("loader") or "fabric").lower(),
        download_url=download_url,
        sha1=str(data.get("sha1") or "").strip().lower(),
        sha256=str(data.get("sha256") or "").strip().lower(),
        size=max(0, int(data.get("size") or 0)),
        released=str(data.get("released") or ""),
        notes=_normalize_notes(data.get("notes")),
    )


def fetch_companion_release(url: str = DEFAULT_UPDATE_URL) -> CompanionRelease | None:
    target = manifest_url(url)
    return parse_companion_release(fetch_manifest(target), target)


# ----------------------------------------------------------------------
# 目标实例与已装模组扫描


@dataclass
class TargetVersion:
    id: str
    base_id: str
    mods_dir: Path

    @property
    def label(self) -> str:
        if self.base_id and self.base_id != self.id:
            return f"{self.id}（{self.base_id}）"
        return self.id


@dataclass
class InstalledMods:
    found: dict[str, str] = field(default_factory=dict)  # 归一化 id -> 版本
    jars: dict[str, Path] = field(default_factory=dict)  # 归一化 id -> jar

    def version(self, mod_id: str) -> str:
        return str(self.found.get(_norm_id(mod_id)) or "")

    def has(self, mod_id: str) -> bool:
        return _norm_id(mod_id) in self.found


def _norm_id(value: str) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def list_targets(config) -> list[TargetVersion]:
    """列出已安装的 1.21.11 Fabric 实例。

    两种形态都算目标：

    * 实例自己的清单里带了加载器（整合包、全合并实例、fabric-loader-* 本体）；
    * 原版实例通过“绑定加载器”实际用 Fabric 启动——首页会显示
      「已绑定」，但版本 JSON 本身仍是原版，只看 ``summary.loader``
      会把它漏掉。

    加载器本体版本同样是可启动、可放 mods 的实例，不能跳过——很多
    玩家装完 Fabric 就直接用它启动，跳过会导致窗口显示“没有实例”。
    """
    try:
        scanned = versions.scan_versions(config.game_path)
    except Exception:
        return []
    targets: list[TargetVersion] = []
    for summary in scanned:
        try:
            context = resolve_context(summary.id, scanned, config)
        except Exception:
            continue
        base = str(context.mc_version or summary.base_id or summary.id)
        if base != TARGET_MC:
            continue
        if str(context.loader or "").strip().lower() != TARGET_LOADER.lower():
            continue
        targets.append(
            TargetVersion(
                id=summary.id,
                base_id=base,
                mods_dir=config.mods_path(summary.id),
            )
        )
    # 玩家实际创建的实例排在前面，加载器本体模板作为兜底选项放后面。
    targets.sort(
        key=lambda item: (
            item.id.lower().startswith("fabric-loader-"),
            item.id.lower(),
        )
    )
    return targets


def read_mod_meta(jar: Path) -> dict[str, Any] | None:
    """读取 jar 内 fabric.mod.json；不是 Fabric 模组时返回 None。"""
    try:
        with zipfile.ZipFile(jar) as archive:
            try:
                info = archive.getinfo("fabric.mod.json")
            except KeyError:
                return None
            if info.file_size > MOD_META_MAX_BYTES:
                return None
            # 有些模组的 fabric.mod.json 字符串里带裸控制字符，
            # 严格模式会整份解析失败，导致明明装了却显示缺失。
            data = json.loads(
                archive.read(info).decode("utf-8-sig"), strict=False
            )
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def scan_mods(mods_dir: Path) -> InstalledMods:
    result = InstalledMods()
    mods_dir = Path(mods_dir)
    if not mods_dir.is_dir():
        return result
    try:
        jars = sorted(mods_dir.glob("*.jar"))
    except OSError:
        return result
    for jar in jars:
        meta = read_mod_meta(jar)
        if not meta:
            continue
        mod_id = _norm_id(str(meta.get("id") or ""))
        if not mod_id:
            continue
        result.found[mod_id] = str(meta.get("version") or "").strip()
        result.jars[mod_id] = jar
    return result


def _mod_state(
    installed: InstalledMods, mod_id: str, min_version: str = ""
) -> tuple[str, str]:
    version = installed.version(mod_id)
    if not installed.has(mod_id):
        return STATE_MISSING, ""
    if min_version and version and is_newer(min_version, version):
        return STATE_OUTDATED, version
    return STATE_OK, version


def _mod_state_any(
    installed: InstalledMods, mod_ids: tuple[str, ...], min_version: str = ""
) -> tuple[str, str]:
    """同一个模组的多个候选 id 只要有一个装着就按已安装处理。"""
    for mod_id in mod_ids:
        state, version = _mod_state(installed, mod_id, min_version)
        if state != STATE_MISSING:
            return state, version
    return STATE_MISSING, ""


# ----------------------------------------------------------------------
# 检查计划


@dataclass
class PlanItem:
    key: str
    title: str
    mod_id: str = ""
    min_version: str = ""
    state: str = STATE_MISSING
    installed: str = ""
    note: str = ""
    origin: str = "modrinth"
    version: dict[str, Any] | None = None
    filename: str = ""

    @property
    def actionable(self) -> bool:
        return self.state != STATE_OK and self.version is not None


@dataclass
class InstallPlan:
    target: TargetVersion
    release: CompanionRelease | None
    items: list[PlanItem] = field(default_factory=list)

    @property
    def pending(self) -> list[PlanItem]:
        return [item for item in self.items if item.actionable]

    @property
    def problems(self) -> list[str]:
        return [
            item.note or f"缺少 {item.title}"
            for item in self.items
            if item.state != STATE_OK and not item.actionable
        ]


def _release_first(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Modrinth 按发布时间倒序返回，最新一版可能是 beta；稳定版优先。"""
    releases = [
        item
        for item in candidates
        if str(item.get("version_type") or "release").lower() == "release"
    ]
    others = [item for item in candidates if item not in releases]
    return releases + others


def _dependency_projects(
    version: dict[str, Any], progress: ProgressCallback
) -> list[tuple[str, str, str, dict[str, Any] | None]]:
    """返回 (project_id, 标题, slug, 适配版本)。标题优先用 Modrinth 项目名。"""
    project_ids: list[str] = []
    for dep in modrinth.required_dependencies(version):
        project_id = str(dep.get("project_id") or "").strip()
        if project_id and project_id not in project_ids:
            project_ids.append(project_id)
    if not project_ids:
        return []
    try:
        projects = modrinth.fetch_projects(project_ids)
    except Exception:
        projects = {}
    result: list[tuple[str, str, str, dict[str, Any] | None]] = []
    for project_id in project_ids:
        info = projects.get(project_id) if isinstance(projects, dict) else None
        info = info if isinstance(info, dict) else {}
        title = str(info.get("title") or info.get("slug") or project_id)
        slug = str(info.get("slug") or "")
        progress(0, f"检查前置：{title}")
        try:
            candidates = modrinth.fetch_mod_versions(
                project_id, TARGET_LOADER, TARGET_MC, content_type="mod"
            )
        except Exception:
            candidates = []
        preferred = _release_first(candidates)
        result.append(
            (project_id, title, slug, preferred[0] if preferred else None)
        )
    return result


def build_plan(
    target: TargetVersion,
    release: CompanionRelease | None,
    progress_cb: ProgressCallback | None = None,
) -> InstallPlan:
    """本地扫描 + Modrinth 查询，生成需要安装的清单。"""
    progress = progress_cb or (lambda percent, message: None)
    plan = InstallPlan(target=target, release=release)
    installed = scan_mods(target.mods_dir)

    progress(2, "检查 Core Companion…")
    companion_version: dict[str, Any] | None = None
    companion_error = ""
    try:
        candidates = modrinth.fetch_mod_versions(
            COMPANION_PROJECT, TARGET_LOADER, TARGET_MC, content_type="mod"
        )
    except Exception as exc:
        candidates = []
        companion_error = str(exc)
    for candidate in _release_first(candidates):
        number = str(candidate.get("version_number") or "")
        if number and not is_newer(COMPANION_MIN_VERSION, number):
            companion_version = candidate
            break
    state, current = _mod_state(
        installed, COMPANION_MOD_ID, COMPANION_MIN_VERSION
    )
    companion_note = ""
    if state == STATE_OUTDATED:
        companion_note = f"已装 {current}，需要 ≥{COMPANION_MIN_VERSION}"
    if companion_version is None:
        if companion_error:
            companion_note = f"查询 Modrinth 失败：{companion_error}"
        else:
            companion_note = f"Modrinth 上没有 ≥{COMPANION_MIN_VERSION} 的 1.21.11 版本"
        if state == STATE_OK:
            # 本地已达标就不算问题，只是没查到可更新的版本。
            companion_note = ""
    plan.items.append(
        PlanItem(
            key="core_companion",
            title="Core Companion",
            mod_id=COMPANION_MOD_ID,
            min_version=COMPANION_MIN_VERSION,
            state=state,
            installed=current,
            note=companion_note,
            version=companion_version,
            filename=str(
                (modrinth.primary_file(companion_version) or {}).get("filename")
                if companion_version
                else ""
            ),
        )
    )

    if companion_version is not None:
        for project_id, title, slug, candidate in _dependency_projects(
            companion_version, progress
        ):
            # Modrinth 项目的 slug 和 jar 里的 fabric.mod.json id 不一定一致
            # （例如 slug 是 3dskinlayers，jar 里是 skinlayers3d），按归一化
            # 后的 slug 查别名表；没登记别名的直接用 slug，连字符会在
            # _norm_id 里被抹平。
            mod_ids = DEPENDENCY_MOD_IDS.get(_norm_id(slug)) or (
                str(slug or title),
            )
            mod_id = mod_ids[0]
            min_version = (
                GECKOLIB_MIN_VERSION if _norm_id(mod_id) == _norm_id(GECKOLIB_MOD_ID) else ""
            )
            dep_state, dep_current = _mod_state_any(installed, mod_ids, min_version)
            dep_note = ""
            if dep_state == STATE_OUTDATED:
                dep_note = f"已装 {dep_current}，需要 ≥{min_version}"
            if candidate is None and dep_state != STATE_OK:
                dep_note = f"Modrinth 上没有适配 {TARGET_MC} 的版本"
            plan.items.append(
                PlanItem(
                    key=project_id,
                    title=title,
                    mod_id=mod_id,
                    min_version=min_version,
                    state=dep_state,
                    installed=dep_current,
                    note=dep_note,
                    version=candidate,
                    filename=str(
                        (modrinth.primary_file(candidate) or {}).get("filename")
                        if candidate
                        else ""
                    ),
                )
            )

    addon_state, addon_current = _mod_state(installed, ADDON_MOD_ID)
    addon_note = ""
    addon_version: dict[str, Any] | None = None
    if release is None:
        addon_state = STATE_UNKNOWN
        addon_note = "读取伴侣模组发布清单失败"
    else:
        if addon_state == STATE_OK and addon_current:
            if is_newer(release.version, addon_current):
                addon_state = STATE_OUTDATED
                addon_note = f"已装 {addon_current}，可以更新到 {release.version}"
        if addon_state == STATE_OUTDATED and not addon_note:
            addon_note = f"需要 {release.version}"
        if not release.download_url:
            addon_note = "发布清单里没有下载地址"
            addon_state = STATE_UNKNOWN
    if release is not None and addon_state != STATE_OK and release.download_url:
        addon_version = {
            "version_number": release.version,
            "_addon_release": release,
        }
    plan.items.append(
        PlanItem(
            key=ADDON_MOD_ID,
            title=release.name if release is not None else ADDON_NAME,
            mod_id=ADDON_MOD_ID,
            state=addon_state,
            installed=addon_current,
            note=addon_note,
            origin="addon",
            version=addon_version,
            filename=release.filename if release is not None else "",
        )
    )
    progress(100, "检查完成")
    return plan


# ----------------------------------------------------------------------
# 安装


@dataclass
class InstallReport:
    installed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def message(self) -> str:
        parts: list[str] = []
        if self.installed:
            parts.append("已安装：" + "、".join(self.installed))
        if self.errors:
            parts.append("失败：" + "、".join(self.errors))
        return "\n".join(parts) or "没有需要安装的内容"


def _install_addon(
    release: CompanionRelease,
    mods_dir: Path,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 8,
) -> Path:
    if not release.download_url:
        raise CompanionError("发布清单里没有伴侣模组下载地址")
    filename = release.filename
    if not filename.lower().endswith(".jar"):
        filename = f"{ADDON_MOD_ID}-{release.version}.jar"
    mods_dir.mkdir(parents=True, exist_ok=True)
    dest = mods_dir / filename
    if release.sha256 and dest.is_file():
        try:
            if sha256_file(dest, cancel_event).lower() == release.sha256.lower():
                return dest
        except DownloadCancelled:
            raise
        except Exception:
            pass

    def on_bytes(done: int, total: int) -> None:
        if progress_cb is None:
            return
        if total:
            percent = max(1, min(95, int(done * 95 / total)))
            progress_cb(
                percent,
                f"{filename} · {done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB",
            )
        else:
            progress_cb(50, f"正在下载 {filename}")

    def verify(path: Path) -> bool:
        if not release.sha256:
            return True
        return sha256_file(path, cancel_event).lower() == release.sha256.lower()

    try:
        download_with_mirrors(
            release.download_url,
            dest,
            sha1=release.sha1,
            size=release.size,
            cancel_event=cancel_event,
            progress_cb=on_bytes,
            connections=min(8, max(2, int(threads))),
            verify=verify,
        )
    except DownloadCancelled:
        raise
    except Exception as exc:
        raise CompanionError(f"下载伴侣模组失败：{exc}") from exc
    if release.sha256:
        try:
            digest = sha256_file(dest, cancel_event).lower()
        except DownloadCancelled:
            raise
        if digest != release.sha256.lower():
            try:
                dest.unlink()
            except OSError:
                pass
            raise CompanionError("伴侣模组校验失败，已删除下载文件")
    return dest


def _retire_old_addons(mods_dir: Path, keep: Path, report: InstallReport) -> None:
    """安装新版本后把同 id 的旧 jar 移入回收站，避免重复模组 id。"""
    try:
        jars = list(mods_dir.glob("*.jar"))
    except OSError:
        return
    for jar in jars:
        if jar == keep:
            continue
        meta = read_mod_meta(jar)
        if not meta:
            continue
        if _norm_id(str(meta.get("id") or "")) != _norm_id(ADDON_MOD_ID):
            continue
        try:
            recycle_path(jar)
            report.superseded.append(jar.name)
        except Exception:
            report.errors.append(f"旧版本 {jar.name} 未能移入回收站，请手动删除")


def install_plan(
    plan: InstallPlan,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 8,
) -> InstallReport:
    progress = progress_cb or (lambda percent, message: None)
    cancel_event = cancel_event or threading.Event()
    report = InstallReport()
    actions = plan.pending
    if not actions:
        progress(100, "所有项目都已就绪")
        return report
    mods_dir = plan.target.mods_dir
    total = len(actions)
    for index, item in enumerate(actions):
        if cancel_event.is_set():
            raise DownloadCancelled()
        base = int(index * 100 / total)
        span = 100 / total

        def sub_progress(
            percent: int,
            message: str,
            base: float = base,
            span: float = span,
        ) -> None:
            value = int(base + span * max(0, min(100, percent)) / 100)
            progress(max(1, min(99, value)), message)

        try:
            if item.origin == "addon":
                release = (
                    (item.version or {}).get("_addon_release")
                    if isinstance(item.version, dict)
                    else plan.release
                )
                if not isinstance(release, CompanionRelease):
                    release = plan.release
                if release is None:
                    raise CompanionError("缺少伴侣模组发布信息")
                sub_progress(5, f"正在下载 {release.name} {release.version}")
                dest = _install_addon(
                    release,
                    mods_dir,
                    progress_cb=sub_progress,
                    cancel_event=cancel_event,
                    threads=threads,
                )
                _retire_old_addons(mods_dir, dest, report)
            else:
                if not isinstance(item.version, dict):
                    raise CompanionError("没有可下载的版本")
                sub_progress(5, f"正在安装 {item.title}")
                modrinth.download_mod_file(
                    item.version,
                    mods_dir,
                    progress_cb=sub_progress,
                    cancel_event=cancel_event,
                    threads=threads,
                )
        except DownloadCancelled:
            raise
        except Exception as exc:
            report.errors.append(f"{item.title}：{exc}")
            continue
        report.installed.append(item.title)
        progress(int(base + span), f"{item.title} 已完成")
    progress(100, "安装结束")
    return report


def verify(mods_dir: Path, release: CompanionRelease | None) -> list[str]:
    """安装完成后按 fabric.mod.json 再核对一遍，返回仍存在的问题。"""
    installed = scan_mods(mods_dir)
    problems: list[str] = []
    if not installed.has(COMPANION_MOD_ID):
        problems.append("Core Companion 未安装")
    elif installed.version(COMPANION_MOD_ID):
        current = installed.version(COMPANION_MOD_ID)
        if is_newer(COMPANION_MIN_VERSION, current):
            problems.append(f"Core Companion 版本过低（{current}）")
    if not installed.has(GECKOLIB_MOD_ID):
        problems.append("Geckolib 未安装")
    else:
        current = installed.version(GECKOLIB_MOD_ID)
        if current and is_newer(GECKOLIB_MIN_VERSION, current):
            problems.append(f"Geckolib 版本过低（{current}）")
    if not installed.has(ADDON_MOD_ID):
        problems.append("伴侣模组未安装")
    elif release is not None and release.version:
        current = installed.version(ADDON_MOD_ID)
        if current and is_newer(release.version, current):
            problems.append(f"伴侣模组可以更新（{current} → {release.version}）")
    return problems


def unlocked(affinity: int, developer: bool = False) -> bool:
    """好感度达到 MIN_AFFINITY，或开了开发者模式，才允许下载伴侣模组。

    未解锁时 OC 菜单里不会出现下载入口；对话框里再按同样的条件
    校验一次按钮，避免通过其它调用路径绕过。
    """
    if developer:
        return True
    try:
        value = int(affinity)
    except (TypeError, ValueError):
        value = 0
    return value >= MIN_AFFINITY
