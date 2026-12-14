from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPixmap

from .config import APP_DIR
from .installer import _http_open
from .microsoft_auth import USER_AGENT, fetch_profile

SKIN_API_URL = "https://api.minecraftservices.com/minecraft/profile/skins"
MOJANG_LOOKUP_URL = "https://api.mojang.com/users/profiles/minecraft/{name}"
SESSION_SERVER_URL = "https://sessionserver.mojang.com/session/minecraft/profile/{uuid}"
SKIN_DIR = APP_DIR / "skins"
LOCAL_SKIN_NAME = "local-skin.png"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
VALID_VARIANTS = ("classic", "slim")
PLAYER_NAME_RE = re.compile(r"^[A-Za-z0-9_]{3,16}$")


class SkinError(Exception):
    pass


@dataclass
class SkinFile:
    image: QImage
    data: bytes
    legacy: bool = False
    source: str = ""


@dataclass
class CurrentSkin:
    image: QImage
    variant: str = "classic"
    url: str = ""
    skin_id: str = ""
    alias: str = ""


@dataclass
class PlayerSkin:
    """按玩家名称查询到的正版皮肤，附带可直接入库的 PNG 数据。"""

    name: str
    uuid: str
    file: SkinFile
    variant: str = "classic"
    url: str = ""


def _friendly_size(width: int, height: int) -> str:
    return f"{width}×{height}"


def validate_skin_bytes(data: bytes, *, source: str = "") -> SkinFile:
    if not data:
        raise SkinError("皮肤文件是空的，请选择有效的 PNG 图片。")
    if not data.startswith(PNG_SIGNATURE):
        raise SkinError("这不是 PNG 图片。Minecraft 皮肤必须使用 PNG 格式。")
    if len(data) > 4 * 1024 * 1024:
        raise SkinError("皮肤文件过大，请选择 64×64 或 64×32 的 PNG 图片。")
    image = QImage.fromData(data, "PNG")
    if image.isNull():
        raise SkinError("无法读取这张 PNG 图片，文件可能已损坏。")
    width, height = image.width(), image.height()
    if (width, height) not in ((64, 64), (64, 32)):
        raise SkinError(
            f"皮肤尺寸为 {_friendly_size(width, height)}，"
            "Minecraft 仅支持 64×64（现代）或 64×32（旧版）皮肤。"
        )
    image = image.convertToFormat(QImage.Format_ARGB32)
    return SkinFile(
        image=image,
        data=data,
        legacy=height == 32,
        source=source,
    )


def load_skin_file(path: str | Path) -> SkinFile:
    file_path = Path(path)
    try:
        data = file_path.read_bytes()
    except OSError as exc:
        raise SkinError(f"无法读取皮肤文件：{exc}") from exc
    return validate_skin_bytes(data, source=str(file_path))


def save_local_skin(skin: SkinFile) -> Path:
    SKIN_DIR.mkdir(parents=True, exist_ok=True)
    dest = SKIN_DIR / LOCAL_SKIN_NAME
    try:
        dest.write_bytes(skin.data)
    except OSError as exc:
        raise SkinError(f"无法保存皮肤预览副本：{exc}") from exc
    return dest


def local_skin_path() -> Path:
    return SKIN_DIR / LOCAL_SKIN_NAME


def account_skin_copy_path(account) -> Path:
    """每个账户各自一份读取到的正版皮肤副本，避免多个账号互相串皮肤。"""
    raw = str(getattr(account, "key", "") or getattr(account, "name", "") or "account")
    digest = hashlib.md5(raw.lower().encode("utf-8")).hexdigest()[:12]
    return SKIN_DIR / f"account-{digest}.png"


def account_skin_candidates(account) -> list[Path]:
    """账户头像可用的皮肤文件，按优先级排列：账户绑定路径 → 账户副本。"""
    candidates: list[Path] = []
    configured = str(getattr(account, "skin_path", "") or "").strip()
    if configured:
        candidates.append(Path(configured))
    copy = account_skin_copy_path(account)
    if copy not in candidates:
        candidates.append(copy)
    return candidates


def account_skin_file(account) -> Path | None:
    """返回账户当前可用的皮肤文件；没有绑定或路径失效时返回 None。"""
    for path in account_skin_candidates(account):
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


_SKIN_IMAGE_CACHE: dict[tuple[str, int, int], QImage] = {}
_FACE_CACHE: dict[tuple, QImage] = {}
_FACE_CACHE_MAX = 32


def _cached_skin_image(path: Path) -> QImage:
    try:
        stat = path.stat()
    except OSError:
        return QImage()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _SKIN_IMAGE_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        image = QImage(str(path))
    except Exception:
        image = QImage()
    if image.isNull():
        return image
    if len(_SKIN_IMAGE_CACHE) >= _FACE_CACHE_MAX:
        _SKIN_IMAGE_CACHE.clear()
    _SKIN_IMAGE_CACHE[key] = image
    return image


def account_face_pixmap(account, size: int = 48) -> QPixmap:
    """按账户绑定的皮肤渲染圆角头像；账户没有皮肤时回退到默认皮肤。"""
    image = QImage()
    source_key: tuple = ("", 0, 0)
    for path in account_skin_candidates(account):
        candidate = _cached_skin_image(path)
        if not candidate.isNull():
            image = candidate
            try:
                stat = path.stat()
                source_key = (str(path), stat.st_mtime_ns, stat.st_size)
            except OSError:
                source_key = (str(path), 0, 0)
            break
    if image.isNull():
        image = default_skin()
    key = (source_key, int(size))
    cached = _FACE_CACHE.get(key)
    if cached is not None:
        return QPixmap.fromImage(cached)
    face = image.copy(8, 8, 8, 8)
    scaled = face.scaled(
        size, size, Qt.IgnoreAspectRatio, Qt.FastTransformation
    )
    canvas = QImage(size, size, QImage.Format_ARGB32)
    canvas.fill(Qt.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.Antialiasing, True)
    radius = max(6.0, size / 5)
    clip = QPainterPath()
    clip.addRoundedRect(0.5, 0.5, size - 1, size - 1, radius, radius)
    painter.setClipPath(clip)
    painter.drawImage(0, 0, scaled)
    painter.end()
    if len(_FACE_CACHE) >= _FACE_CACHE_MAX:
        _FACE_CACHE.clear()
    _FACE_CACHE[key] = canvas
    return QPixmap.fromImage(canvas)


def active_skin(profile: dict[str, Any] | None) -> CurrentSkin | None:
    if not isinstance(profile, dict):
        return None
    skins = profile.get("skins")
    if not isinstance(skins, list):
        return None
    chosen: dict[str, Any] | None = None
    for entry in skins:
        if isinstance(entry, dict) and entry.get("url"):
            if str(entry.get("state") or "").upper() == "ACTIVE":
                chosen = entry
                break
    if chosen is None:
        chosen = next(
            (entry for entry in skins if isinstance(entry, dict) and entry.get("url")),
            None,
        )
    if chosen is None:
        return None
    return CurrentSkin(
        image=QImage(),
        variant=str(chosen.get("variant") or "classic").lower(),
        url=str(chosen.get("url") or ""),
        skin_id=str(chosen.get("id") or ""),
        alias=str(chosen.get("alias") or ""),
    )


def download_skin_image(url: str, timeout: int = 30) -> QImage:
    if not url:
        raise SkinError("没有可下载的皮肤地址。")
    try:
        with _http_open(
            url,
            timeout=timeout,
            headers={"Accept": "image/png,image/*;q=0.8"},
        ) as response:
            raw = response.read()
    except Exception as exc:
        raise SkinError(f"下载皮肤纹理失败：{exc}") from exc
    skin = validate_skin_bytes(raw, source=url)
    return skin.image


def fetch_account_skin(
    account, client_id: str
) -> tuple[CurrentSkin | None, Any]:
    """刷新正版令牌并读取当前皮肤，返回 (皮肤, 更新后的账户)。"""
    from .microsoft_auth import ensure_minecraft_token

    account = ensure_minecraft_token(account, client_id)
    profile = fetch_profile(account.mc_access_token)
    skin = active_skin(profile)
    if skin is not None:
        skin.image = download_skin_image(skin.url)
        if skin.variant not in VALID_VARIANTS:
            skin.variant = "classic"
    return skin, account


def normalize_player_name(name: str) -> str:
    """校验正版玩家名称，返回去掉首尾空白后的名称。"""
    clean = str(name or "").strip()
    if not clean:
        raise SkinError("请输入要查询的正版玩家名称。")
    if not PLAYER_NAME_RE.fullmatch(clean):
        raise SkinError(
            "正版玩家名称只能包含字母、数字和下划线，长度为 3-16 个字符。"
        )
    return clean


def _read_json(
    url: str, timeout: int, *, not_found: str = ""
) -> Any:
    try:
        with _http_open(
            url,
            timeout=timeout,
            headers={"Accept": "application/json"},
        ) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and not_found:
            raise SkinError(not_found) from exc
        detail = ""
        try:
            detail = _api_message(exc.read(), exc.code)
        except Exception:
            detail = ""
        raise SkinError(
            detail or f"Mojang 接口返回 HTTP {exc.code}，请稍后再试。"
        ) from exc
    except Exception as exc:
        raise SkinError(f"连接 Mojang 服务器失败：{exc}") from exc
    if not raw.strip():
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SkinError("Mojang 返回的数据无法解析，请稍后再试。") from exc


def _session_texture(profile: dict[str, Any]) -> tuple[str, str]:
    """从会话档案的 textures 属性里解析皮肤地址与手臂模型。"""
    properties = profile.get("properties")
    if not isinstance(properties, list):
        return "", "classic"
    for prop in properties:
        if not isinstance(prop, dict):
            continue
        if str(prop.get("name") or "") != "textures":
            continue
        value = str(prop.get("value") or "")
        if not value:
            continue
        try:
            payload = json.loads(base64.b64decode(value).decode("utf-8"))
        except Exception:
            continue
        textures = payload.get("textures") if isinstance(payload, dict) else None
        skin = textures.get("SKIN") if isinstance(textures, dict) else None
        if not isinstance(skin, dict) or not skin.get("url"):
            continue
        metadata = skin.get("metadata")
        model = ""
        if isinstance(metadata, dict):
            model = str(metadata.get("model") or "")
        return str(skin["url"]), "slim" if model.lower() == "slim" else "classic"
    return "", "classic"


def _download_skin_bytes(url: str, timeout: int = 30) -> bytes:
    try:
        with _http_open(
            url,
            timeout=timeout,
            headers={"Accept": "image/png,image/*;q=0.8"},
        ) as response:
            return response.read()
    except Exception as exc:
        raise SkinError(f"下载皮肤纹理失败：{exc}") from exc


def fetch_player_skin(name: str, timeout: int = 20) -> PlayerSkin:
    """按正版玩家名称查询 Mojang，下载该玩家当前使用的皮肤。"""
    clean = normalize_player_name(name)
    lookup = _read_json(
        MOJANG_LOOKUP_URL.format(name=urllib.parse.quote(clean)),
        timeout,
        not_found=f"找不到名为「{clean}」的正版玩家，请检查名称是否正确。",
    )
    if not isinstance(lookup, dict) or not lookup.get("id") or not lookup.get("name"):
        raise SkinError(f"找不到名为「{clean}」的正版玩家，请检查名称是否正确。")
    uuid_hex = str(lookup["id"])
    real_name = str(lookup["name"])
    profile = _read_json(
        SESSION_SERVER_URL.format(uuid=urllib.parse.quote(uuid_hex)),
        timeout,
        not_found=f"已找到「{real_name}」，但读取玩家档案失败，请稍后再试。",
    )
    if not isinstance(profile, dict):
        raise SkinError(f"读取「{real_name}」的玩家档案失败，请稍后再试。")
    url, variant = _session_texture(profile)
    if not url:
        raise SkinError(
            f"玩家「{real_name}」当前使用默认皮肤，没有可下载的自定义皮肤。"
        )
    raw = _download_skin_bytes(url, timeout)
    skin = validate_skin_bytes(raw, source=url)
    if skin.legacy:
        variant = "classic"
    return PlayerSkin(
        name=real_name,
        uuid=uuid_hex,
        file=skin,
        variant=variant,
        url=url,
    )


def _api_message(raw: bytes, status: int) -> str:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        payload = {}
    if isinstance(payload, dict):
        for key in ("errorMessage", "error_message", "message", "error", "details"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:240]
    if status == 401:
        return "Minecraft 登录已失效，请重新登录正版账户。"
    if status == 403:
        return "该账户没有修改皮肤的权限。"
    if status == 429:
        return "皮肤服务请求过于频繁，请稍后再试。"
    return f"皮肤服务返回了错误（HTTP {status}）。"


def _skin_request(
    method: str, access_token: str, data: bytes | None = None, content_type: str = ""
) -> None:
    if not access_token:
        raise SkinError("Minecraft 登录令牌为空，请重新登录正版账户。")
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(
        SKIN_API_URL, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        raise SkinError(_api_message(raw, exc.code)) from None
    except urllib.error.URLError as exc:
        raise SkinError(f"无法连接 Minecraft 皮肤服务：{exc.reason}") from None
    except OSError as exc:
        raise SkinError(f"皮肤请求失败：{exc}") from None


def change_skin(access_token: str, png_data: bytes, variant: str = "classic") -> None:
    variant = (variant or "classic").lower()
    if variant not in VALID_VARIANTS:
        variant = "classic"
    if not png_data:
        raise SkinError("没有可上传的皮肤文件。")
    boundary = "----DarkittenSkin" + uuid.uuid4().hex
    chunks: list[bytes] = [
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="variant"\r\n\r\n',
        variant.encode("ascii"),
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="file"; filename="skin.png"\r\n',
        b"Content-Type: image/png\r\n\r\n",
        png_data,
        b"\r\n",
        f"--{boundary}--\r\n".encode("ascii"),
    ]
    _skin_request(
        "POST",
        access_token,
        b"".join(chunks),
        f"multipart/form-data; boundary={boundary}",
    )


def reset_skin(access_token: str) -> None:
    _skin_request("DELETE", access_token)


def variant_text(variant: str) -> str:
    return "Slim（Alex 细手臂）" if str(variant).lower() == "slim" else "Classic（Steve 标准手臂）"


def _fill(painter: QPainter, x: int, y: int, w: int, h: int, color: str) -> None:
    painter.fillRect(QRect(x, y, w, h), QColor(color))


def bundled_skin_path() -> Path:
    return APP_DIR / "assets" / "dkl_skin.png"


_DEFAULT_SKIN: QImage | None = None


def default_skin() -> QImage:
    """优先使用内置的官方 Steve 皮肤，缺失时回退到程序绘制的 Steve 占位皮肤。

    绘制一次后缓存起来：调用方都是绘制/拷贝使用，QImage 隐式共享，
    返回同一份不会互相污染。
    """
    global _DEFAULT_SKIN
    if _DEFAULT_SKIN is not None:
        return _DEFAULT_SKIN

    bundled = bundled_skin_path()
    if bundled.is_file():
        image = QImage(str(bundled), "PNG")
        if not image.isNull() and (image.width(), image.height()) in ((64, 64), (64, 32)):
            _DEFAULT_SKIN = image.convertToFormat(QImage.Format_ARGB32)
            return _DEFAULT_SKIN

    image = QImage(64, 64, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setPen(Qt.NoPen)

    skin = "#C99C6E"
    skin_dark = "#B5875C"
    hair = "#3B2B20"
    shirt = "#2E8E9C"
    shirt_dark = "#257680"
    pants = "#3C4F9E"
    pants_dark = "#314181"
    shoe = "#57534E"
    eye = "#2F4F73"
    mouth = "#8A5A45"

    # 头部
    _fill(painter, 8, 0, 8, 8, hair)
    _fill(painter, 16, 0, 8, 8, skin_dark)
    _fill(painter, 0, 8, 8, 8, hair)
    _fill(painter, 8, 8, 8, 8, skin)
    _fill(painter, 16, 8, 8, 8, hair)
    _fill(painter, 24, 8, 8, 8, hair)
    _fill(painter, 8, 8, 8, 2, hair)
    _fill(painter, 8, 10, 1, 3, hair)
    _fill(painter, 15, 10, 1, 3, hair)
    _fill(painter, 9, 12, 2, 1, "#F2F2F2")
    _fill(painter, 13, 12, 2, 1, "#F2F2F2")
    _fill(painter, 10, 12, 1, 1, eye)
    _fill(painter, 13, 12, 1, 1, eye)
    _fill(painter, 11, 13, 2, 1, skin_dark)
    _fill(painter, 11, 14, 2, 1, mouth)

    # 身体
    for rect in ((20, 16, 8, 4), (28, 16, 8, 4), (16, 20, 4, 12),
                 (20, 20, 8, 12), (24, 20, 4, 12), (32, 20, 8, 12)):
        _fill(painter, *rect, shirt)
    _fill(painter, 20, 28, 8, 4, shirt_dark)

    # 右臂 / 左臂
    for ox, oy in ((40, 16), (32, 48)):
        for rect in ((ox + 4, oy, 4, 4), (ox + 8, oy, 4, 4),
                     (ox, oy + 4, 4, 12), (ox + 4, oy + 4, 4, 12),
                     (ox + 8, oy + 4, 4, 12), (ox + 12, oy + 4, 4, 12)):
            _fill(painter, *rect, skin)
        _fill(painter, ox + 4, oy, 4, 4, shirt)
        _fill(painter, ox, oy + 4, 16, 4, shirt)

    # 右腿 / 左腿
    for ox, oy in ((0, 16), (16, 48)):
        for rect in ((ox + 4, oy, 4, 4), (ox + 8, oy, 4, 4),
                     (ox, oy + 4, 4, 12), (ox + 4, oy + 4, 4, 12),
                     (ox + 8, oy + 4, 4, 12), (ox + 12, oy + 4, 4, 12)):
            _fill(painter, *rect, pants)
        _fill(painter, ox, oy + 13, 16, 3, shoe)
        _fill(painter, ox + 12, oy + 4, 4, 12, pants_dark)

    painter.end()
    _DEFAULT_SKIN = image
    return image
