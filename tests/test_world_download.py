"""地图下载：CurseForge 分类、地图模式按钮与下载后导入存档。"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import curseforge  # noqa: E402
from darkitten.ui import mod_dialog  # noqa: E402
from darkitten.ui.download_center import TASK_SUCCESS  # noqa: E402


class WorldClassificationTests(unittest.TestCase):
    def test_world_class_id_is_curseforge_map(self) -> None:
        self.assertEqual(curseforge.CLASS_IDS["world"], 17)
        self.assertEqual(curseforge.CONTENT_PATHS[17], "worlds")

    def test_normalize_hit_keeps_world_type(self) -> None:
        hit = curseforge.normalize_hit(
            {
                "id": 81000,
                "slug": "skyblock-map",
                "name": "SkyBlock Map",
                "classId": 17,
                "links": {
                    "websiteUrl": "https://www.curseforge.com/minecraft/worlds/skyblock-map"
                },
            }
        )
        self.assertEqual(hit["content_type"], "world")
        self.assertIn("/worlds/skyblock-map", hit["project_url"])

    def test_normalize_file_page_url_uses_worlds_path(self) -> None:
        version = curseforge.normalize_file(
            {
                "id": 90001,
                "displayName": "SkyBlock v1",
                "fileName": "skyblock.zip",
                "gameVersions": ["1.20.1"],
            },
            project_slug="skyblock-map",
            content_type="world",
        )
        self.assertIn("/worlds/skyblock-map/files/90001", version["page_url"])
        self.assertEqual(version["content_type"], "world")


class WorldSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        curseforge.clear_cache()

    def _payload(self) -> dict:
        return {
            "data": [
                {
                    "id": 81001,
                    "slug": "one-block",
                    "name": "One Block",
                    "classId": 17,
                }
            ],
            "pagination": {"totalCount": 1},
        }

    def test_search_uses_world_class_without_loader(self) -> None:
        with mock.patch.object(
            curseforge, "_request_json", return_value=self._payload()
        ) as request:
            data = curseforge.search_mods(
                "one block",
                loader="fabric",
                game_version="1.20.1",
                content_type="world",
            )
        params = request.call_args.args[1]
        self.assertEqual(params["classId"], 17)
        self.assertNotIn("modLoaderType", params)
        self.assertEqual(params["gameVersion"], "1.20.1")
        self.assertEqual(data["hits"][0]["content_type"], "world")

    def test_versions_ignore_loader_for_worlds(self) -> None:
        with mock.patch.object(
            curseforge, "_request_json", return_value={"data": []}
        ) as request:
            curseforge.fetch_mod_versions(
                "81001", "fabric", "1.20.1", content_type="world"
            )
        params = request.call_args.args[1]
        self.assertNotIn("modLoaderType", params)
        self.assertEqual(params["gameVersion"], "1.20.1")


class _Combo:
    def __init__(self, data) -> None:
        self._data = data

    def currentData(self):
        return self._data


def _version() -> dict:
    return {
        "id": "90001",
        "files": [
            {
                "primary": True,
                "url": "https://mediafilez.forgecdn.net/files/9000/1/map.zip",
                "filename": "map.zip",
                "size": 1024,
            }
        ],
    }


class WorldModeDialogTests(unittest.TestCase):
    def test_tab_labels_and_folder(self) -> None:
        self.assertEqual(mod_dialog.CONTENT_LABELS["world"], "地图")
        self.assertEqual(mod_dialog.CONTENT_FOLDERS["world"], "地图")
        # Modrinth 没有地图分类，地图不能落进它的路径表。
        self.assertNotIn("world", mod_dialog.MODRINTH_PATHS)

    def test_button_text(self) -> None:
        fake = types.SimpleNamespace(_content_type="world", _target_mode="installed")
        self.assertEqual(
            mod_dialog.ModBrowserDialog._download_button_text(fake),
            "下载并导入地图",
        )
        fake._target_mode = "folder"
        self.assertEqual(
            mod_dialog.ModBrowserDialog._download_button_text(fake),
            "下载到自选文件夹",
        )

    def test_world_requires_target_version(self) -> None:
        def can(target: str) -> bool:
            fake = types.SimpleNamespace(
                _content_type="world",
                _target_mode="installed",
                _target_version_id=target,
                _download_task=None,
                _downloading=lambda: False,
                version_combo=_Combo(_version()),
                main=types.SimpleNamespace(config=types.SimpleNamespace(
                    version_isolation=False
                )),
            )
            return mod_dialog.ModBrowserDialog._can_download(fake)

        # 版本隔离关掉也不能不选版本：地图必须进某个版本的 saves。
        self.assertFalse(can(""))
        self.assertTrue(can("1.20.1-forge"))

    def test_modrinth_is_rejected_for_worlds(self) -> None:
        toasts: list[tuple[str, str]] = []
        selected: list[str] = []
        fake = types.SimpleNamespace(
            _content_type="world",
            source_tabs=types.SimpleNamespace(set_value=selected.append),
            main=types.SimpleNamespace(
                toast=lambda text, kind="info": toasts.append((text, kind))
            ),
        )
        mod_dialog.ModBrowserDialog._set_source(fake, "modrinth")
        self.assertEqual(selected, ["curseforge"])
        self.assertTrue(toasts and "CurseForge" in toasts[0][0])


class WorldFinishTests(unittest.TestCase):
    def test_finished_world_download_opens_import(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        target = Path(tmp.name)
        calls: dict = {}
        saved_texts: list[str] = []
        task = types.SimpleNamespace(
            id=7,
            status=TASK_SUCCESS,
            filename="map.zip",
            target=target,
            pack_mode=False,
        )
        fake = types.SimpleNamespace(
            _download_task=task,
            _pack_download_dir=None,
            _world_saves=Path(tmp.name) / "saves",
            _world_version_id="1.20.1-forge",
            _set_download_button=lambda downloading: None,
            progress=types.SimpleNamespace(setValue=lambda value: None),
            progress_text=types.SimpleNamespace(setText=saved_texts.append),
            main=types.SimpleNamespace(
                toast=lambda text, kind="info": None,
                mods_page=None,
            ),
            _open_world_import=lambda path, saves, version: calls.update(
                path=path, saves=saves, version=version
            ),
        )
        mod_dialog.ModBrowserDialog._on_download_finished(fake, task)
        self.assertEqual(calls["path"], target / "map.zip")
        self.assertEqual(calls["saves"], Path(tmp.name) / "saves")
        self.assertEqual(calls["version"], "1.20.1-forge")
        self.assertIsNone(fake._world_saves)
        self.assertEqual(fake._world_version_id, "")


if __name__ == "__main__":
    unittest.main()
