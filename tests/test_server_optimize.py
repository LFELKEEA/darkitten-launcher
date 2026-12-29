"""服务端优化回归测试：JVM 参数、内存推荐、目录与状态恢复。"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import servers as servers_module  # noqa: E402
from darkitten.optimize import InstalledOptimization  # noqa: E402
from darkitten.server_optimize import (  # noqa: E402
    SERVER_JVM_ARGS,
    apply_server_optimization,
    build_server_plan,
    recommend_server_memory_mb,
    restore_server_optimization,
    server_catalog_for,
    state_summary,
)
from darkitten.servers import (  # noqa: E402
    ServerInfo,
    build_server_command,
    load_server,
)

JAR_NAME = "ferrite-core-6.0.0.jar"
JAR_BYTES = b"fake-server-mod"
JAR_SHA1 = hashlib.sha1(JAR_BYTES).hexdigest()
PROJECT = {
    "id": "FERRITE01",
    "slug": "ferrite-core",
    "title": "FerriteCore",
}


def _slugs(mods) -> set[str]:
    return {mod.slug for mod in mods}


class ServerCatalogTests(unittest.TestCase):
    def test_plugin_server_has_no_mods(self) -> None:
        self.assertEqual(server_catalog_for("paper", "1.21.1"), ())
        self.assertEqual(server_catalog_for("spigot", "1.21.1"), ())

    def test_neoforge_catalog_excludes_client_only_mods(self) -> None:
        slugs = _slugs(server_catalog_for("neoforge", "1.21.1"))
        self.assertTrue(
            {"ferrite-core", "modernfix", "radium", "saturn", "ksyxis", "clumps"}
            <= slugs
        )
        self.assertFalse(
            {
                "embeddium",
                "sodium",
                "immediatelyfast",
                "entityculling",
                "canary",
            }
            & slugs
        )

    def test_forge_1211_keeps_only_supported_server_mods(self) -> None:
        slugs = _slugs(server_catalog_for("forge", "1.21.1"))
        self.assertEqual(slugs, {"ksyxis", "clumps"})


class ServerMemoryTests(unittest.TestCase):
    def test_modded_server_gets_conservative_budget(self) -> None:
        self.assertEqual(recommend_server_memory_mb(32768, "neoforge", 0), 3072)
        self.assertEqual(recommend_server_memory_mb(32768, "neoforge", 200), 7168)

    def test_plugin_server_scales_with_addons(self) -> None:
        self.assertEqual(recommend_server_memory_mb(16384, "paper", 120), 3584)
        self.assertEqual(recommend_server_memory_mb(4096, "paper", 200), 2048)

    def test_low_memory_machine_is_clamped(self) -> None:
        self.assertEqual(recommend_server_memory_mb(2048, "fabric", 100), 1024)


class ServerCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._temp.name)
        self.servers_dir = self.workspace / "servers"
        self.servers_dir.mkdir()
        patcher = mock.patch.object(
            servers_module, "SERVERS_DIR", self.servers_dir
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _info(self, **kwargs) -> ServerInfo:
        data = dict(
            folder="test-server",
            name="Test Server",
            kind="neoforge",
            mc_version="1.21.1",
            installed=True,
        )
        data.update(kwargs)
        return ServerInfo(**data)

    def test_custom_jvm_args_are_inserted_before_system_flags(self) -> None:
        info = self._info(memory_mb=2048, jvm_args="-XX:+UseG1GC -XX:MaxGCPauseMillis=50")
        info.path.mkdir(parents=True)
        (info.path / "server.jar").write_bytes(b"")
        command = build_server_command(info, java_path="C:/Java/bin/java.exe")
        self.assertEqual(command[:3], ["C:/Java/bin/java.exe", "-Xms1024M", "-Xmx2048M"])
        self.assertEqual(command[3:5], ["-XX:+UseG1GC", "-XX:MaxGCPauseMillis=50"])
        self.assertEqual(
            command[5:7], ["-Dfile.encoding=UTF-8", "-Dterminal.jline=false"]
        )
        self.assertEqual(command[-3:], ["-jar", "server.jar", "nogui"])

    def test_empty_jvm_args_keeps_original_order(self) -> None:
        info = self._info(memory_mb=2048)
        info.path.mkdir(parents=True)
        (info.path / "server.jar").write_bytes(b"")
        command = build_server_command(info, java_path="C:/Java/bin/java.exe")
        self.assertEqual(
            command[:3], ["C:/Java/bin/java.exe", "-Xms1024M", "-Xmx2048M"]
        )
        self.assertEqual(
            command[3:5], ["-Dfile.encoding=UTF-8", "-Dterminal.jline=false"]
        )

    def test_plan_warns_for_plugin_server(self) -> None:
        info = self._info(kind="paper", mc_version="1.21.1")
        plan = build_server_plan(info, total_ram_mb=16384)
        self.assertEqual(plan.missing, [])
        self.assertTrue(any("不加载 Mod" in item for item in plan.warnings))

    def test_plan_uses_version_filtered_catalog(self) -> None:
        info = self._info(kind="neoforge", mc_version="1.21.1")
        plan = build_server_plan(info, total_ram_mb=16384)
        self.assertNotIn("canary", [mod.slug for mod in plan.missing])
        self.assertIn("ferrite-core", [mod.slug for mod in plan.missing])


class ServerApplyRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._temp.name)
        self.servers_dir = self.workspace / "servers"
        self.servers_dir.mkdir()
        patcher = mock.patch.object(
            servers_module, "SERVERS_DIR", self.servers_dir
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.info = ServerInfo(
            folder="test-server",
            name="Test Server",
            kind="neoforge",
            mc_version="1.21.1",
            memory_mb=4096,
            installed=True,
        )
        self.info.path.mkdir(parents=True)
        (self.info.path / "mods").mkdir()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _patch_network(self):
        def fake_download(version, target_dir, **kwargs):
            path = Path(target_dir) / JAR_NAME
            path.write_bytes(JAR_BYTES)
            return path

        patches = [
            mock.patch(
                "darkitten.optimize.modrinth.fetch_project",
                return_value=dict(PROJECT),
            ),
            mock.patch(
                "darkitten.optimize.modrinth.fetch_mod_versions",
                return_value=[{"id": "version-1", "files": []}],
            ),
            mock.patch(
                "darkitten.optimize.modrinth.download_mod_file",
                side_effect=fake_download,
            ),
            mock.patch(
                "darkitten.optimize.modrinth.primary_file",
                return_value={
                    "filename": JAR_NAME,
                    "hashes": {"sha1": JAR_SHA1},
                },
            ),
            mock.patch(
                "darkitten.optimize.modrinth.required_dependencies",
                return_value=[],
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_apply_saves_settings_and_installs_mod(self) -> None:
        self._patch_network()
        plan = build_server_plan(self.info, total_ram_mb=16384)
        plan.missing = [mod for mod in plan.missing if mod.slug == "ferrite-core"]
        events: list[tuple[int, str]] = []
        result = apply_server_optimization(
            plan, progress_cb=lambda p, m: events.append((p, m))
        )

        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.installed), 1)
        self.assertEqual(result.installed[0].slug, "ferrite-core")
        self.assertTrue((self.info.path / "mods" / JAR_NAME).is_file())
        self.assertEqual(result.memory_mb, plan.recommended_memory_mb)
        self.assertEqual(result.jvm_args, SERVER_JVM_ARGS)

        messages = [message for _percent, message in events]
        self.assertTrue(any("正在写入推荐内存" in item for item in messages))
        self.assertTrue(
            any("正在写入推荐服务端 JVM 参数" in item for item in messages)
        )
        self.assertEqual(messages[-1], "服务端优化完成")

        saved = load_server("test-server")
        self.assertIsNotNone(saved)
        self.assertEqual(saved.memory_mb, plan.recommended_memory_mb)
        self.assertEqual(saved.jvm_args, SERVER_JVM_ARGS)
        self.assertTrue(state_summary(saved))

    def test_apply_settings_only_reports_specific_completion(self) -> None:
        plan = build_server_plan(self.info, total_ram_mb=16384)
        events: list[tuple[int, str]] = []
        apply_server_optimization(
            plan,
            install_mods=False,
            progress_cb=lambda p, m: events.append((p, m)),
        )
        messages = [message for _percent, message in events]
        self.assertIn("内存与 JVM 参数已写入，重启服务端后生效", messages)
        self.assertEqual(messages[-1], "内存与 JVM 参数已应用，重启服务端后生效")

    def test_rollback_snapshot_is_saved_before_settings_change(self) -> None:
        plan = build_server_plan(self.info, total_ram_mb=16384)
        with mock.patch(
            "darkitten.server_optimize.save_server",
            side_effect=RuntimeError("磁盘写入失败"),
        ):
            with self.assertRaises(RuntimeError):
                apply_server_optimization(plan, install_mods=False)

        state = json.loads(
            (
                self.info.path / ".dkl-optimize" / "state.json"
            ).read_text(encoding="utf-8")
        )
        self.assertTrue(state["active"])
        self.assertEqual(
            state["settings"], {"memory": 4096, "jvm_args": ""}
        )

    def test_completed_mod_is_recorded_before_install_finishes(self) -> None:
        plan = build_server_plan(self.info, total_ram_mb=16384)
        plan.missing = [mod for mod in plan.missing if mod.slug == "ferrite-core"]

        def fake_install(installer, mods, *, base, progress, cancel_event=None):
            installer.installed.append(
                InstalledOptimization(
                    kind="mod",
                    slug="ferrite-core",
                    title="FerriteCore",
                    filename=JAR_NAME,
                    sha1=JAR_SHA1,
                    version_id="version-1",
                    project_id="FERRITE01",
                )
            )
            installer.on_installed(installer.installed[-1])
            raise RuntimeError("模拟安装中断")

        with mock.patch(
            "darkitten.server_optimize.install_optimization_mods",
            fake_install,
        ):
            with self.assertRaises(RuntimeError):
                apply_server_optimization(plan)

        state = json.loads(
            (
                self.info.path / ".dkl-optimize" / "state.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            [entry["filename"] for entry in state["installed"]], [JAR_NAME]
        )
        self.assertTrue(state["active"])

    def test_restore_brings_back_settings_and_moves_jar(self) -> None:
        self._patch_network()
        plan = build_server_plan(self.info, total_ram_mb=16384)
        plan.missing = [mod for mod in plan.missing if mod.slug == "ferrite-core"]
        apply_server_optimization(plan)

        saved = load_server("test-server")
        result = restore_server_optimization(saved)

        self.assertEqual(result.errors, [])
        self.assertTrue(result.settings_restored)
        self.assertEqual(result.moved_files, [JAR_NAME])
        self.assertFalse((self.info.path / "mods" / JAR_NAME).exists())
        self.assertFalse(state_summary(saved))
        restored = list((self.info.path / ".dkl-optimize" / "restored").rglob(JAR_NAME))
        self.assertEqual(len(restored), 1)

        loaded = load_server("test-server")
        self.assertEqual(loaded.memory_mb, 4096)
        self.assertEqual(loaded.jvm_args, "")

    def test_restore_keeps_modified_file(self) -> None:
        self._patch_network()
        plan = build_server_plan(self.info, total_ram_mb=16384)
        plan.missing = [mod for mod in plan.missing if mod.slug == "ferrite-core"]
        apply_server_optimization(plan)
        jar = self.info.path / "mods" / JAR_NAME
        jar.write_bytes(b"user-replaced")

        saved = load_server("test-server")
        result = restore_server_optimization(saved)

        self.assertEqual(result.kept_files, [JAR_NAME])
        self.assertTrue(jar.is_file())


if __name__ == "__main__":
    unittest.main()
