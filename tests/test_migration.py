"""版本迁移的单元测试。

运行：pyruntime/python.exe tests/test_migration.py
"""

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

from darkitten import migration  # noqa: E402


def _write_version(game_dir: Path, version_id: str, data: dict) -> None:
    folder = game_dir / "versions" / version_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{version_id}.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )


def _vanilla(game_dir: Path, mc: str) -> None:
    _write_version(
        game_dir,
        mc,
        {
            "id": mc,
            "type": "release",
            "mainClass": "net.minecraft.client.main.Main",
            "libraries": [],
        },
    )


def _loader(game_dir: Path, profile_id: str, mc: str) -> None:
    _write_version(
        game_dir,
        profile_id,
        {
            "id": profile_id,
            "type": "release",
            "inheritsFrom": mc,
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.9"}],
        },
    )


MODRINTH_VERSION = {
    "id": "targetVersionId",
    "project_id": "P1",
    "loaders": ["fabric"],
    "game_versions": ["1.21.4"],
    "files": [
        {
            "primary": True,
            "url": "https://example.invalid/sodium-0.6.9-fabric-1.21.4.jar",
            "filename": "sodium-0.6.9-fabric-1.21.4.jar",
            "size": 4,
            "hashes": {"sha1": "0" * 40},
        }
    ],
}


class PlanDirTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.21.4")
        _vanilla(self.game, "1.20.1")
        _loader(self.game, "fabric-loader-0.16.9-1.21.4", "1.21.4")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loader_mode_targets_base_version_dir(self):
        """加载器只是 profile，内容目录仍是原版版本目录。"""
        plan = migration.collect_migration_plan(
            self.game,
            "1.21.4",
            "fabric-loader-0.16.9-1.21.4",
            ["mods"],
        )
        self.assertEqual(plan.content_id, "")
        self.assertEqual(plan.target_dir, self.game / "versions" / "1.21.4")
        self.assertTrue(plan.same_dir)

    def test_content_id_overrides_target_dir(self):
        plan = migration.collect_migration_plan(
            self.game,
            "1.21.4",
            "fabric-loader-0.16.9-1.21.4",
            ["mods"],
            content_id="1.21.4",
        )
        self.assertEqual(plan.target_dir, self.game / "versions" / "1.21.4")
        self.assertTrue(plan.same_dir)

    def test_existing_version_migration_maps_to_base_dirs(self):
        """A → B 时按 B 对应的原版版本目录落位。"""
        plan = migration.collect_migration_plan(self.game, "1.20.1", "1.21.4", ["mods"])
        self.assertEqual(plan.source_dir, self.game / "versions" / "1.20.1")
        self.assertEqual(plan.target_dir, self.game / "versions" / "1.21.4")
        self.assertFalse(plan.same_dir)
        self.assertEqual(plan.target_mc, "1.21.4")

    def test_merged_export_uses_its_own_dir(self):
        """PCL/HMCL 导出的全合并实例没有 inheritsFrom，游戏跑在自己的目录里。"""
        merged = "1.21.4-Fabric 0.16.10"
        _write_version(
            self.game,
            merged,
            {
                "id": merged,
                "clientVersion": "1.21.4",
                "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
                "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.10"}],
            },
        )
        (self.game / "versions" / merged / "mods").mkdir(parents=True, exist_ok=True)
        plan = migration.collect_migration_plan(self.game, merged, "1.21.4", ["mods"])
        self.assertEqual(plan.source_dir, self.game / "versions" / merged)
        self.assertEqual(plan.source_mc, "1.21.4")
        self.assertFalse(plan.same_dir)


class ModMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.21.4")
        _loader(self.game, "fabric-loader-0.16.9-1.21.4", "1.21.4")
        self.mods = self.game / "versions" / "1.21.4" / "mods"
        self.mods.mkdir(parents=True, exist_ok=True)
        self.source = self.mods / "sodium-0.5.8-fabric-1.20.1.jar"
        self.source.write_bytes(b"old!")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, plan, **kwargs):
        def fake_download(version, mods_dir, **kw):
            mods_dir = Path(mods_dir)
            mods_dir.mkdir(parents=True, exist_ok=True)
            dest = mods_dir / version["files"][0]["filename"]
            dest.write_bytes(b"new!")
            return dest

        def fake_recycle(path):
            Path(path).unlink()

        with mock.patch.object(migration, "download_mod_file", fake_download), \
                mock.patch.object(migration, "_find_compatible_mod",
                                  lambda *a, **k: MODRINTH_VERSION), \
                mock.patch.object(migration, "recycle_path",
                                  side_effect=fake_recycle) as recycled:
            report = migration.run_migration(plan, **kwargs)
        return report, recycled

    def test_matched_mod_keeps_target_filename(self):
        """迁移后应得到目标 MC/加载器版本的文件名，而不是源文件名。"""
        plan = migration.collect_migration_plan(
            self.game, "1.21.4", content_id="1.21.4", categories=["mods"]
        )
        report, recycled = self._run(plan, overwrite=True)
        self.assertEqual(report.matched_mods, 1)
        self.assertTrue((self.mods / "sodium-0.6.9-fabric-1.21.4.jar").exists())
        self.assertFalse((self.mods / "sodium-0.5.8-fabric-1.20.1.jar").exists())
        recycled.assert_called_once()
        self.assertEqual(Path(recycled.call_args[0][0]).name,
                         "sodium-0.5.8-fabric-1.20.1.jar")

    def test_disabled_source_stays_disabled(self):
        disabled = self.mods / "sodium-0.5.8-fabric-1.20.1.jar.disabled"
        self.source.rename(disabled)
        plan = migration.collect_migration_plan(
            self.game, "1.21.4", content_id="1.21.4", categories=["mods"]
        )
        self._run(plan, overwrite=True)
        self.assertTrue(
            (self.mods / "sodium-0.6.9-fabric-1.21.4.jar.disabled").exists()
        )

    def test_existing_target_is_not_overwritten(self):
        plan = migration.collect_migration_plan(
            self.game, "1.21.4", content_id="1.21.4", categories=["mods"]
        )
        existing = self.mods / "sodium-0.6.9-fabric-1.21.4.jar"
        existing.write_bytes(b"keep")
        report, _recycled = self._run(plan, overwrite=False)
        self.assertEqual(report.skipped_mods, 1)
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_source_untouched_when_cross_directory(self):
        """跨版本迁移不能动源版本里的 Mod。"""
        _vanilla(self.game, "1.20.1")
        old_mods = self.game / "versions" / "1.20.1" / "mods"
        old_mods.mkdir(parents=True, exist_ok=True)
        source = old_mods / "sodium-0.5.8-fabric-1.20.1.jar"
        source.write_bytes(b"old!")
        plan = migration.collect_migration_plan(
            self.game, "1.20.1", "1.21.4", ["mods"]
        )
        self.assertFalse(plan.same_dir)
        with mock.patch.object(migration, "download_mod_file",
                               side_effect=lambda v, d, **k: _fake(v, d)), \
                mock.patch.object(migration, "_find_compatible_mod",
                                  lambda *a, **k: MODRINTH_VERSION), \
                mock.patch.object(migration, "recycle_path") as recycled:
            migration.run_migration(plan, overwrite=True)
        self.assertTrue(source.exists())
        recycled.assert_not_called()
        self.assertTrue(
            (self.game / "versions" / "1.21.4" / "mods"
             / "sodium-0.6.9-fabric-1.21.4.jar").exists()
        )

    @staticmethod
    def _matched_like(path: Path) -> dict:
        return {
            **MODRINTH_VERSION,
            "files": [
                {
                    "primary": True,
                    "url": "https://example.invalid/unused.jar",
                    "filename": "sodium-0.6.9-fabric-1.21.4.jar",
                    "size": path.stat().st_size,
                    "hashes": {
                        "sha1": hashlib.sha1(path.read_bytes()).hexdigest()
                    },
                }
            ],
        }

    def test_matched_mod_reuses_local_file_without_download(self):
        """匹配版本就是本地 jar 时直接复用，不再重新下载。"""
        plan = migration.collect_migration_plan(
            self.game, "1.21.4", content_id="1.21.4", categories=["mods"]
        )
        matched = self._matched_like(self.source)
        with mock.patch.object(migration, "download_mod_file") as download, \
                mock.patch.object(migration, "_find_compatible_mod",
                                  return_value=matched), \
                mock.patch.object(migration, "recycle_path",
                                  side_effect=lambda p: Path(p).unlink()):
            report = migration.run_migration(
                plan, overwrite=True, log_cb=lambda _m: None
            )
        download.assert_not_called()
        self.assertEqual(report.matched_mods, 1)
        self.assertEqual(report.copied_mods, 1)
        target = self.mods / "sodium-0.6.9-fabric-1.21.4.jar"
        self.assertEqual(target.read_bytes(), b"old!")
        self.assertFalse(self.source.exists())

    def test_matched_local_file_copied_across_directories(self):
        """跨版本复用本地 jar 时只复制，源版本保持不变。"""
        _vanilla(self.game, "1.20.1")
        old_mods = self.game / "versions" / "1.20.1" / "mods"
        old_mods.mkdir(parents=True, exist_ok=True)
        source = old_mods / "sodium-0.5.8-fabric-1.20.1.jar"
        source.write_bytes(b"old!")
        plan = migration.collect_migration_plan(
            self.game, "1.20.1", "1.21.4", ["mods"]
        )
        matched = self._matched_like(source)
        with mock.patch.object(migration, "download_mod_file") as download, \
                mock.patch.object(migration, "_find_compatible_mod",
                                  return_value=matched), \
                mock.patch.object(migration, "recycle_path") as recycled:
            report = migration.run_migration(
                plan, overwrite=True, log_cb=lambda _m: None
            )
        download.assert_not_called()
        recycled.assert_not_called()
        self.assertTrue(source.exists())
        self.assertEqual(report.matched_mods, 1)
        self.assertEqual(report.copied_bytes, len(b"old!"))
        target = (
            self.game / "versions" / "1.21.4" / "mods"
            / "sodium-0.6.9-fabric-1.21.4.jar"
        )
        self.assertEqual(target.read_bytes(), b"old!")


class _FakeConfig:
    """只记录 loader 绑定结果的 Config 替身。"""

    def __init__(self) -> None:
        self.version_loaders: dict[str, str] = {}
        self.saved = 0

    def bind_loader(self, version_id: str, loader_id: str) -> None:
        if loader_id:
            self.version_loaders[version_id] = loader_id
        else:
            self.version_loaders.pop(version_id, None)

    def loader_for(self, version_id: str) -> str:
        return str(self.version_loaders.get(version_id) or "")

    def save(self) -> None:
        self.saved += 1


class _FakeReport:
    warnings: list[str] = []

    def summary(self) -> str:
        return "完成"


class InstanceLoaderSwitchTests(unittest.TestCase):
    """游戏实例自身继承加载器 profile 时，切换加载器必须原地替换。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.21.11")
        _loader(self.game, "fabric-loader-0.16.9-1.21.11", "1.21.11")
        self.instance = "1.21.11-Fabric 0.16.9"
        _write_version(
            self.game,
            self.instance,
            {
                "id": self.instance,
                "type": "release",
                "inheritsFrom": "fabric-loader-0.16.9-1.21.11",
            },
        )
        (self.game / "versions" / self.instance / "mods").mkdir(
            parents=True, exist_ok=True
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _worker(self, config, **kwargs):
        from darkitten import workers

        return workers.MigrationWorker(
            self.game,
            self.instance,
            categories=["mods"],
            config=config,
            target_mc="1.21.11",
            **kwargs,
        )

    def _instance_json(self) -> dict:
        path = self.game / "versions" / self.instance / f"{self.instance}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_switch_loader_rewrites_instance_instead_of_new_game_version(self):
        from darkitten import workers

        config = _FakeConfig()
        worker = self._worker(
            config, loader_kind="fabric", loader_version="0.20.1"
        )
        worker._version_ready = lambda _version: True
        plans: list[dict] = []
        results: list[tuple] = []
        worker.finished.connect(lambda *args: results.append(args))

        def fake_install(game_dir, base_mc, kind, version, **_kwargs):
            profile = f"fabric-loader-{version}-{base_mc}"
            _loader(Path(game_dir), profile, base_mc)
            return profile

        with mock.patch("darkitten.loaders.install_loader", fake_install), \
                mock.patch.object(
                    workers, "collect_migration_plan",
                    side_effect=lambda *a, **k: plans.append({"args": a, **k})
                    or mock.Mock(
                        file_counts={}, total_files=0, total_bytes=0,
                        conflicts=0, same_dir=True,
                    ),
                ), \
                mock.patch.object(workers, "run_migration",
                                  return_value=_FakeReport()):
            worker._run()

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0][0])
        self.assertEqual(
            self._instance_json()["inheritsFrom"],
            "fabric-loader-0.20.1-1.21.11",
        )
        # 不再把加载器绑到原版版本上，避免多出一个游戏版本
        self.assertEqual(config.version_loaders, {})
        self.assertEqual(results[0][3], self.instance)
        self.assertEqual(plans[0]["content_id"], self.instance)

    def test_switch_to_vanilla_rewrites_instance_parent(self):
        from darkitten import workers

        config = _FakeConfig()
        config.bind_loader(self.instance, "fabric-loader-0.16.9-1.21.11")
        worker = self._worker(config)
        worker._version_ready = lambda _version: True
        results: list[tuple] = []
        worker.finished.connect(lambda *args: results.append(args))

        with mock.patch.object(
            workers, "collect_migration_plan",
            return_value=mock.Mock(
                file_counts={}, total_files=0, total_bytes=0,
                conflicts=0, same_dir=True,
            ),
        ), mock.patch.object(workers, "run_migration",
                             return_value=_FakeReport()):
            worker._run()

        self.assertTrue(results[0][0])
        self.assertEqual(self._instance_json()["inheritsFrom"], "1.21.11")
        self.assertEqual(config.version_loaders, {})
        self.assertEqual(results[0][3], self.instance)


class LoaderBindingTests(unittest.TestCase):
    """加载器迁移必须真的换掉原版版本绑定的加载器。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.21.4")
        _loader(self.game, "fabric-loader-0.16.9-1.21.4", "1.21.4")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _worker(self, config):
        from darkitten import workers

        return workers.MigrationWorker(
            self.game,
            "1.21.4",
            categories=["mods"],
            loader_kind="fabric",
            loader_version="0.17.2",
            config=config,
        )

    def test_loader_mode_binds_new_profile_to_base_version(self):
        from darkitten import workers

        config = _FakeConfig()
        installed: list[str] = []

        def fake_install(game_dir, base_mc, kind, version, **_kwargs):
            profile = f"fabric-loader-{version}-{base_mc}"
            _loader(Path(game_dir), profile, base_mc)
            installed.append(profile)
            return profile

        worker = self._worker(config)
        results = []
        plans = []
        worker.finished.connect(lambda *a: results.append(a))

        with mock.patch("darkitten.loaders.install_loader", fake_install), \
                mock.patch.object(workers, "collect_migration_plan",
                                  side_effect=lambda *a, **k: plans.append(k) or
                                  migration.collect_migration_plan(*a, **k)), \
                mock.patch.object(workers, "run_migration",
                                  return_value=_FakeReport()):
            worker._run()

        new_profile = "fabric-loader-0.17.2-1.21.4"
        self.assertEqual(installed, [new_profile])
        # 关键：原版版本 1.21.4 的加载器被换成了新装的 profile
        self.assertEqual(config.version_loaders, {"1.21.4": new_profile})
        self.assertEqual(config.saved, 1)
        # 内容目录仍是原版版本目录，Mod 才会落在游戏真正读取的地方
        self.assertEqual(plans[0]["content_id"], "1.21.4")
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0][0])
        self.assertEqual(results[0][2], new_profile)
        self.assertEqual(results[0][3], "1.21.4")


class BoundLoaderTests(unittest.TestCase):
    """原版版本靠绑定拿到加载器，匹配 Mod 时必须按绑定后的加载器算。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.21.4")
        _vanilla(self.game, "1.20.1")
        _loader(self.game, "fabric-loader-0.16.9-1.21.4", "1.21.4")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bound_loader_is_used_for_target(self):
        config = _FakeConfig()
        config.bind_loader("1.21.4", "fabric-loader-0.16.9-1.21.4")
        plan = migration.collect_migration_plan(
            self.game, "1.20.1", "1.21.4", ["mods"], config=config
        )
        self.assertEqual(plan.target_loader, "Fabric")
        self.assertEqual(plan.target_dir, self.game / "versions" / "1.21.4")

    def test_unbound_vanilla_target_has_no_loader(self):
        plan = migration.collect_migration_plan(
            self.game, "1.20.1", "1.21.4", ["mods"], config=_FakeConfig()
        )
        self.assertEqual(plan.target_loader, "")


class MigrateToBoundVanillaTests(unittest.TestCase):
    """用户报告的场景：A 迁移到 B，B 是绑定了加载器的原版版本。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.20.1")
        _vanilla(self.game, "1.21.4")
        _loader(self.game, "fabric-loader-0.16.9-1.20.1", "1.20.1")
        _loader(self.game, "fabric-loader-0.16.9-1.21.4", "1.21.4")
        self.config = _FakeConfig()
        self.config.bind_loader("1.20.1", "fabric-loader-0.16.9-1.20.1")
        self.config.bind_loader("1.21.4", "fabric-loader-0.16.9-1.21.4")
        old_mods = self.game / "versions" / "1.20.1" / "mods"
        old_mods.mkdir(parents=True, exist_ok=True)
        (old_mods / "sodium-0.5.8-fabric-1.20.1.jar").write_bytes(b"old!")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_target_gets_build_matching_its_own_mc_version(self):
        plan = migration.collect_migration_plan(
            self.game, "1.20.1", "1.21.4", ["mods"], config=self.config
        )
        self.assertEqual(plan.target_loader, "Fabric")
        self.assertEqual(plan.target_mc, "1.21.4")
        with mock.patch.object(migration, "download_mod_file",
                               side_effect=_fake), \
                mock.patch.object(migration, "_find_compatible_mod",
                                  return_value=MODRINTH_VERSION) as finder, \
                mock.patch.object(migration, "recycle_path"):
            report = migration.run_migration(plan, overwrite=True, log_cb=lambda _m: None)
        self.assertEqual(report.matched_mods, 1)
        # 匹配时必须把目标绑定后的加载器与 MC 版本传下去
        _mod, loader, mc, _log = finder.call_args[0]
        self.assertEqual((loader, mc), ("fabric", "1.21.4"))
        self.assertTrue(
            (self.game / "versions" / "1.21.4" / "mods"
             / "sodium-0.6.9-fabric-1.21.4.jar").exists()
        )
        self.assertFalse(
            (self.game / "versions" / "1.21.4" / "mods"
             / "sodium-0.5.8-fabric-1.20.1.jar").exists()
        )


def _fake(version, mods_dir, **_kwargs):
    mods_dir = Path(mods_dir)
    mods_dir.mkdir(parents=True, exist_ok=True)
    dest = mods_dir / version["files"][0]["filename"]
    dest.write_bytes(b"new!")
    return dest


class VersionChangeTests(unittest.TestCase):
    """修改版本 / 加载器：换 MC 版本、换加载器或退回原版。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game = Path(self._tmp.name)
        _vanilla(self.game, "1.20.1")
        _loader(self.game, "fabric-loader-0.16.9-1.20.1", "1.20.1")
        self.config = _FakeConfig()
        self.config.bind_loader("1.20.1", "fabric-loader-0.16.9-1.20.1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _worker(self, **kwargs):
        from darkitten import workers

        return workers.MigrationWorker(
            self.game,
            "1.20.1",
            categories=["mods"],
            config=self.config,
            **kwargs,
        )

    @staticmethod
    def _stub_plan() -> mock.Mock:
        return mock.Mock(
            file_counts={},
            total_files=0,
            total_bytes=0,
            conflicts=0,
            same_dir=False,
        )

    def test_vanilla_target_same_mc_clears_binding(self):
        from darkitten import workers

        worker = self._worker(target_mc="1.20.1")
        installed: list[str] = []
        plans: list[dict] = []
        results: list[tuple] = []
        worker._version_ready = lambda _version: True
        worker._install_vanilla = lambda version, _start, _end: installed.append(
            version
        )
        worker.finished.connect(lambda *args: results.append(args))

        with mock.patch.object(
            workers, "collect_migration_plan",
            side_effect=lambda *a, **k: plans.append({"args": a, **k})
            or self._stub_plan(),
        ), mock.patch.object(workers, "run_migration",
                             return_value=_FakeReport()):
            worker._run()

        self.assertEqual(installed, [])
        self.assertEqual(plans[0]["args"][2], "1.20.1")
        self.assertEqual(plans[0]["content_id"], "1.20.1")
        # 同一个 MC 版本退回原版必须解除原来的加载器绑定
        self.assertEqual(self.config.version_loaders, {})
        self.assertEqual(self.config.saved, 1)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0][0])
        self.assertEqual(results[0][2], "1.20.1")
        self.assertEqual(results[0][3], "1.20.1")

    def test_vanilla_target_new_mc_installs_and_keeps_source(self):
        from darkitten import workers

        worker = self._worker(target_mc="1.21.4")
        installed: list[str] = []
        plans: list[dict] = []
        worker._version_ready = lambda _version: False
        worker._install_vanilla = lambda version, _start, _end: installed.append(
            version
        )

        with mock.patch.object(
            workers, "collect_migration_plan",
            side_effect=lambda *a, **k: plans.append({"args": a, **k})
            or self._stub_plan(),
        ), mock.patch.object(workers, "run_migration",
                             return_value=_FakeReport()):
            worker._run()

        self.assertEqual(installed, ["1.21.4"])
        self.assertEqual(plans[0]["args"][2], "1.21.4")
        self.assertEqual(plans[0]["content_id"], "1.21.4")
        # 源版本保持不动
        self.assertEqual(
            self.config.version_loaders,
            {"1.20.1": "fabric-loader-0.16.9-1.20.1"},
        )

    def test_loader_target_uses_new_mc(self):
        from darkitten import workers

        worker = self._worker(
            target_mc="1.21.4",
            loader_kind="fabric",
            loader_version="0.17.2",
        )
        installed_vanilla: list[str] = []
        installed_loaders: list[tuple] = []
        plans: list[dict] = []
        results: list[tuple] = []
        worker._version_ready = lambda _version: False
        worker._install_vanilla = (
            lambda version, _start, _end: installed_vanilla.append(version)
        )
        worker._content_version = lambda _loader_id: "1.21.4"
        worker.finished.connect(lambda *args: results.append(args))

        def fake_install(game_dir, base_mc, kind, version, **_kwargs):
            profile = f"fabric-loader-{version}-{base_mc}"
            _loader(Path(game_dir), profile, base_mc)
            installed_loaders.append((base_mc, kind, version))
            return profile

        with mock.patch("darkitten.loaders.install_loader", fake_install), \
                mock.patch.object(
                    workers, "collect_migration_plan",
                    side_effect=lambda *a, **k: plans.append({"args": a, **k})
                    or self._stub_plan(),
                ), \
                mock.patch.object(workers, "run_migration",
                                  return_value=_FakeReport()):
            worker._run()

        profile = "fabric-loader-0.17.2-1.21.4"
        self.assertEqual(installed_vanilla, ["1.21.4"])
        self.assertEqual(installed_loaders, [("1.21.4", "fabric", "0.17.2")])
        self.assertEqual(plans[0]["content_id"], "1.21.4")
        self.assertEqual(self.config.version_loaders["1.21.4"], profile)
        self.assertEqual(
            self.config.version_loaders["1.20.1"],
            "fabric-loader-0.16.9-1.20.1",
        )
        self.assertEqual(results[0][2], profile)
        self.assertEqual(results[0][3], "1.21.4")

    def test_existing_mode_does_not_install_or_change_binding(self):
        from darkitten import workers

        worker = self._worker(target_id="1.20.1")
        plans: list[dict] = []
        worker._version_ready = mock.Mock()
        worker._install_vanilla = mock.Mock()

        with mock.patch.object(
            workers, "collect_migration_plan",
            side_effect=lambda *a, **k: plans.append({"args": a, **k})
            or self._stub_plan(),
        ), mock.patch.object(workers, "run_migration",
                             return_value=_FakeReport()):
            worker._run()

        worker._version_ready.assert_not_called()
        worker._install_vanilla.assert_not_called()
        self.assertEqual(plans[0]["args"][2], "1.20.1")
        self.assertEqual(plans[0]["content_id"], "")
        self.assertEqual(
            self.config.version_loaders,
            {"1.20.1": "fabric-loader-0.16.9-1.20.1"},
        )

    def test_ready_vanilla_target_skips_install(self):
        from darkitten import workers

        worker = self._worker(target_mc="1.21.4")
        worker._version_ready = lambda _version: True
        worker._install_vanilla = mock.Mock()

        with mock.patch.object(
            workers, "collect_migration_plan", return_value=self._stub_plan()
        ), mock.patch.object(workers, "run_migration",
                             return_value=_FakeReport()):
            worker._run()

        worker._install_vanilla.assert_not_called()


class LoaderUnbindTests(unittest.TestCase):
    def test_bind_empty_loader_removes_binding(self):
        from darkitten.config import Config

        cfg = Config()
        cfg.version_loaders["1.21.4"] = "fabric-loader-0.16.9-1.21.4"
        cfg.bind_loader("1.21.4", "")
        self.assertEqual(cfg.version_loaders, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
