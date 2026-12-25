"""Java 运行环境自动下载的线路回退测试，全部离线运行。"""

from __future__ import annotations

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

from darkitten import java_runtime  # noqa: E402
from darkitten.java import JavaInfo  # noqa: E402


def _write_java_zip(path: Path, major: int) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"jdk-{major}/bin/java.exe", b"stub")


class SourceTests(unittest.TestCase):
    def test_windows_x64_order(self) -> None:
        with mock.patch.object(
            java_runtime.platform, "machine", return_value="AMD64"
        ):
            labels = [name for name, _ in java_runtime._download_sources(21)]
            self.assertEqual(
                labels, ["Adoptium 官方线路", "华为云镜像", "微软镜像"]
            )
            labels8 = [name for name, _ in java_runtime._download_sources(8)]
            self.assertEqual(labels8, ["Adoptium 官方线路", "Azul 镜像"])

    def test_windows_arm_skips_huawei(self) -> None:
        with mock.patch.object(
            java_runtime.platform, "machine", return_value="ARM64"
        ):
            labels = [name for name, _ in java_runtime._download_sources(21)]
        self.assertEqual(labels, ["Adoptium 官方线路", "微软镜像"])

    def test_azul_picks_non_fx_package(self) -> None:
        payload = [
            {
                "name": "zulu8.98-ca-fx-jre8.0.514-win_x64.zip",
                "download_url": "https://cdn.example/fx.zip",
            },
            {
                "name": "zulu8.98-ca-jre8.0.514-win_x64.zip",
                "download_url": "https://cdn.example/jre.zip",
            },
        ]

        class Response:
            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(payload).encode("utf-8")

        with mock.patch.object(
            java_runtime.platform, "machine", return_value="AMD64"
        ), mock.patch.object(
            java_runtime.urllib.request, "urlopen", return_value=Response()
        ):
            self.assertEqual(
                java_runtime._azul_url(8), "https://cdn.example/jre.zip"
            )

    def test_candidate_alive_returns_false_on_error(self) -> None:
        with mock.patch.object(
            java_runtime.urllib.request,
            "urlopen",
            side_effect=OSError("no response"),
        ):
            self.assertFalse(
                java_runtime._candidate_alive("https://a", deadline=1.0)
            )


class EnsureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        patcher = mock.patch.object(
            java_runtime, "runtime_root", return_value=self.root
        )
        patcher.start()
        alive = mock.patch.object(
            java_runtime, "_candidate_alive", return_value=True
        )
        alive.start()
        self.addCleanup(mock.patch.stopall)
        self.statuses: list[str] = []

    def _fake_download(self, fail_first: bool = True, low_first: bool = False):
        calls: list[str] = []

        def fake(url: str, dest: Path, **kwargs: object) -> int:
            calls.append(url)
            self.assertEqual(kwargs.get("attempts"), 1)
            self.assertEqual(kwargs.get("connections"), 4)
            if fail_first and len(calls) == 1:
                raise RuntimeError("模拟线路不可用")
            major = 17 if low_first and len(calls) == 1 else 21
            _write_java_zip(Path(dest), major)
            return Path(dest).stat().st_size

        return fake, calls

    def test_falls_back_to_second_source(self) -> None:
        fake, calls = self._fake_download()
        sources = [("线路甲", "https://a"), ("线路乙", "https://b")]
        with mock.patch.object(
            java_runtime, "_download_sources", return_value=sources
        ), mock.patch.object(
            java_runtime, "download_to_file", side_effect=fake
        ), mock.patch.object(
            java_runtime,
            "probe_java",
            side_effect=lambda path: JavaInfo(
                path=path, version="21.0.2", major=21
            ),
        ):
            info = java_runtime.ensure_java_runtime(
                21, status_cb=self.statuses.append
            )

        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.major, 21)
        self.assertTrue(info.path.endswith("bin\\java.exe") or info.path.endswith("bin/java.exe"))
        self.assertTrue((self.root / "java-21" / "bin" / "java.exe").is_file())
        self.assertEqual(calls, ["https://a", "https://b"])
        self.assertTrue(any("切换下载线路" in text for text in self.statuses))

    def test_rejects_too_old_build_and_retries(self) -> None:
        fake, calls = self._fake_download(fail_first=False, low_first=True)
        sources = [("线路甲", "https://a"), ("线路乙", "https://b")]
        majors = iter([17, 21, 21])
        with mock.patch.object(
            java_runtime, "_download_sources", return_value=sources
        ), mock.patch.object(
            java_runtime, "download_to_file", side_effect=fake
        ), mock.patch.object(
            java_runtime,
            "probe_java",
            side_effect=lambda path: JavaInfo(
                path=path, version="21.0.2", major=next(majors)
            ),
        ):
            info = java_runtime.ensure_java_runtime(21)

        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.major, 21)
        self.assertEqual(len(calls), 2)

    def test_unresponsive_source_is_skipped(self) -> None:
        fake, calls = self._fake_download(fail_first=False)
        sources = [("线路甲", "https://a"), ("线路乙", "https://b")]
        with mock.patch.object(
            java_runtime, "_download_sources", return_value=sources
        ), mock.patch.object(
            java_runtime, "download_to_file", side_effect=fake
        ), mock.patch.object(
            java_runtime, "_candidate_alive", side_effect=[False, True]
        ), mock.patch.object(
            java_runtime,
            "probe_java",
            side_effect=lambda path: JavaInfo(
                path=path, version="21.0.2", major=21
            ),
        ):
            info = java_runtime.ensure_java_runtime(
                21, status_cb=self.statuses.append
            )

        self.assertIsNotNone(info)
        self.assertEqual(calls, ["https://b"])
        self.assertTrue(
            any("连接无响应" in text for text in self.statuses)
        )

    def test_reports_all_failures(self) -> None:
        def fake(url: str, dest: Path, **kwargs: object) -> int:
            raise RuntimeError(f"无法连接 {url}")

        sources = [("线路甲", "https://a"), ("线路乙", "https://b")]
        with mock.patch.object(
            java_runtime, "_download_sources", return_value=sources
        ), mock.patch.object(
            java_runtime, "download_to_file", side_effect=fake
        ):
            with self.assertRaises(RuntimeError) as ctx:
                java_runtime.ensure_java_runtime(21)

        message = str(ctx.exception)
        self.assertIn("线路甲", message)
        self.assertIn("线路乙", message)
        self.assertFalse((self.root / "java-21").exists())


if __name__ == "__main__":
    unittest.main()
