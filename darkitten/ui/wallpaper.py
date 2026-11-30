"""个性化壁纸：把用户选的背景图按显示方式铺到启动器根窗口上。

背景图只画在 #Root 的绘制层，再叠一层半透明底色保证文字对比度；
原图不会被修改，缩放、位移和纹路都在内存里完成。
"""

from __future__ import annotations

import random
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap

SUPPORTED_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif")

MODES = {
    "cover": "铺满裁切",
    "contain": "完整显示",
}

TEXTURES = {
    "none": "无纹路",
    "dots": "圆点",
    "grid": "网格",
    "diagonal": "斜纹",
    "noise": "磨砂",
}

TEXTURE_TILE = 32

_CACHE: dict[tuple[str, float], QImage] = {}
_CACHE_MAX = 3
_TEXTURE_CACHE: dict[str, QPixmap] = {}


def is_supported(path: str | Path) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_SUFFIXES


def load_image(path: str | Path) -> QImage | None:
    """读取背景图并做缓存；找不到或格式不支持时返回 None。"""
    text = str(path or "").strip()
    if not text or not is_supported(text):
        return None
    target = Path(text)
    try:
        stamp = target.stat().st_mtime
    except OSError:
        return None
    key = (str(target), stamp)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    image = QImage(str(target))
    if image.isNull():
        return None
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = image
    return image


def clear_cache() -> None:
    _CACHE.clear()
    _TEXTURE_CACHE.clear()


def _texture_pixmap(name: str) -> QPixmap | None:
    """生成一小块可平铺的纹路；只在内存里拼一次，之后复用。"""
    if name in _TEXTURE_CACHE:
        return _TEXTURE_CACHE[name]
    if name not in TEXTURES or name == "none":
        return None
    tile = QImage(TEXTURE_TILE, TEXTURE_TILE, QImage.Format_ARGB32)
    tile.fill(Qt.transparent)
    painter = QPainter(tile)
    painter.setRenderHint(QPainter.Antialiasing, False)
    if name == "dots":
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255, 200))
        for x, y in ((8, 8), (24, 24)):
            painter.drawEllipse(x - 1, y - 1, 2, 2)
    elif name == "grid":
        painter.setPen(QPen(QColor(255, 255, 255, 150), 1))
        painter.drawLine(0, 0, TEXTURE_TILE, 0)
        painter.drawLine(0, 0, 0, TEXTURE_TILE)
    elif name == "diagonal":
        painter.setPen(QPen(QColor(255, 255, 255, 130), 1))
        for offset in range(-TEXTURE_TILE, TEXTURE_TILE * 2, 8):
            painter.drawLine(offset, TEXTURE_TILE, offset + TEXTURE_TILE, 0)
    elif name == "noise":
        painter.setPen(Qt.NoPen)
        rng = random.Random(20240101)
        for _ in range(120):
            painter.setBrush(QColor(255, 255, 255, rng.randint(40, 150)))
            painter.drawRect(
                rng.randrange(TEXTURE_TILE), rng.randrange(TEXTURE_TILE), 1, 1
            )
    painter.end()
    pixmap = QPixmap.fromImage(tile)
    _TEXTURE_CACHE[name] = pixmap
    return pixmap


def paint_background(
    widget,
    image: QImage,
    mode: str,
    opacity: int,
    veil: QColor,
    *,
    zoom: int = 100,
    offset_x: int = 50,
    offset_y: int = 50,
    texture: str = "none",
    texture_opacity: int = 12,
) -> None:
    """把背景图画到控件上，再盖一层底色压住对比度，最后叠纹路。"""
    if image is None or image.isNull():
        return
    rect = QRect(0, 0, widget.width(), widget.height())
    if rect.isEmpty():
        return
    mode = mode if mode in MODES else "cover"

    painter = QPainter(widget)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    base = image.scaled(
        rect.size(),
        Qt.KeepAspectRatioByExpanding if mode == "cover" else Qt.KeepAspectRatio,
        Qt.SmoothTransformation,
    )
    scale = max(50, min(200, int(zoom))) / 100.0
    if abs(scale - 1.0) > 0.001:
        base = base.scaled(
            max(1, int(base.width() * scale)),
            max(1, int(base.height() * scale)),
            Qt.IgnoreAspectRatio,
            Qt.SmoothTransformation,
        )
    # 偏移按“可移动余量”的百分比算：50 是正中，0 贴左/上，100 贴右/下。
    slack_x = rect.width() - base.width()
    slack_y = rect.height() - base.height()
    x = int(slack_x * max(0, min(100, int(offset_x))) / 100)
    y = int(slack_y * max(0, min(100, int(offset_y))) / 100)
    painter.drawImage(x, y, base)
    painter.end()

    # opacity 是“看得见多少原图”，所以遮罩浓度取反。
    strength = max(0, min(100, int(opacity)))
    alpha = int(255 * (1 - strength / 100.0))
    if alpha > 0:
        overlay = QColor(veil)
        overlay.setAlpha(alpha)
        painter = QPainter(widget)
        painter.fillRect(rect, overlay)
        painter.end()

    pixmap = _texture_pixmap(texture)
    if pixmap is None:
        return
    weight = max(0, min(100, int(texture_opacity)))
    if weight <= 0:
        return
    painter = QPainter(widget)
    painter.setOpacity(weight / 100.0)
    painter.drawTiledPixmap(rect, pixmap)
    painter.end()
