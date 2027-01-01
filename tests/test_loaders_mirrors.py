from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import installer, loaders  # noqa: E402
from darkitten.downloader import DownloadCancelled  # noqa: E402


class InstallerUrlTests(unittest.TestCase):
    def test_forge_installer_official_first(self):
        urls, name = loaders._installer_urls("forge", "1.20.1", "47.3.0")
        self.assertEqual(name, "forge-1.20.1-47.3.0-installer.jar")
        self.assertTrue(urls[0].startswith("https://maven.minecraftforge.net/"))
        self.assertIn("maven.creeperhost.net", urls[1])
        self.assertIn("bmclapi", urls[-1])

    def test_forge_installer_accepts_prefixed_version(self):
        urls, name = loaders._installer_urls("forge", "1.20.1", "1.20.1-47.3.0")
        self.assertEqual(name, "forge-1.20.1-47.3.0-installer.jar")
        self.assertNotIn("1.20.1-1.20.1", urls[0])

    def test_neoforge_installer_official_first(self):
        urls, name = loaders._installer_urls("neoforge", "1.21.1", "21.1.80")
        self.assertEqual(name, "neoforge-21.1.80-installer.jar")
        self.assertTrue(urls[0].startswith("https://maven.neoforged.net/"))
        self.assertFalse(
            any(url.startswith("https://maven.minecraftforge.net/") for url in urls)
        )
        self.assertIn("bmclapi", urls[-1])

    def test_neoforge_legacy_1201_names(self):
        urls, name = loaders._installer_urls("neoforge", "1.20.1", "1.20.1-47.1.106")
        self.assertEqual(name, "forge-1.20.1-47.1.106-installer.jar")
        self.assertIn("net/neoforged/forge/1.20.1-47.1.106/", urls[0])


class LibraryUrlTests(unittest.TestCase):
    def test_forge_artifact_skips_central(self):
        path = (
            "net/minecraftforge/forge/1.20.1-47.3.0/"
            "forge-1.20.1-47.3.0-universal.jar"
        )
        urls = loaders._library_urls(
            path, loaders.BMCL_MAVEN + path, "official"
        )
        self.assertTrue(urls[0].startswith("https://maven.minecraftforge.net/"))
        self.assertFalse(any("repo1.maven.org" in url for url in urls))
        self.assertTrue(urls[-1].startswith(loaders.BMCL_MAVEN))

    def test_neoforge_artifact_uses_neoforged_maven(self):
        path = "net/neoforged/neoforge/21.1.80/neoforge-21.1.80-universal.jar"
        urls = loaders._library_urls(path, loaders.BMCL_MAVEN + path, "official")
        self.assertTrue(urls[0].startswith("https://maven.neoforged.net/"))
        self.assertFalse(any("repo1.maven.org" in url for url in urls))

    def test_central_namespace_keeps_central(self):
        path = "org/ow2/asm/asm/9.5/asm-9.5.jar"
        urls = loaders._library_urls(path, loaders.BMCL_MAVEN + path, "official")
        self.assertIn(loaders.CENTRAL_MAVEN + path, urls)
        self.assertTrue(urls[-1].startswith(loaders.BMCL_MAVEN))

    def test_patched_unknown_third_party_uses_creeper_then_bmcl(self):
        path = "de/oceanlabs/mixin/0.8.5/mixin-0.8.5.jar"
        urls = loaders._library_urls(path, loaders.BMCL_MAVEN + path, "official")
        self.assertTrue(urls[0].startswith(loaders.CREEPER_MAVEN))
        self.assertTrue(urls[-1].startswith(loaders.BMCL_MAVEN))

    def test_mojang_library_keeps_official(self):
        path = "com/mojang/brigadier/1.0.18/brigadier-1.0.18.jar"
        url = "https://libraries.minecraft.net/" + path
        with patch.object(installer, "is_source_usable", return_value=True):
            urls = loaders._library_urls(path, url, "official")
        self.assertEqual(urls[0], url)
        self.assertIn("bmclapi", urls[1])


class DownloadFallbackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dest = Path(self._tmp.name) / "lib.jar"

    def test_multi_source_first_passes_all_candidates(self):
        calls: list[tuple[str, dict]] = []
        progress: list[tuple[int, int]] = []

        def fake(url, dest, **kwargs):
            calls.append((url, kwargs))
            Path(dest).write_bytes(b"ok")
            return 2

        with patch.object(loaders, "download_to_file", side_effect=fake):
            changed = loaders._download(
                ["https://a.example/x.jar", "https://b.example/x.jar"],
                self.dest,
                progress_cb=lambda done, total: progress.append((done, total)),
            )
        self.assertTrue(changed)
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, "https://a.example/x.jar")
        self.assertEqual(
            kwargs["urls"],
            ["https://a.example/x.jar", "https://b.example/x.jar"],
        )
        self.assertIsNotNone(kwargs["progress_cb"])
        self.assertEqual(self.dest.read_bytes(), b"ok")

    def test_falls_back_to_single_lines_when_multi_source_fails(self):
        calls: list[tuple[str, dict]] = []

        def fake(url, dest, **kwargs):
            calls.append((url, kwargs))
            if len(calls) == 1:
                raise OSError("multi source failed")
            if len(calls) == 2:
                raise OSError("connection reset")
            Path(dest).write_bytes(b"ok")
            return 2

        with patch.object(loaders, "download_to_file", side_effect=fake):
            changed = loaders._download(
                ["https://a.example/x.jar", "https://b.example/x.jar"],
                self.dest,
            )
        self.assertTrue(changed)
        self.assertEqual(
            [url for url, _kwargs in calls],
            [
                "https://a.example/x.jar",
                "https://a.example/x.jar",
                "https://b.example/x.jar",
            ],
        )
        # 前面的线路确认滴流就换线，最后一条耐心跑完。
        self.assertTrue(calls[1][1].get("switch_on_slow"))
        self.assertFalse(calls[1][1].get("patient"))
        self.assertFalse(calls[2][1].get("switch_on_slow"))
        self.assertTrue(calls[2][1].get("patient"))
        self.assertEqual(self.dest.read_bytes(), b"ok")

    def test_cancel_translates_to_install_cancelled(self):
        def fake(url, dest, **kwargs):
            raise DownloadCancelled()

        with patch.object(loaders, "download_to_file", side_effect=fake):
            with self.assertRaises(loaders.InstallCancelled):
                loaders._download(
                    ["https://a.example/x.jar"], self.dest
                )

    def test_existing_valid_file_is_not_downloaded(self):
        self.dest.write_bytes(b"done")
        with patch.object(
            loaders, "download_to_file", side_effect=AssertionError("不应下载")
        ):
            changed = loaders._download([], self.dest, size=4)
        self.assertFalse(changed)


class ForgeInstallProgressTests(unittest.TestCase):
    def test_installer_download_reports_bytes_between_2_and_12(self):
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp) / "game"
            game_dir.mkdir()
            cache = Path(tmp) / "cache"
            cache.mkdir()
            events: list[tuple[int, str]] = []

            def fake_download(urls, dest, **kwargs):
                callback = kwargs["progress_cb"]
                callback(512 * 1024, 2 * 1024 * 1024)
                callback(2 * 1024 * 1024, 2 * 1024 * 1024)
                Path(dest).write_bytes(b"jar")
                return True

            with patch.object(loaders, "INSTALLER_CACHE", cache), patch.object(
                loaders, "_download", side_effect=fake_download
            ), patch.object(loaders, "_patch_installer"), patch.object(
                loaders, "_preseed_libraries"
            ), patch.object(loaders, "_run_installer"), patch.object(
                loaders, "_find_loader_version", return_value="forge-1.20.1-id"
            ), patch.object(loaders, "Installer") as installer_cls:
                installer_cls.return_value.install.return_value = None
                version_id = loaders._install_forge_family(
                    game_dir,
                    "1.20.1",
                    "47.4.10",
                    "forge",
                    java_path="java",
                    source="official",
                    progress_cb=lambda p, m: events.append((p, m)),
                    log_cb=lambda m: None,
                    cancel_event=None,
                    process_cb=None,
                )

        self.assertEqual(version_id, "forge-1.20.1-id")
        self.assertEqual(events[0][0], 2)
        self.assertIn("下载 Forge 安装器", events[0][1])
        download_events = [item for item in events if 2 < item[0] <= 12]
        self.assertTrue(download_events)
        self.assertTrue(
            any("MB" in message for _percent, message in download_events)
        )
        self.assertEqual(download_events[-1][0], 12)
        self.assertIn("已就绪", download_events[-1][1])

    def test_rate_and_size_formatting(self):
        self.assertEqual(loaders._format_bytes(512 * 1024), "512 KB")
        self.assertEqual(loaders._format_bytes(3 * 1024 * 1024), "3.0 MB")
        self.assertEqual(loaders._format_rate(80 * 1024), "80 KB/s")
        self.assertEqual(
            loaders._format_rate(2.5 * 1024 * 1024), "2.5 MB/s"
        )


if __name__ == "__main__":
    unittest.main()
