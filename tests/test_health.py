"""环境检查（日志分析 / 服务端插件解析）的单元测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import config as config_module  # noqa: E402
from darkitten.config import Config  # noqa: E402
from darkitten.game_health import analyze_log_text, scan_logs  # noqa: E402
from darkitten.server_health import (  # noqa: E402
    check_server_health,
    parse_yaml_lite,
    read_plugin_meta,
)
from darkitten.servers import ServerInfo  # noqa: E402


def _write_plugin(path: Path, name: str, depend: str = "", api: str = "") -> None:
    lines = [
        f"name: {name}",
        "version: 1.0",
        "main: com.example.Main",
    ]
    if api:
        lines.append(f"api-version: {api}")
    if depend:
        lines.append(f"depend: [{depend}]")
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.yml", "\n".join(lines) + "\n")


class LogAnalysisTests(unittest.TestCase):
    def test_fabric_missing_dependency(self) -> None:
        text = (
            "[12:00:00] [main/ERROR]: Mod 'Sodium Extra' requires any version "
            "of mod 'sodium', which is missing!"
        )
        issues, missing = analyze_log_text(text, "latest.log")
        self.assertIn("sodium", missing)
        self.assertTrue(any(item.title == "日志显示缺少前置" for item in issues))

    def test_missing_list(self) -> None:
        text = (
            "Missing or unsupported mandatory dependencies: "
            "fabric-api, cloth-config"
        )
        _issues, missing = analyze_log_text(text)
        self.assertEqual(missing, ["fabric-api", "cloth-config"])

    def test_bukkit_unknown_dependency(self) -> None:
        text = "Unknown dependency Vault for plugin EssentialsX"
        _issues, missing = analyze_log_text(text)
        self.assertEqual(missing, ["Vault"])

    def test_duplicate_mod_id(self) -> None:
        issues, _missing = analyze_log_text("Duplicate mod: create")
        self.assertTrue(any(item.title == "Mod ID 重复" for item in issues))

    def test_java_version_error(self) -> None:
        issues, _missing = analyze_log_text(
            "java.lang.UnsupportedClassVersionError: class file version 65.0"
        )
        self.assertTrue(any(item.title == "Java 版本不匹配" for item in issues))

    def test_mixin_conflict(self) -> None:
        issues, _missing = analyze_log_text(
            "Mixin apply for mod iris failed: InvalidMixinException"
        )
        self.assertTrue(any("Mixin" in item.title for item in issues))

    def test_clean_log_has_no_issues(self) -> None:
        issues, missing = analyze_log_text(
            "[12:00:00] [main/INFO]: Done (2.134s)! For help, type \"help\""
        )
        self.assertEqual(issues, [])
        self.assertEqual(missing, [])

    def test_missing_game_library_is_not_a_mod_problem(self) -> None:
        text = (
            'Exception in thread "main" java.lang.NoClassDefFoundError: '
            "org/lwjgl/opengl/OpenGLException\n"
            "Caused by: java.lang.ClassNotFoundException: "
            "org.lwjgl.opengl.OpenGLException"
        )
        issues, _missing = analyze_log_text(text, "game.log")
        self.assertEqual([item.severity for item in issues], ["error"])
        self.assertEqual(issues[0].title, "游戏运行库缺失")
        self.assertIn("org.lwjgl.opengl.OpenGLException", issues[0].message)
        self.assertIn("补全", issues[0].message)

    def test_mod_class_missing_stays_warning(self) -> None:
        issues, _missing = analyze_log_text(
            "java.lang.NoClassDefFoundError: dev/example/mod/Helper"
        )
        self.assertTrue(
            any(item.title == "Mod / 插件版本与游戏不匹配" for item in issues)
        )
        self.assertFalse(any(item.severity == "error" for item in issues))

    def test_unhandled_main_exception_is_reported(self) -> None:
        issues, _missing = analyze_log_text(
            'Exception in thread "main" java.lang.IllegalStateException: boom'
        )
        self.assertTrue(any(item.severity == "error" for item in issues))
        self.assertTrue(
            any("未处理异常" in item.title for item in issues)
        )

    def test_same_issue_in_two_logs_is_merged(self) -> None:
        text = (
            'Exception in thread "main" java.lang.NoClassDefFoundError: '
            "org/lwjgl/opengl/OpenGLException"
        )
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "game-1.log"
            second = Path(tmp) / "game-2.log"
            first.write_text(text, encoding="utf-8")
            second.write_text(text, encoding="utf-8")
            issues, _missing, checked = scan_logs([first, second])
        self.assertEqual(checked, ["game-1.log", "game-2.log"])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].title, "游戏运行库缺失")
        self.assertIn("game-2.log", issues[0].related)


class YamlLiteTests(unittest.TestCase):
    def test_plugin_yaml(self) -> None:
        data = parse_yaml_lite(
            "name: EssentialsX\n"
            "version: 2.20\n"
            "main: com.example.Main\n"
            "api-version: '1.20'\n"
            "depend: [Vault, ProtocolLib]\n"
            "softdepend:\n"
            "  - PlaceholderAPI\n"
            "  - LuckPerms\n"
        )
        self.assertEqual(data["name"], "EssentialsX")
        self.assertEqual(data["depend"], ["Vault", "ProtocolLib"])
        self.assertEqual(data["softdepend"], ["PlaceholderAPI", "LuckPerms"])

    def test_paper_dependencies(self) -> None:
        data = parse_yaml_lite(
            "name: PaperPlugin\n"
            "version: 1.0\n"
            "main: com.example.Main\n"
            "dependencies:\n"
            "  server:\n"
            "    - name: Vault\n"
            "      required: true\n"
            "    - name: PlaceholderAPI\n"
            "      required: false\n"
        )
        server = data["dependencies"]["server"]
        self.assertEqual(server[0]["name"], "Vault")
        self.assertEqual(server[1]["name"], "PlaceholderAPI")


class PluginMetaTests(unittest.TestCase):
    def test_read_plugin_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "Test.jar"
            _write_plugin(jar, "TestPlugin", depend="Vault", api="1.20")
            meta = read_plugin_meta(jar)
        self.assertIsNotNone(meta)
        self.assertEqual(meta.name, "TestPlugin")
        self.assertEqual(meta.depend, ["Vault"])
        self.assertTrue(meta.valid)

    def test_not_a_plugin_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jar = Path(tmp) / "fabric.jar"
            with zipfile.ZipFile(jar, "w") as archive:
                archive.writestr("fabric.mod.json", "{}")
            self.assertIsNone(read_plugin_meta(jar))


class ServerHealthTests(unittest.TestCase):
    def test_duplicate_and_missing_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            servers_dir = Path(tmp)
            folder = "paper-test"
            addons = servers_dir / folder / "plugins"
            jar = addons / "TestPlugin-1.0.jar"
            _write_plugin(jar, "TestPlugin", depend="Vault", api="1.20")
            # 同一个插件再放一个旧版本，mtime 更新的是保留项。
            old = addons / "TestPlugin-0.9.jar"
            _write_plugin(old, "TestPlugin", depend="Vault", api="1.20")
            os.utime(old, (1_600_000_000, 1_600_000_000))
            info = ServerInfo(
                folder=folder, name="Test", kind="paper", mc_version="1.21.1"
            )
            with mock.patch("darkitten.servers.SERVERS_DIR", servers_dir):
                health = check_server_health(info)
        self.assertTrue(any(item.title == "插件重复安装" for item in health.issues))
        self.assertIn("Vault", health.missing_plugins)
        self.assertIn("TestPlugin", health.duplicates)
        self.assertEqual(len(health.duplicates["TestPlugin"]), 1)
        self.assertEqual(
            health.duplicates["TestPlugin"][0].name, "TestPlugin-0.9.jar"
        )
        self.assertGreaterEqual(health.auto_count, 2)


class HealthConfigTests(unittest.TestCase):
    def _load_with(self, payload: dict) -> Config:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(config_module, "CONFIG_PATH", path):
                return Config.load()

    def test_auto_optimize_defaults_on(self) -> None:
        self.assertTrue(Config().game_auto_optimize)
        self.assertTrue(Config().launch_background)

    def test_custom_theme_colors_are_validated(self) -> None:
        config = self._load_with(
            {
                "custom_theme_enabled": True,
                "custom_bg": "#101820",
                "custom_card": "red",
                "custom_text": "#F0F0F0",
            }
        )
        self.assertTrue(config.custom_theme_enabled)
        self.assertEqual(config.custom_bg, "#101820")
        self.assertEqual(config.custom_card, "")
        self.assertEqual(config.custom_text, "#F0F0F0")

    def test_custom_theme_without_colors_is_disabled(self) -> None:
        config = self._load_with({"custom_theme_enabled": True})
        self.assertFalse(config.custom_theme_enabled)


if __name__ == "__main__":
    unittest.main()
