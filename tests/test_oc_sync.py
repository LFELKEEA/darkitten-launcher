"""OC 与桌宠、游戏模组同步的单元测试（不联网、不碰真实数据）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import oc, oc_sync  # noqa: E402


class OCSyncBase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self._old_env = os.environ.get("DARKITTEN_PET_STATE")
        self._pet_state = self.root / "pet-state"
        os.environ["DARKITTEN_PET_STATE"] = str(self._pet_state)
        self._old_bridge = oc_sync.BRIDGE_PATH
        self._old_events = oc_sync.GAME_EVENTS_PATH
        self._old_cursor = oc_sync.GAME_CURSOR_PATH
        self._old_memory = oc.MEMORY_PATH
        oc_sync.BRIDGE_PATH = self.root / "oc_bridge.json"
        oc_sync.GAME_EVENTS_PATH = self.root / "oc_game_events.jsonl"
        oc_sync.GAME_CURSOR_PATH = self.root / "oc_game_events.cursor.json"
        oc.MEMORY_PATH = self.root / "oc_memory.json"

    def tearDown(self) -> None:
        oc_sync.BRIDGE_PATH = self._old_bridge
        oc_sync.GAME_EVENTS_PATH = self._old_events
        oc_sync.GAME_CURSOR_PATH = self._old_cursor
        oc.MEMORY_PATH = self._old_memory
        if self._old_env is None:
            os.environ.pop("DARKITTEN_PET_STATE", None)
        else:
            os.environ["DARKITTEN_PET_STATE"] = self._old_env
        self._temp.cleanup()

    def write_pet(self, payload: dict) -> None:
        export = self._pet_state / "export"
        export.mkdir(parents=True, exist_ok=True)
        (export / "context.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    def write_events(self, rows: list[dict]) -> None:
        with open(oc_sync.GAME_EVENTS_PATH, "w", encoding="utf-8") as fp:
            for row in rows:
                fp.write(json.dumps(row, ensure_ascii=False) + "\n")


class SharedStyleTests(OCSyncBase):
    def test_fallback_always_has_cat_rule_and_human_voice(self) -> None:
        style = oc_sync.shared_style()
        joined = "\n".join(style["voice"] + style["rules"])
        self.assertIn("喵", joined)
        self.assertIn("客服腔", joined)
        # 好感度判别规则跟着共享规则一起同步给三端。
        self.assertIn("[[affinity:", joined)

    def test_exported_style_is_used_and_cat_rule_added(self) -> None:
        self.write_pet(
            {
                "voice": ["一两句就够。"],
                "rules": ["像真人一样说话，别客服腔。", "只用给出的记忆。"],
            }
        )
        style = oc_sync.shared_style()
        self.assertIn("一两句就够。", style["voice"])
        self.assertTrue(any("喵" in item for item in style["voice"]))
        self.assertIn("只用给出的记忆。", style["rules"])
        # 导出里已经有拟人规则时，不再重复追加兜底。
        self.assertNotIn(oc_sync.HUMAN_VOICE, style["voice"])

    def test_exported_cat_rule_is_not_duplicated(self) -> None:
        self.write_pet({"voice": ["说话带口癖，至少一个喵。"], "rules": []})
        style = oc_sync.shared_style()
        self.assertEqual(sum("喵" in item for item in style["voice"]), 1)

    def test_prompt_block_includes_style_and_pet_recent(self) -> None:
        self.write_pet(
            {
                "name": "喵呜",
                "core": "我是猫娘。",
                "voice": ["一两句就够。"],
                "rules": ["只用给出的记忆。"],
                "working": {
                    "turns": [
                        {"role": "user", "text": "桌宠这边说的话", "source": "pet"},
                        {"role": "assistant", "text": "桌宠这边的回答喵", "source": "pet"},
                        {"role": "user", "text": "启动器转写的话", "source": "qq"},
                    ]
                },
            }
        )
        block = oc_sync.prompt_block("attachment", "今天怎么样")
        self.assertIn("一两句就够。", block)
        self.assertIn("桌宠这边说的话", block)
        self.assertIn("桌宠这边的回答喵", block)
        self.assertNotIn("启动器转写的话", block)
        self.assertEqual(oc_sync.prompt_block("shattered"), "")

    def test_publish_carries_style_and_pet_recent(self) -> None:
        self.write_pet(
            {
                "name": "喵呜",
                "core": "我是猫娘。",
                "voice": ["一两句就够。"],
                "rules": [],
                "working": {
                    "turns": [
                        {"role": "assistant", "text": "回来啦喵", "source": "pet"}
                    ]
                },
            }
        )
        payload = oc_sync.publish(
            persona="attachment",
            affinity=81,
            player="Tester",
            memory={"messages": []},
        )
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["chat_event_type"], "oc_chat")
        self.assertTrue(any("喵" in item for item in payload["style"]["voice"]))
        self.assertEqual(payload["pet_recent"][0]["text"], "回来啦喵")
        saved = json.loads(oc_sync.BRIDGE_PATH.read_text(encoding="utf-8"))
        self.assertTrue(saved["companion_unlocked"])


class OCEventIngestTests(OCSyncBase):
    def test_oc_chat_events_become_messages(self) -> None:
        self.write_events(
            [
                {
                    "type": "oc_chat",
                    "role": "user",
                    "text": "在游戏里说的话",
                    "at": "2026-12-15T10:00:00",
                },
                {
                    "type": "oc_chat",
                    "role": "assistant",
                    "text": "在游戏里的回答喵",
                    "at": "2026-12-15T10:00:01",
                    "affinity_delta": 2,
                },
            ]
        )
        self.assertEqual(oc.ingest_game_events(), 2)
        memory = oc.load_memory()
        self.assertEqual(memory["chats"], 1)
        # 好感度只认事件里 AI 判别的 affinity_delta。
        self.assertEqual(memory["affinity"], oc.DEFAULT_AFFINITY + 2)
        self.assertEqual(memory["messages"][-1]["content"], "在游戏里的回答喵")
        # 游标推进后不应重复摄入。
        self.assertEqual(oc.ingest_game_events(), 0)
        self.assertEqual(len(oc.load_memory()["messages"]), 2)

    def test_game_event_without_delta_keeps_affinity(self) -> None:
        self.write_events(
            [
                {
                    "type": "game_interaction",
                    "action": "hug",
                    "at": "2026-12-15T11:00:00",
                }
            ]
        )
        self.assertEqual(oc.ingest_game_events(), 1)
        memory = oc.load_memory()
        self.assertEqual(len(memory["events"]), 1)
        # 没带 AI 判别值就不动好感度，不再按互动次数固定累加。
        self.assertEqual(memory["affinity"], oc.DEFAULT_AFFINITY)

    def test_game_event_with_delta_applies_it(self) -> None:
        self.write_events(
            [
                {
                    "type": "game_interaction",
                    "action": "feed",
                    "at": "2026-12-15T11:05:00",
                    "affinity_delta": 3,
                }
            ]
        )
        self.assertEqual(oc.ingest_game_events(), 1)
        self.assertEqual(oc.load_memory()["affinity"], oc.DEFAULT_AFFINITY + 3)


if __name__ == "__main__":
    unittest.main()
