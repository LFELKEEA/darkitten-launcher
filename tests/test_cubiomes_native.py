"""cubiomes 原生结构查找的对照测试。

期望坐标取自 cubiomes 自带的 tests/test_structures.c，
不是用 Python 实现自己验证自己。没有 DLL 时跳过原生相关用例。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import cubiomes_native as cn  # noqa: E402
from darkitten import game_assistant as ga  # noqa: E402

HAS_NATIVE = cn.available()


class PlatformMapTests(unittest.TestCase):
    def test_java_versions_map(self):
        self.assertEqual(cn.platform_version("java_1_21_9"), (32, 0))
        self.assertEqual(cn.platform_version("java_26_3"), (35, 0))
        self.assertEqual(cn.platform_version("java_1_16"), (20, 0))

    def test_large_biomes_flag(self):
        self.assertEqual(cn.platform_version("java_1_21_9_lb"), (32, 1))

    def test_bedrock_unsupported(self):
        self.assertIsNone(cn.platform_version("bedrock_1_21"))
        self.assertIsNone(cn.platform_version(""))


@unittest.skipUnless(HAS_NATIVE, "cubiomes_dk.dll 未加载")
class NativePositionTests(unittest.TestCase):
    def test_nether_structures_match_cubiomes_reference(self):
        seed = 1551515151585454
        self.assertEqual(
            cn.raw_structure_pos(seed, "nether_ruined_portal", "java_1_16", 1, 0),
            (528, 160),
        )
        self.assertEqual(
            cn.raw_structure_pos(seed, "nether_fortress", "java_1_16", 1, 0),
            (544, 32),
        )

    def test_end_city_matches_cubiomes_reference(self):
        self.assertEqual(
            cn.raw_structure_pos(6983438112510666596, "end_city", "java_26_3", -40, -17),
            (-12768, -5424),
        )

    def test_version_support(self):
        self.assertIs(cn.structure_supported("java_1_20", "trial_chambers"), False)
        self.assertIs(cn.structure_supported("java_1_21_9", "trial_chambers"), True)
        self.assertIs(cn.structure_supported("java_1_12", "ancient_city"), False)

    def test_village_candidates_are_validated(self):
        result = cn.find_structures(0, "village", "java_1_21_9", 3, 10)
        self.assertIsNotNone(result)
        self.assertTrue(result)
        for block_x, block_z, region_x, region_z in result:
            self.assertEqual(block_x % 16, 0)
            self.assertEqual(block_z % 16, 0)
            self.assertEqual(block_x >> 4, block_x // 16)
            self.assertEqual(block_z >> 4, block_z // 16)

    def test_unsupported_structure_returns_empty(self):
        self.assertEqual(cn.find_structures(0, "trial_chambers", "java_1_20", 2, 10), [])


class StructureIntegrationTests(unittest.TestCase):
    def test_fallback_marks_unverified(self):
        with mock.patch.object(cn, "find_structures", return_value=None):
            candidates = ga.structure_candidates(
                0, "village", 1, 100, version="java_1_21_9"
            )
        self.assertTrue(candidates)
        self.assertFalse(any(item.verified for item in candidates))

    @unittest.skipUnless(HAS_NATIVE, "cubiomes_dk.dll 未加载")
    def test_native_marks_verified_and_sorted(self):
        candidates = ga.structure_candidates(
            0, "village", 3, 10, version="java_1_21_9"
        )
        self.assertTrue(candidates)
        self.assertTrue(all(item.verified for item in candidates))
        distances = [item.distance for item in candidates]
        self.assertEqual(distances, sorted(distances))
        self.assertTrue(all(item.dimension == "overworld" for item in candidates))


if __name__ == "__main__":
    unittest.main()
