"""个性化壁纸：把用户选的背景图按显示方式铺到启动器根窗口上。

背景图只画在 #Root 的绘制层，再叠一层半透明底色保证文字对比度；
原图不会被修改，缩放和位移都在内存里完成。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

SUPPORTED_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif")

MODES = {
    "cover": "铺满裁切",
    "contain": "完整显示",
}

_CACHE: dict[tuple[str, float], QImage] = {}
_CACHE_MAX = 3
# 基础缩放缓存：只和窗口尺寸、显示方式有关，与 zoom 无关。
# 拖缩放滑块时如果每格都从 4K 原图重新 Smooth 缩放，一张图就要几十毫秒，
# 表现就是滑块一卡一卡；先把“窗口尺寸的底图”缓存住，zoom 只在这张小图上
# 再缩一次，成本从几十毫秒降到几毫秒。
_BASE: dict[tuple, tuple[QImage, QImage]] = {}
_BASE_MAX = 4
# 缩放结果缓存：同一组参数只算一次。
_SCALED: dict[tuple, tuple[QImage, QImage]] = {}
_SCALED_MAX = 8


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
    _BASE.clear()
    _SCALED.clear()


def _base_scaled(image: QImage, size, mode: str) -> QImage:
    """把原图缩到窗口尺寸，结果与 zoom 无关，可以反复复用。"""
    key = (id(image), int(size.width()), int(size.height()), mode)
    cached = _BASE.get(key)
    # 值里带着原图引用，保证 id(image) 在条目存活期间不会被回收复用。
    if cached is not None and cached[0] is image:
        return cached[1]
    base = image.scaled(
        size,
        Qt.KeepAspectRatioByExpanding if mode == "cover" else Qt.KeepAspectRatio,
        Qt.SmoothTransformation,
    )
    if len(_BASE) >= _BASE_MAX:
        _BASE.pop(next(iter(_BASE)))
    _BASE[key] = (image, base)
    return base


def _scaled(image: QImage, size, mode: str, zoom: int, fast: bool = False) -> QImage:
    """按目标尺寸和缩放系数算一次缩放结果，命中缓存直接返回。"""
    zoom = max(50, min(200, int(zoom)))
    key = (id(image), int(size.width()), int(size.height()), mode, zoom, bool(fast))
    cached = _SCALED.get(key)
    # 值里带着原图引用，保证 id(image) 在条目存活期间不会被回收复用。
    if cached is not None and cached[0] is image:
        return cached[1]
    base = _base_scaled(image, size, mode)
    scale = zoom / 100.0
    if abs(scale - 1.0) > 0.001:
        base = base.scaled(
            max(1, int(base.width() * scale)),
            max(1, int(base.height() * scale)),
            Qt.IgnoreAspectRatio,
            Qt.FastTransformation if fast else Qt.SmoothTransformation,
        )
    if len(_SCALED) >= _SCALED_MAX:
        _SCALED.pop(next(iter(_SCALED)))
    _SCALED[key] = (image, base)
    return base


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
    fast: bool = False,
) -> None:
    """把背景图画到控件上，再盖一层底色压住对比度。"""
    if image is None or image.isNull():
        return
    rect = QRect(0, 0, widget.width(), widget.height())
    if rect.isEmpty():
        return
    mode = mode if mode in MODES else "cover"

    painter = QPainter(widget)
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    base = _scaled(image, rect.size(), mode, zoom, fast=fast)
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
