"""优化 Mod 安装链路回归测试：查重顺序、下载、无适配版本跳过。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.game_context import LoaderContext  # noqa: E402
from darkitten.optimize import (  # noqa: E402
    _ModInstaller,
    _sibling_mod_dirs,
    install_optimization_mods,
)

PROJECT = {
    "id": "AABBCC",
    "slug": "ferritecore",
    "title": "FerriteCore",
}
FORK_PROJECT = {
    "id": "FF0011",
    "slug": "modernfix-mvus",
    "title": "ModernFix-mVUS",
}
FORK_VERSION = {
    "id": "fork-version-1",
    "project_id": "FF0011",
    "files": [],
}
JAR_NAME = "ferritecore-8.2.0-fabric.jar"
JAR_BYTES = b"fake-jar-content"
JAR_SHA1 = hashlib.sha1(JAR_BYTES).hexdigest()


class OptimizeInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._temp.name)
        # 模拟真实的 versions/<版本>/mods 布局，兄弟实例才能被正确收集。
        self.root = self.workspace / "versions" / "1.21.11"
        self.root.mkdir(parents=True)
        mods = self.root / "mods"
        mods.mkdir()
        self.context = LoaderContext(
            version_id="1.21.11-Fabric 0.19.5",
            launch_id="1.21.11-Fabric 0.19.5",
            mc_version="1.21.11",
            loader="Fabric",
            loader_key="fabric",
            game_dir=self.root,
            mods_dir=mods,
            resourcepacks_dir=self.root / "resourcepacks",
            shaderpacks_dir=self.root / "shaderpacks",
            options_path=self.root / "options.txt",
        )

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _patch(self, versions):
        def fake_download(version, target_dir, **kwargs):
            path = Path(target_dir) / JAR_NAME
            path.write_bytes(JAR_BYTES)
            return path

        return [
            mock.patch(
                "darkitten.optimize.modrinth.fetch_project",
                return_value=dict(PROJECT),
            ),
            mock.patch(
                "darkitten.optimize.modrinth.fetch_mod_versions",
                return_value=list(versions),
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

    def test_install_downloads_once_and_skips_duplicate(self) -> None:
        installer = _ModInstaller(self.context)
        patches = self._patch([{"id": "version-1", "files": []}])
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        path = installer.install_project("ferritecore", title="FerriteCore")
        self.assertIsNotNone(path)
        self.assertTrue((self.context.mods_dir / JAR_NAME).is_file())
        self.assertEqual(len(installer.installed), 1)
        self.assertEqual(installer.installed[0].filename, JAR_NAME)
        self.assertEqual(installer.errors, [])

        again = installer.install_project("ferritecore", title="FerriteCore")
        self.assertIsNone(again)
        self.assertEqual(len(installer.installed), 1)
        self.assertEqual(installer.errors, [])

    def test_sibling_instance_mod_dirs_are_collected(self) -> None:
        sibling = self.workspace / "versions" / "1.21.10" / "mods"
        sibling.mkdir(parents=True)
        dirs = _sibling_mod_dirs(self.context.game_dir)
        self.assertIn(sibling, dirs)
        self.assertNotIn(self.context.mods_dir, dirs)

    def test_missing_version_reports_skip(self) -> None:
        installer = _ModInstaller(self.context)
        patches = self._patch([])
        patches.append(
            mock.patch(
                "darkitten.mod_install.resolve_mod_project",
                return_value=None,
            )
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        path = installer.install_project("modernfix", title="ModernFix")
        self.assertIsNone(path)
        self.assertEqual(installer.installed, [])
        self.assertTrue(
            any("没有适配" in item and "ModernFix" in item for item in installer.errors)
        )

    def test_official_project_without_version_falls_back_to_search(self) -> None:
        installer = _ModInstaller(self.context)

        def fake_fetch(ident):
            if ident in ("modernfix", "AABBCC"):
                return dict(PROJECT)
            if ident in ("FF0011", "modernfix-mvus"):
                return dict(FORK_PROJECT)
            raise RuntimeError(f"未知项目：{ident}")

        def fake_download(version, target_dir, **kwargs):
            path = Path(target_dir) / JAR_NAME
            path.write_bytes(JAR_BYTES)
            return path

        patches = [
            mock.patch(
                "darkitten.optimize.modrinth.fetch_project",
                side_effect=fake_fetch,
            ),
            mock.patch(
                "darkitten.optimize.modrinth.fetch_mod_versions",
                return_value=[],
            ),
            mock.patch(
                "darkitten.mod_install.resolve_mod_project",
                return_value=(dict(FORK_VERSION), "modernfix-mvus"),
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

        path = installer.install_project("modernfix", title="ModernFix")
        self.assertIsNotNone(path)
        self.assertEqual(len(installer.installed), 1)
        self.assertEqual(installer.installed[0].slug, "modernfix-mvus")
        self.assertEqual(installer.installed[0].project_id, "FF0011")
        self.assertEqual(installer.errors, [])


class ParallelInstallTests(unittest.TestCase):
    """并行安装：顶层 Mod 同时下载，共享前置只下载一次。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        root = Path(self._temp.name) / "versions" / "1.21.11"
        (root / "mods").mkdir(parents=True)
        self.context = LoaderContext(
            version_id="1.21.11-Fabric 0.19.5",
            launch_id="1.21.11-Fabric 0.19.5",
            mc_version="1.21.11",
            loader="Fabric",
            loader_key="fabric",
            game_dir=root,
            mods_dir=root / "mods",
            resourcepacks_dir=root / "resourcepacks",
            shaderpacks_dir=root / "shaderpacks",
            options_path=root / "options.txt",
        )
        self.projects = {
            "sodium": {"id": "P-SODIUM", "slug": "sodium", "title": "Sodium"},
            "lithium": {"id": "P-LITHIUM", "slug": "lithium", "title": "Lithium"},
            "dep-lib": {"id": "P-DEP", "slug": "dep-lib", "title": "Dep Lib"},
        }

    def _start_network_patches(self):
        projects = {
            ident: dict(info) for ident, info in self.projects.items()
        }
        projects.update(
            {
                info["id"]: dict(info) for info in self.projects.values()
            }
        )
        dep_ids = {"P-SODIUM", "P-LITHIUM"}

        def fake_fetch(ident):
            if ident in projects:
                return dict(projects[ident])
            raise RuntimeError(f"未知项目：{ident}")

        def fake_versions(project_id, _loader, _mc, _content_type):
            return [
                {
                    "id": f"{project_id}-v",
                    "project_id": project_id,
                    "files": [],
                }
            ]

        def fake_deps(version):
            if version.get("project_id") in dep_ids:
                return [{"project_id": "P-DEP", "version_id": "P-DEP-v"}]
            return []

        def fake_download(version, target_dir, **kwargs):
            # 用真实文件区分不同项目，并稍微拉长窗口放大并发重叠。
            time.sleep(0.02)
            path = Path(target_dir) / f"{version['project_id']}.jar"
            path.write_bytes(JAR_BYTES)
            return path

        patches = [
            mock.patch(
                "darkitten.optimize.modrinth.fetch_project",
                side_effect=fake_fetch,
            ),
            mock.patch(
                "darkitten.optimize.modrinth.fetch_mod_versions",
                side_effect=fake_versions,
            ),
            mock.patch(
                "darkitten.optimize.modrinth.required_dependencies",
                side_effect=fake_deps,
            ),
            mock.patch(
                "darkitten.optimize.modrinth.download_mod_file",
                side_effect=fake_download,
            ),
        ]
        started = []
        for patch in patches:
            started.append(patch.start())
            self.addCleanup(patch.stop)
        return started[3]

    def test_top_level_mods_install_in_parallel_and_share_dependency(self) -> None:
        download = self._start_network_patches()
        installer = _ModInstaller(self.context)
        events: list[tuple[int, str]] = []
        mods = [
            SimpleNamespace(slug="sodium", title="Sodium"),
            SimpleNamespace(slug="lithium", title="Lithium"),
        ]
        install_optimization_mods(
            installer,
            mods,
            base=0,
            progress=lambda percent, message: events.append(
                (percent, message)
            ),
        )

        filenames = sorted(item.filename for item in installer.installed)
        self.assertEqual(
            filenames,
            ["P-DEP.jar", "P-LITHIUM.jar", "P-SODIUM.jar"],
        )
        self.assertEqual(installer.errors, [])
        # 共享前置被两个线程同时发现，但只允许下载一次。
        self.assertEqual(download.call_count, 3)
        self.assertTrue(any("[1/2]" in text for _, text in events))
        self.assertTrue(any("[2/2]" in text for _, text in events))
        self.assertTrue(all(0 <= percent <= 100 for percent, _ in events))

    def test_duplicate_top_level_entry_is_claimed_once(self) -> None:
        download = self._start_network_patches()
        installer = _ModInstaller(self.context)
        mods = [
            SimpleNamespace(slug="sodium", title="Sodium"),
            SimpleNamespace(slug="sodium", title="Sodium"),
        ]
        install_optimization_mods(
            installer,
            mods,
            base=0,
            progress=lambda percent, message: None,
        )
        self.assertEqual(len(installer.installed), 2)
        self.assertEqual(download.call_count, 2)

    def test_per_call_progress_does_not_touch_shared_callback(self) -> None:
        self._start_network_patches()
        installer = _ModInstaller(self.context)
        installer.progress = mock.Mock(
            side_effect=AssertionError("并行安装不应改写共享进度回调")
        )
        events: list[tuple[int, str]] = []
        path = installer.install_project(
            "sodium",
            title="Sodium",
            progress_cb=lambda percent, message: events.append(
                (percent, message)
            ),
        )
        self.assertIsNotNone(path)
        installer.progress.assert_not_called()
        self.assertTrue(any("安装完成" in text for _, text in events))

    def test_parallel_progress_counts_every_in_flight_file(self) -> None:
        """并行下载时总进度要按所有在途文件加权，而不是只看完成个数。"""

        class GateInstaller:
            def __init__(self, gate: threading.Barrier) -> None:
                self.gate = gate
                self.errors: list[str] = []

            def install_project(
                self, slug, *, title, content_type, progress_cb
            ) -> None:
                progress_cb(30, f"{title} 下载中")
                self.gate.wait(timeout=5)

            def record_error(self, message: str) -> None:
                self.errors.append(message)

        events: list[int] = []
        installer = GateInstaller(threading.Barrier(3))
        mods = [
            SimpleNamespace(slug=f"m{index}", title=f"M{index}")
            for index in range(3)
        ]
        with mock.patch(
            "darkitten.optimize.net_tune.workers", return_value=3
        ):
            install_optimization_mods(
                installer,
                mods,
                base=0,
                progress=lambda percent, _message: events.append(percent),
            )
        self.assertEqual(installer.errors, [])
        # 三个文件各自停在同一进度时，总进度应是它们的平均值，
        # 旧算法只按“已完成个数”算，会长时间停在 0~10% 看起来像卡死。
        self.assertTrue(
            any(value >= 25 for value in events if value < 100), events
        )
        self.assertEqual(events, sorted(events))


class ApplyOptimizationProgressTests(unittest.TestCase):
    """只勾内存/JVM 时也要有中间进度和明确的完成提示。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name) / "versions" / "1.21.11"
        self.root.mkdir(parents=True)
        self.context = LoaderContext(
            version_id="1.21.11-Fabric 0.19.5",
            launch_id="1.21.11-Fabric 0.19.5",
            mc_version="1.21.11",
            loader="Fabric",
            loader_key="fabric",
            game_dir=self.root,
            mods_dir=self.root / "mods",
            resourcepacks_dir=self.root / "resourcepacks",
            shaderpacks_dir=self.root / "shaderpacks",
            options_path=self.root / "options.txt",
        )

    def _config(self):
        return SimpleNamespace(
            version_memory={},
            version_jvm_args={},
            memory_mb=2048,
            jvm_args="",
            save=lambda: None,
        )

    def test_settings_only_reports_specific_completion(self) -> None:
        from darkitten.optimize import apply_optimization

        plan = SimpleNamespace(
            context=self.context,
            recommended_memory_mb=4096,
            recommended_jvm_args="-Xmx4G -XX:+UseG1GC",
            has_loader=True,
            missing=[],
        )
        events: list[tuple[int, str]] = []
        result = apply_optimization(
            plan,
            self._config(),
            install_mods=False,
            progress_cb=lambda p, m: events.append((p, m)),
        )
        messages = [message for _percent, message in events]
        self.assertTrue(any("正在写入推荐内存" in item for item in messages))
        self.assertIn("内存与 JVM 参数已写入，重启游戏后生效", messages)
        self.assertEqual(messages[-1], "内存与 JVM 参数已应用，重启游戏后生效")
        self.assertEqual(result.memory_mb, 4096)
        self.assertEqual(result.jvm_args, "-Xmx4G -XX:+UseG1GC")


if __name__ == "__main__":
    unittest.main()
