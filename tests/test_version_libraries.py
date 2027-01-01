"""版本 JSON 库合并的回归测试：平台变体不能把主库挤掉。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import versions as V  # noqa: E402


def _make_version(game_dir: Path, version_id: str, payload: dict) -> None:
    folder = game_dir / "versions" / version_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{version_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _lib(name: str, rules: list[dict] | None = None) -> dict:
    entry: dict = {"name": name, "url": "https://libraries.minecraft.net/"}
    if rules is not None:
        entry["rules"] = rules
    return entry


# 1.8.5 真实清单：2.9.4 给 Windows/Linux，2.9.2 只给 macOS。
CLASSIC = {
    "id": "1.8.5",
    "type": "release",
    "mainClass": "net.minecraft.client.main.Main",
    "libraries": [
        _lib(
            "org.lwjgl.lwjgl:lwjgl:2.9.4-nightly-20150209",
            [{"action": "allow"}, {"action": "disallow", "os": {"name": "osx"}}],
        ),
        _lib(
            "org.lwjgl.lwjgl:lwjgl:2.9.2-nightly-20140822",
            [{"action": "allow", "os": {"name": "osx"}}],
        ),
    ],
}


class LibraryVariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.game_dir = Path(self.tmp.name) / "game"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_os_specific_variant_does_not_hide_main_library(self) -> None:
        _make_version(self.game_dir, "1.8.5", CLASSIC)
        resolved = V.resolve_version(self.game_dir, "1.8.5")
        names = [art.name for art in V.active_library_artifacts(resolved)]
        expected = (
            "org.lwjgl.lwjgl:lwjgl:2.9.4-nightly-20150209"
            if V.library_allowed(CLASSIC["libraries"][0])
            else "org.lwjgl.lwjgl:lwjgl:2.9.2-nightly-20140822"
        )
        self.assertIn(expected, names)
        self.assertEqual(
            [name for name in names if name.startswith("org.lwjgl.lwjgl:lwjgl:")],
            [expected],
        )

    def test_child_library_version_still_overrides_parent(self) -> None:
        _make_version(
            self.game_dir,
            "base",
            {
                "id": "base",
                "type": "release",
                "mainClass": "net.minecraft.client.main.Main",
                "libraries": [_lib("net.example:demo:1.0")],
            },
        )
        _make_version(
            self.game_dir,
            "child",
            {
                "id": "child",
                "inheritsFrom": "base",
                "mainClass": "net.minecraft.client.main.Main",
                "libraries": [_lib("net.example:demo:2.0")],
            },
        )
        resolved = V.resolve_version(self.game_dir, "child")
        names = [art.name for art in V.active_library_artifacts(resolved)]
        self.assertEqual(
            [name for name in names if name.startswith("net.example:demo:")],
            ["net.example:demo:2.0"],
        )


if __name__ == "__main__":
    unittest.main()
