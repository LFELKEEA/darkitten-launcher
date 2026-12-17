"""伴侣模组安装逻辑的单元测试（不联网）。"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import companion  # noqa: E402
from darkitten.config import Config  # noqa: E402


def _write_jar(path: Path, mod_id: str, version: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"id": mod_id, "version": version}).encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fabric.mod.json", payload)


def _version(number: str, filename: str, dependencies: list[str] | None = None) -> dict:
    return {
        "id": f"ver-{number}",
        "version_number": number,
        "loaders": ["fabric"],
        "game_versions": ["1.21.11"],
        "files": [
            {
                "primary": True,
                "url": f"https://cdn.example/{filename}",
                "filename": filename,
                "size": 10,
                "hashes": {"sha1": "0" * 40},
            }
        ],
        "dependencies": [
            {"project_id": project_id, "dependency_type": "required"}
            for project_id in (dependencies or [])
        ],
    }


GECKOLIB_ID = "geckolib-project"
FABRIC_ID = "fabric-api-project"
SKIN_ID = "skin-layers-project"


class CompanionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.game_dir = self.root / "minecraft"
        self._write_version_profiles()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _write_version_profiles(self) -> None:
        versions = self.game_dir / "versions"
        base = versions / "1.21.11"
        base.mkdir(parents=True)
        (base / "1.21.11.json").write_text(
            json.dumps(
                {
                    "id": "1.21.11",
                    "type": "release",
                    "mainClass": "net.minecraft.client.main.Main",
                    "releaseTime": "2026-12-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        profile = versions / "fabric-loader-0.16.9-1.21.11"
        profile.mkdir()
        (profile / "fabric-loader-0.16.9-1.21.11.json").write_text(
            json.dumps(
                {
                    "id": "fabric-loader-0.16.9-1.21.11",
                    "inheritsFrom": "1.21.11",
                    "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
                }
            ),
            encoding="utf-8",
        )
        instance = versions / "MyFabric"
        instance.mkdir()
        (instance / "MyFabric.json").write_text(
            json.dumps(
                {
                    "id": "MyFabric",
                    "inheritsFrom": "fabric-loader-0.16.9-1.21.11",
                }
            ),
            encoding="utf-8",
        )

    def _config(self) -> Config:
        config = Config(game_dir=str(self.game_dir))
        config.version_isolation = True
        return config

    def _release(self, version: str = "0.1.0", sha256: str = "") -> companion.CompanionRelease:
        return companion.CompanionRelease(
            version=version,
            download_url=f"https://lfelkeea.github.io/darkitten-launcher/downloads/companion/lfelkeea-core-addon-1.21.11-{version}.jar",
            sha1="",
            sha256=sha256,
            size=0,
        )


class ReleaseManifestTests(unittest.TestCase):
    def test_manifest_url_relative_to_update_json(self) -> None:
        self.assertEqual(
            companion.manifest_url(
                "https://lfelkeea.github.io/darkitten-launcher/update.json"
            ),
            "https://lfelkeea.github.io/darkitten-launcher/companion_release.json",
        )
        self.assertEqual(
            companion.manifest_url("https://lfelkeea.github.io/darkitten-launcher/"),
            "https://lfelkeea.github.io/darkitten-launcher/companion_release.json",
        )

    def test_parse_relative_download_url(self) -> None:
        release = companion.parse_companion_release(
            {
                "version": "v0.1.0",
                "download_url": "downloads/companion/addon.jar",
                "sha256": "ABC",
                "size": "123",
                "notes": ["第一条", "- 第二条"],
            },
            "https://lfelkeea.github.io/darkitten-launcher/companion_release.json",
        )
        assert release is not None
        self.assertEqual(release.version, "0.1.0")
        self.assertEqual(
            release.download_url,
            "https://lfelkeea.github.io/darkitten-launcher/downloads/companion/addon.jar",
        )
        self.assertEqual(release.sha256, "abc")
        self.assertEqual(release.size, 123)
        self.assertEqual(release.notes, ["第一条", "第二条"])

    def test_parse_missing_version_returns_none(self) -> None:
        self.assertIsNone(companion.parse_companion_release({}))


class TargetAndScanTests(CompanionTestCase):
    def test_list_targets_includes_fabric_instances(self) -> None:
        targets = companion.list_targets(self._config())
        # 加载器本体也是可用的目标，但玩家实例排在前面。
        self.assertEqual(
            [item.id for item in targets],
            ["MyFabric", "fabric-loader-0.16.9-1.21.11"],
        )
        self.assertEqual(targets[0].base_id, "1.21.11")
        self.assertEqual(
            targets[0].mods_dir,
            self.game_dir / "versions" / "MyFabric" / "mods",
        )

    def test_list_targets_includes_bound_vanilla_instance(self) -> None:
        """原版实例绑定加载器后，版本 JSON 里没有加载器，也要算目标。"""
        config = self._config()
        config.bind_loader("1.21.11", "fabric-loader-0.16.9-1.21.11")
        targets = companion.list_targets(config)
        self.assertEqual(
            [item.id for item in targets],
            ["1.21.11", "MyFabric", "fabric-loader-0.16.9-1.21.11"],
        )
        self.assertEqual(targets[0].base_id, "1.21.11")
        self.assertEqual(
            targets[0].mods_dir,
            self.game_dir / "versions" / "1.21.11" / "mods",
        )

    def test_scan_mods_reads_fabric_metadata(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "core-companion-2.6.0.jar", "core_companion", "2.6.0")
        _write_jar(mods / "random.jar", "other_mod", "1.0.0")
        (mods / "broken.jar").write_bytes(b"not a zip")
        installed = companion.scan_mods(mods)
        self.assertTrue(installed.has("core-companion"))
        self.assertEqual(installed.version("core_companion"), "2.6.0")
        self.assertTrue(installed.has("other_mod"))
        self.assertFalse(installed.has("missing"))

    def test_scan_tolerates_control_chars_in_metadata(self) -> None:
        """部分模组的 fabric.mod.json 带裸控制字符，不能因此漏识别。"""
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        mods.mkdir(parents=True, exist_ok=True)
        payload = (
            b'{"id": "ctrl_mod", "version": "1.0", '
            b'"description": "bad\x01char"}'
        )
        with zipfile.ZipFile(mods / "ctrl.jar", "w") as archive:
            archive.writestr("fabric.mod.json", payload)
        installed = companion.scan_mods(mods)
        self.assertTrue(installed.has("ctrl_mod"))
        self.assertEqual(installed.version("ctrl_mod"), "1.0")

    def test_unlocked_threshold(self) -> None:
        self.assertFalse(companion.unlocked(79, False))
        self.assertTrue(companion.unlocked(80, False))
        # 开发者模式保留调试入口；未解锁时 OC 菜单不会显示下载项。
        self.assertTrue(companion.unlocked(0, True))


class BuildPlanTests(CompanionTestCase):
    def _patch_network(self) -> mock._patch:
        def fetch(project_id, loader="", game_version="", content_type="mod"):
            if project_id == companion.COMPANION_PROJECT:
                return [
                    _version(
                        "2.6.0",
                        "core-companion-2.6.0-fabric-1.21.11.jar",
                        [GECKOLIB_ID, FABRIC_ID],
                    )
                ]
            if project_id == GECKOLIB_ID:
                return [_version("5.4.6", "geckolib-5.4.6.jar")]
            if project_id == FABRIC_ID:
                return [_version("0.141.7+1.21.11", "fabric-api-0.141.7.jar")]
            return []

        projects = {
            GECKOLIB_ID: {"title": "Geckolib", "slug": "geckolib"},
            FABRIC_ID: {"title": "Fabric API", "slug": "fabric-api"},
        }
        return mock.patch.multiple(
            companion.modrinth,
            fetch_mod_versions=mock.Mock(side_effect=fetch),
            fetch_projects=mock.Mock(return_value=projects),
        )

    def test_plan_lists_all_missing_dependencies(self) -> None:
        target = companion.list_targets(self._config())[0]
        with self._patch_network():
            plan = companion.build_plan(target, self._release())
        keys = [item.key for item in plan.items]
        self.assertEqual(
            keys,
            ["core_companion", GECKOLIB_ID, FABRIC_ID, companion.ADDON_MOD_ID],
        )
        self.assertTrue(all(item.state == companion.STATE_MISSING for item in plan.items))
        self.assertEqual(len(plan.pending), 4)

    def test_plan_marks_outdated_companion_and_ready_geckolib(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "core-companion-2.5.0.jar", "core_companion", "2.5.0")
        _write_jar(mods / "geckolib-5.4.5.jar", "geckolib", "5.4.5")
        _write_jar(mods / "fabric-api.jar", "fabric-api", "0.141.7+1.21.11")
        target = companion.list_targets(self._config())[0]
        with self._patch_network():
            plan = companion.build_plan(target, self._release("0.1.0"))
        states = {item.key: item.state for item in plan.items}
        self.assertEqual(states["core_companion"], companion.STATE_OUTDATED)
        self.assertEqual(states[GECKOLIB_ID], companion.STATE_OK)
        self.assertEqual(states[FABRIC_ID], companion.STATE_OK)
        self.assertEqual(states[companion.ADDON_MOD_ID], companion.STATE_MISSING)
        self.assertEqual(len(plan.pending), 2)

    def test_plan_all_ready(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "core-companion-2.6.0.jar", "core_companion", "2.6.0")
        _write_jar(mods / "geckolib-5.4.6.jar", "geckolib", "5.4.6")
        _write_jar(mods / "fabric-api.jar", "fabric-api", "0.141.7+1.21.11")
        _write_jar(mods / "addon.jar", "lfelkeea_core_addon", "0.1.0")
        target = companion.list_targets(self._config())[0]
        with self._patch_network():
            plan = companion.build_plan(target, self._release("0.1.0"))
        self.assertEqual(plan.pending, [])
        self.assertEqual(plan.problems, [])
        self.assertEqual(companion.verify(mods, self._release("0.1.0")), [])

    def test_plan_without_release_keeps_addon_unknown(self) -> None:
        target = companion.list_targets(self._config())[0]
        with self._patch_network():
            plan = companion.build_plan(target, None)
        addon = [item for item in plan.items if item.key == companion.ADDON_MOD_ID][0]
        self.assertEqual(addon.state, companion.STATE_UNKNOWN)
        self.assertFalse(addon.actionable)

    def test_dependency_mod_ids_use_jar_ids(self) -> None:
        """Modrinth slug 与实际模组 id 不同时要按真实 id 识别。"""

        def fetch(project_id, loader="", game_version="", content_type="mod"):
            if project_id == companion.COMPANION_PROJECT:
                return [
                    _version(
                        "2.6.0",
                        "core-companion-2.6.0.jar",
                        [GECKOLIB_ID, FABRIC_ID, SKIN_ID],
                    )
                ]
            if project_id == GECKOLIB_ID:
                return [_version("5.4.6", "geckolib-5.4.6.jar")]
            if project_id == FABRIC_ID:
                return [_version("0.141.7+1.21.11", "fabric-api-0.141.7.jar")]
            if project_id == SKIN_ID:
                return [_version("1.12.0", "skinlayers3d-1.12.0.jar")]
            return []

        projects = {
            GECKOLIB_ID: {"title": "Geckolib", "slug": "geckolib"},
            FABRIC_ID: {"title": "Fabric API", "slug": "fabric-api"},
            # Modrinth 上 3D Skin Layers 的真实 slug 就是没有连字符的写法。
            SKIN_ID: {"title": "3D Skin Layers", "slug": "3dskinlayers"},
        }
        target = companion.list_targets(self._config())[0]
        with mock.patch.multiple(
            companion.modrinth,
            fetch_mod_versions=mock.Mock(side_effect=fetch),
            fetch_projects=mock.Mock(return_value=projects),
        ):
            plan = companion.build_plan(target, self._release())
        ids = {item.title: item.mod_id for item in plan.items}
        self.assertEqual(ids["Fabric API"], "fabric-api")
        self.assertEqual(ids["3D Skin Layers"], "skinlayers3d")

        # 已经装了这两个模组时应识别为就绪，而不是重复下载。
        # fabric-api 和 skinlayers3d 才是 jar 里 fabric.mod.json 的真实 id。
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "fabric-api.jar", "fabric-api", "0.141.7+1.21.11")
        _write_jar(mods / "3d-skin-layers.jar", "skinlayers3d", "1.12.0")
        with mock.patch.multiple(
            companion.modrinth,
            fetch_mod_versions=mock.Mock(side_effect=fetch),
            fetch_projects=mock.Mock(return_value=projects),
        ):
            plan = companion.build_plan(target, self._release())
        states = {item.title: item.state for item in plan.items}
        self.assertEqual(states["Fabric API"], companion.STATE_OK)
        self.assertEqual(states["3D Skin Layers"], companion.STATE_OK)

    def test_dependency_slug_with_hyphens_still_matches(self) -> None:
        """别名表按归一化 slug 查，带连字符的写法也要命中。"""
        self.assertEqual(
            companion.DEPENDENCY_MOD_IDS.get(
                companion._norm_id("3d-skin-layers")
            ),
            ("skinlayers3d", "3dskinlayers"),
        )
        self.assertEqual(
            companion.DEPENDENCY_MOD_IDS.get(companion._norm_id("3dskinlayers")),
            ("skinlayers3d", "3dskinlayers"),
        )

    def test_dependency_accepts_legacy_jar_ids(self) -> None:
        """旧版 jar 的 fabric.mod.json id 也要认，避免升级后误报缺失。"""

        def fetch(project_id, loader="", game_version="", content_type="mod"):
            if project_id == companion.COMPANION_PROJECT:
                return [
                    _version(
                        "2.6.0",
                        "core-companion-2.6.0.jar",
                        [FABRIC_ID, SKIN_ID],
                    )
                ]
            if project_id == FABRIC_ID:
                return [_version("0.141.7+1.21.11", "fabric-api-0.141.7.jar")]
            if project_id == SKIN_ID:
                return [_version("1.7.0", "3d-skin-layers-1.7.0.jar")]
            return []

        projects = {
            FABRIC_ID: {"title": "Fabric API", "slug": "fabric-api"},
            SKIN_ID: {"title": "3D Skin Layers", "slug": "3d-skin-layers"},
        }
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "fabric-api.jar", "fabric", "0.141.7+1.21.11")
        _write_jar(mods / "3d-skin-layers.jar", "3dskinlayers", "1.7.0")
        target = companion.list_targets(self._config())[0]
        with mock.patch.multiple(
            companion.modrinth,
            fetch_mod_versions=mock.Mock(side_effect=fetch),
            fetch_projects=mock.Mock(return_value=projects),
        ):
            plan = companion.build_plan(target, self._release())
        states = {item.title: item.state for item in plan.items}
        self.assertEqual(states["Fabric API"], companion.STATE_OK)
        self.assertEqual(states["3D Skin Layers"], companion.STATE_OK)


class InstallTests(CompanionTestCase):
    def _jar_bytes(self, mod_id: str, version: str) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(
                "fabric.mod.json",
                json.dumps({"id": mod_id, "version": version}),
            )
        return buffer.getvalue()

    def test_install_plan_downloads_dependencies(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        mods.mkdir(parents=True)
        downloaded: list[str] = []

        def fake_download(version, mods_dir, **kwargs):
            number = str(version.get("version_number") or "")
            downloaded.append(number)
            path = Path(mods_dir) / f"dep-{number}.jar"
            _write_jar(path, "geckolib", number)
            return path

        plan = companion.InstallPlan(
            target=companion.TargetVersion("MyFabric", "1.21.11", mods),
            release=None,
            items=[
                companion.PlanItem(
                    key=GECKOLIB_ID,
                    title="Geckolib",
                    mod_id="geckolib",
                    state=companion.STATE_MISSING,
                    version=_version("5.4.6", "geckolib-5.4.6.jar"),
                )
            ],
        )
        with mock.patch.object(
            companion.modrinth, "download_mod_file", side_effect=fake_download
        ):
            report = companion.install_plan(plan)
        self.assertEqual(report.installed, ["Geckolib"])
        self.assertEqual(downloaded, ["5.4.6"])
        self.assertTrue((mods / "dep-5.4.6.jar").is_file())

    def test_addon_installs_and_retires_previous(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        mods.mkdir(parents=True)
        old = mods / "lfelkeea-core-addon-0.0.9.jar"
        _write_jar(old, "lfelkeea_core_addon", "0.0.9")
        addon_bytes = self._jar_bytes("lfelkeea_core_addon", "0.1.0")
        digest = hashlib.sha256(addon_bytes).hexdigest()
        release = self._release("0.1.0", digest)
        release.download_url = "https://example.com/lfelkeea-core-addon-0.1.0.jar"
        recycled: list[Path] = []

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(addon_bytes)
            return len(addon_bytes)

        plan = companion.InstallPlan(
            target=companion.TargetVersion("MyFabric", "1.21.11", mods),
            release=release,
            items=[
                companion.PlanItem(
                    key=companion.ADDON_MOD_ID,
                    title="LFELKEEA Core Addon",
                    mod_id=companion.ADDON_MOD_ID,
                    state=companion.STATE_MISSING,
                    origin="addon",
                    version={"_addon_release": release},
                )
            ],
        )
        report = companion.InstallReport()
        with mock.patch.object(companion, "download_with_mirrors", side_effect=fake_download), mock.patch.object(
            companion, "recycle_path", side_effect=lambda path: recycled.append(Path(path))
        ):
            result = companion.install_plan(plan)
        self.assertEqual(result.installed, ["LFELKEEA Core Addon"])
        self.assertEqual(result.errors, [])
        new = mods / "lfelkeea-core-addon-0.1.0.jar"
        self.assertTrue(new.is_file())
        self.assertIn(old, recycled)
        installed = companion.scan_mods(mods)
        self.assertEqual(installed.version("lfelkeea_core_addon"), "0.1.0")

    def test_checksum_mismatch_removes_download(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        mods.mkdir(parents=True)
        release = self._release("0.1.0", "f" * 64)
        release.download_url = "https://example.com/addon.jar"
        addon_bytes = self._jar_bytes("lfelkeea_core_addon", "0.1.0")

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(addon_bytes)
            return len(addon_bytes)

        with mock.patch.object(companion, "download_with_mirrors", side_effect=fake_download):
            with self.assertRaises(companion.CompanionError):
                companion._install_addon(release, mods)
        self.assertFalse((mods / "addon.jar").exists())


class VerifyTests(CompanionTestCase):
    def test_verify_reports_missing_geckolib(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "core-companion-2.6.0.jar", "core_companion", "2.6.0")
        _write_jar(mods / "addon.jar", "lfelkeea_core_addon", "0.1.0")
        problems = companion.verify(mods, self._release("0.1.0"))
        self.assertIn("Geckolib 未安装", problems)

    def test_verify_reports_old_companion(self) -> None:
        mods = self.game_dir / "versions" / "MyFabric" / "mods"
        _write_jar(mods / "core-companion-2.5.0.jar", "core_companion", "2.5.0")
        _write_jar(mods / "geckolib-5.4.6.jar", "geckolib", "5.4.6")
        _write_jar(mods / "addon.jar", "lfelkeea_core_addon", "0.1.0")
        problems = companion.verify(mods, self._release("0.1.0"))
        self.assertTrue(any("Core Companion" in item for item in problems))


if __name__ == "__main__":
    unittest.main()
