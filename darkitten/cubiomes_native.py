"""cubiomes 原生库封装：用真正的世界生成算法校验结构位置。

cubiomes 是开源的 Minecraft 生物群系/结构生成库（MIT），这里加载随启动器
分发的 Windows DLL，把「区域随机数给出的候选点」再按生物群系、地形筛一遍，
只留下会真正生成的位置。

DLL 缺失或加载失败时所有函数返回 None，调用方回退到纯 Python 推算。
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path

DLL_NAME = "cubiomes_dk.dll"
DLL_ENV = "DARKITTEN_CUBIOMES_DLL"

# Chunkbase 平台 ID → cubiomes MCVersion 枚举值。
# 枚举顺序取自 xpple/cubiomes 的 biomes.h（MC_26_4 为最新）。
_PLATFORM_MC: dict[str, int] = {
    "java_26_4": 36,
    "java_26_3": 35,
    "java_26_2": 34,
    "java_26_1": 33,
    "java_1_21_9": 32,  # 1.21.9 – 1.21.11 共用
    "java_1_21_6": 30,
    "java_1_21_5": 29,
    "java_1_21_4": 28,
    "java_1_21_2": 27,
    "java_1_21": 26,
    "java_1_20": 25,
    "java_1_19_3": 24,
    "java_1_19": 23,
    "java_1_18": 22,
    "java_1_17": 21,
    "java_1_16": 20,
    "java_1_15": 18,
    "java_1_14": 17,
    "java_1_13": 16,
    "java_1_12": 15,
    "java_1_11": 14,
    "java_1_10": 13,
    "java_1_9": 12,
    "java_1_8": 11,
    "java_1_7": 10,
}

# setupGenerator 的 LARGE_BIOMES 标志。
_FLAG_LARGE_BIOMES = 0x1

# 启动器结构 ID → cubiomes StructureType 枚举值。
_STRUCTURE_ENUM: dict[str, int] = {
    "desert_pyramid": 1,
    "jungle_temple": 2,
    "swamp_hut": 3,
    "igloo": 4,
    "village": 5,
    "ocean_ruin": 6,
    "shipwreck": 7,
    "ocean_monument": 8,
    "woodland_mansion": 9,
    "pillager_outpost": 10,
    "ruined_portal": 11,
    "nether_ruined_portal": 12,
    "ancient_city": 13,
    "buried_treasure": 14,
    "mineshaft": 15,
    "nether_fortress": 18,
    "bastion_remnant": 19,
    "end_city": 21,
    "trail_ruins": 24,
    "trial_chambers": 25,
}

_RESULT_STRIDE = 5

_lib: ctypes.CDLL | None = None
_load_attempted = False
_load_error = ""


def _dll_path() -> Path | None:
    override = os.environ.get(DLL_ENV, "").strip()
    if override:
        path = Path(override)
        return path if path.is_file() else None
    path = Path(__file__).resolve().parent / "native" / DLL_NAME
    return path if path.is_file() else None


def _load() -> ctypes.CDLL | None:
    global _lib, _load_attempted, _load_error
    if _load_attempted:
        return _lib
    _load_attempted = True
    path = _dll_path()
    if path is None:
        _load_error = "未找到 cubiomes_dk.dll"
        return None
    try:
        lib = ctypes.CDLL(str(path))
        lib.dk_find_structures.argtypes = [
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.c_int,
        ]
        lib.dk_find_structures.restype = ctypes.c_int
        lib.dk_find_mineshafts.argtypes = [
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.c_int,
        ]
        lib.dk_find_mineshafts.restype = ctypes.c_int
        lib.dk_structure_supported.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.dk_structure_supported.restype = ctypes.c_int
        lib.dk_get_structure_pos.argtypes = [
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.dk_get_structure_pos.restype = ctypes.c_int
        _lib = lib
    except OSError as error:  # 缺运行时 DLL、位数不对等
        _load_error = str(error)
        _lib = None
    return _lib


def available() -> bool:
    return _load() is not None


def last_error() -> str:
    _load()
    return _load_error


def platform_version(platform: str) -> tuple[int, int] | None:
    """把 Chunkbase 平台 ID 换成 (MCVersion, generatorFlags)；不支持返回 None。"""
    key = str(platform or "").strip().lower()
    if not key:
        return None
    flags = 0
    if key.endswith("_lb"):
        key = key[:-3]
        flags |= _FLAG_LARGE_BIOMES
    mc = _PLATFORM_MC.get(key)
    if mc is None:
        return None
    return mc, flags


def structure_supported(platform: str, structure_id: str) -> bool | None:
    """该平台版本是否存在这种结构；原生库不可用或结构未知时返回 None。"""
    lib = _load()
    version = platform_version(platform)
    enum = _STRUCTURE_ENUM.get(structure_id)
    if lib is None or version is None or enum is None:
        return None
    mc, _flags = version
    try:
        return bool(lib.dk_structure_supported(mc, enum))
    except OSError:
        return None


def raw_structure_pos(
    seed: int,
    structure_id: str,
    platform: str,
    region_x: int,
    region_z: int,
) -> tuple[int, int] | None:
    """单个区域的原版结构起点（未做生物群系校验），主要给测试和排查用。"""
    lib = _load()
    version = platform_version(platform)
    enum = _STRUCTURE_ENUM.get(structure_id)
    if lib is None or version is None or enum is None:
        return None
    mc, _flags = version
    x = ctypes.c_int32()
    z = ctypes.c_int32()
    try:
        found = lib.dk_get_structure_pos(
            mc,
            ctypes.c_uint64(seed & 0xFFFFFFFFFFFFFFFF),
            enum,
            int(region_x),
            int(region_z),
            ctypes.byref(x),
            ctypes.byref(z),
        )
    except OSError:
        return None
    if not found:
        return None
    return int(x.value), int(z.value)


def find_structures(
    seed: int,
    structure_id: str,
    platform: str,
    region_radius: int,
    limit: int,
) -> list[tuple[int, int, int, int]] | None:
    """带生物群系/地形校验的结构位置。

    返回 [(block_x, block_z, region_x, region_z), ...]，按距离从近到远；
    原生库不可用、版本不支持（如基岩版）时返回 None 让调用方回退。
    """
    lib = _load()
    version = platform_version(platform)
    enum = _STRUCTURE_ENUM.get(structure_id)
    if lib is None or version is None or enum is None:
        return None
    mc, flags = version
    radius = max(0, min(int(region_radius), 64))
    count = max(1, min(int(limit), 1024))

    try:
        if structure_id == "mineshaft":
            chunk_radius = max(16, radius * 16)
            buf = (ctypes.c_int32 * (count * _RESULT_STRIDE))()
            got = lib.dk_find_mineshafts(
                mc, ctypes.c_uint64(seed & 0xFFFFFFFFFFFFFFFF), chunk_radius, buf, count
            )
        else:
            if not lib.dk_structure_supported(mc, enum):
                return []
            buf = (ctypes.c_int32 * (count * _RESULT_STRIDE))()
            got = lib.dk_find_structures(
                mc,
                ctypes.c_uint64(seed & 0xFFFFFFFFFFFFFFFF),
                enum,
                radius,
                flags,
                buf,
                count,
            )
    except (OSError, ValueError):
        return None

    got = max(0, min(int(got), count))
    results: list[tuple[int, int, int, int]] = []
    for index in range(got):
        base = index * _RESULT_STRIDE
        results.append(
            (
                int(buf[base]),
                int(buf[base + 1]),
                int(buf[base + 2]),
                int(buf[base + 3]),
            )
        )
    return results
