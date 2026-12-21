"""23 · R-072/R-073, AC-F-08. Время в мс, без часов ОС."""
import unittest


class SilenceTimersTests(unittest.TestCase):
    reasons = ('hangup_silence', 'hangup_machine')

    def setUp(self):
        from agrobot.silence_timers import SilenceTimers
        self.factory = SilenceTimers

    def arm(self, timer, reason, start=0):
        if reason == 'hangup_silence':
            result = timer.handle('question_delivered', start)
        else:
            result = timer.handle('machine_confirmed', start, segment_start_ms=start)
        self.assertIsNone(result)

    def test_strict_threshold(self):
        for threshold in (7000, 8000, 8123, 10000):
            for reason in self.reasons:
                for delta in (1, 10):
                    with self.subTest(threshold=threshold, reason=reason, delta=delta):
                        timer = self.factory(threshold_ms=threshold)
                        self.assertIsNone(timer.handle('answered', 0))
                        self.assertIsNone(timer.handle('tick', 11000))
                        self.arm(timer, reason, 12000)
                        deadline = 12000 + threshold
                        self.assertIsNone(timer.handle('tick', deadline - delta))
                        self.assertIsNone(timer.handle('tick', deadline))
                        self.assertEqual(timer.handle('tick', deadline + delta), reason)
                        self.assertIsNone(timer.handle('tick', deadline + delta))

    def test_invalid_threshold(self):
        for value in (6999, 10001, True, False, 8000.0, '8000', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.factory(value)

    def test_machine_replaces_silence(self):
        for confirmations in ((5000, 7000), (11010,)):
            with self.subTest(confirmations=confirmations):
                timer = self.factory()
                self.assertIsNone(timer.handle('answered', 0))
                self.arm(timer, 'hangup_silence', 1000)
                for now in confirmations:
                    self.assertIsNone(timer.handle('machine_confirmed', now, segment_start_ms=3000))
                if confirmations[0] == 5000:
                    for now in (9001, 10990, 11000):
                        self.assertIsNone(timer.handle('tick', now))
                self.assertEqual(timer.handle('tick', 11010), 'hangup_machine')

    def test_cancel_and_rearm(self):
        for reason in self.reasons:
            events = ['human_speech', 'delivery_unknown', 'machine_uncertain']
            if reason == 'hangup_silence':
                events.extend(['own_speech', 'api_wait', 'intra_phrase_pause'])
            for event in events:
                for when in (4000, 8001):
                    with self.subTest(reason=reason, event=event, when=when):
                        timer = self.factory()
                        self.arm(timer, reason)
                        review = event in ('delivery_unknown', 'machine_uncertain')
                        self.assertEqual(timer.handle(event, when), 'review' if review else None)
                        self.assertIsNone(timer.handle('tick', 8001))
                        self.assertIsNone(timer.handle('tick', 20000))
                        new = reason if review else 'hangup_silence'
                        self.arm(timer, new, 21000)
                        self.assertIsNone(timer.handle('tick', 29000))
                        self.assertEqual(timer.handle('tick', 29001), new)

    def test_late_machine_after_human(self):
        for armed in (False, True):
            with self.subTest(armed=armed):
                timer = self.factory()
                if armed:
                    self.arm(timer, 'hangup_machine', 100)
                timer.handle('human_speech', 900)
                timer.handle('machine_confirmed', 1200, segment_start_ms=100)
                self.assertIsNone(timer.handle('tick', 9000))
                self.arm(timer, 'hangup_silence', 9100)
                self.assertEqual(timer.handle('tick', 17101), 'hangup_silence')

    def test_terminal_and_isolation(self):
        for reason in self.reasons:
            for ended in (False, True):
                with self.subTest(reason=reason, ended=ended):
                    timer, other = self.factory(7000), self.factory(10000)
                    self.arm(timer, reason, 3000)
                    self.arm(other, 'hangup_silence')
                    if ended:
                        self.assertIsNone(timer.handle('ended', 9999))
                    else:
                        self.assertEqual(timer.handle('tick', 10001), reason)
                    for event in ('tick', 'human_speech', 'delivery_unknown', 'machine_uncertain', 'answered'):
                        self.assertIsNone(timer.handle(event, 10001))
                    for start, new in zip((11000, 20000), self.reasons):
                        self.arm(timer, new, start)
                        self.assertIsNone(timer.handle('tick', start + 8001))
                    self.assertIsNone(timer.handle('ended', 29000))
                    self.assertIsNone(other.handle('tick', 10000))
                    self.assertEqual(other.handle('tick', 10001), 'hangup_silence')

    def test_invalid_input_preserves_deadline_and_clock(self):
        cases = [('unknown', 9000, {}), ('machine_confirmed', 9000, {})]
        cases.extend(('human_speech', t, {}) for t in (0, True, 2.0, '2', None))
        cases.extend(('machine_confirmed', 9000, dict(segment_start_ms=t))
                     for t in (None, -1, 9001, True, False, 2.0, '2'))
        for reason in self.reasons:
            for event, now, kwargs in cases:
                with self.subTest(reason=reason, event=event, now=now, kwargs=kwargs):
                    timer = self.factory()
                    self.arm(timer, reason)
                    self.assertIsNone(timer.handle('tick', 1))
                    with self.assertRaises(ValueError):
                        timer.handle(event, now, **kwargs)
                    self.assertIsNone(timer.handle('tick', 1))
                    self.assertIsNone(timer.handle('tick', 8000))
                    self.assertEqual(timer.handle('tick', 8001), reason)

    def test_invalid_initial_time(self):
        for now in (-1, False, True, 0.0):
            with self.subTest(now=now):
                timer = self.factory()
                with self.assertRaises(ValueError):
                    timer.handle('question_delivered', now)
                self.assertIsNone(timer.handle('tick', 0))
                self.assertIsNone(timer.handle('tick', 9000))
