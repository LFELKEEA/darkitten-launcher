"""启动参数拼装的单元测试：1.20+ 用 quickPlay 直接进服。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.config import Config  # noqa: E402
from darkitten.java import JavaInfo  # noqa: E402
from darkitten.launch import (  # noqa: E402
    _server_launch_args,
    _singleplayer_launch_args,
    _split_memory_flags,
    _xmx_mb,
    memory_args,
    prepare_launch,
)
from darkitten.versions import ResolvedVersion  # noqa: E402


class MemoryArgsTests(unittest.TestCase):
    """初始堆要小于最大堆，否则 JVM 启动时会先提交一大块内存。"""

    def test_common_config_starts_small(self):
        self.assertEqual(memory_args(4096), ["-Xmx4096M", "-Xms512M"])

    def test_small_config_does_not_exceed_limit(self):
        self.assertEqual(memory_args(256), ["-Xmx256M", "-Xms256M"])

    def test_tiny_config_is_raised_to_minimum(self):
        self.assertEqual(memory_args(128), ["-Xmx256M", "-Xms256M"])



class MemoryFlagParsingTests(unittest.TestCase):
    def test_xmx_accepts_units(self):
        self.assertEqual(_xmx_mb("4096"), 4096)
        self.assertEqual(_xmx_mb("4G"), 4096)
        self.assertEqual(_xmx_mb("1g"), 1024)
        self.assertEqual(_xmx_mb("2097152k"), 2048)

    def test_xmx_rejects_invalid_values(self):
        for value in ("", "abc", "0", "-4G", "4GB"):
            self.assertIsNone(_xmx_mb(value), value)

    def test_split_removes_all_memory_flags(self):
        xmx, cleaned, invalid = _split_memory_flags(
            ["-Dfoo=1", "-Xmx4G", "-Xms512M", "-Xmn256M", "-Bar"]
        )
        self.assertEqual(xmx, 4096)
        self.assertEqual(cleaned, ["-Dfoo=1", "-Bar"])
        self.assertEqual(invalid, [])

    def test_split_accepts_separate_value(self):
        xmx, cleaned, invalid = _split_memory_flags(["-Xmx", "3g", "-Dx=1"])
        self.assertEqual(xmx, 3072)
        self.assertEqual(cleaned, ["-Dx=1"])
        self.assertEqual(invalid, [])

    def test_split_keeps_last_xmx(self):
        xmx, _, _ = _split_memory_flags(["-Xmx1G", "-Xmx2G"])
        self.assertEqual(xmx, 2048)

    def test_split_reports_invalid_xmx(self):
        xmx, cleaned, invalid = _split_memory_flags(
            ["-Xmx", "-Xms512M", "-Xmxlots"]
        )
        # 后面紧跟另一个参数时 -Xmx 没有值，不能把 -Xms512M 当成它的值。
        self.assertIsNone(xmx)
        self.assertEqual(cleaned, [])
        self.assertEqual(invalid, ["-Xmx", "-Xmxlots"])


class LaunchMemoryPriorityTests(unittest.TestCase):
    """版本参数、用户参数与自动限制的优先级。"""

    @staticmethod
    def resolved(
        default_jvm: list[str], version_jvm: list[str]
    ) -> ResolvedVersion:
        item = object.__new__(ResolvedVersion)
        item.id = "1.21.4"
        item.jar_id = "1.21.4"
        item.main_class = "net.minecraft.client.main.Main"
        item.java_major = 17
        item.type = "release"
        item.asset_index_id = "17"
        item.arguments = {
            "jvm": list(version_jvm),
            "game": ["--username", "${auth_player_name}"],
        }
        item.default_user_jvm = list(default_jvm)
        item.minecraft_arguments = ""
        item.logging = None
        item.chain = ["1.21.4"]
        item.raw = {}
        return item

    def _launch(self, cfg: Config, resolved: ResolvedVersion, clamp):
        java = JavaInfo(path="java.exe", version="17", major=17)
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "darkitten.launch.resolve_version", return_value=resolved
        ), mock.patch(
            "darkitten.launch._check_files", return_value=[]
        ), mock.patch(
            "darkitten.launch.active_library_artifacts", return_value=[]
        ), mock.patch(
            "darkitten.launch.game_guard.clamp_memory", return_value=clamp
        ) as clamp_mock, mock.patch(
            "darkitten.offline_skin.prepare_offline_runtime", return_value=None
        ):
            plan = prepare_launch(Path(tmp), resolved.id, cfg, java_info=java)
        return plan, clamp_mock

    def test_user_xmx_overrides_config_and_version_args(self):
        cfg = Config()
        cfg.memory_mb = 4096
        cfg.version_memory = {}
        cfg.jvm_args = "-Xmx3G -Duser=1"
        cfg.version_jvm_args = {}
        resolved = self.resolved(
            default_jvm=["-Xmx2G", "-Ddefault=1"],
            version_jvm=["-Xmx1G", "-Dversion=1"],
        )

        plan, clamp_mock = self._launch(cfg, resolved, (3072, ""))

        # 用户显式 -Xmx 变成内存请求，交给夹取逻辑统一处理。
        clamp_mock.assert_called_once_with(3072)
        command = plan.command
        self.assertEqual(
            [arg for arg in command if arg.lower().startswith("-xmx")],
            ["-Xmx3072M"],
        )
        self.assertEqual(
            [arg for arg in command if arg.lower().startswith("-xms")],
            ["-Xms512M"],
        )
        for keep in ("-Duser=1", "-Ddefault=1", "-Dversion=1"):
            self.assertIn(keep, command)

    def test_invalid_user_xmx_is_ignored_with_warning(self):
        cfg = Config()
        cfg.memory_mb = 4096
        cfg.version_memory = {}
        cfg.jvm_args = "-Xmxlots"
        cfg.version_jvm_args = {}
        resolved = self.resolved([], [])

        plan, clamp_mock = self._launch(cfg, resolved, (4096, ""))

        clamp_mock.assert_called_once_with(4096)
        self.assertEqual(
            [arg for arg in plan.command if arg.lower().startswith("-xmx")],
            ["-Xmx4096M"],
        )
        self.assertTrue(any("-Xmxlots" in item for item in plan.warnings))

    def test_clamped_user_xmx_reports_original_value(self):
        cfg = Config()
        cfg.memory_mb = 4096
        cfg.version_memory = {}
        cfg.jvm_args = "-Xmx8G"
        cfg.version_jvm_args = {}
        resolved = self.resolved([], [])

        plan, _ = self._launch(cfg, resolved, (6144, "已调整"))

        self.assertEqual(
            [arg for arg in plan.command if arg.lower().startswith("-xmx")],
            ["-Xmx6144M"],
        )
        self.assertTrue(
            any(
                "JVM 参数中的 -Xmx8192M" in item and "6144" in item
                for item in plan.warnings
            )
        )


class ServerLaunchArgsTests(unittest.TestCase):
    def test_modern_version_uses_quick_play(self):
        self.assertEqual(
            _server_launch_args("127.0.0.1", 25565, "1.21.4"),
            ["--quickPlayMultiplayer", "127.0.0.1:25565"],
        )

    def test_1_20_boundary(self):
        self.assertEqual(
            _server_launch_args("example.com", 25566, "1.20"),
            ["--quickPlayMultiplayer", "example.com:25566"],
        )

    def test_legacy_version_keeps_server_flags(self):
        self.assertEqual(
            _server_launch_args("example.com", 25565, "1.19.4"),
            ["--server", "example.com", "--port", "25565"],
        )

    def test_ipv6_host_is_bracketed(self):
        self.assertEqual(
            _server_launch_args("[::1]", 25565, "1.21.1"),
            ["--quickPlayMultiplayer", "[::1]:25565"],
        )


class SingleplayerLaunchArgsTests(unittest.TestCase):
    def test_modern_version_uses_quick_play(self):
        self.assertEqual(
            _singleplayer_launch_args("My World", "1.21.4"),
            ["--quickPlaySingleplayer", "My World"],
        )

    def test_1_20_boundary(self):
        self.assertEqual(
            _singleplayer_launch_args("world", "1.20"),
            ["--quickPlaySingleplayer", "world"],
        )

    def test_legacy_version_has_no_quick_play(self):
        self.assertEqual(_singleplayer_launch_args("world", "1.19.4"), [])

    def test_empty_level_is_ignored(self):
        self.assertEqual(_singleplayer_launch_args("   ", "1.21.4"), [])


class GameVersionTests(unittest.TestCase):
    @staticmethod
    def resolved(chain: list[str], jar_id: str) -> ResolvedVersion:
        item = object.__new__(ResolvedVersion)
        item.id = chain[-1]
        item.jar_id = jar_id
        item.chain = list(chain)
        return item

    def test_fabric_loader_parent_uses_minecraft_version(self):
        resolved = self.resolved(
            [
                "1.21.11",
                "fabric-loader-0.19.5-1.21.11",
                "1.21.11-Fabric 0.19.5",
            ],
            "fabric-loader-0.19.5-1.21.11",
        )
        self.assertEqual(resolved.game_version, "1.21.11")
        self.assertEqual(
            _singleplayer_launch_args("新的世界", resolved.game_version),
            ["--quickPlaySingleplayer", "新的世界"],
        )

    def test_vanilla_chain_returns_itself(self):
        resolved = self.resolved(["1.20.1"], "1.20.1")
        self.assertEqual(resolved.game_version, "1.20.1")

    def test_snapshot_chain_is_treated_as_modern(self):
        resolved = self.resolved(
            ["23w45a", "fabric-loader-0.15.0-23w45a"],
            "fabric-loader-0.15.0-23w45a",
        )
        self.assertEqual(resolved.game_version, "1.20")


if __name__ == "__main__":
    unittest.main()