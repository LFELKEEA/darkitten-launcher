"""聊天隐私组件：独立发布、按需下载、启动时以 javaagent 注入。

组件本体不随启动器安装包分发，启动器只负责：

* 读取 gh-pages 上的 ``chat_agent_release.json`` 发布清单；
* 按版本下载到 ``cache/chat_agent``，做 SHA-256 校验；
* 启动 1.19.1 及以上版本时注入 ``-javaagent``；
* 检测到 No Chat Reports 或版本不支持时跳过。

组件自身是另一套发布节奏，启动器只认 ``agent_api`` 与最低启动器版本。
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

from .config import APP_DIR, APP_VERSION, DEFAULT_UPDATE_URL
from .downloader import DownloadCancelled, download_with_mirrors
from .updater import fetch_manifest, is_newer, sha256_file

AGENT_NAME = "Darkitten Chat Privacy Agent"
AGENT_MANIFEST_NAME = "chat_agent_release.json"
AGENT_API = 1
MIN_MINECRAFT = "1.19.1"
NCR_MOD_ID = "nochatreports"
FEATURE_CHAT_PRIVACY = "chat_privacy"
FEATURE_ACCOUNT_UNLOCK = "account_unlock"
STATE_FILE = "agent.json"
MAX_AGENT_BYTES = 8 * 1024 * 1024

ProgressCallback = Callable[[int, str], None]


class ChatAgentError(Exception):
    pass


@dataclass
class ChatAgentRelease:
    version: str
    agent_api: int = AGENT_API
    min_launcher_version: str = ""
    min_minecraft: str = MIN_MINECRAFT
    download_url: str = ""
    sha256: str = ""
    size: int = 0
    released: str = ""
    features: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def filename(self) -> str:
        return Path(str(self.download_url or "")).name


@dataclass
class CachedAgent:
    version: str
    path: Path
    sha256: str = ""
    size: int = 0
    agent_api: int = AGENT_API
    min_minecraft: str = MIN_MINECRAFT
    features: list[str] = field(default_factory=list)


@dataclass
class LaunchDecision:
    """启动时是否注入组件；warning 会进入启动提示列表。"""

    path: Path | None = None
    version: str = ""
    args: str = ""
    warning: str = ""


def agent_root() -> Path:
    return Path(APP_DIR) / "cache" / "chat_agent"


def state_path(root: Path | None = None) -> Path:
    return (Path(root) if root is not None else agent_root()) / STATE_FILE


def manifest_url(update_url: str = DEFAULT_UPDATE_URL) -> str:
    base = str(update_url or "").strip() or DEFAULT_UPDATE_URL
    if base.rsplit("/", 1)[-1].lower().endswith(".json"):
        return urljoin(base, AGENT_MANIFEST_NAME)
    return base.rstrip("/") + "/" + AGENT_MANIFEST_NAME


def _normalize_notes(value) -> list[str]:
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


def _normalize_features(value) -> list[str]:
    if isinstance(value, str):
        raw = re.split(r"[,;\s]+", value)
    elif isinstance(value, (list, tuple, set)):
        raw = [str(item) for item in value]
    else:
        return []
    features: list[str] = []
    for item in raw:
        text = str(item).strip().lower()
        if text and text not in features:
            features.append(text)
    return features


def feature_supported(features, feature: str) -> bool:
    """旧清单没有 features 字段时，至少按 1.0.0 的行为支持聊天隐私。"""
    values = _normalize_features(features)
    if feature == FEATURE_CHAT_PRIVACY and not values:
        return True
    return feature in values


def _int(value, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def parse_release(
    manifest: dict, base_url: str = DEFAULT_UPDATE_URL
) -> ChatAgentRelease | None:
    data = manifest if isinstance(manifest, dict) else None
    if not data:
        return None
    version = str(data.get("version") or "").strip().lstrip("vV")
    if not version:
        return None
    download_url = str(data.get("download_url") or data.get("url") or "").strip()
    if download_url:
        download_url = urljoin(base_url, download_url)
    minecraft = data.get("minecraft")
    if isinstance(minecraft, dict):
        min_minecraft = str(minecraft.get("min") or MIN_MINECRAFT).strip()
    else:
        min_minecraft = str(minecraft or MIN_MINECRAFT).strip()
    return ChatAgentRelease(
        version=version,
        agent_api=max(0, _int(data.get("agent_api"), AGENT_API)),
        min_launcher_version=str(data.get("min_launcher_version") or "").strip(),
        min_minecraft=min_minecraft or MIN_MINECRAFT,
        download_url=download_url,
        sha256=str(data.get("sha256") or "").strip().lower(),
        size=max(0, _int(data.get("size"), 0)),
        released=str(data.get("released") or ""),
        features=_normalize_features(data.get("features")),
        notes=_normalize_notes(data.get("notes")),
    )


def fetch_release(url: str = DEFAULT_UPDATE_URL) -> ChatAgentRelease | None:
    target = manifest_url(url)
    # 组件只在设置页由用户主动启用时读取，给镜像留足握手时间。
    return parse_release(fetch_manifest(target, timeout=40), target)


def release_problem(release: ChatAgentRelease | None) -> str:
    """返回组件当前不可用的原因；空字符串表示可以使用。"""
    if release is None:
        return "发布清单里还没有聊天隐私组件"
    if not release.download_url:
        return "组件发布清单缺少下载地址"
    if not release.sha256:
        return "组件发布清单缺少 SHA-256，已停止下载以保护安全"
    if release.size > MAX_AGENT_BYTES:
        return "组件体积异常，已停止下载"
    if release.agent_api > AGENT_API:
        return (
            f"组件需要 Agent API {release.agent_api}，"
            f"当前启动器只支持 {AGENT_API}，请先更新启动器"
        )
    if release.min_launcher_version:
        try:
            if is_newer(release.min_launcher_version, APP_VERSION):
                return (
                    f"组件需要启动器 {release.min_launcher_version} 及以上，"
                    f"当前为 {APP_VERSION}"
                )
        except Exception:
            pass
    return ""


def _read_state(root: Path | None = None) -> dict:
    try:
        data = json.loads(state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(
    release: ChatAgentRelease,
    jar: Path,
    root: Path | None = None,
) -> None:
    state = {
        "version": release.version,
        "agent_api": release.agent_api,
        "min_minecraft": release.min_minecraft,
        "features": list(release.features),
        "sha256": release.sha256,
        "size": jar.stat().st_size if jar.is_file() else release.size,
        "filename": jar.name,
        "downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    target = state_path(root)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, target)
    except OSError:
        pass


def cached_agent(root: Path | None = None) -> CachedAgent | None:
    """返回已下载且哈希匹配的组件；没有或损坏时返回 None。"""
    data = _read_state(root)
    version = str(data.get("version") or "").strip()
    filename = str(data.get("filename") or "").strip()
    sha256 = str(data.get("sha256") or "").strip().lower()
    if not version or not filename or not sha256:
        return None
    base = Path(root) if root is not None else agent_root()
    path = base / filename
    # 只接受 cache/chat_agent 下的文件名，避免状态文件被改写后指向别处。
    if path.parent.resolve() != base.resolve() or not path.is_file():
        return None
    try:
        if sha256_file(path).lower() != sha256:
            return None
    except OSError:
        return None
    return CachedAgent(
        version=version,
        path=path,
        sha256=sha256,
        size=max(0, _int(data.get("size"), 0)),
        agent_api=max(0, _int(data.get("agent_api"), AGENT_API)),
        min_minecraft=str(data.get("min_minecraft") or MIN_MINECRAFT),
        features=_normalize_features(data.get("features")),
    )


def cached_agent_ready(root: Path | None = None) -> CachedAgent | None:
    agent = cached_agent(root)
    if agent is None or agent.agent_api > AGENT_API:
        return None
    return agent


def download_agent(
    release: ChatAgentRelease,
    root: Path | None = None,
    *,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
    threads: int = 4,
) -> Path:
    problem = release_problem(release)
    if problem:
        raise ChatAgentError(problem)
    cancel_event = cancel_event or threading.Event()
    base = Path(root) if root is not None else agent_root()
    base.mkdir(parents=True, exist_ok=True)
    dest = base / f"darkitten-chat-agent-{release.version}.jar"

    if dest.is_file():
        try:
            if sha256_file(dest, cancel_event).lower() == release.sha256:
                _write_state(release, dest, root)
                _emit(progress_cb, 100, f"组件 v{release.version} 已下载")
                return dest
        except DownloadCancelled:
            raise
        except OSError:
            pass

    def on_bytes(done: int, total: int) -> None:
        total = int(total or release.size or 0)
        if total:
            percent = max(1, min(99, int(done * 100 / total)))
            _emit(
                progress_cb,
                percent,
                f"组件下载中 · {done / 1024:.0f}/{total / 1024:.0f} KB",
            )
        else:
            _emit(progress_cb, 50, f"组件下载中 · {done / 1024:.0f} KB")

    def verify(path: Path) -> bool:
        return sha256_file(path, cancel_event).lower() == release.sha256

    _emit(progress_cb, 1, f"正在下载聊天隐私组件 v{release.version}…")
    try:
        download_with_mirrors(
            release.download_url,
            dest,
            size=release.size,
            cancel_event=cancel_event,
            progress_cb=on_bytes,
            connections=2,
            verify=verify,
        )
    except DownloadCancelled:
        raise
    except Exception as exc:
        raise ChatAgentError(f"聊天隐私组件下载失败：{exc}") from exc

    if not dest.is_file():
        raise ChatAgentError("聊天隐私组件下载后找不到文件")
    if dest.stat().st_size > MAX_AGENT_BYTES:
        try:
            dest.unlink()
        except OSError:
            pass
        raise ChatAgentError("聊天隐私组件体积异常，已删除")
    digest = sha256_file(dest, cancel_event).lower()
    if digest != release.sha256:
        try:
            dest.unlink()
        except OSError:
            pass
        raise ChatAgentError("聊天隐私组件 SHA-256 校验失败，已删除损坏文件")
    _write_state(release, dest, root)
    _emit(progress_cb, 100, f"组件 v{release.version} 已就绪")
    return dest


def _emit(progress: ProgressCallback | None, percent: int, message: str) -> None:
    if progress is not None:
        progress(max(0, min(100, int(percent))), str(message))


def _mc_key(value: str) -> tuple[int, int, int] | None:
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", str(value or "").strip())
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def supports_minecraft(
    mc_version: str, minimum: str = MIN_MINECRAFT
) -> bool:
    """1.19.1 以下不注入。

    快照或自定义版本号无法直接比较，交给组件自身的结构匹配决定是否生效，
    这里按支持处理，避免把新快照误拦。
    """
    current = _mc_key(mc_version)
    floor = _mc_key(minimum) or (1, 19, 1)
    if current is None:
        return True
    return current >= floor


def ncr_installed(mods_dir: Path) -> bool:
    from . import mods

    return mods.has_mod_id(mods_dir, NCR_MOD_ID)


def resolve_for_launch(
    mc_version: str,
    mods_dir: Path,
    *,
    chat_privacy: bool = True,
    account_unlock: bool = False,
) -> LaunchDecision:
    """启动前的门控：开关由调用方判断，这里只看版本、功能、模组冲突和缓存。"""
    chat = bool(chat_privacy)
    unlock = bool(account_unlock)
    if not chat and not unlock:
        return LaunchDecision()
    if not supports_minecraft(mc_version):
        return LaunchDecision(
            warning=(
                f"当前游戏版本 {mc_version} 低于 {MIN_MINECRAFT}，"
                "聊天组件不会生效。"
            )
        )
    agent = cached_agent_ready()
    if agent is None:
        raw = cached_agent()
        if raw is not None and raw.agent_api > AGENT_API:
            return LaunchDecision(
                warning=(
                    f"聊天组件版本过新（Agent API {raw.agent_api}），"
                    "请更新启动器；本次未注入。"
                )
            )
        return LaunchDecision(
            warning="聊天组件未下载或校验失败，本次未注入；请到设置中重新下载。"
        )
    if not supports_minecraft(mc_version, agent.min_minecraft):
        return LaunchDecision(
            version=agent.version,
            warning=(
                f"当前游戏版本 {mc_version} 低于 {agent.min_minecraft}，"
                "聊天组件不会生效。"
            ),
        )

    warnings: list[str] = []
    if unlock and not feature_supported(agent.features, FEATURE_ACCOUNT_UNLOCK):
        unlock = False
        warnings.append(
            f"组件 v{agent.version} 不支持账号限制解锁，"
            "请到设置中刷新组件；本次只注入聊天隐私。"
        )
    if chat and ncr_installed(mods_dir):
        chat = False
        warnings.append("已安装 No Chat Reports，启动器跳过内置聊天隐私部分。")
    if not chat and not unlock:
        return LaunchDecision(
            version=agent.version,
            warning=" ".join(warnings),
        )

    features: list[str] = []
    if chat:
        features.append(FEATURE_CHAT_PRIVACY)
    if unlock:
        features.append(FEATURE_ACCOUNT_UNLOCK)
    return LaunchDecision(
        path=agent.path,
        version=agent.version,
        args=",".join(features),
        warning=" ".join(warnings),
    )


__all__ = [
    "AGENT_API",
    "AGENT_MANIFEST_NAME",
    "AGENT_NAME",
    "CachedAgent",
    "ChatAgentError",
    "ChatAgentRelease",
    "FEATURE_ACCOUNT_UNLOCK",
    "FEATURE_CHAT_PRIVACY",
    "LaunchDecision",
    "MIN_MINECRAFT",
    "NCR_MOD_ID",
    "agent_root",
    "cached_agent",
    "cached_agent_ready",
    "download_agent",
    "feature_supported",
    "fetch_release",
    "manifest_url",
    "ncr_installed",
    "parse_release",
    "release_problem",
    "resolve_for_launch",
    "supports_minecraft",
]
