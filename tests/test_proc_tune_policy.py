from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.proc_tune import PriorityPolicy  # noqa: E402


class FakePriority:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ok = {
            "above": True,
            "normal": True,
            "high": True,
            "background": True,
        }

    def _apply(self, name: str) -> bool:
        self.calls.append(name)
        return bool(self.ok[name])

    def above(self) -> bool:
        return self._apply("above")

    def normal(self) -> bool:
        return self._apply("normal")

    def high(self) -> bool:
        return self._apply("high")

    def background(self) -> bool:
        return self._apply("background")

    def count(self, name: str) -> int:
        return self.calls.count(name)


def make_policy(fake: FakePriority, **kwargs) -> PriorityPolicy:
    options = {
        "auto_optimize": True,
        "background_tune": False,
        "apply_above": fake.above,
        "apply_normal": fake.normal,
        "apply_high": fake.high,
        "apply_background": fake.background,
        "hang_ticks": 3,
        "recover_ticks": 2,
        "boost_max_seconds": 30,
        "boost_cooldown_seconds": 60,
    }
    options.update(kwargs)
    return PriorityPolicy(**options)


class PriorityPolicyTests(unittest.TestCase):
    def test_boost_needs_three_hang_ticks_and_has_max_duration(self) -> None:
        fake = FakePriority()
        policy = make_policy(fake)

        policy.tick(True, True, now=0)
        policy.tick(True, True, now=1.5)
        self.assertEqual(fake.count("high"), 0)
        messages = policy.tick(True, True, now=3)
        self.assertEqual(fake.count("high"), 1)
        self.assertTrue(policy.boosted)
        self.assertTrue(any("最多保持 30 秒" in item for item in messages))

        # 到达上限前不降档，达到上限后回到基础档。
        policy.tick(True, True, now=32.9)
        self.assertEqual(fake.count("above"), 0)
        messages = policy.tick(True, True, now=33.0)
        self.assertEqual(fake.count("above"), 1)
        self.assertFalse(policy.boosted)
        self.assertTrue(any("上限" in item for item in messages))

        # 冷却期内不再提升。
        for moment in (34, 35, 36):
            policy.tick(True, True, now=moment)
        self.assertEqual(fake.count("high"), 1)

        # 冷却结束后可以再次临时提升。
        policy.tick(True, True, now=94)
        self.assertEqual(fake.count("high"), 2)
        self.assertTrue(policy.boosted)

    def test_background_cancels_high_when_background_tune_disabled(self) -> None:
        fake = FakePriority()
        policy = make_policy(fake, background_tune=False)
        for moment in (0, 1, 2):
            policy.tick(True, True, now=moment)
        self.assertTrue(policy.boosted)

        messages = policy.tick(False, False, now=3)
        self.assertEqual(fake.count("background"), 0)
        self.assertEqual(fake.count("above"), 1)
        self.assertFalse(policy.boosted)
        self.assertTrue(any("取消临时提升" in item for item in messages))

    def test_background_tune_lowers_and_restores(self) -> None:
        fake = FakePriority()
        policy = make_policy(fake, background_tune=True)
        for moment in (0, 1, 2):
            policy.tick(True, True, now=moment)

        messages = policy.tick(False, False, now=3)
        self.assertEqual(fake.count("background"), 1)
        self.assertFalse(policy.boosted)
        self.assertTrue(policy.background)
        self.assertTrue(any("让出 CPU" in item for item in messages))

        # 已在后台时不重复调用。
        policy.tick(False, False, now=4.5)
        self.assertEqual(fake.count("background"), 1)

        messages = policy.tick(True, False, now=6)
        self.assertEqual(fake.count("above"), 1)
        self.assertFalse(policy.background)
        self.assertTrue(any("回到前台" in item for item in messages))

    def test_failed_restore_keeps_boosted_state(self) -> None:
        fake = FakePriority()
        policy = make_policy(fake, background_tune=False)
        for moment in (0, 1, 2):
            policy.tick(True, True, now=moment)
        self.assertTrue(policy.boosted)

        fake.ok["above"] = False
        policy.tick(False, False, now=3)
        self.assertTrue(policy.boosted)
        self.assertEqual(fake.count("above"), 1)

        fake.ok["above"] = True
        policy.tick(False, False, now=4.5)
        self.assertFalse(policy.boosted)
        self.assertEqual(fake.count("above"), 2)

    def test_failed_high_does_not_mark_boosted(self) -> None:
        fake = FakePriority()
        fake.ok["high"] = False
        policy = make_policy(fake)
        for moment in (0, 1, 2, 3):
            policy.tick(True, True, now=moment)
        self.assertFalse(policy.boosted)
        self.assertGreaterEqual(fake.count("high"), 2)
        self.assertEqual(fake.count("above"), 0)

    def test_recovery_needs_two_ok_ticks(self) -> None:
        fake = FakePriority()
        policy = make_policy(fake)
        for moment in (0, 1, 2):
            policy.tick(True, True, now=moment)
        self.assertTrue(policy.boosted)

        policy.tick(True, False, now=3)
        self.assertTrue(policy.boosted)
        self.assertEqual(fake.count("above"), 0)
        messages = policy.tick(True, False, now=4.5)
        self.assertFalse(policy.boosted)
        self.assertEqual(fake.count("above"), 1)
        self.assertTrue(any("恢复响应" in item for item in messages))

    def test_background_before_first_foreground_does_nothing(self) -> None:
        fake = FakePriority()
        policy = make_policy(fake, background_tune=True)
        policy.tick(False, False, now=0)
        self.assertEqual(fake.calls, [])
        self.assertFalse(policy.background)
        self.assertFalse(policy.boosted)


if __name__ == "__main__":
    unittest.main()
