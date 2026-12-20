"""下载线路镜像（mirrors）与多线路下载的单元测试，全部离线运行。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import downloader, mirrors  # noqa: E402

PAGES_URL = "https://lfelkeea.github.io/darkitten-launcher/downloads/DKL-1.27.6-update.zip"
RELEASE_URL = (
    "https://github.com/LFELKEEA/darkitten-launcher/releases/"
    "download/pet-v1.4.7/LFELKEEA-1.4.7.zip"
)


class MirrorCandidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "mirror_routes.json"
        patcher = mock.patch.object(mirrors, "STATE_PATH", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        mirrors._state_cache = None
        self.addCleanup(setattr, mirrors, "_state_cache", None)

    def test_pages_url_gets_jsdelivr(self) -> None:
        routes = mirrors.candidates(PAGES_URL)
        self.assertEqual(routes[0], PAGES_URL)
        self.assertIn(
            "https://cdn.jsdelivr.net/gh/LFELKEEA/darkitten-launcher@gh-pages/"
            "downloads/DKL-1.27.6-update.zip",
            routes,
        )

    def test_manifest_keeps_direct_first(self) -> None:
        url = "https://lfelkeea.github.io/darkitten-launcher/update.json"
        routes = mirrors.candidates(url)
        self.assertEqual(len(routes), 2)
        self.assertEqual(routes[0], url)
        self.assertTrue(routes[1].startswith("https://cdn.jsdelivr.net/"))

    def test_release_url_gets_mirrors_first_when_preferred(self) -> None:
        routes = mirrors.candidates(RELEASE_URL, prefer_mirror=True)
        self.assertEqual(len(routes), 1 + len(mirrors.GH_MIRRORS))
        self.assertNotEqual(routes[0], RELEASE_URL)
        self.assertTrue(routes[0].startswith("https://gh-proxy.com/"))
        self.assertEqual(routes[-1], RELEASE_URL)

    def test_release_url_direct_first_by_default(self) -> None:
        routes = mirrors.candidates(RELEASE_URL)
        self.assertEqual(routes[0], RELEASE_URL)

    def test_unmapped_url_returns_itself(self) -> None:
        url = "https://cdn.modrinth.com/data/a/b.jar"
        self.assertEqual(mirrors.candidates(url), [url])

    def test_empty_url(self) -> None:
        self.assertEqual(mirrors.candidates(""), [])

    def test_measured_route_wins(self) -> None:
        mirrors.note_result(
            "https://ghfast.top/" + RELEASE_URL, True, 4 * 1024 * 1024, 1.0
        )
        routes = mirrors.candidates(RELEASE_URL)
        self.assertTrue(routes[0].startswith("https://ghfast.top/"))

    def test_prefer_mirror_keeps_fast_direct_first(self) -> None:
        # 直连实测 4 MB/s，镜像只有 0.25 MB/s：不应为了“优先镜像”把直连降级。
        mirrors.note_result(RELEASE_URL, True, 4 * 1024 * 1024, 1.0)
        mirrors.note_result(
            "https://ghfast.top/" + RELEASE_URL, True, 512 * 1024, 2.0
        )
        routes = mirrors.candidates(RELEASE_URL, prefer_mirror=True)
        self.assertEqual(routes[0], RELEASE_URL)

    def test_prefer_mirror_switches_when_direct_is_slow(self) -> None:
        # 直连实测只有 0.125 MB/s，镜像 4 MB/s：镜像应排到前面。
        mirrors.note_result(RELEASE_URL, True, 512 * 1024, 4.0)
        mirrors.note_result(
            "https://ghfast.top/" + RELEASE_URL, True, 4 * 1024 * 1024, 1.0
        )
        routes = mirrors.candidates(RELEASE_URL, prefer_mirror=True)
        self.assertTrue(routes[0].startswith("https://ghfast.top/"))

    def test_two_failures_block_route(self) -> None:
        mirror_url = "https://ghfast.top/" + RELEASE_URL
        mirrors.note_result(mirror_url, False)
        mirrors.note_result(mirror_url, False)
        routes = mirrors.candidates(RELEASE_URL, prefer_mirror=True)
        self.assertEqual(routes[-1], mirror_url)

    def test_route_labels(self) -> None:
        self.assertEqual(mirrors.route_label(RELEASE_URL), "原线路")
        self.assertEqual(
            mirrors.route_label(
                "https://cdn.jsdelivr.net/gh/LFELKEEA/darkitten-launcher@gh-pages/x"
            ),
            "jsDelivr",
        )
        self.assertEqual(
            mirrors.route_label("https://ghfast.top/" + RELEASE_URL),
            "ghfast.top",
        )


class DownloadWithMirrorsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "mirror_routes.json"
        patcher = mock.patch.object(mirrors, "STATE_PATH", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        mirrors._state_cache = None
        self.addCleanup(setattr, mirrors, "_state_cache", None)
        self.dest = Path(self.tmp.name) / "out.bin"

    def test_failover_to_next_route(self) -> None:
        calls: list[str] = []

        def fake_download(url, dest, **kwargs):
            calls.append(url)
            if "gh-proxy" in url:
                raise downloader.TransferError("镜像挂了")
            Path(dest).write_bytes(b"payload")
            return 7

        with mock.patch.object(downloader, "download_to_file", fake_download):
            written = downloader.download_with_mirrors(RELEASE_URL, self.dest)

        self.assertEqual(written, 7)
        self.assertTrue(calls[0].startswith("https://gh-proxy.com/"))
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(self.dest.is_file())

    def test_verify_failure_tries_next_route(self) -> None:
        calls: list[str] = []

        def fake_download(url, dest, **kwargs):
            calls.append(url)
            Path(dest).write_bytes(b"wrong" if len(calls) == 1 else b"right")
            return len(calls)

        with mock.patch.object(downloader, "download_to_file", fake_download):
            written = downloader.download_with_mirrors(
                RELEASE_URL,
                self.dest,
                verify=lambda path: path.read_bytes() == b"right",
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(written, 2)
        self.assertEqual(self.dest.read_bytes(), b"right")

    def test_all_routes_fail(self) -> None:
        with mock.patch.object(
            downloader,
            "download_to_file",
            side_effect=downloader.TransferError("down"),
        ):
            with self.assertRaises(downloader.TransferError):
                downloader.download_with_mirrors(RELEASE_URL, self.dest)

    def test_cancel_propagates(self) -> None:
        import threading

        cancel = threading.Event()

        def fake_download(url, dest, **kwargs):
            raise downloader.DownloadCancelled()

        with mock.patch.object(downloader, "download_to_file", fake_download):
            with self.assertRaises(downloader.DownloadCancelled):
                downloader.download_with_mirrors(
                    RELEASE_URL, self.dest, cancel_event=cancel
                )


if __name__ == "__main__":
    unittest.main()
