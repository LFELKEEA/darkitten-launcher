"""前置检测与批量下载条目的离线行为测试。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from darkitten.mods import ModInfo, dependency_status, write_mod_meta  # noqa: E402
from darkitten.ui.widgets import DependencyBar  # noqa: E402
from darkitten.workers import (  # noqa: E402
    ModBatchDownloadWorker,
    _dependency_report,
)

APP = QApplication.instance() or QApplication([])


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class DependencyStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mods_dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_installed_disabled_missing(self) -> None:
        (self.mods_dir / "alpha.jar").write_bytes(b"alpha")
        write_mod_meta(
            self.mods_dir, "alpha.jar", {"project_id": "AAA", "title": "Alpha"}
        )
        (self.mods_dir / "beta.jar.disabled").write_bytes(b"beta")
        write_mod_meta(
            self.mods_dir,
            "beta.jar.disabled",
            {"project_id": "BBB", "title": "Beta"},
        )
        result = dependency_status(
            self.mods_dir,
            [
                {"project_id": "AAA"},
                {"project_id": "BBB"},
                {"project_id": "CCC"},
            ],
        )
        self.assertEqual(
            result, {"AAA": "installed", "BBB": "disabled", "CCC": "missing"}
        )

    def test_dependency_bar_emits_missing_batch(self) -> None:
        bar = DependencyBar()
        seen: list[list[dict]] = []
        bar.missing_clicked.connect(lambda items: seen.append(items))
        deps = [
            {"project_id": "AAA", "file_name": "alpha.jar"},
            {"project_id": "BBB", "file_name": "beta.jar"},
        ]
        bar.set_state(
            deps,
            statuses={"AAA": "installed", "BBB": "missing"},
        )
        buttons = bar.findChildren(QPushButton)
        fill = next(
            btn for btn in buttons if str(btn.text()).startswith("补全缺失")
        )
        fill.click()
        self.assertEqual(len(seen), 1)
        self.assertEqual([item["project_id"] for item in seen[0]], ["BBB"])


class BatchSkipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mods_dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _info(
        self,
        name: str,
        project_id: str,
        data: bytes,
        *,
        enabled: bool = True,
        sha1: str = "",
    ) -> ModInfo:
        path = self.mods_dir / name
        path.write_bytes(data)
        return ModInfo(
            path=path,
            name=name,
            enabled=enabled,
            size=len(data),
            project_id=project_id,
            sha1=sha1,
        )

    def test_same_hash_is_skipped(self) -> None:
        data = b"same-file"
        info = self._info("alpha.jar", "AAA", data, sha1=_sha1(data))
        state = ModBatchDownloadWorker._installed_state(
            [info], "AAA", _sha1(data), len(data)
        )
        self.assertEqual(state, "skip")

    def test_same_size_different_hash_is_not_skipped(self) -> None:
        info = self._info("alpha.jar", "AAA", b"old-file", sha1=_sha1(b"old-file"))
        state = ModBatchDownloadWorker._installed_state(
            [info], "AAA", _sha1(b"new-file"), len(b"new-file")
        )
        self.assertEqual(state, "other")

    def test_disabled_is_reported(self) -> None:
        data = b"disabled"
        info = self._info(
            "alpha.jar.disabled", "AAA", data, enabled=False, sha1=_sha1(data)
        )
        state = ModBatchDownloadWorker._installed_state(
            [info], "AAA", _sha1(data), len(data)
        )
        self.assertEqual(state, "disabled")

    def test_worker_dedupes_selected_projects(self) -> None:
        worker = ModBatchDownloadWorker(
            [
                {"project_id": "AAA", "title": "Alpha"},
                {"project_id": "AAA", "title": "Alpha again"},
                {"project_id": ""},
                {"title": "no id"},
            ],
            self.mods_dir,
        )
        self.assertEqual([item["project_id"] for item in worker.items], ["AAA"])

    def test_dependency_report_lists_installed_and_missing(self) -> None:
        summary, detail = _dependency_report(
            {
                "AAA": "installed",
                "BBB": "disabled",
                "CCC": "missing",
                "DDD": "selected",
            },
            {"AAA": "Alpha", "BBB": "Beta", "CCC": "Gamma", "DDD": "Delta"},
        )
        self.assertEqual(
            summary,
            "前置 4 个：编入本批 1 · 已安装 1 · 已禁用 1 · 缺失（自动补全） 1",
        )
        self.assertIn("Alpha：已安装", detail)
        self.assertIn("Beta：已安装但被禁用", detail)
        self.assertIn("Gamma：缺失，将自动补全", detail)
        self.assertIn("Delta：已选，随本批安装", detail)


if __name__ == "__main__":
    unittest.main()
