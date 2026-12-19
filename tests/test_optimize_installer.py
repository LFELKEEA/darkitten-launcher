"""优化 Mod 安装链路回归测试：查重顺序、下载、无适配版本跳过。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.game_context import LoaderContext  # noqa: E402
from darkitten.optimize import _ModInstaller, _sibling_mod_dirs  # noqa: E402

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
