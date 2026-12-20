"""按名称或搜索结果安装 Mod / 服务端插件。

崩溃修复、AI 诊断和 AI 搜索都要做同一件事：把“缺什么”变成 Modrinth 上
真实存在、且适配当前游戏版本的文件。这里集中处理项目匹配、版本筛选和
一层必需前置，避免三个界面各写一套。

只从 Modrinth 官方接口下载；匹配不精确时宁可不装，不做猜测。
"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import modrinth, net_tune
from .downloader import DownloadCancelled

ProgressCallback = Callable[[int, str], None]


@dataclass
class InstallReport:
    installed: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.installed) + len(self.dependencies)

    @property
    def message(self) -> str:
        parts: list[str] = []
        if self.installed:
            parts.append("已安装：" + "、".join(self.installed))
        if self.dependencies:
            parts.append("同时补装前置：" + "、".join(self.dependencies))
        if self.errors:
            parts.append("未能处理：" + "、".join(self.errors))
        return "\n".join(parts) or "没有需要安装的内容"


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def pick_project(hits: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    target = _normalize(name)
    if not target:
        return None
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        if target in (
            _normalize(hit.get("slug")),
            _normalize(hit.get("title")),
        ):
            return hit
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        title = _normalize(hit.get("title"))
        slug = _normalize(hit.get("slug"))
        if target in title or target in slug or title in target or slug in target:
            return hit
    return None


def resolve_mod_project(
    name: str,
    *,
    game_version: str,
    loader: str,
) -> tuple[dict[str, Any], str] | None:
    """在 Modrinth 找客户端/服务端 Mod 项目与第一个适配版本。"""
    try:
        data = modrinth.search_mods(
            name,
            loader=loader,
            game_version=game_version,
            limit=8,
            project_type="mod",
        )
    except Exception:
        return None
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return None
    hit = pick_project(hits, name)
    if hit is not None:
        project_id = str(hit.get("project_id") or hit.get("slug") or "")
        slug = str(hit.get("slug") or project_id)
    else:
        # 搜索没有结果时，允许把 name 当作 slug 直接查版本。
        project_id = str(name or "").strip()
        slug = project_id
    if not project_id:
        return None
    try:
        versions = modrinth.fetch_mod_versions(
            project_id, loader, game_version, content_type="mod"
        )
    except Exception:
        return None
    if not versions:
        return None
    return versions[0], slug


def resolve_plugin_project(
    name: str,
    *,
    server_type: str,
    game_version: str,
) -> tuple[dict[str, Any], str] | None:
    from .server_health import resolve_server_plugin

    return resolve_server_plugin(name, server_type, game_version)


def resolve_any(
    name: str,
    *,
    kind: str,
    game_version: str,
    loader: str = "",
) -> tuple[dict[str, Any], str] | None:
    if kind == "plugin":
        return resolve_plugin_project(
            name, server_type=loader, game_version=game_version
        )
    return resolve_mod_project(
        name, game_version=game_version, loader=loader
    )


def _version_dependencies(
    version: dict[str, Any],
    *,
    loader: str,
    game_version: str,
) -> list[tuple[dict[str, Any], str]]:
    result: list[tuple[dict[str, Any], str]] = []
    seen: set[str] = set()
    for dep in modrinth.required_dependencies(version):
        project_id = str(dep.get("project_id") or "").strip()
        if not project_id or project_id in seen:
            continue
        seen.add(project_id)
        try:
            versions = modrinth.fetch_mod_versions(
                project_id, loader, game_version, content_type="mod"
            )
        except Exception:
            continue
        if versions:
            result.append((versions[0], project_id))
    return result


def install_version(
    version: dict[str, Any],
    target_dir: Path,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 8,
    search_dirs: list[Path] | None = None,
) -> Path:
    return modrinth.download_mod_file(
        version,
        Path(target_dir),
        progress_cb=progress_cb,
        cancel_event=cancel_event,
        threads=threads,
        search_dirs=search_dirs,
    )


def install_by_name(
    name: str,
    *,
    kind: str,
    game_version: str,
    loader: str,
    target_dir: Path,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, str]:
    """按名称安装一个项目（含一层必需前置），返回（成功，说明）。"""
    progress = progress_cb or (lambda percent, message: None)
    name = str(name or "").strip()
    if not name:
        return False, "名称为空"
    progress(5, f"查找 {name}")
    found = resolve_any(
        name, kind=kind, game_version=game_version, loader=loader
    )
    if found is None:
        return False, f"没有找到适配 {game_version or '当前版本'} 的「{name}」"
    version, slug = found
    try:
        path = install_version(
            version,
            target_dir,
            progress_cb=lambda percent, message: progress(
                max(5, min(90, percent)), message
            ),
            cancel_event=cancel_event,
        )
    except DownloadCancelled:
        return False, "下载已取消"
    except Exception as exc:
        return False, f"{name} 下载失败：{exc}"

    if kind != "plugin":
        for dep_version, dep_id in _version_dependencies(
            version, loader=loader, game_version=game_version
        ):
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                install_version(
                    dep_version,
                    target_dir,
                    progress_cb=lambda percent, message: progress(
                        max(90, min(99, percent)), message
                    ),
                    cancel_event=cancel_event,
                )
            except Exception:
                continue
    progress(100, f"{name} 已安装")
    return True, f"{slug or name} → {path.name}"


def install_hits(
    hits: list[dict[str, Any]],
    *,
    kind: str,
    game_version: str,
    loader: str,
    target_dir: Path,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> InstallReport:
    """安装搜索结果里勾选的项目；Mod 会自动带一层必需前置。

    插件不自动装前置：服务端插件的前置通常由服主按服务端情况统一
    管理，自动下载反而容易放错目录。Mod 的共享前置只下载一次。
    多个项目并行安装（并发数随网络档位变化），进度按完成个数聚合，
    且只前进不后退。报告内容仍按勾选顺序排列。
    """
    progress = progress_cb or (lambda percent, message: None)
    report = InstallReport()
    target_dir = Path(target_dir)
    pending = [hit for hit in hits if isinstance(hit, dict)]
    total = len(pending)
    if not total:
        progress(100, "没有需要安装的内容")
        return report

    lock = threading.RLock()
    claimed: set[str] = set()
    installed_projects: set[str] = set()
    entries: list[tuple[int, int, str, str]] = []
    state = {"done": 0, "shown": 0, "seq": 0}
    cancel_reported = {"value": False}

    def add(kind_name: str, index: int, text: str) -> None:
        with lock:
            state["seq"] += 1
            entries.append((index, state["seq"], kind_name, text))

    def overall(done: int, inner: float, message: str) -> None:
        value = min(float(total), float(done) + max(0.0, min(1.0, inner)))
        percent = min(99, int(value / total * 100))
        with lock:
            if percent < state["shown"]:
                percent = state["shown"]
            else:
                state["shown"] = percent
        progress(percent, message)

    def note_cancelled() -> None:
        with lock:
            if cancel_reported["value"]:
                return
            cancel_reported["value"] = True
        add("errors", total, "已取消")

    def claim(key: str) -> bool:
        with lock:
            if key in claimed or key in installed_projects:
                return False
            claimed.add(key)
            return True

    def work(index: int, hit: dict[str, Any]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            note_cancelled()
            return
        project_id = str(hit.get("project_id") or hit.get("slug") or "")
        title = str(hit.get("title") or hit.get("slug") or project_id or "未命名")
        if not project_id:
            add("errors", index, f"{title}：缺少项目 ID")
            return
        if not claim(project_id):
            return
        with lock:
            done = state["done"]
        overall(done, 0.0, f"准备安装 {title}")

        if kind == "plugin":
            try:
                versions = modrinth.fetch_server_addon_versions(
                    project_id, loader, game_version
                )
            except Exception as exc:
                add("errors", index, f"{title}：读取版本失败（{exc}）")
                return
        else:
            try:
                versions = modrinth.fetch_mod_versions(
                    project_id, loader, game_version, content_type="mod"
                )
            except Exception as exc:
                add("errors", index, f"{title}：读取版本失败（{exc}）")
                return
        if not versions:
            add(
                "errors",
                index,
                f"{title}：没有适配 {game_version or '当前版本'} 的文件",
            )
            return
        version = versions[0]
        try:
            install_version(
                version,
                target_dir,
                progress_cb=lambda percent, message: overall(
                    state["done"], percent / 100.0, message
                ),
                cancel_event=cancel_event,
            )
        except DownloadCancelled:
            note_cancelled()
            return
        except Exception as exc:
            add("errors", index, f"{title}：下载失败（{exc}）")
            return

        with lock:
            installed_projects.add(project_id)
        add("installed", index, title)

        if kind != "plugin":
            for dep_version, dep_id in _version_dependencies(
                version, loader=loader, game_version=game_version
            ):
                if cancel_event is not None and cancel_event.is_set():
                    note_cancelled()
                    break
                dep_key = str(
                    dep_id or dep_version.get("project_id") or ""
                ).strip()
                if dep_key and not claim(dep_key):
                    continue
                try:
                    install_version(
                        dep_version,
                        target_dir,
                        cancel_event=cancel_event,
                    )
                except DownloadCancelled:
                    note_cancelled()
                    break
                except Exception:
                    if dep_key:
                        with lock:
                            claimed.discard(dep_key)
                    continue
                if dep_key:
                    with lock:
                        installed_projects.add(dep_key)
                dep_title = str(
                    (dep_version.get("_project") or {}).get("title")
                    if isinstance(dep_version.get("_project"), dict)
                    else ""
                ) or dep_key
                if dep_title:
                    add("dependencies", index, dep_title)

    count = max(1, min(net_tune.workers(4), total))
    if count == 1:
        for index, hit in enumerate(pending):
            work(index, hit)
            with lock:
                state["done"] += 1
    else:
        def wrapped(index: int, hit: dict[str, Any]) -> None:
            try:
                work(index, hit)
            finally:
                with lock:
                    state["done"] += 1
                overall(state["done"], 0.0, "安装进度")

        with ThreadPoolExecutor(
            max_workers=count, thread_name_prefix="dkl-install"
        ) as pool:
            futures = [
                pool.submit(wrapped, index, hit)
                for index, hit in enumerate(pending)
            ]
            for future in futures:
                future.result()

    entries.sort(key=lambda item: (item[0], item[1]))
    for _index, _seq, kind_name, text in entries:
        if kind_name == "installed":
            report.installed.append(text)
        elif kind_name == "dependencies":
            report.dependencies.append(text)
        else:
            report.errors.append(text)
    progress(100, "安装完成")
    return report
