"""Token scheduling and per-request cancellation in the production Qwen scheduler."""

import unittest
from threading import Event
from time import monotonic

from agrobot.qwen_schedule import BATCH, SLOTS, Work, select_batch


def request(size, *, remaining=30, consumed=0, output=()):
    return Work(list(range(size)), None, Event(), 20, monotonic() + remaining,
                consumed=consumed, output=list(output))


class ParallelInference(unittest.TestCase):
    def test_twelve_prompts_share_one_batch(self):
        requests = {i: request(800) for i in range(12)}
        rows = select_batch(requests)
        self.assertGreaterEqual(SLOTS, 12)
        self.assertEqual([slot for slot, _, _ in rows], list(requests))
        counts = [count for _, _, count in rows]
        self.assertEqual(sum(counts), BATCH)
        self.assertGreater(min(counts), 0)
        self.assertLessEqual(max(counts) - min(counts), 1)

    def test_generating_turn_has_priority(self):
        first, second = request(700), request(15, consumed=15, output=(17,))
        rows = select_batch({0: first, 3: second})
        self.assertEqual(rows, [(3, second, 1), (0, first, BATCH - 1)])

    def test_partial_prompt_does_not_read_past_end(self):
        left, right = request(170, consumed=165), request(900)
        self.assertEqual(select_batch({2: left, 5: right}), [(2, left, 5), (5, right, BATCH - 5)])

    def test_cancellation_and_deadline_are_independent(self):
        a, b, c = request(12), request(12, remaining=-1), request(12)
        a.stop.set()
        self.assertTrue(a.cancelled())
        self.assertTrue(b.cancelled())
        self.assertFalse(c.cancelled())
        self.assertIsNot(a.result, c.result)
        self.assertIsNot(b.output, c.output)

    def test_insufficient_budget_is_rejected(self):
        with self.assertRaises(ValueError):
            select_batch({1: request(27), 2: request(8)}, budget=1)
