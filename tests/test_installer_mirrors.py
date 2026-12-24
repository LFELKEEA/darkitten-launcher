"""installer.mirror_urls 的线路候选测试，全部离线运行。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import installer, sources  # noqa: E402

OBJECT_URL = (
    "https://piston-data.mojang.com/v1/objects/"
    "0123456789abcdef0123456789abcdef01234567/client.jar"
)
BMCL_OBJECT_URL = (
    "https://bmclapi2.bangbang93.com/v1/objects/"
    "0123456789abcdef0123456789abcdef01234567/client.jar"
)
FORGE_URL = (
    "https://maven.minecraftforge.net/net/minecraftforge/forge/"
    "1.20.1-47.4.0/forge-1.20.1-47.4.0-installer.jar"
)
FORGE_BMCL_URL = (
    "https://bmclapi2.bangbang93.com/maven/net/minecraftforge/forge/"
    "1.20.1-47.4.0/forge-1.20.1-47.4.0-installer.jar"
)
FORGE_CENTRAL_PREFIX_URL = (
    "https://maven.minecraftforge.net/org/ow2/asm/asm/9.5/asm-9.5.jar"
)
FORGE_CENTRAL_URL = (
    "https://repo1.maven.org/maven2/org/ow2/asm/asm/9.5/asm-9.5.jar"
)


class InstallerMirrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name) / "source_health.json"
        patcher = mock.patch.object(sources, "STATE_PATH", state)
        patcher.start()
        self.addCleanup(patcher.stop)
        sources._state_cache = None
        self.addCleanup(setattr, sources, "_state_cache", None)

    def test_piston_data_objects_get_bmclapi_candidate(self) -> None:
        routes = installer.mirror_urls(OBJECT_URL, "official")
        self.assertEqual(routes[0], OBJECT_URL)
        self.assertIn(BMCL_OBJECT_URL, routes)

    def test_piston_data_bmclapi_preference_puts_mirror_first(self) -> None:
        routes = installer.mirror_urls(OBJECT_URL, "bmclapi")
        self.assertEqual(routes[0], BMCL_OBJECT_URL)
        self.assertIn(OBJECT_URL, routes)

    def test_piston_data_mapping_keeps_other_objects(self) -> None:
        url = (
            "https://piston-data.mojang.com/v1/objects/"
            "abcdefabcdefabcdefabcdefabcdefabcdefabcd/server.jar"
        )
        routes = installer.mirror_urls(url, "official")
        self.assertIn(
            "https://bmclapi2.bangbang93.com/v1/objects/"
            "abcdefabcdefabcdefabcdefabcdefabcdefabcd/server.jar",
            routes,
        )

    def test_is_mirror_url(self) -> None:
        self.assertTrue(installer.is_mirror_url(BMCL_OBJECT_URL))
        self.assertTrue(
            installer.is_mirror_url(
                "https://bmclapi2.bangbang93.com/version/1.20.1/client"
            )
        )
        self.assertFalse(installer.is_mirror_url(OBJECT_URL))

    def test_forge_artifact_skips_maven_central(self) -> None:
        # Forge 自己的构件在 Central 上必然 404，不该浪费一个往返。
        routes = installer.mirror_urls(FORGE_URL, "official")
        self.assertEqual(routes[0], FORGE_URL)
        self.assertIn(FORGE_BMCL_URL, routes)
        self.assertFalse(any("repo1.maven.org" in item for item in routes))

    def test_central_namespace_keeps_central_first(self) -> None:
        routes = installer.mirror_urls(FORGE_CENTRAL_PREFIX_URL, "official")
        self.assertEqual(routes[0], FORGE_CENTRAL_URL)
        self.assertIn(FORGE_CENTRAL_PREFIX_URL, routes)
        self.assertIn(
            "https://bmclapi2.bangbang93.com/maven/"
            "org/ow2/asm/asm/9.5/asm-9.5.jar",
            routes,
        )

    def test_explicit_bmclapi_prefers_mirror_for_forge(self) -> None:
        routes = installer.mirror_urls(FORGE_URL, "bmclapi")
        self.assertEqual(routes[0], FORGE_BMCL_URL)
        self.assertIn(FORGE_URL, routes)


class InstallClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _resolved(self) -> SimpleNamespace:
        return SimpleNamespace(
            jar_id="1.20.1",
            client_download={
                "url": OBJECT_URL,
                "sha1": "0123456789abcdef0123456789abcdef01234567",
                "size": 1024,
            },
        )

    def _installer(self, source: str) -> installer.Installer:
        inst = installer.Installer(self.root, source=source, threads=8)
        inst.effective_source = source
        return inst

    def _fake_download(self, calls: list[dict], fail_first: bool = False):
        def fake(url, dest, **kwargs):
            calls.append({"url": url, **kwargs})
            if fail_first and len(calls) == 1:
                raise installer.DownloadError("模拟官方线路失败")
            dest = Path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"x")
            return 1

        return fake

    def test_official_client_uses_full_connections(self) -> None:
        calls: list[dict] = []
        inst = self._installer("official")
        with mock.patch.object(
            inst, "_download_file", side_effect=self._fake_download(calls)
        ):
            inst._install_client(self._resolved())

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], OBJECT_URL)
        self.assertEqual(calls[0]["connections"], inst.big_file_connections)
        self.assertIsNone(calls[0]["attempts"])
        self.assertFalse(calls[0]["use_mirrors"])

    def test_mirror_client_uses_single_connection_and_one_attempt(self) -> None:
        calls: list[dict] = []
        inst = self._installer("bmclapi")
        with mock.patch.object(
            inst, "_download_file", side_effect=self._fake_download(calls)
        ):
            inst._install_client(self._resolved())

        self.assertTrue(calls)
        # bmclapi 优先走版本接口兜底地址，且强制单连接、只试一次。
        self.assertEqual(
            calls[0]["url"],
            "https://bmclapi2.bangbang93.com/version/1.20.1/client",
        )
        self.assertEqual(calls[0]["connections"], 1)
        self.assertEqual(calls[0]["attempts"], 1)
        self.assertFalse(calls[0]["use_mirrors"])

    def test_official_failure_falls_back_to_single_stream_mirror(self) -> None:
        calls: list[dict] = []
        inst = self._installer("official")
        with mock.patch.object(
            inst,
            "_download_file",
            side_effect=self._fake_download(calls, fail_first=True),
        ):
            inst._install_client(self._resolved())

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["url"], OBJECT_URL)
        self.assertEqual(calls[1]["url"], BMCL_OBJECT_URL)
        self.assertEqual(calls[1]["connections"], 1)
        self.assertEqual(calls[1]["attempts"], 1)
        self.assertFalse(calls[1]["use_mirrors"])


if __name__ == "__main__":
    unittest.main()
