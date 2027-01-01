from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

APP_NAME = "Darkitten Launcher"
APP_NAME_EN = "Darkitten Launcher"
APP_SHORT_NAME = "DKL"
APP_TAGLINE = "恶魔小猫的秘密基地"
APP_AUTHOR = "LFELKEEA"
APP_EMAIL = "lfel278623@outlook.com"
APP_VERSION = "2.1.1"
APP_ID = "DarkittenLauncher"
DEFAULT_UPDATE_URL = "https://lfelkeea.github.io/darkitten-launcher/update.json"

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent.parent

CONFIG_PATH = APP_DIR / "config.json"
LOG_DIR = APP_DIR / "logs"
LOG_FILE = LOG_DIR / "launcher.log"


def default_game_dir() -> str:
    """新安装默认把游戏目录放在启动器文件夹内。"""
    return str(APP_DIR / "minecraft")


def _backup_config() -> None:
    """覆盖配置前保存一份可解析的副本，供 self_heal 恢复时使用。

    只在现有文件是合法 JSON 时才备份，避免把已经损坏的内容覆盖到
    唯一一份好备份上。
    """
    if not CONFIG_PATH.exists():
        return
    try:
        json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    try:
        shutil.copyfile(
            CONFIG_PATH, CONFIG_PATH.with_name(CONFIG_PATH.name + ".bak")
        )
    except Exception:
        pass


# 个性化主题配色。ID 与 ui/theme.py 的调色板一一对应。
THEME_PALETTES = {
    "sakura": "樱花",
    "midnight": "暗夜",
    "ocean": "深海",
    "forest": "森林",
    "amber": "琥珀",
    "mono": "素白",
    "lavender": "紫罗兰",
    "peach": "蜜桃",
    "mint": "薄荷",
    "cocoa": "摩卡",
}


def _valid_hex_color(value: str) -> bool:
    text = str(value or "").strip()
    if len(text) not in (4, 7) or not text.startswith("#"):
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in text[1:])


def _clean_preset_map(raw: Any) -> dict[str, list[dict]]:
    """整理「版本 / 服务端 -> 保存的启用方案」结构。"""

    if not isinstance(raw, dict):
        return {}
    result: dict[str, list[dict]] = {}
    for key, entries in raw.items():
        container = str(key or "").strip()
        if not container or not isinstance(entries, list):
            continue
        cleaned: list[dict] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:24]
            mods = item.get("mods")
            if not name or not isinstance(mods, list):
                continue
            files: list[str] = []
            for filename in mods:
                text = str(filename or "").strip()
                if text and text not in files:
                    files.append(text)
            cleaned.append({"name": name, "mods": files})
        if cleaned:
            result[container] = cleaned
    return result


@dataclass
class Config:
    game_dir: str = ""
    java_path: str = ""
    memory_mb: int = 4096
    jvm_args: str = ""
    # 游戏版本级覆盖：一键优化只影响当前实例，不改变全局默认值。
    version_memory: dict[str, int] = field(default_factory=dict)
    version_jvm_args: dict[str, str] = field(default_factory=dict)
    download_source: str = "auto"
    download_threads: int = 8
    # 下载调度：auto 跟随网络档位，其余为固定档位；cap 只限制总连接数。
    download_mode: str = "auto"
    download_connection_cap: int = 0
    # 内容缓存：按 SHA-1 复用已下载文件，跨版本安装与整合包导入共用。
    content_cache_enabled: bool = True
    content_cache_limit_mb: int = 8192
    # 局域网内容缓存：默认关闭；开启后分享本机缓存并尝试复用邻居缓存。
    lan_cache_enabled: bool = False
    lan_cache_port: int = 39271
    lan_cache_peers: str = ""
    theme: str = "dark"
    # 模组搜索每页条数；镜像单请求限速，页越大越依赖并发分段。
    mod_page_size: int = 20
    # 个性化：主题配色（内置方案 ID）、自定义强调色、面板不透明度。
    theme_palette: str = "sakura"
    theme_accent: str = ""
    # 自定义界面配色：底色 / 卡片 / 文字。关闭时完全跟随内置配色。
    custom_theme_enabled: bool = False
    custom_bg: str = ""
    custom_card: str = ""
    custom_text: str = ""
    surface_opacity: int = 100
    # 个性化：背景图路径、显示方式、缩放、位置。
    background_image: str = ""
    background_mode: str = "cover"
    background_opacity: int = 28
    background_zoom: int = 100
    background_x: int = 50
    background_y: int = 50
    # 游戏窗口到前台时恢复正常调度，切到后台时降优先级但不动工作集。
    launch_background: bool = True
    # 游戏自动优化：启动后提升游戏优先级；检测到未响应时临时再提一档。
    game_auto_optimize: bool = True
    # 实验功能：启用后由启动器下载独立的聊天隐私组件，并在启动时注入。
    chat_privacy_enabled: bool = False
    # 实验功能：忽略账号属性里的聊天/多人/Realms 限制标记与封禁详情。
    account_unlock_enabled: bool = False
    last_version: str = ""
    player_name: str = "Steve"
    window_width: int = 1180
    window_height: int = 760
    auto_complete: bool = True
    version_isolation: bool = True
    shortcut_offered: bool = False
    # 关闭窗口后留在系统托盘继续下载/运行服务端；托盘不可用时自动忽略。
    background_enabled: bool = True
    tray_hint_shown: bool = False
    microsoft_client_id: str = ""
    microsoft_email: str = ""
    account: dict[str, Any] = field(default_factory=dict)
    # 多账户列表：每条包含 kind/name/uuid/令牌/皮肤绑定；主账号单独用 key 指向。
    accounts: list[dict[str, Any]] = field(default_factory=list)
    primary_account: str = ""
    # LittleSkin 账户资料（只保存令牌，不保存密码）；登录后会同步为游戏账户。
    littleskin_account: dict[str, Any] = field(default_factory=dict)
    skin_path: str = ""
    skin_variant: str = "classic"
    sakura_token: str = ""
    sakura_frpc_path: str = ""
    sakura_node_id: int = 0
    sakura_tunnel_id: int = 0
    # 服务端公网联机使用独立的隧道，避免和房间号隧道互相改端口。
    sakura_server_node_id: int = 0
    sakura_server_tunnel_id: int = 0
    # EasyTier P2P 联机：不需要账户，房间号同时包含网络名与密钥。
    easytier_machine_id: str = ""
    easytier_direct_only: bool = False
    easytier_hide_address: bool = False
    easytier_last_port: int = 25565
    easytier_node_ids: list[str] = field(default_factory=list)
    update_url: str = DEFAULT_UPDATE_URL
    update_auto_check: bool = True
    update_skipped_version: str = ""
    update_last_check: str = ""
    feedback_last_seen: str = ""
    developer_unlocked: bool = False
    developer_page_token: str = ""
    # 游戏版本 -> 纯加载器配置。没有条目表示原版启动。
    version_loaders: dict[str, str] = field(default_factory=dict)
    # 游戏版本 -> 保存的 Mod 配置：[{name, mods: [启用的文件名]}]。
    # 只记启用项，应用配置时其余 Mod 一律关闭。
    version_mod_presets: dict[str, list[dict]] = field(default_factory=dict)
    # 服务端目录 -> 保存的插件/Mod 配置，结构同上。
    server_addon_presets: dict[str, list[dict]] = field(default_factory=dict)
    # 游戏版本 -> 用户自定义显示名称。内部目录和 ID 保持不变。
    version_names: dict[str, str] = field(default_factory=dict)
    # 1.9.14 之前加载器版本直接出现在首页。首次运行时把旧选择迁移成绑定，
    # 之后尊重用户手动选择的“原版启动”，不再自动改回来。
    loaders_migrated: bool = False

    def __post_init__(self) -> None:
        if not self.game_dir:
            self.game_dir = default_game_dir()

    @property
    def game_path(self) -> Path:
        return Path(os.path.expandvars(self.game_dir)).expanduser()

    def version_game_path(self, version_id: str) -> Path:
        from .paths import version_game_dir

        return version_game_dir(
            self.game_path, version_id, self.version_isolation
        )

    def mods_path(self, version_id: str = "") -> Path:
        return self.version_game_path(version_id) / "mods"

    def resourcepacks_path(self, version_id: str = "") -> Path:
        return self.version_game_path(version_id) / "resourcepacks"

    def shaderpacks_path(self, version_id: str = "") -> Path:
        return self.version_game_path(version_id) / "shaderpacks"

    def loader_for(self, version_id: str) -> str:
        return str(self.version_loaders.get(version_id) or "").strip()

    def memory_for(self, version_id: str) -> int:
        """当前实例实际使用的内存；没有单独优化时沿用全局设置。"""
        try:
            value = int(self.version_memory.get(str(version_id or ""), 0) or 0)
        except Exception:
            value = 0
        return value if value >= 512 else int(self.memory_mb)

    def jvm_args_for(self, version_id: str) -> str:
        key = str(version_id or "")
        if key in self.version_jvm_args:
            return str(self.version_jvm_args.get(key) or "")
        return str(self.jvm_args or "")

    def version_name(self, version_id: str) -> str:
        return str(self.version_names.get(str(version_id or "")) or "").strip()

    def migrate_version_keys(self, version_ids) -> bool:
        """版本目录被改名后，把还认得出来的旧设置迁移到新目录名上。

        某些版本（尤其是整合包）被重命名后，自定义名称、内存、JVM 参数和
        Mod 方案还挂在旧名字上。这里按“旧名字和新目录名互为前缀且唯一”的
        规则迁移；匹配不唯一时宁可不迁移，避免张冠李戴。
        """
        ids = {str(item) for item in version_ids or [] if str(item)}
        if not ids:
            return False
        changed = False
        for attr in (
            "version_names",
            "version_memory",
            "version_jvm_args",
            "version_mod_presets",
            "version_loaders",
        ):
            mapping = getattr(self, attr, None)
            if not isinstance(mapping, dict) or not mapping:
                continue
            stale = [key for key in mapping if str(key) not in ids]
            if not stale:
                continue
            # 更长的旧名字更具体，优先让它占用目标。
            stale.sort(key=lambda key: len(str(key)), reverse=True)
            moves: dict[str, str] = {}
            taken = {key for key in mapping if str(key) in ids}
            for key in stale:
                key_text = str(key)
                if not key_text.strip():
                    continue
                candidates = [
                    vid
                    for vid in ids
                    if vid != key_text
                    and (
                        vid.startswith(key_text)
                        or key_text.startswith(vid)
                    )
                ]
                if len(candidates) != 1:
                    continue
                target = candidates[0]
                if target in taken or target in moves.values():
                    continue
                moves[key_text] = target
            for old, new in moves.items():
                mapping[new] = mapping.pop(old)
                changed = True
        return changed

    def set_version_name(self, version_id: str, name: str) -> None:
        version_id = str(version_id or "").strip()
        name = str(name or "").strip()
        if not version_id:
            return
        if name and name != version_id:
            self.version_names[version_id] = name
        else:
            self.version_names.pop(version_id, None)

    def bind_loader(self, version_id: str, loader_id: str) -> None:
        version_id = str(version_id or "").strip()
        loader_id = str(loader_id or "").strip()
        if not version_id:
            return
        if loader_id:
            self.version_loaders[version_id] = loader_id
        else:
            self.version_loaders.pop(version_id, None)

    @classmethod
    def load(cls) -> "Config":
        data: dict = {}
        try:
            if CONFIG_PATH.exists():
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}

        known = {f.name for f in fields(cls)}
        clean = {k: v for k, v in data.items() if k in known}
        cfg = cls(**clean)

        # 1.6.x 及更早版本没有线程设置；旧配置里的 BMCLAPI 单源容易在
        # 镜像不稳定时拖慢整个安装，这里一次性迁移到智能加速。
        if "download_threads" not in data and cfg.download_source == "bmclapi":
            cfg.download_source = "auto"

        if not str(cfg.player_name).strip():
            cfg.player_name = "Steve"
        try:
            cfg.memory_mb = max(512, min(65536, int(cfg.memory_mb)))
        except Exception:
            cfg.memory_mb = 4096
        if cfg.theme not in ("light", "dark"):
            cfg.theme = "light"
        if cfg.download_source not in ("auto", "official", "bmclapi"):
            cfg.download_source = "auto"
        try:
            cfg.download_threads = max(1, min(64, int(cfg.download_threads)))
        except Exception:
            cfg.download_threads = 8
        if cfg.download_mode not in (
            "auto",
            "gentle",
            "balanced",
            "speed",
            "custom",
        ):
            cfg.download_mode = "auto"
        try:
            cfg.download_connection_cap = max(
                0, min(128, int(cfg.download_connection_cap))
            )
        except Exception:
            cfg.download_connection_cap = 0
        cfg.content_cache_enabled = bool(cfg.content_cache_enabled)
        try:
            cfg.content_cache_limit_mb = max(
                0, min(102400, int(cfg.content_cache_limit_mb))
            )
        except Exception:
            cfg.content_cache_limit_mb = 8192
        cfg.lan_cache_enabled = bool(cfg.lan_cache_enabled)
        try:
            cfg.lan_cache_port = max(1024, min(65535, int(cfg.lan_cache_port)))
        except Exception:
            cfg.lan_cache_port = 39271
        cfg.lan_cache_peers = str(cfg.lan_cache_peers or "")[:2000]
        cfg.version_isolation = bool(cfg.version_isolation)
        cfg.shortcut_offered = bool(cfg.shortcut_offered)
        cfg.microsoft_client_id = str(cfg.microsoft_client_id or "").strip()
        cfg.microsoft_email = str(cfg.microsoft_email or "").strip()
        if not isinstance(cfg.account, dict):
            cfg.account = {}
        if not isinstance(cfg.littleskin_account, dict):
            cfg.littleskin_account = {}
        cfg.skin_path = str(cfg.skin_path or "").strip()
        cfg.skin_variant = (
            "slim" if str(cfg.skin_variant or "").lower() == "slim" else "classic"
        )
        cfg.sakura_token = str(cfg.sakura_token or "").strip()
        cfg.sakura_frpc_path = str(cfg.sakura_frpc_path or "").strip()
        try:
            cfg.sakura_node_id = max(0, int(cfg.sakura_node_id))
        except Exception:
            cfg.sakura_node_id = 0
        try:
            cfg.sakura_tunnel_id = max(0, int(cfg.sakura_tunnel_id))
        except Exception:
            cfg.sakura_tunnel_id = 0
        try:
            cfg.sakura_server_node_id = max(0, int(cfg.sakura_server_node_id))
        except Exception:
            cfg.sakura_server_node_id = 0
        try:
            cfg.sakura_server_tunnel_id = max(
                0, int(cfg.sakura_server_tunnel_id)
            )
        except Exception:
            cfg.sakura_server_tunnel_id = 0
        cfg.easytier_machine_id = str(cfg.easytier_machine_id or "").strip()
        if not cfg.easytier_machine_id:
            # 只在房间里用来区分玩家，不包含可识别的硬件信息。
            cfg.easytier_machine_id = hashlib.sha1(
                str(uuid.getnode()).encode("utf-8")
            ).hexdigest()[:32]
        cfg.easytier_direct_only = bool(cfg.easytier_direct_only)
        cfg.easytier_hide_address = bool(cfg.easytier_hide_address)
        try:
            cfg.easytier_last_port = max(
                1, min(65535, int(cfg.easytier_last_port))
            )
        except Exception:
            cfg.easytier_last_port = 25565
        if not isinstance(cfg.easytier_node_ids, list):
            cfg.easytier_node_ids = []
        cfg.easytier_node_ids = [
            str(item) for item in cfg.easytier_node_ids if str(item).strip()
        ]
        # 旧版本留下过本机、临时托管和测试源。现在只保留官方 GitHub Pages
        # 地址，避免升级后仍然去请求已经失效的旧地址。
        cfg.update_url = DEFAULT_UPDATE_URL
        cfg.update_auto_check = bool(cfg.update_auto_check)
        cfg.update_skipped_version = str(
            cfg.update_skipped_version or ""
        ).strip()
        cfg.update_last_check = str(cfg.update_last_check or "").strip()
        cfg.feedback_last_seen = str(cfg.feedback_last_seen or "").strip()
        cfg.developer_unlocked = bool(cfg.developer_unlocked)
        cfg.developer_page_token = str(
            cfg.developer_page_token or ""
        ).strip()
        if not isinstance(cfg.version_loaders, dict):
            cfg.version_loaders = {}
        cfg.version_loaders = {
            str(key): str(value)
            for key, value in cfg.version_loaders.items()
            if str(key).strip() and str(value).strip()
        }
        if not isinstance(cfg.version_names, dict):
            cfg.version_names = {}
        cfg.version_names = {
            str(key): str(value).strip()
            for key, value in cfg.version_names.items()
            if str(key).strip() and str(value).strip()
        }
        cfg.version_mod_presets = _clean_preset_map(cfg.version_mod_presets)
        cfg.server_addon_presets = _clean_preset_map(cfg.server_addon_presets)
        if not isinstance(cfg.version_memory, dict):
            cfg.version_memory = {}
        clean_memory: dict[str, int] = {}
        for key, value in cfg.version_memory.items():
            try:
                size = int(value)
            except Exception:
                continue
            if str(key).strip() and 512 <= size <= 65536:
                clean_memory[str(key)] = size
        cfg.version_memory = clean_memory
        if not isinstance(cfg.version_jvm_args, dict):
            cfg.version_jvm_args = {}
        cfg.version_jvm_args = {
            str(key): str(value)
            for key, value in cfg.version_jvm_args.items()
            if str(key).strip()
        }
        cfg.loaders_migrated = bool(cfg.loaders_migrated)
        if cfg.theme not in ("light", "dark"):
            cfg.theme = "dark"
        try:
            cfg.mod_page_size = max(10, min(100, int(cfg.mod_page_size)))
        except Exception:
            cfg.mod_page_size = 20
        if cfg.theme_palette not in THEME_PALETTES:
            cfg.theme_palette = "sakura"
        cfg.theme_accent = str(cfg.theme_accent or "").strip()
        if not _valid_hex_color(cfg.theme_accent):
            cfg.theme_accent = ""
        cfg.custom_theme_enabled = bool(cfg.custom_theme_enabled)
        for name in ("custom_bg", "custom_card", "custom_text"):
            value = str(getattr(cfg, name) or "").strip()
            setattr(cfg, name, value if _valid_hex_color(value) else "")
        if not any((cfg.custom_bg, cfg.custom_card, cfg.custom_text)):
            cfg.custom_theme_enabled = False
        try:
            cfg.surface_opacity = max(40, min(100, int(cfg.surface_opacity)))
        except Exception:
            cfg.surface_opacity = 100
        cfg.background_image = str(cfg.background_image or "").strip()
        # 平铺方式已移除；旧配置里的 tile 按铺满裁切处理。
        if cfg.background_mode not in ("cover", "contain"):
            cfg.background_mode = "cover"
        try:
            cfg.background_opacity = max(0, min(100, int(cfg.background_opacity)))
        except Exception:
            cfg.background_opacity = 28
        try:
            cfg.background_zoom = max(50, min(200, int(cfg.background_zoom)))
        except Exception:
            cfg.background_zoom = 100
        for name in ("background_x", "background_y"):
            try:
                setattr(cfg, name, max(0, min(100, int(getattr(cfg, name)))))
            except Exception:
                setattr(cfg, name, 50)
        cfg.launch_background = bool(cfg.launch_background)
        cfg.game_auto_optimize = bool(cfg.game_auto_optimize)
        cfg.chat_privacy_enabled = bool(cfg.chat_privacy_enabled)
        cfg.account_unlock_enabled = bool(cfg.account_unlock_enabled)
        # 旧版本只有单份 account/player_name。加载时统一迁移成账户列表，
        # 之后所有启动和皮肤逻辑都认列表，旧字段只作为主账号的镜像。
        if not isinstance(cfg.accounts, list):
            cfg.accounts = []
        cfg.accounts = [item for item in cfg.accounts if isinstance(item, dict)]
        cfg.primary_account = str(cfg.primary_account or "").strip()
        try:
            from .accounts import ensure_accounts

            ensure_accounts(cfg)
        except Exception:
            pass
        return cfg

    @property
    def sakura_access_token(self) -> str:
        from .secret import unprotect

        return unprotect(self.sakura_token)

    def set_sakura_token(self, token: str) -> None:
        from .secret import protect

        self.sakura_token = protect(str(token or "").strip())

    def save(self) -> None:
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            # 写新配置前先留一份可用的旧配置。断电或磁盘写入失败时，
            # self_heal 可以从 config.json.bak 把用户的设置找回来。
            _backup_config()
            tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
            tmp.write_text(
                json.dumps(asdict(self), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            pass


def ensure_dirs() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    config = Config.load()
    try:
        config.game_path.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def append_log(message: str) -> None:
    """把启动器日志写入文件；失败时静默忽略。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        from datetime import datetime

        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE.open("a", encoding="utf-8") as fp:
            fp.write(f"[{stamp}] {message}\n")
    except Exception:
        pass
