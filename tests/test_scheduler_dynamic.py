from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import scheduler  # noqa: E402


class DynamicLimiterTests(unittest.TestCase):
    def tearDown(self) -> None:
        scheduler.configure(scheduler.MODE_AUTO, 0)
        scheduler.reset_for_tests()

    def test_same_object_survives_budget_change(self) -> None:
        scheduler.reset_for_tests()
        scheduler.configure(scheduler.MODE_SPEED, 0)
        first = scheduler.limiter()
        self.assertEqual(first.capacity(), scheduler.connection_budget())
        for _ in range(60):
            self.assertTrue(first.acquire(blocking=False))
        self.assertEqual(first.active(), 60)

        scheduler.configure(scheduler.MODE_CUSTOM, 4)
        second = scheduler.limiter()
        self.assertIs(first, second)
        self.assertEqual(second.capacity(), 4)
        # 缩容不会把已经建立的连接算丢，也不会立即中断它们。
        self.assertEqual(second.active(), 60)
        self.assertFalse(second.acquire(blocking=False))

        for _ in range(58):
            second.release()
        self.assertEqual(second.active(), 2)
        self.assertTrue(second.acquire(blocking=False))
        self.assertTrue(second.acquire(blocking=False))
        self.assertFalse(second.acquire(blocking=False))
        for _ in range(4):
            second.release()

    def test_shrink_waits_and_expand_wakes(self) -> None:
        scheduler.reset_for_tests()
        scheduler.configure(scheduler.MODE_GENTLE, 0)
        limiter = scheduler.limiter()
        self.assertEqual(limiter.capacity(), 12)
        for _ in range(12):
            self.assertTrue(limiter.acquire(blocking=False))

        started = threading.Event()
        acquired = threading.Event()

        def waiter() -> None:
            started.set()
            if limiter.acquire(timeout=5):
                acquired.set()
                limiter.release()

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        started.wait(1)
        time.sleep(0.1)
        self.assertFalse(acquired.is_set())
        self.assertEqual(limiter.waiting(), 1)

        # 缩容到 2：已有 12 个名额要等它们自然归还。
        scheduler.configure(scheduler.MODE_CUSTOM, 2)
        self.assertEqual(scheduler.limiter().capacity(), 2)
        self.assertFalse(acquired.is_set())
        for _ in range(11):
            limiter.release()
        self.assertTrue(acquired.wait(2))
        self.assertEqual(limiter.active(), 1)
        limiter.release()

    def test_waiting_counts_and_stats(self) -> None:
        scheduler.reset_for_tests()
        scheduler.configure(scheduler.MODE_CUSTOM, 1)
        limiter = scheduler.limiter()
        self.assertTrue(limiter.acquire(blocking=False))

        thread = threading.Thread(target=limiter.acquire, daemon=True)
        thread.start()
        deadline = time.time() + 2
        while limiter.waiting() != 1 and time.time() < deadline:
            time.sleep(0.01)
        snapshot = scheduler.stats()
        self.assertEqual(snapshot["connections_active"], 1)
        self.assertEqual(snapshot["connections_waiting"], 1)
        self.assertEqual(snapshot["connections_budget"], 1)
        limiter.release()
        thread.join(2)
        self.assertEqual(limiter.active(), 1)
        limiter.release()

    def test_configure_updates_existing_limiters_immediately(self) -> None:
        scheduler.reset_for_tests()
        scheduler.configure(scheduler.MODE_SPEED, 0)
        connections = scheduler.limiter()
        tasks = scheduler.task_limiter()
        scheduler.configure(scheduler.MODE_GENTLE, 0)
        # 不等下一次 limiter()/stats() 访问，已有实例立刻套用新上限。
        self.assertEqual(connections.capacity(), scheduler.connection_budget())
        self.assertEqual(tasks.capacity(), scheduler.task_budget())
        self.assertEqual(connections.capacity(), 12)
        self.assertEqual(tasks.capacity(), 8)

    def test_task_limiter_also_dynamic(self) -> None:
        scheduler.reset_for_tests()
        scheduler.configure(scheduler.MODE_SPEED, 0)
        tasks = scheduler.task_limiter()
        capacity = tasks.capacity()
        self.assertEqual(capacity, scheduler.task_budget())
        for _ in range(capacity):
            self.assertTrue(tasks.acquire(blocking=False))
        self.assertFalse(tasks.acquire(blocking=False))
        scheduler.configure(scheduler.MODE_GENTLE, 0)
        self.assertIs(tasks, scheduler.task_limiter())
        self.assertEqual(tasks.capacity(), scheduler.task_budget())
        self.assertEqual(tasks.active(), capacity)
        for _ in range(capacity):
            tasks.release()


if __name__ == "__main__":
    unittest.main()
