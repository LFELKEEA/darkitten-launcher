"""版本显示名称的单元测试：只改显示，不动内部版本目录。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.config import Config  # noqa: E402


class VersionNameTests(unittest.TestCase):
    def test_set_and_read_name(self):
        config = Config()
        config.set_version_name("1.21.4-Forge", "周末生存")
        self.assertEqual(config.version_name("1.21.4-Forge"), "周末生存")

    def test_empty_name_removes_alias(self):
        config = Config()
        config.set_version_name("1.21.4", "测试")
        config.set_version_name("1.21.4", "   ")
        self.assertEqual(config.version_name("1.21.4"), "")

    def test_name_equal_to_id_is_not_stored(self):
        config = Config()
        config.set_version_name("1.21.4", "1.21.4")
        self.assertNotIn("1.21.4", config.version_names)

    def test_blank_version_id_is_ignored(self):
        config = Config()
        config.set_version_name("  ", "名字")
        self.assertEqual(config.version_names, {})

    def test_migrate_renamed_version_keys(self):
        config = Config()
        config.version_names["宝可梦"] = "Pixelmon"
        config.version_memory["PHS-v3.2"] = 8192
        config.version_jvm_args["自然之需YSM兼容整合1.6.2+2.1.0"] = "-XX:+UseG1GC"
        changed = config.migrate_version_keys(
            {
                "PHS-v3.2（fabric1.21.11）整合包",
                "自然之需YSM兼容整合",
                "1.21.11",
            }
        )
        self.assertTrue(changed)
        self.assertEqual(
            config.version_name("PHS-v3.2（fabric1.21.11）整合包"), ""
        )
        self.assertEqual(
            config.version_memory["PHS-v3.2（fabric1.21.11）整合包"], 8192
        )
        self.assertEqual(
            config.version_jvm_args["自然之需YSM兼容整合"], "-XX:+UseG1GC"
        )
        # 认不出来的名字保持原样，不强行塞给别的版本。
        self.assertEqual(config.version_names["宝可梦"], "Pixelmon")

    def test_migrate_prefers_longer_stale_key(self):
        config = Config()
        config.version_memory["PHS"] = 7168
        config.version_memory["PHS-v3.2"] = 8192
        config.migrate_version_keys({"PHS-v3.2（fabric1.21.11）整合包"})
        self.assertEqual(
            config.version_memory["PHS-v3.2（fabric1.21.11）整合包"], 8192
        )
        self.assertIn("PHS", config.version_memory)

    def test_migrate_skips_ambiguous_match(self):
        config = Config()
        config.version_names["1.21"] = "旧版本"
        config.migrate_version_keys({"1.21.1", "1.21.4"})
        self.assertEqual(config.version_names, {"1.21": "旧版本"})


if __name__ == "__main__":
    unittest.main()