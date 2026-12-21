"""30/07–09. Адаптация матрицы Б: решение таймера не доказывает доставку."""
import unittest
from importlib.util import find_spec


class ReadDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(find_spec('agrobot.read_deadlines'), 'Нет agrobot.read_deadlines')
        from agrobot.read_deadlines import ReadDeadline, WAIT_PHRASE
        self.timer, self.phrase = ReadDeadline, WAIT_PHRASE

    def check(self, t, key, end, state, prompted):
        self.assertEqual((t.tool_call_id, t.deadline_ms, t.state), (key, end, state))
        self.assertIs(t.prompt_emitted, prompted)

    def test_r086_threshold_and_single_prompt(self):
        self.assertEqual(self.phrase, 'Секунду, уточню информацию')
        t = self.timer('a', 5000)
        for elapsed, expected in ((0, ()), (990, ()), (999, ()), (1000, ()),
                                  (1001, ('prompt',)), (1001, ()), (1010, ()), (2000, ())):
            self.assertEqual(t.advance(5000 + elapsed), expected)
            self.check(t, 'a', 8000, 'pending', elapsed > 1000)

    def test_r086_deferred_prompt(self):
        for event in ('response', 'tick', 'cancel'):
            with self.subTest(event=event):
                t = self.timer('a', 0)
                self.assertEqual(t.advance(1100, speaking=True), ())
                self.assertEqual(t.advance(1200, active=False), ())
                self.check(t, 'a', 3000, 'pending', False)
                result = dict(response='completed', tick='prompt', cancel='cancelled')[event]
                self.assertEqual(t.advance(1300, event=event), (result,))
                self.assertEqual(t.advance(1300), ())
                self.check(t, 'a', 3000, 'pending' if event == 'tick' else result, event == 'tick')

    def test_terminal_orders(self):
        for duration in (1, 800, 1001, 1002, 1800, 3000):
            for event in ('response', 'cancel', 'tick'):
                for elapsed in sorted({0, 990, 1000, 1001, 1010, 1100, 1500, 2990, 3010,
                                       duration - 1, duration, duration + 1}):
                    expired = elapsed >= duration
                    if event == 'tick' and not expired:
                        continue
                    for first in (False, True):
                        with self.subTest(duration=duration, event=event, elapsed=elapsed, first=first):
                            t = self.timer('a', 500, timeout_ms=duration)
                            prompt = first and min(duration - 1, elapsed) >= 1001
                            if prompt:
                                self.assertEqual(t.advance(1501), ('prompt',))
                                self.check(t, 'a', 500 + duration, 'pending', True)
                            result = 'timeout' if expired else ('completed' if event == 'response' else 'cancelled')
                            now = 500 + elapsed
                            self.assertEqual(t.advance(now, event=event), (result,))
                            for later in ('response', 'cancel', 'tick', event):
                                self.assertEqual(t.advance(now, event=later), ())
                            self.assertEqual(t.advance(now + duration, event='response'), ())
                            self.check(t, 'a', 500 + duration, 'timed_out' if expired else result, prompt)

    def test_r085_r086_independent_calls(self):
        a, b = self.timer('a', 100), self.timer('b', 600)
        self.assertEqual(a.advance(1101), ('prompt',))
        self.assertEqual(b.advance(1101), ())
        self.assertEqual(a.advance(1200, event='cancel'), ('cancelled',))
        self.check(b, 'b', 3600, 'pending', False)
        self.assertEqual(b.advance(1601), ('prompt',))
        self.assertEqual(b.advance(3100), ())
        self.assertEqual(b.advance(3600), ('timeout',))
        self.check(b, 'b', 3600, 'timed_out', True)
        self.check(a, 'a', 3100, 'cancelled', True)

    def test_r085_custom_timeout_and_blocked_speech(self):
        for duration in (1, 800, 1001, 1002, 1800, 3000):
            for flags in ({}, {'speaking': True}, {'active': False}):
                with self.subTest(duration=duration, flags=flags):
                    t = self.timer('a', 200, timeout_ms=duration)
                    end = 200 + duration
                    self.assertEqual(t.advance(end - 1, speaking=True), ())
                    self.check(t, 'a', end, 'pending', False)
                    self.assertEqual(t.advance(end, **flags), ('timeout',))
                    self.check(t, 'a', end, 'timed_out', False)

    def test_r085_invalid_constructor(self):
        for field, values in (('tool_call_id', ('', None, 1)), ('sent_ms', (-1, 1.5, True, '0', None)),
                              ('timeout_ms', (-1, 0, 3001, 1.5, True, '800', None))):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.timer(**{'tool_call_id': 'a', 'sent_ms': 0, field: value})

    def test_r085_r086_invalid_input_is_atomic(self):
        for now, flags in ((-1, {}), (99, {}), (1099, {'event': 'cancel'}), (1200.5, {}),
                           ('1200', {}), (None, {}), (3100, {'event': 'unknown'}),
                           (1300, {'event': None}), (1300, {'active': 1}), (1300, {'speaking': 'no'})):
            with self.subTest(now=now, flags=flags):
                t = self.timer('a', 100)
                self.assertEqual(t.advance(1100), ())
                with self.assertRaises(ValueError):
                    t.advance(now, **flags)
                self.check(t, 'a', 3100, 'pending', False)
                with self.assertRaises(ValueError):
                    t.advance(1099)
                self.assertEqual(t.advance(1101), ('prompt',))
                self.assertEqual(t.advance(3100), ('timeout',))

    def test_r085_clock_starts_at_send_and_survives_completion(self):
        t = self.timer('a', 100)
        with self.assertRaises(ValueError):
            t.advance(99)
        self.check(t, 'a', 3100, 'pending', False)
        self.assertEqual(t.advance(100, event='response'), ('completed',))
        for now, event in ((99, 'tick'), (101, 'unknown')):
            with self.subTest(now=now, event=event):
                with self.assertRaises(ValueError):
                    t.advance(now, event=event)
                self.check(t, 'a', 3100, 'completed', False)

    def test_r085_r086_read_only_properties(self):
        for name, value in (('tool_call_id', 'b'), ('deadline_ms', 1), ('state', 'completed'),
                            ('prompt_emitted', True)):
            with self.subTest(name=name):
                t = self.timer('a', 0)
                with self.assertRaises(AttributeError):
                    setattr(t, name, value)
                self.check(t, 'a', 3000, 'pending', False)
