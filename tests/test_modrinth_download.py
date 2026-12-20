"""Modrinth 文件下载：已有文件校验、连接数策略与单流重试。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import modrinth  # noqa: E402
from darkitten.downloader import DownloadCancelled, TransferError  # noqa: E402

PAYLOAD = b"fake-mod-jar-payload" * 64
SHA1 = hashlib.sha1(PAYLOAD).hexdigest()
FILENAME = "example-mod-1.0.jar"


def _version(sha1: str = SHA1, size: int | None = None) -> dict:
    return {
        "id": "version-1",
        "files": [
            {
                "primary": True,
                "url": (
                    "https://cdn.modrinth.com/data/AABBCC/versions/version-1/"
                    "example-mod-1.0.jar"
                ),
                "filename": FILENAME,
                "size": len(PAYLOAD) if size is None else size,
                "hashes": {"sha1": sha1},
            }
        ],
    }


class DownloadCandidatesTests(unittest.TestCase):
    def test_official_url_expands_to_mirrors(self) -> None:
        url = "https://cdn.modrinth.com/data/AABBCC/versions/1/file.jar?v=1"
        self.assertEqual(
            modrinth.download_candidates(url),
            [
                url,
                "https://mod.mcimirror.top/data/AABBCC/versions/1/file.jar?v=1",
                "https://cdn-raw.modrinth.com/data/AABBCC/versions/1/file.jar?v=1",
            ],
        )

    def test_other_hosts_are_untouched(self) -> None:
        url = "https://example.com/a.jar"
        self.assertEqual(modrinth.download_candidates(url), [url])

    def test_empty_url(self) -> None:
        self.assertEqual(modrinth.download_candidates(""), [])


class ModConnectionsTests(unittest.TestCase):
    def test_small_mods_use_single_stream(self) -> None:
        self.assertEqual(modrinth._mod_connections(2 * 1024 * 1024, 64), 1)
        self.assertEqual(modrinth._mod_connections(0, 64), 1)

    def test_connections_grow_with_file_size(self) -> None:
        self.assertEqual(modrinth._mod_connections(8 * 1024 * 1024, 64), 2)
        self.assertEqual(modrinth._mod_connections(32 * 1024 * 1024, 64), 4)
        self.assertEqual(modrinth._mod_connections(128 * 1024 * 1024, 64), 8)

    def test_user_thread_setting_is_respected(self) -> None:
        self.assertEqual(modrinth._mod_connections(8 * 1024 * 1024, 1), 1)
        self.assertEqual(modrinth._mod_connections(32 * 1024 * 1024, 3), 3)


class DownloadModFileTests(unittest.TestCase):
    def setUp(self) -> None:
        modrinth.reset_route_state()
        self.addCleanup(modrinth.reset_route_state)
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.mods_dir = Path(self._temp.name) / "mods"
        self.dest = self.mods_dir / FILENAME

    def test_valid_existing_file_is_reused(self) -> None:
        self.mods_dir.mkdir(parents=True)
        self.dest.write_bytes(PAYLOAD)
        with mock.patch.object(modrinth, "download_to_file") as download:
            path = modrinth.download_mod_file(_version(), self.mods_dir)
        self.assertEqual(path, self.dest)
        download.assert_not_called()

    def test_corrupt_existing_file_is_redownloaded(self) -> None:
        self.mods_dir.mkdir(parents=True)
        # 大小一致但内容损坏：旧实现会直接信任，导致游戏里加载失败。
        self.dest.write_bytes(b"\0" * len(PAYLOAD))

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ) as download:
            path = modrinth.download_mod_file(_version(), self.mods_dir)
        self.assertEqual(path, self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        download.assert_called_once()

    def test_size_mismatch_is_redownloaded(self) -> None:
        self.mods_dir.mkdir(parents=True)
        self.dest.write_bytes(b"short")

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ):
            modrinth.download_mod_file(_version(), self.mods_dir)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)

    def test_definitive_failure_switches_to_mirror_single_stream(self) -> None:
        calls: list[dict] = []

        def fake_download(url, dest, **kwargs):
            calls.append({"url": url, **kwargs})
            if "cdn.modrinth.com" in url:
                # 403 是确定性错误，原路重试没有意义。
                raise TransferError("HTTP Error 403: Forbidden")
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ):
            path = modrinth.download_mod_file(
                _version(size=32 * 1024 * 1024), self.mods_dir
            )
        self.assertEqual(path, self.dest)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["connections"], 4)
        # 官方失败后换镜像线路，镜像强制单流，绕开被 CDN 限速的多连接分段。
        self.assertIn("mod.mcimirror.top", calls[1]["url"])
        self.assertEqual(calls[1]["connections"], 1)
        # 每条线路只尝试一次，避免同一条死线路反复重试拖长时间。
        self.assertEqual(calls[0]["attempts"], 1)
        self.assertEqual(calls[1]["attempts"], 1)

    def test_official_transient_failure_retries_same_url_once(self) -> None:
        calls: list[dict] = []

        def fake_download(url, dest, **kwargs):
            calls.append({"url": url, **kwargs})
            if len(calls) == 1:
                raise TransferError("连接被重置")
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "_TRANSIENT_RETRY_DELAY", 0
        ), mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ):
            path = modrinth.download_mod_file(
                _version(size=32 * 1024 * 1024), self.mods_dir
            )
        self.assertEqual(path, self.dest)
        self.assertEqual(len(calls), 2)
        # 官方的瞬时错误先原路重试一次，不急着换镜像。
        self.assertEqual(calls[0]["url"], calls[1]["url"])
        self.assertIn("cdn.modrinth.com", calls[1]["url"])
        self.assertEqual(calls[1]["connections"], 4)

    def test_all_routes_failure_reports_hosts(self) -> None:
        def fail_download(url, dest, **kwargs):
            raise TransferError("连接超时")

        with mock.patch.object(
            modrinth, "_TRANSIENT_RETRY_DELAY", 0
        ), mock.patch.object(
            modrinth, "download_to_file", side_effect=fail_download
        ) as download:
            with self.assertRaises(modrinth.ModrinthError) as ctx:
                modrinth.download_mod_file(_version(), self.mods_dir)
        # 两个官方 CDN 各原路重试一次，镜像只试一次。
        self.assertEqual(download.call_count, 5)
        message = str(ctx.exception)
        self.assertIn("cdn.modrinth.com", message)
        self.assertIn("mod.mcimirror.top", message)
        self.assertIn("cdn-raw.modrinth.com", message)

    def test_cancel_is_not_retried(self) -> None:
        with mock.patch.object(
            modrinth,
            "download_to_file",
            side_effect=DownloadCancelled(),
        ) as download:
            with self.assertRaises(DownloadCancelled):
                modrinth.download_mod_file(_version(), self.mods_dir)
        download.assert_called_once()

    def test_repeated_official_failures_switch_to_mirror_first(self) -> None:
        calls: list[str] = []

        def fake_download(url, dest, **kwargs):
            calls.append(url)
            if "cdn.modrinth.com" in url:
                raise TransferError("连接被重置")
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "_TRANSIENT_RETRY_DELAY", 0
        ), mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ):
            for _ in range(2):
                modrinth.download_mod_file(_version(), self.mods_dir)
                self.dest.unlink()
            calls.clear()
            modrinth.download_mod_file(_version(), self.mods_dir)

        self.assertTrue(calls)
        # 官方连续失败两次后，本会话后续文件直接先走镜像。
        self.assertIn("mod.mcimirror.top", calls[0])
        self.assertNotIn("cdn.modrinth.com", calls[0])

    def test_reuses_matching_local_copy(self) -> None:
        source_dir = Path(self._temp.name) / "other-instance" / "mods"
        source_dir.mkdir(parents=True)
        (source_dir / FILENAME).write_bytes(PAYLOAD)
        messages: list[str] = []
        with mock.patch.object(modrinth, "download_to_file") as download:
            path = modrinth.download_mod_file(
                _version(),
                self.mods_dir,
                progress_cb=lambda _p, m: messages.append(m),
                search_dirs=[source_dir],
            )
        self.assertEqual(path, self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        download.assert_not_called()
        self.assertTrue(any("复用" in item for item in messages))

    def test_reuse_rejects_wrong_hash(self) -> None:
        source_dir = Path(self._temp.name) / "other-instance" / "mods"
        source_dir.mkdir(parents=True)
        (source_dir / FILENAME).write_bytes(b"\0" * len(PAYLOAD))

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ) as download:
            modrinth.download_mod_file(
                _version(), self.mods_dir, search_dirs=[source_dir]
            )
        download.assert_called_once()
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)


class MetadataCacheTests(unittest.TestCase):
    """元数据短缓存：重复查询不再逐个项目等网络往返。"""

    def setUp(self) -> None:
        modrinth.clear_cache()
        self.addCleanup(modrinth.clear_cache)

    @staticmethod
    def _response(payload: bytes):
        class _FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def read(self):
                return payload

        return _FakeResponse()

    def test_repeated_queries_hit_cache_and_return_fresh_objects(self) -> None:
        url = "https://api.modrinth.com/v2/project/ferritecore"
        payload = b'{"id": "AABBCC", "slug": "ferritecore"}'
        with mock.patch.object(
            modrinth,
            "_http_open",
            side_effect=lambda *_a, **_k: self._response(payload),
        ) as opener:
            first = modrinth._get_json(url)
            second = modrinth._get_json(url)

        self.assertEqual(opener.call_count, 1)
        self.assertEqual(first, second)
        self.assertIsNot(first, second)
        first["slug"] = "changed"
        self.assertEqual(modrinth._get_json(url)["slug"], "ferritecore")

    def test_clear_cache_forces_refetch(self) -> None:
        url = "https://api.modrinth.com/v2/project/ferritecore"
        payload = b'{"id": "AABBCC"}'
        with mock.patch.object(
            modrinth,
            "_http_open",
            side_effect=lambda *_a, **_k: self._response(payload),
        ) as opener:
            modrinth._get_json(url)
            modrinth.clear_cache()
            modrinth._get_json(url)
        self.assertEqual(opener.call_count, 2)


class InstallVersionTests(unittest.TestCase):
    def test_passes_threads_and_search_dirs(self) -> None:
        from darkitten import mod_install

        with mock.patch.object(
            mod_install.modrinth,
            "download_mod_file",
            return_value=Path("x.jar"),
        ) as download:
            mod_install.install_version(
                {"id": "version-1"},
                Path("mods"),
                threads=4,
                search_dirs=[Path("other-mods")],
            )
        download.assert_called_once()
        kwargs = download.call_args.kwargs
        self.assertEqual(kwargs["threads"], 4)
        self.assertEqual(kwargs["search_dirs"], [Path("other-mods")])


if __name__ == "__main__":
    unittest.main()
