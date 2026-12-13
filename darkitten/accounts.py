from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .secret import protect, unprotect

NAME_RE = re.compile(r"^[A-Za-z0-9_]{3,16}$")
DEFAULT_OFFLINE_NAME = "Steve"


def valid_player_name(name: str) -> bool:
    return bool(NAME_RE.fullmatch(name.strip()))


def offline_uuid(name: str) -> str:
    """生成与 Minecraft 离线模式一致的 UUID（MD5 version 3）。"""
    digest = bytearray(hashlib.md5(f"OfflinePlayer:{name}".encode("utf-8")).digest())
    digest[6] = (digest[6] & 0x0F) | 0x30
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


@dataclass
class Account:
    kind: str = "offline"
    name: str = ""
    uuid: str = ""
    access_token: str = ""
    refresh_token: str = ""
    client_id: str = ""
    client_token: str = ""
    expires_at: float = 0.0
    mc_access_token: str = ""
    mc_expires_at: float = 0.0
    xuid: str = ""
    # 每个账户各自绑定一套皮肤；主账号的皮肤会镜像到全局 skin_path。
    skin_path: str = ""
    skin_variant: str = "classic"

    @property
    def key(self) -> str:
        return account_key(self)

    @property
    def is_msa(self) -> bool:
        return self.kind == "msa"

    @property
    def is_littleskin(self) -> bool:
        return self.kind == "littleskin"

    @property
    def is_online(self) -> bool:
        """微软正版或 LittleSkin 这类需要在线验证的账户。"""
        return self.is_msa or self.is_littleskin

    @property
    def kind_label(self) -> str:
        if self.is_msa:
            return "微软正版"
        if self.is_littleskin:
            return "LittleSkin"
        return "离线模式"

    @property
    def display_name(self) -> str:
        return self.name or "Steve"

    @classmethod
    def offline(cls, name: str) -> "Account":
        return cls(kind="offline", name=name, uuid=offline_uuid(name))

    @classmethod
    def from_littleskin(cls, account) -> "Account":
        """把 LittleSkin 登录结果转成启动器当前游戏账户。"""
        return cls(
            kind="littleskin",
            name=str(getattr(account, "name", "") or ""),
            uuid=str(getattr(account, "uuid", "") or ""),
            access_token=str(getattr(account, "access_token", "") or ""),
            client_token=str(getattr(account, "client_token", "") or ""),
        )

    @classmethod
    def from_config(cls, data: dict[str, Any] | None) -> "Account":
        if not isinstance(data, dict):
            return cls()
        kind = str(data.get("kind") or "offline")
        skin_path, skin_variant = _skin_fields(data)
        if kind == "littleskin":
            return cls(
                kind="littleskin",
                name=str(data.get("name") or ""),
                uuid=str(data.get("uuid") or ""),
                access_token=unprotect(str(data.get("access_token") or "")),
                client_token=unprotect(str(data.get("client_token") or "")),
                skin_path=skin_path,
                skin_variant=skin_variant,
            )
        if kind != "msa":
            name = str(data.get("name") or "").strip()
            uid = str(data.get("uuid") or "").strip()
            if name and not uid:
                uid = offline_uuid(name)
            return cls(
                kind="offline",
                name=name,
                uuid=uid,
                skin_path=skin_path,
                skin_variant=skin_variant,
            )
        return cls(
            kind="msa",
            name=str(data.get("name") or ""),
            uuid=str(data.get("uuid") or ""),
            access_token=unprotect(str(data.get("access_token") or "")),
            refresh_token=unprotect(str(data.get("refresh_token") or "")),
            client_id=str(data.get("client_id") or "").strip(),
            expires_at=float(data.get("expires_at") or 0),
            mc_access_token=unprotect(str(data.get("mc_access_token") or "")),
            mc_expires_at=float(data.get("mc_expires_at") or 0),
            xuid=str(data.get("xuid") or ""),
            skin_path=skin_path,
            skin_variant=skin_variant,
        )

    def to_config(self) -> dict[str, Any]:
        if self.is_littleskin:
            return {
                "kind": "littleskin",
                "name": self.name,
                "uuid": self.uuid,
                "access_token": protect(self.access_token),
                "client_token": protect(self.client_token),
            }
        if not self.is_msa:
            return {}
        return {
            "kind": "msa",
            "name": self.name,
            "uuid": self.uuid,
            "access_token": protect(self.access_token),
            "refresh_token": protect(self.refresh_token),
            "client_id": self.client_id,
            "expires_at": self.expires_at,
            "mc_access_token": protect(self.mc_access_token),
            "mc_expires_at": self.mc_expires_at,
            "xuid": self.xuid,
        }

    def to_entry(self) -> dict[str, Any]:
        """写进 config.accounts 的一条记录；离线账户也会保留名称和 UUID。"""
        if self.is_online:
            entry = dict(self.to_config())
            entry["kind"] = self.kind
        else:
            entry = {
                "kind": "offline",
                "name": self.name,
                "uuid": self.uuid or offline_uuid(self.name),
            }
        entry["key"] = account_key(self)
        entry["skin_path"] = self.skin_path
        entry["skin_variant"] = (
            "slim" if str(self.skin_variant).lower() == "slim" else "classic"
        )
        return entry


def _skin_fields(data: dict[str, Any]) -> tuple[str, str]:
    path = str(data.get("skin_path") or "").strip()
    variant = "slim" if str(data.get("skin_variant") or "").lower() == "slim" else "classic"
    return path, variant


def _usable_skin_path(path: Any) -> str:
    """只保留真实存在的皮肤文件；旧版本留下的失效路径视同没有皮肤。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        return raw if Path(raw).is_file() else ""
    except OSError:
        return ""


def _local_preview_skin_path() -> str:
    """旧版本唯一保存的预览副本，主账号皮肤迁移时用作最后回退。"""
    try:
        from .config import APP_DIR
    except Exception:
        return ""
    path = APP_DIR / "skins" / "local-skin.png"
    try:
        return str(path) if path.is_file() else ""
    except OSError:
        return ""


def account_key(account: "Account") -> str:
    """账户在一个配置里的稳定标识，同时也是主账号指针。"""
    if account.is_msa:
        return f"msa:{(account.uuid or account.name).strip().lower()}"
    if account.is_littleskin:
        return f"littleskin:{(account.uuid or account.name).strip().lower()}"
    return f"offline:{account.name.strip().lower() or DEFAULT_OFFLINE_NAME.lower()}"


def load_accounts(cfg) -> list["Account"]:
    raw = getattr(cfg, "accounts", None)
    if not isinstance(raw, list):
        return []
    accounts: list[Account] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        account = Account.from_config(item)
        if not account.name.strip():
            continue
        key = account_key(account)
        if key in seen:
            continue
        seen.add(key)
        accounts.append(account)
    return accounts


def sync_primary(cfg, account: "Account") -> None:
    """把主账号写回旧字段，兼容所有仍在读 config.account/player_name 的代码。"""
    cfg.primary_account = account_key(account)
    cfg.account = account.to_config() if account.is_online else {}
    if not account.is_online:
        cfg.player_name = account.name or DEFAULT_OFFLINE_NAME
    cfg.skin_path = account.skin_path
    cfg.skin_variant = (
        "slim" if str(account.skin_variant).lower() == "slim" else "classic"
    )


def ensure_accounts(cfg) -> list["Account"]:
    """配置加载时把旧的单账户数据迁移成账户列表，保证列表与主账号始终有效。"""
    accounts = load_accounts(cfg)
    by_key = {account_key(item): item for item in accounts}

    legacy = Account.from_config(getattr(cfg, "account", None))
    if legacy.is_online and legacy.name.strip():
        key = account_key(legacy)
        existing = by_key.get(key)
        if existing is None:
            accounts.insert(0, legacy)
            by_key[key] = legacy
        else:
            # config.account 通常保存着最近一次刷新后的令牌，优先采用。
            legacy.skin_path = existing.skin_path or legacy.skin_path
            legacy.skin_variant = (
                existing.skin_variant
                if existing.skin_variant == "slim"
                else legacy.skin_variant
            )
            accounts[accounts.index(existing)] = legacy
            by_key[key] = legacy

    player = (
        str(getattr(cfg, "player_name", "") or "").strip() or DEFAULT_OFFLINE_NAME
    )
    offline = Account.offline(player)
    offline_key = account_key(offline)
    if not accounts:
        offline.skin_path = str(getattr(cfg, "skin_path", "") or "").strip()
        offline.skin_variant = str(
            getattr(cfg, "skin_variant", "classic") or "classic"
        )
    if offline_key not in by_key:
        accounts.append(offline)
        by_key[offline_key] = offline

    primary_key = str(getattr(cfg, "primary_account", "") or "").strip()
    if primary_key not in by_key:
        online = next((item for item in accounts if item.is_online), None)
        primary_key = account_key(online or accounts[0])
    cfg.primary_account = primary_key

    primary = by_key[primary_key]
    # 账户头像和游戏皮肤都读账户自己的 skin_path；旧版本的全局路径可能指向
    # 已被清理的临时文件，失效后头像会退回默认 Steve。这里先校验再回填，
    # 并且必须在写回 cfg.accounts 之前完成，否则修复结果下次启动就会丢失。
    primary.skin_path = _usable_skin_path(primary.skin_path)
    if not primary.skin_path:
        primary.skin_path = _usable_skin_path(getattr(cfg, "skin_path", ""))
    if not primary.skin_path and not any(
        _usable_skin_path(item.skin_path)
        for item in accounts
        if account_key(item) != primary_key
    ):
        # 只有确认其他账户没有绑定皮肤时才认领旧版预览副本，避免串皮肤。
        primary.skin_path = _local_preview_skin_path()

    cfg.accounts = [item.to_entry() for item in accounts]
    sync_primary(cfg, primary)
    return accounts


def ordered_accounts(cfg) -> list["Account"]:
    """展示顺序：主账号、微软正版、LittleSkin、离线账户。"""
    accounts = load_accounts(cfg)
    key = str(getattr(cfg, "primary_account", "") or "")

    def rank(account: "Account") -> int:
        if account_key(account) == key:
            return 0
        if account.is_msa:
            return 1
        if account.is_littleskin:
            return 2
        return 3

    return sorted(accounts, key=rank)


def primary_account(cfg) -> "Account":
    accounts = load_accounts(cfg)
    key = str(getattr(cfg, "primary_account", "") or "").strip()
    for account in accounts:
        if account_key(account) == key:
            return account
    if accounts:
        online = next((item for item in accounts if item.is_online), None)
        return online or accounts[0]
    legacy = Account.from_config(getattr(cfg, "account", None))
    if legacy.is_online and legacy.name.strip():
        return legacy
    name = (
        str(getattr(cfg, "player_name", "") or "").strip() or DEFAULT_OFFLINE_NAME
    )
    return Account.offline(name)


def create_offline_account(cfg, name: str) -> "Account":
    """创建并保存一个新的离线账户；名称非法或重名时抛出 ValueError。"""
    clean = str(name or "").strip()
    if not valid_player_name(clean):
        raise ValueError("名称需为 3-16 位字母、数字或下划线")
    account = Account.offline(clean)
    if any(
        account_key(item) == account_key(account) for item in load_accounts(cfg)
    ):
        raise ValueError("账号列表里已经有这个离线账户")
    upsert_account(cfg, account)
    cfg.save()
    return account


def upsert_account(cfg, account: "Account", make_primary: bool = False) -> "Account":
    accounts = load_accounts(cfg)
    key = account_key(account)
    for index, item in enumerate(accounts):
        if account_key(item) == key:
            # 启动/刷新只回传令牌时，不要丢掉这个账户已绑定的皮肤。
            if not account.skin_path:
                account.skin_path = item.skin_path
                if item.skin_variant == "slim":
                    account.skin_variant = "slim"
            accounts[index] = account
            break
    else:
        accounts.append(account)
    cfg.accounts = [item.to_entry() for item in accounts]
    if make_primary or key == str(getattr(cfg, "primary_account", "") or ""):
        sync_primary(cfg, account)
    return account


def set_primary_account(cfg, account: "Account") -> "Account | None":
    accounts = load_accounts(cfg)
    key = account_key(account)
    target = next((item for item in accounts if account_key(item) == key), None)
    if target is None:
        return None
    cfg.accounts = [item.to_entry() for item in accounts]
    sync_primary(cfg, target)
    return target


def remove_account(cfg, account: "Account") -> "Account":
    """移除账户；如果移除的是主账号，自动把下一个账户设为主账号。"""
    key = account_key(account)
    accounts = [item for item in load_accounts(cfg) if account_key(item) != key]
    if not accounts:
        accounts = [Account.offline(DEFAULT_OFFLINE_NAME)]
    primary_key = str(getattr(cfg, "primary_account", "") or "")
    if not any(account_key(item) == primary_key for item in accounts):
        online = next((item for item in accounts if item.is_online), None)
        target = online or accounts[0]
    else:
        target = next(item for item in accounts if account_key(item) == primary_key)
    cfg.accounts = [item.to_entry() for item in accounts]
    sync_primary(cfg, target)
    return target
