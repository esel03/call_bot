"""22.2/22.4: adapted independent buffer cases, virtual milliseconds."""
import unittest


class AudioBuffersTest(unittest.TestCase):
    def setUp(self):
        from agrobot.audio_buffers import AudioBuffers, Frame
        self.buffers, self.frame_type = AudioBuffers, Frame

    def frame(self, n, duration=20):
        return self.frame_type(n, bytes([n, 0]), duration)

    def test_capacity_loss_and_reuse(self):
        for side in ('rx', 'tx'):
            for size, limit, durations in ((2, 100, (20, 20)), (5, 40, (30, 10)),
                                           (2, 40, (20, 20)), (4, 39, (20, 19))):
                with self.subTest(side=side, size=size, limit=limit):
                    q = self.buffers(size, limit, 100)
                    pop = q.pop_rx if side == 'rx' else q.pop_tx
                    a, b = [self.frame(i, d) for i, d in enumerate(durations)]
                    self.assertTrue(q.push(side, a, 0))
                    self.assertTrue(q.push(side, b, 4))
                    for n, loss in ((2, (2, 2)), (3, (2, 3))):
                        self.assertFalse(q.push(side, self.frame(n, 1), 5))
                        s = q.stats(side, 5)
                        self.assertEqual((s.queued_frames, s.queued_ms, s.oldest_age_ms,
                                          s.dropped_frames, s.last_loss_range),
                                         (2, sum(durations), 5, n - 1, loss))
                    self.assertEqual(pop(5), a)
                    self.assertEqual(q.stats(side, 5).oldest_age_ms, 1)
                    self.assertTrue(q.push(side, self.frame(4), 5))
                    self.assertFalse(q.push(side, self.frame(5, 40), 6))
                    self.assertEqual(pop(35), b)
                    self.assertEqual(pop(55), self.frame(4))
                    self.assertIsNone(pop(100))
                    end = q.stats(side, 100)
                    self.assertEqual((end.queued_frames, end.queued_ms, end.oldest_age_ms,
                                      end.peak_frames, end.peak_ms, end.dropped_frames,
                                      end.last_loss_range), (0, 0, None, 2, sum(durations), 3, (5, 5)))
                    self.assertEqual(s.queued_frames, 2)

    def test_isolated_stall_and_progress(self):
        for side in ('rx', 'tx'):
            with self.subTest(side=side):
                other = 'tx' if side == 'rx' else 'rx'
                a, b = (self.buffers(2, 40, 100) for _ in range(2))
                pop = a.pop_rx if side == 'rx' else a.pop_tx
                self.assertFalse(a.push(side, self.frame(0, 41), 0))
                self.assertTrue(a.push(side, self.frame(1), 0))
                self.assertTrue(a.push(side, self.frame(2), 99))
                self.assertTrue(a.push(other, self.frame(3), 99))
                self.assertTrue(b.push(side, self.frame(4), 99))
                for t in (99, 100, 101):
                    self.assertIs(a.stats(side, t).stalled, t >= 100)
                    for q, d in ((a, other), (b, side)):
                        s = q.stats(d, t)
                        self.assertEqual((s.stalled, s.dropped_frames, s.queued_frames), (False, 0, 1))
                self.assertEqual(pop(101), self.frame(1))
                self.assertFalse(a.stats(side, 200).stalled)
                self.assertTrue(a.stats(side, 201).stalled)
                self.assertEqual(pop(201), self.frame(2))
                self.assertFalse(a.stats(side, 500).stalled)
                self.assertTrue(a.push(side, self.frame(5), 500))
                self.assertFalse(a.stats(side, 599).stalled)
                self.assertTrue(a.stats(side, 600).stalled)

    def test_actual_deadlines(self):
        for second in (20, 100):
            with self.subTest(second=second):
                q = self.buffers(3, 60, 200)
                for n in range(3):
                    self.assertTrue(q.push('tx', self.frame(n), 0))
                self.assertEqual(q.pop_tx(0), self.frame(0))
                self.assertIsNone(q.pop_tx(19))
                self.assertEqual(q.pop_tx(second), self.frame(1))
                self.assertIsNone(q.pop_tx(second))
                self.assertIsNone(q.pop_tx(second + 19))
                self.assertEqual(q.pop_tx(second + 20), self.frame(2))
                self.assertIsNone(q.pop_tx(300))

    def test_refill_preserves_deadline(self):
        q = self.buffers(2, 60, 10)
        self.assertTrue(q.push('tx', self.frame(1, 30), 0))
        self.assertEqual(q.pop_tx(5), self.frame(1, 30))
        self.assertTrue(q.push('tx', self.frame(2, 7), 8))
        self.assertIsNone(q.pop_tx(17))
        self.assertTrue(q.stats('tx', 18).stalled)
        self.assertTrue(q.push('tx', self.frame(3), 19))
        self.assertIsNone(q.pop_tx(34))
        self.assertEqual(q.pop_tx(35), self.frame(2, 7))
        self.assertIsNone(q.pop_tx(41))
        self.assertEqual(q.pop_tx(42), self.frame(3))

    def test_invalid_limits_and_clock_rollback(self):
        for i in range(3):
            for value in (0, -1, True, 1.0, '1', None):
                with self.subTest(i=i, value=value):
                    args = [2, 40, 100]
                    args[i] = value
                    with self.assertRaises(ValueError):
                        self.buffers(*args)
        for method, args in [('push', ('rx', self.frame(2))), ('stats', ('rx',)),
                             ('pop_rx', ()), ('pop_tx', ())]:
            with self.subTest(method=method):
                q = self.buffers(1, 20, 10)
                self.assertTrue(q.push('rx', self.frame(1), 0))
                self.assertIsNone(q.pop_tx(5))
                with self.assertRaises(ValueError):
                    getattr(q, method)(*args, 4)
                self.assertEqual(q.stats('rx', 5).dropped_frames, 0)
                self.assertEqual(q.pop_rx(5), self.frame(1))
