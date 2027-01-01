from __future__ import annotations

import json
import os
import platform
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

WINDOWS = platform.system().lower() == "windows"
OS_NAME = "windows" if WINDOWS else ("osx" if platform.system() == "Darwin" else "linux")
ARCH_RAW = platform.machine().lower()
if ARCH_RAW in ("amd64", "x86_64", "x64"):
    ARCH = "x86_64"
elif ARCH_RAW in ("arm64", "aarch64"):
    ARCH = "arm64"
elif ARCH_RAW in ("x86", "i386", "i686"):
    ARCH = "x86"
else:
    ARCH = ARCH_RAW

TYPE_NAMES = {
    "release": "正式版",
    "snapshot": "快照",
    "old_beta": "旧测试版",
    "old_alpha": "远古版",
}

LOADER_COLORS = {
    "Forge": "#e08b3f",
    "NeoForge": "#d97706",
    "Fabric": "#d4b483",
    "Quilt": "#a78bfa",
    "OptiFine": "#5aa469",
    "LiteLoader": "#7c9cbf",
}


class VersionError(Exception):
    pass


@dataclass
class VersionSummary:
    id: str
    type: str = "release"
    loader: str = ""
    release_time: str = ""
    json_path: str = ""
    java_major: int = 0
    error: str = ""
    folder_mtime: float = 0.0
    parent_id: str = ""
    base_id: str = ""
    # 纯加载器配置：自身是加载器版本，直接继承一个原版游戏版本。
    # 整合包实例通常会再继承一层加载器，因此不会被误判成加载器。
    is_loader_profile: bool = False

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.type, self.type or "未知")

    @property
    def display_type(self) -> str:
        return self.loader or self.type_name

    @property
    def loader_version(self) -> str:
        """从版本名里提取加载器版本，失败时返回空字符串。"""
        value = self.id
        lower = value.lower()
        markers = (
            ("fabric-loader-", ""),
            ("quilt-loader-", ""),
        )
        for marker, _ in markers:
            if lower.startswith(marker):
                rest = value[len(marker) :]
                return rest.rsplit("-", 1)[0] if "-" in rest else rest
        if "-forge-" in lower:
            return value.split("-forge-", 1)[1]
        if lower.startswith("neoforge-"):
            return value[len("neoforge-") :]
        if "-neoforge-" in lower:
            return value.split("-neoforge-", 1)[1]
        return ""


def game_versions(versions: Iterable[VersionSummary]) -> list[VersionSummary]:
    return [item for item in versions if not item.is_loader_profile]


def loader_profiles(versions: Iterable[VersionSummary]) -> list[VersionSummary]:
    return [item for item in versions if item.is_loader_profile]


@dataclass
class Artifact:
    path: str
    url: str = ""
    sha1: str = ""
    size: int = 0
    name: str = ""


@dataclass
class NativeArtifact:
    artifact: Artifact
    excludes: list[str] = field(default_factory=list)


@dataclass
class ResolvedVersion:
    id: str
    jar_id: str
    type: str
    release_time: str
    main_class: str
    asset_index_id: str
    asset_index_url: str
    asset_index_sha1: str
    asset_index_size: int
    assets: str
    libraries: list[dict[str, Any]]
    arguments: dict[str, list[Any]]
    minecraft_arguments: str
    default_user_jvm: list[Any]
    logging: dict[str, Any]
    java_major: int
    client_download: dict[str, Any]
    chain: list[str]
    loader: str
    json_path: str
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def client_jar(self) -> str:
        return self.jar_id

    @property
    def game_version(self) -> str:
        """实际 Minecraft 版本号，跳过 Fabric/Forge 等加载器父节点。

        ``jar_id`` 在加载器实例里可能指向 ``fabric-loader-0.19.5-1.21.11``，
        不能直接拿来和 1.20 比较，否则 quickPlay 参数会被误判为不支持。
        """
        for item in reversed(self.chain or []):
            text = str(item or "").strip()
            if re.fullmatch(r"\d+(?:\.\d+)+", text):
                return text
            if re.fullmatch(r"\d{2}w\d{2}[a-z]", text):
                return "1.20"
        client = str((self.raw or {}).get("clientVersion") or "").strip()
        if re.fullmatch(r"\d+(?:\.\d+)+", client):
            return client
        return self.jar_id or self.id


def base_version(resolved: ResolvedVersion) -> str:
    """实例对应的原版版本号，取继承链最底层。

    全合并导出（PCL/HMCL）只有一条链记录，此时退到 ``clientVersion``，
    与 :func:`_base_version_of` 保持同一套判定。
    """
    chain = [str(item or "") for item in (resolved.chain or []) if item]
    if len(chain) > 1:
        return chain[0]
    client = str((resolved.raw or {}).get("clientVersion") or "").strip()
    if re.fullmatch(r"\d+(?:\.\d+)+", client):
        return client
    return chain[0] if chain else resolved.id


# ---------------------------------------------------------------------------
# Rules

def _version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in re.split(r"[._\-+]", str(value)):
        m = re.match(r"(\d+)", piece)
        if m:
            parts.append(int(m.group(1)))
    return tuple(parts)


def _compare_versions(a: str, b: str) -> int:
    ta, tb = _version_tuple(a), _version_tuple(b)
    length = max(len(ta), len(tb))
    ta += (0,) * (length - len(ta))
    tb += (0,) * (length - len(tb))
    return (ta > tb) - (ta < tb)


def _os_matches(os_rule: dict[str, Any]) -> bool:
    name = os_rule.get("name")
    if name and name != OS_NAME:
        return False

    arch = os_rule.get("arch")
    if arch:
        if ARCH == "x86_64":
            if arch not in ("x86_64", "amd64", "x64"):
                return False
        elif ARCH == "arm64":
            if arch not in ("arm64", "aarch64"):
                return False
        elif arch != ARCH:
            return False

    version = os_rule.get("version")
    if version:
        try:
            if not re.search(version, platform.version()):
                return False
        except re.error:
            pass

    version_range = os_rule.get("versionRange")
    if version_range:
        current = platform.version()
        minimum = version_range.get("min")
        maximum = version_range.get("max")
        if minimum and _compare_versions(current, minimum) < 0:
            return False
        if maximum and _compare_versions(current, maximum) > 0:
            return False

    return True


def rules_allowed(
    rules: Iterable[dict[str, Any]] | None,
    features: dict[str, bool] | None = None,
) -> bool:
    if not rules:
        return True
    features = features or {}
    allowed = False
    for rule in rules:
        action = rule.get("action", "allow")
        match = True
        if "os" in rule and not _os_matches(rule["os"]):
            match = False
        if match and "features" in rule:
            for key, value in rule["features"].items():
                if bool(features.get(key, False)) != bool(value):
                    match = False
                    break
        if match:
            allowed = action == "allow"
    return allowed


def features_for(extra: dict[str, bool] | None = None) -> dict[str, bool]:
    features = {
        "is_demo_user": False,
        "has_custom_resolution": False,
        "has_quick_plays_support": False,
        "is_quick_play_singleplayer": False,
        "is_quick_play_multiplayer": False,
        "is_quick_play_realms": False,
    }
    if extra:
        features.update(extra)
    return features


def library_allowed(lib: dict[str, Any], features: dict[str, bool] | None = None) -> bool:
    return rules_allowed(lib.get("rules"), features)


# ---------------------------------------------------------------------------
# Maven helpers

def maven_path(name: str) -> str:
    name = name.split("@", 1)[0]
    parts = name.split(":")
    if len(parts) < 3:
        return ""
    group, artifact, version = parts[0], parts[1], parts[2]
    classifier = parts[3] if len(parts) > 3 else ""
    filename = f"{artifact}-{version}"
    if classifier:
        filename += f"-{classifier}"
    filename += ".jar"
    return "/".join(group.split(".") + [artifact, version, filename])


def library_artifact(lib: dict[str, Any]) -> Artifact | None:
    downloads = lib.get("downloads") or {}
    art = downloads.get("artifact")
    if isinstance(art, dict) and (art.get("path") or art.get("url")):
        path = art.get("path") or maven_path(lib.get("name", ""))
        url = art.get("url", "")
        if not url:
            base = str(lib.get("url") or "https://libraries.minecraft.net/")
            if not base.endswith("/"):
                base += "/"
            url = base + path
        return Artifact(
            path=path,
            url=url,
            sha1=art.get("sha1", ""),
            size=int(art.get("size") or 0),
            name=lib.get("name", ""),
        )

    if downloads:
        # 只提供 classifiers 的库是纯 natives 包，不进入 classpath。
        return None
    path = maven_path(lib.get("name", ""))
    if not path:
        return None
    base = str(lib.get("url") or "https://libraries.minecraft.net/")
    if not base.endswith("/"):
        base += "/"
    # Fabric / Quilt 的 profile 不带 downloads 字段，只把大小与校验值写在
    # 库条目顶层。丢掉它们会让安装进度少算这些文件，最后一个文件明明还
    # 在下载，界面却已经显示 “xx/xx MB” 满了。
    return Artifact(
        path=path,
        url=base + path,
        sha1=str(lib.get("sha1") or ""),
        size=int(lib.get("size") or 0),
        name=lib.get("name", ""),
    )


def natives_classifier(lib: dict[str, Any]) -> str | None:
    natives = lib.get("natives")
    if not isinstance(natives, dict):
        return None
    classifier = natives.get(OS_NAME)
    if not classifier:
        return None
    arch = "64" if ARCH in ("x86_64", "arm64") else "32"
    return str(classifier).replace("${arch}", arch)


def native_artifact(lib: dict[str, Any]) -> NativeArtifact | None:
    classifier = natives_classifier(lib)
    if not classifier:
        return None
    downloads = lib.get("downloads") or {}
    classifiers = downloads.get("classifiers") or {}
    art = classifiers.get(classifier)
    if not isinstance(art, dict):
        return None
    path = art.get("path") or ""
    if not path:
        name = lib.get("name", "")
        parts = name.split(":")
        if len(parts) >= 3:
            group, artifact, version = parts[:3]
            path = "/".join(
                group.split(".")
                + [artifact, version, f"{artifact}-{version}-{classifier}.jar"]
            )
    url = art.get("url", "")
    if not url:
        base = str(lib.get("url") or "https://libraries.minecraft.net/")
        if not base.endswith("/"):
            base += "/"
        url = base + path
    if not path:
        return None
    extract = lib.get("extract") or {}
    excludes = list(extract.get("exclude") or [])
    return NativeArtifact(
        artifact=Artifact(
            path=path,
            url=url,
            sha1=art.get("sha1", ""),
            size=int(art.get("size") or 0),
            name=lib.get("name", ""),
        ),
        excludes=excludes,
    )


def active_library_artifacts(
    resolved: ResolvedVersion, features: dict[str, bool] | None = None
) -> list[Artifact]:
    result: list[Artifact] = []
    seen: set[str] = set()
    for lib in resolved.libraries:
        if not library_allowed(lib, features):
            continue
        art = library_artifact(lib)
        if art and art.path and art.path not in seen:
            seen.add(art.path)
            result.append(art)
    return result


def active_natives(resolved: ResolvedVersion) -> list[NativeArtifact]:
    result: list[NativeArtifact] = []
    seen: set[str] = set()
    for lib in resolved.libraries:
        if not library_allowed(lib, features_for()):
            continue
        native = native_artifact(lib)
        if native and native.artifact.path not in seen:
            seen.add(native.artifact.path)
            result.append(native)
    return result


def detect_loader(chain: list[str], main_class: str, libraries: list[dict[str, Any]]) -> str:
    blob = " ".join(chain).lower()
    main = (main_class or "").lower()
    lib_names = [str(lib.get("name", "")).lower() for lib in libraries]
    # NeoForge 1.20.1 沿用 Forge 的版本命名（如 1.20.1-forge-47.1.106），
    # 需要先看依赖里的 net.neoforged 才能和真正的 Forge 区分开。
    if (
        "neoforge" in blob
        or "neoforge" in main
        or any("net.neoforged" in name for name in lib_names)
    ):
        return "NeoForge"
    if "forge" in blob or "fml" in main or "forge" in main:
        return "Forge"
    if "quilt" in blob or "quilt" in main:
        return "Quilt"
    if "fabric" in blob or "fabric" in main:
        return "Fabric"
    if "optifine" in blob or "optifine" in main:
        return "OptiFine"
    if "liteloader" in blob or "liteloader" in main:
        return "LiteLoader"
    for name in lib_names:
        if "net.minecraftforge" in name:
            return "Forge"
        if "net.fabricmc" in name:
            return "Fabric"
        if "org.quiltmc" in name:
            return "Quilt"
    return ""


# ---------------------------------------------------------------------------
# Loading / resolving versions

def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise VersionError(f"无法读取版本 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise VersionError("版本 JSON 格式不正确")
    return data


def version_json_path(game_dir: Path, version_id: str) -> Path:
    return game_dir / "versions" / version_id / f"{version_id}.json"


def clone_version_folder(
    game_dir: Path, source_id: str, new_id: str
) -> Path:
    """以 source_id 为模板新建一个版本实例目录，不下载任何文件。

    新实例写成原版风格的清单（``id`` + ``inheritsFrom``），这样
    ``scan_versions`` 不会把它当成加载器配置，两个实例可以各自绑定
    不同加载器、各自独立保存存档与 Mod。
    """
    game_dir = Path(game_dir)
    source_id = str(source_id or "").strip()
    new_id = str(new_id or "").strip()
    if not source_id or not new_id:
        raise VersionError("缺少版本名称")
    if source_id == new_id:
        raise VersionError("新版本名称不能和原版本相同")
    target = game_dir / "versions" / new_id
    if target.exists() or find_version_json(game_dir, new_id) is not None:
        raise VersionError(f"版本 {new_id} 已存在")

    resolved = resolve_version(game_dir, source_id)
    base = base_version(resolved)
    # 只有「纯官方清单」才让副本继承父版本。全合并实例（PCL / HMCL
    # 导出）自带 mainClass 与加载器库，写成 inheritsFrom 会把这些内容
    # 丢掉，副本直接启动不了。
    raw = resolved.raw
    self_contained = bool(str(raw.get("inheritsFrom") or "").strip()) or any(
        isinstance(lib.get("name"), str) and ":" in str(lib.get("name"))
        for lib in (raw.get("libraries") or [])
        if isinstance(lib, dict)
    )
    parent_exists = (
        not self_contained
        and bool(base)
        and find_version_json(game_dir, base) is not None
    )

    payload: dict[str, Any] = {
        "id": new_id,
        "type": resolved.type or "release",
        "releaseTime": resolved.release_time or "",
    }
    if parent_exists:
        payload["inheritsFrom"] = base
        payload["clientVersion"] = base
    else:
        # 自包含实例（PCL/HMCL 合并导出）没有父级可继承，把源实例的
        # 启动要素原样搬过来，只换 id。
        for key in (
            "clientVersion",
            "assets",
            "assetIndex",
            "downloads",
            "libraries",
            "arguments",
            "minecraftArguments",
            "mainClass",
            "javaVersion",
            "logging",
        ):
            value = resolved.raw.get(key)
            if value not in (None, "", [], {}):
                payload[key] = value

    target.mkdir(parents=True, exist_ok=True)
    json_path = version_json_path(game_dir, new_id)
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return target


def _version_json_payload(path: Path) -> dict[str, Any] | None:
    """读取并判断一个 JSON 是否像版本清单，不像就返回 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    markers = ("inheritsFrom", "libraries", "mainClass", "downloads",
               "arguments", "minecraftArguments", "assetIndex")
    if not any(key in data for key in markers):
        return None
    return data


def find_version_json(game_dir: Path, version_id: str) -> Path | None:
    """定位版本目录里的清单 JSON。

    标准布局是 ``<版本目录>/<版本目录名>.json``，但玩家用 PCL、HMCL 等工具
    「导出/合并」出来的实例，目录名和 JSON 文件名经常对不上。找不到同名
    文件时依次退让：JSON 里 ``id`` 与目录名一致的 → 目录内唯一一份像版本
    清单的 JSON。都不满足才返回 None。
    """
    folder = Path(game_dir) / "versions" / version_id
    canonical = folder / f"{version_id}.json"
    if canonical.is_file():
        return canonical
    if not folder.is_dir():
        return None
    matched: list[Path] = []
    candidates: list[Path] = []
    try:
        entries = sorted(folder.glob("*.json"))
    except OSError:
        return None
    for path in entries:
        data = _version_json_payload(path)
        if data is None:
            continue
        if str(data.get("id") or "") == version_id:
            matched.append(path)
        else:
            candidates.append(path)
    if matched:
        return matched[0]
    if len(candidates) == 1:
        return candidates[0]
    return None


def load_chain(game_dir: Path, version_id: str) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    current = version_id
    while current:
        if current in seen:
            raise VersionError("版本继承出现循环")
        seen.add(current)
        path = find_version_json(game_dir, current)
        if path is None:
            raise VersionError(f"缺少版本文件：{current}.json")
        data = _read_json(path)
        data.setdefault("id", current)
        chain.append(data)
        current = data.get("inheritsFrom") or ""
    chain.reverse()
    return chain


def instance_loader_profile(game_dir: Path, version_id: str) -> str:
    """返回游戏实例 JSON 里直接继承的加载器 profile。

    有些实例（包括整合包导入和旧版启动器建的副本）自己是一份很薄的
    游戏清单，通过 ``inheritsFrom`` 指向某个纯加载器 profile。切换加载器
    时应该改写这一条继承关系，而不是换到另一个游戏版本目录。
    """
    try:
        resolved = resolve_version(game_dir, version_id)
    except Exception:
        return ""
    parent_id = str((resolved.raw or {}).get("inheritsFrom") or "")
    if not parent_id:
        return ""
    try:
        parent = resolve_version(game_dir, parent_id)
    except Exception:
        return ""
    return parent_id if parent.loader else ""


def set_instance_loader(
    game_dir: Path, version_id: str, loader_id: str
) -> bool:
    """原地替换游戏实例继承的加载器 profile。

    ``loader_id`` 为空表示退回原版（改为继承该 MC 的原版版本）。
    只处理 ``inheritsFrom`` 指向加载器 profile 的实例；其它版本返回 False。
    改写不会动实例自己的目录、存档和 Mod，也不会新建游戏版本。
    """
    game_dir = Path(game_dir)
    current_parent = instance_loader_profile(game_dir, version_id)
    if not current_parent:
        return False
    try:
        resolved = resolve_version(game_dir, version_id)
        base = base_version(resolved)
    except Exception:
        return False
    target_parent = str(loader_id or base or "")
    if not target_parent:
        return False
    if target_parent == current_parent:
        return True
    path = find_version_json(game_dir, version_id)
    if path is None:
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    data["inheritsFrom"] = target_parent
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def _base_version_of(chain: list[dict[str, Any]]) -> str:
    """推断版本链对应的原版 Minecraft 版本号。

    正常继承链的最底层就是原版。但 PCL/HMCL 导出的「全合并」实例没有
    ``inheritsFrom``，整份 JSON 只有一条记录，真实游戏版本记在
    ``clientVersion`` 里（例如 ``1.21.4-Fabric 0.16.10`` 的 clientVersion
    是 ``1.21.4``）。不读这个字段的话，base_id 会退化成版本自己的名字，
    导致整合包/加载器实例认不出对应原版，Mod 兼容性判断全部走偏。
    """
    base = str(chain[0].get("id") or "")
    if len(chain) > 1 and base:
        return base
    for data in chain:
        client = str(data.get("clientVersion") or "").strip()
        if re.fullmatch(r"\d+(?:\.\d+)+", client):
            return client
    return base


def _merge_libraries(
    chain: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for data in chain:
        for lib in data.get("libraries") or []:
            if not isinstance(lib, dict):
                continue
            name = str(lib.get("name", ""))
            parts = name.split(":")
            key = ":".join(parts[:2]) if len(parts) >= 2 else name
            classifier = parts[3] if len(parts) > 3 else ""
            key = f"{key}:{classifier}"
            if not key:
                key = f"unknown-{len(order)}"
            existing = merged.get(key)
            if existing is not None:
                # 同一坐标在不同系统上可能是不同版本：1.8.5 的 LWJGL 给
                # Windows/Linux 用 2.9.4，给 macOS 用 2.9.2。若让后者的
                # macOS 专用条目直接覆盖前者，随后 OS 规则又会把它过滤掉，
                # 最终整条库既不下载也不进 classpath，游戏起来就报
                # NoClassDefFoundError。这里只让适用于当前系统的条目覆盖。
                if library_allowed(existing) and not library_allowed(lib):
                    continue
                try:
                    order.remove(key)
                except ValueError:
                    pass
            merged[key] = lib
            order.append(key)
    return [merged[k] for k in order]


def _merge_args(chain: list[dict[str, Any]], key: str) -> list[Any]:
    result: list[Any] = []
    for data in chain:
        arguments = data.get("arguments") or {}
        if isinstance(arguments, dict):
            values = arguments.get(key)
            if isinstance(values, list):
                result.extend(values)
    return result


def _last(chain: list[dict[str, Any]], key: str, default: Any = None) -> Any:
    for data in reversed(chain):
        if key in data and data[key] is not None:
            return data[key]
    return default


def resolve_version(game_dir: Path, version_id: str) -> ResolvedVersion:
    chain = load_chain(game_dir, version_id)
    child = chain[-1]

    def tail(key: str, default: Any = None) -> Any:
        for data in reversed(chain):
            value = data.get(key)
            if value:
                return value
        return default

    main_class = str(tail("mainClass", ""))
    libraries = _merge_libraries(chain)
    loader = detect_loader([str(d.get("id", "")) for d in chain], main_class, libraries)

    downloads = {}
    for data in chain:
        downloads.update(data.get("downloads") or {})
    client_download = downloads.get("client") or {}

    jar_id = ""
    for data in reversed(chain):
        if data.get("jar"):
            jar_id = str(data["jar"])
            break
    if not jar_id:
        own_client = (child.get("downloads") or {}).get("client") or {}
        if own_client.get("url"):
            jar_id = str(child.get("id", version_id))
        elif len(chain) > 1:
            # Fabric/Forge/NeoForge 的版本 JSON 只描述加载器，客户端 jar
            # 仍然来自父版本；不能把父级的 downloads.client 误当成本版本自带。
            parent = chain[-2]
            jar_id = str(parent.get("jar") or parent.get("id") or version_id)
        else:
            jar_id = str(child.get("id", version_id))

    asset_index = _last(chain, "assetIndex", {}) or {}
    assets = str(_last(chain, "assets", "") or "")

    java_version = _last(chain, "javaVersion", {}) or {}
    try:
        java_major = int(java_version.get("majorVersion") or 0)
    except Exception:
        java_major = 0

    merged_raw: dict[str, Any] = {}
    for data in chain:
        merged_raw.update(data)

    return ResolvedVersion(
        id=str(child.get("id", version_id)),
        jar_id=jar_id,
        type=str(tail("type", "release")),
        release_time=str(tail("releaseTime", "")),
        main_class=main_class,
        asset_index_id=str(asset_index.get("id") or assets or ""),
        asset_index_url=str(asset_index.get("url") or ""),
        asset_index_sha1=str(asset_index.get("sha1") or ""),
        asset_index_size=int(asset_index.get("size") or 0),
        assets=assets,
        libraries=libraries,
        arguments={
            "game": _merge_args(chain, "game"),
            "jvm": _merge_args(chain, "jvm"),
        },
        minecraft_arguments=str(tail("minecraftArguments", "") or ""),
        default_user_jvm=_merge_args(chain, "default-user-jvm"),
        logging=_last(chain, "logging", {}) or {},
        java_major=java_major,
        client_download=client_download,
        chain=[str(d.get("id", "")) for d in chain],
        loader=loader,
        json_path=str(
            find_version_json(game_dir, version_id)
            or version_json_path(game_dir, version_id)
        ),
        raw=merged_raw,
    )


def client_jar_path(game_dir: Path, resolved: ResolvedVersion) -> Path:
    path = game_dir / "versions" / resolved.jar_id / f"{resolved.jar_id}.jar"
    if path.exists():
        return path
    own = game_dir / "versions" / resolved.id / f"{resolved.id}.jar"
    return own


def libraries_dir(game_dir: Path) -> Path:
    return game_dir / "libraries"


def assets_dir(game_dir: Path) -> Path:
    return game_dir / "assets"


def natives_dir(game_dir: Path, resolved: ResolvedVersion) -> Path:
    return game_dir / "versions" / resolved.id / "natives"


def asset_index_path(game_dir: Path, resolved: ResolvedVersion) -> Path:
    return assets_dir(game_dir) / "indexes" / f"{resolved.asset_index_id}.json"


_ASSET_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def read_asset_index(index_path: Path) -> tuple[dict[str, Any], str]:
    """解析资源索引，返回 (objects, 错误说明)。

    错误说明非空表示索引不可用。结构不对时不能当成“空资源清单”，
    否则完整离线检查和安装完成判定都会把坏索引判成齐全。
    """
    try:
        data = json.loads(Path(index_path).read_text(encoding="utf-8"))
    except OSError:
        return {}, "无法读取"
    except Exception as exc:
        return {}, f"不是有效的 JSON（{exc}）"
    if not isinstance(data, dict):
        return {}, "格式不正确：顶层不是对象"
    objects = data.get("objects")
    if not isinstance(objects, dict):
        return {}, "格式不正确：缺少 objects 对象"
    for name, obj in objects.items():
        if not isinstance(obj, dict):
            return {}, f"格式不正确：{name} 条目不是对象"
        digest = str(obj.get("hash") or "")
        if not _ASSET_HASH_RE.match(digest):
            return {}, f"格式不正确：{name} 的资源哈希无效"
    return objects, ""


# ---------------------------------------------------------------------------
# Scanning

def dependent_versions(game_dir: Path, version_id: str) -> list[str]:
    """返回所有直接或间接依赖 version_id 的已安装版本。"""
    root = Path(game_dir) / "versions"
    if not root.exists():
        return []
    result: list[str] = []
    for folder in root.iterdir():
        if not folder.is_dir() or folder.name == version_id:
            continue
        json_path = find_version_json(game_dir, folder.name)
        if json_path is None:
            continue
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        seen: set[str] = set()
        current = data
        while isinstance(current, dict):
            parent = str(current.get("inheritsFrom") or "")
            if not parent:
                break
            if parent == version_id:
                result.append(folder.name)
                break
            if parent in seen:
                break
            seen.add(parent)
            parent_path = version_json_path(game_dir, parent)
            try:
                current = json.loads(parent_path.read_text(encoding="utf-8"))
            except Exception:
                break
    return result


def forget_deleted_version(config, version_id: str, is_profile: bool) -> bool:
    """删除版本后清理启动器配置里指向它的记录。

    只改配置，不动任何游戏文件：删游戏版本不会带走加载器，删加载器
    也不会带走游戏版本；删加载器时最多让绑定它的游戏退回原版启动。
    """
    version_id = str(version_id or "")
    if not version_id:
        return False
    changed = False
    if str(getattr(config, "last_version", "") or "") == version_id:
        config.last_version = ""
        changed = True
    loaders = getattr(config, "version_loaders", None)
    if isinstance(loaders, dict):
        if loaders.pop(version_id, None) is not None:
            changed = True
        if is_profile:
            for game_id in list(loaders):
                if loaders[game_id] == version_id:
                    del loaders[game_id]
                    changed = True
    return changed


def scan_versions(game_dir: Path) -> list[VersionSummary]:
    versions_root = game_dir / "versions"
    result: list[VersionSummary] = []
    if not versions_root.exists():
        return result

    for folder in versions_root.iterdir():
        if not folder.is_dir():
            continue
        json_path = find_version_json(game_dir, folder.name)
        if json_path is None:
            continue
        summary = VersionSummary(
            id=folder.name,
            json_path=str(json_path),
            folder_mtime=folder.stat().st_mtime,
        )
        try:
            chain = load_chain(game_dir, folder.name)
            child = chain[-1]
            main_class = ""
            for data in reversed(chain):
                if data.get("mainClass"):
                    main_class = str(data["mainClass"])
                    break
            libs: list[dict[str, Any]] = []
            for data in chain:
                libs.extend(data.get("libraries") or [])
            summary.type = str(child.get("type") or "release")
            summary.release_time = str(child.get("releaseTime") or "")
            summary.loader = detect_loader(
                [str(d.get("id", "")) for d in chain], main_class, libs
            )
            summary.parent_id = str(child.get("inheritsFrom") or "")
            summary.base_id = _base_version_of(chain)
            if summary.loader and summary.parent_id:
                try:
                    parent_chain = load_chain(game_dir, summary.parent_id)
                    parent_main = ""
                    for data in reversed(parent_chain):
                        if data.get("mainClass"):
                            parent_main = str(data["mainClass"])
                            break
                    parent_libs: list[dict[str, Any]] = []
                    for data in parent_chain:
                        parent_libs.extend(data.get("libraries") or [])
                    parent_loader = detect_loader(
                        [str(d.get("id", "")) for d in parent_chain],
                        parent_main,
                        parent_libs,
                    )
                except Exception:
                    parent_loader = ""
                summary.is_loader_profile = not parent_loader
            for data in reversed(chain):
                java_version = data.get("javaVersion") or {}
                try:
                    summary.java_major = int(java_version.get("majorVersion") or 0)
                except Exception:
                    summary.java_major = 0
                if summary.java_major:
                    break
        except Exception as exc:
            summary.error = str(exc)
            summary.type = "unknown"
        result.append(summary)

    def sort_key(item: VersionSummary) -> tuple:
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})T", item.release_time)
        stamp = 0
        if m:
            try:
                from datetime import datetime

                stamp = datetime(
                    int(m.group(1)), int(m.group(2)), int(m.group(3))
                ).timestamp()
            except Exception:
                stamp = 0
        return (item.error == "", stamp or item.folder_mtime)

    result.sort(key=sort_key, reverse=True)
    return result


def check_installation(
    game_dir: Path, resolved: ResolvedVersion, check_assets: bool = False
) -> list[str]:
    """返回缺失文件的描述列表。"""
    missing: list[str] = []

    def size_ok(path: Path, expected: int) -> bool:
        try:
            if not path.is_file():
                return False
            if expected > 0 and path.stat().st_size != expected:
                return False
        except OSError:
            return False
        return True

    jar = client_jar_path(game_dir, resolved)
    if not size_ok(
        jar, int((resolved.client_download or {}).get("size") or 0)
    ):
        missing.append(f"客户端 {resolved.jar_id}.jar")

    for art in active_library_artifacts(resolved):
        path = libraries_dir(game_dir) / art.path
        if not size_ok(path, art.size):
            missing.append(f"依赖库 {art.name or art.path}")

    index_path = asset_index_path(game_dir, resolved)
    if not index_path.exists():
        missing.append("资源索引文件")

    log_file = ((resolved.logging or {}).get("client") or {}).get("file") or {}
    if log_file.get("id"):
        path = assets_dir(game_dir) / "log_configs" / str(log_file["id"])
        if not size_ok(path, int(log_file.get("size") or 0)):
            missing.append("日志配置")

    if check_assets and index_path.exists():
        objects, index_error = read_asset_index(index_path)
        expected_index = int(resolved.asset_index_size or 0)
        if expected_index > 0:
            try:
                if index_path.stat().st_size != expected_index:
                    index_error = index_error or "文件大小不符"
            except OSError:
                index_error = index_error or "无法读取"
        if index_error:
            missing.append("资源索引损坏")
        else:
            objects_root = assets_dir(game_dir) / "objects"
            entries = [
                (str(obj.get("hash", "")), int(obj.get("size") or 0))
                for obj in objects.values()
                if str(obj.get("hash", ""))
            ]

            def chunk_missing(
                items: list[tuple[str, int]],
            ) -> bool:
                for h, expected in items:
                    path = objects_root / h[:2] / h
                    if not path.exists():
                        return True
                    if expected > 0:
                        try:
                            if path.stat().st_size != expected:
                                return True
                        except OSError:
                            return True
                return False

            missing_asset = False
            if len(entries) >= 64:
                # 几千个 stat 逐个做在机械盘上要花一两秒，
                # 分块并行检查，任一块缺失就停。
                workers = min(8, max(2, len(entries) // 256))
                chunks = [entries[i::workers] for i in range(workers)]
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    missing_asset = any(pool.map(chunk_missing, chunks))
            elif entries:
                missing_asset = chunk_missing(entries)
            if missing_asset:
                missing.append("资源文件")

    return missing


def installation_ready(
    game_dir: Path, version_id: str, check_assets: bool = True
) -> bool:
    """纯本地检查版本是否已经完整，不发任何网络请求。

    导入本地版本包时先跑一遍：已经完整的包直接落到 versions 目录，
    不再走 Installer 的测速与补全流程，弱网下也不会白等。
    """
    try:
        resolved = resolve_version(game_dir, version_id)
        return not check_installation(game_dir, resolved, check_assets=check_assets)
    except Exception:
        return False
