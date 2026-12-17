"""整合包导入时自动选 Java、复用已装加载器的离线测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.java import (  # noqa: E402
    JavaInfo,
    ensure_java,
    required_java_major,
)
from darkitten.loaders import (  # noqa: E402
    _expected_loader_versions,
    _loader_version_ready,
    install_loader,
)


class RequiredJavaMajorTests(unittest.TestCase):
    def test_modern_versions(self) -> None:
        self.assertEqual(required_java_major("1.21.1"), 21)
        self.assertEqual(required_java_major("1.21.11"), 21)
        self.assertEqual(required_java_major("1.20.5"), 21)
        self.assertEqual(required_java_major("1.20.6"), 21)
        self.assertEqual(required_java_major("26.1"), 25)

    def test_legacy_versions(self) -> None:
        self.assertEqual(required_java_major("1.20.1"), 17)
        self.assertEqual(required_java_major("1.19.4"), 17)
        self.assertEqual(required_java_major("1.17.1"), 16)
        self.assertEqual(required_java_major("1.12.2"), 8)
        self.assertEqual(required_java_major("1.7.10"), 8)

    def test_unknown_version_defaults_to_21(self) -> None:
        self.assertEqual(required_java_major(""), 21)


class EnsureJavaTests(unittest.TestCase):
    def test_picks_installed_java(self) -> None:
        installs = [
            JavaInfo(path="C:/Java/jdk8/bin/java.exe", major=8),
            JavaInfo(path="C:/Java/jdk21/bin/java.exe", major=21),
        ]
        chosen = ensure_java(21, installs=installs, allow_download=False)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.major, 21)

    def test_skips_too_old_preferred(self) -> None:
        installs = [
            JavaInfo(path="C:/Java/jdk8/bin/java.exe", major=8),
            JavaInfo(path="C:/Java/jdk21/bin/java.exe", major=21),
        ]
        chosen = ensure_java(
            21,
            preferred="C:/Java/jdk8/bin/java.exe",
            installs=installs,
            allow_download=False,
        )
        self.assertIsNotNone(chosen)
        self.assertTrue(chosen.path.endswith("jdk21/bin/java.exe"))

    def test_returns_none_without_suitable_java(self) -> None:
        installs = [JavaInfo(path="C:/Java/jdk8/bin/java.exe", major=8)]
        self.assertIsNone(
            ensure_java(21, installs=installs, allow_download=False)
        )

    def test_download_failure_returns_none(self) -> None:
        installs = [JavaInfo(path="C:/Java/jdk8/bin/java.exe", major=8)]
        with mock.patch(
            "darkitten.java_runtime.ensure_java_runtime",
            side_effect=RuntimeError("no network"),
        ):
            self.assertIsNone(ensure_java(21, installs=installs))


class LoaderVersionNameTests(unittest.TestCase):
    def test_neoforge_names(self) -> None:
        names = _expected_loader_versions("1.21.1", "neoforge", "21.1.257")
        self.assertIn("neoforge-21.1.257", names)
        self.assertIn("1.21.1-neoforge-21.1.257", names)
        self.assertIn("1.21.1-forge-21.1.257", names)
        self.assertEqual(len(names), len(set(names)))

    def test_forge_names(self) -> None:
        names = _expected_loader_versions("1.20.1", "forge", "47.2.0")
        self.assertEqual(names, ["1.20.1-forge-47.2.0"])
        prefixed = _expected_loader_versions("1.20.1", "forge", "1.20.1-47.2.0")
        self.assertIn("1.20.1-forge-47.2.0", prefixed)


class LoaderReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.game_dir = self.root / "minecraft"
        self.game_dir.mkdir()

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _write_version(self, version_id: str, data: dict) -> Path:
        folder = self.game_dir / "versions" / version_id
        folder.mkdir(parents=True)
        path = folder / f"{version_id}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_ready_detection(self) -> None:
        self._write_version("neoforge-21.1.257", {"libraries": [{"name": "x"}]})
        self.assertTrue(
            _loader_version_ready(self.game_dir, "neoforge-21.1.257")
        )
        self._write_version("thin-wrapper", {"id": "thin-wrapper"})
        self.assertFalse(_loader_version_ready(self.game_dir, "thin-wrapper"))
        self.assertFalse(_loader_version_ready(self.game_dir, "missing"))

    def test_install_loader_reuses_installed_neoforge(self) -> None:
        self._write_version(
            "neoforge-21.1.257",
            {
                "id": "neoforge-21.1.257",
                "mainClass": "cpw.mods.bootstraplauncher.BootstrapLauncher",
                "libraries": [{"name": "net.neoforged:test:1"}],
            },
        )
        with mock.patch(
            "darkitten.loaders._install_forge_family",
            side_effect=AssertionError("已安装的加载器不应重新安装"),
        ):
            version_id = install_loader(
                self.game_dir, "1.21.1", "neoforge", "21.1.257"
            )
        self.assertEqual(version_id, "neoforge-21.1.257")

    def test_install_loader_auto_picks_java(self) -> None:
        captured: dict[str, str] = {}

        def fake_install(game_dir, mc_version, loader_version, kind, **kwargs):
            captured["java_path"] = kwargs.get("java_path", "")
            return "neoforge-21.1.257"

        chosen = JavaInfo(path="C:/Java/jdk21/bin/java.exe", major=21)
        with mock.patch(
            "darkitten.loaders._install_forge_family", side_effect=fake_install
        ), mock.patch(
            "darkitten.loaders.ensure_java", return_value=chosen
        ) as ensure:
            version_id = install_loader(
                self.game_dir, "1.21.1", "neoforge", "21.1.257"
            )
        self.assertEqual(version_id, "neoforge-21.1.257")
        self.assertEqual(captured["java_path"], chosen.path)
        self.assertEqual(ensure.call_args.args[0], 21)

    def test_install_loader_reports_missing_java(self) -> None:
        from darkitten.loaders import LoaderError

        with mock.patch(
            "darkitten.loaders.ensure_java", return_value=None
        ), mock.patch(
            "darkitten.loaders._install_forge_family",
            side_effect=AssertionError("没有 Java 时不应启动安装器"),
        ):
            with self.assertRaises(LoaderError):
                install_loader(
                    self.game_dir, "1.21.1", "neoforge", "21.1.257"
                )


if __name__ == "__main__":
    unittest.main()
