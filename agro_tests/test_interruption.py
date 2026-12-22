"""25b,d — шкала от речи. Словарь mark/report для обмена с DEV.

active/buffer — снимок незавершённых работ и буферов; stopped/empty —
фактический выход и подтверждённая пустота; audible — дорожка получателя.
"""
import unittest


class InterruptionTimes(unittest.TestCase):
    start = 1700
    tasks = ('llm', 'tts')
    buffers = ('synthesis', 'tx', 'gateway')

    def setUp(self):
        try:
            from agrobot import interruption, interruption_target
        except ImportError as error:
            self.fail(str(error))
        self.key = interruption_target.PlaybackKey('A', 't', 'r', 7)
        self.trace = interruption.InterruptionTrace

    def episode(self, tasks):
        trace = self.trace(self.key, self.start)
        for name in tasks:
            trace.mark('active', self.start, component=name)
        for name in self.buffers:
            trace.mark('buffer', self.start, component=name)
        return trace

    def test_each_deadline_and_order(self):
        for slow in self.tasks + self.buffers:
            for delay in (499, 500, 501):
                for tasks_first in (True, False):
                    with self.subTest(component=slow, delay=delay, tasks_first=tasks_first):
                        trace = self.episode(self.tasks)
                        first = self.tasks if tasks_first else self.buffers
                        second = self.buffers if tasks_first else self.tasks
                        # Keep just one outlier; reverse the fast groups independently.
                        order = [n for n in first + second if n != slow] + [slow]
                        times = {n: 100 + i * 30 for i, n in enumerate(order)}
                        times[slow] = delay
                        for name in order:
                            kind = 'stopped' if name in self.tasks else 'empty'
                            trace.mark(kind, self.start + times[name], component=name)
                        trace.mark('audible', self.start + 640)
                        result = trace.report()
                        self.assertEqual(result['speech_started_ms'], self.start)
                        self.assertEqual(result['elapsed_ms'], times)
                        self.assertEqual(result['at_ms'], {k: self.start + v for k, v in times.items()})
                        self.assertCountEqual(result['violations'], [slow] if delay > 500 else [])
                        self.assertFalse(result['missing'])
                        self.assertEqual(result['tail_ms'], 640)
                        self.assertEqual(result['last_audible_ms'], self.start + 640)

    def test_missing_is_not_zero(self):
        for absent in self.tasks + self.buffers:
            with self.subTest(absent=absent):
                trace = self.episode(self.tasks)
                for name in self.tasks + self.buffers:
                    if name != absent:
                        trace.mark('stopped' if name in self.tasks else 'empty',
                                   self.start + 10, component=name)
                result = trace.report()
                self.assertIn(absent, result['missing'])
                self.assertIsNone(result['elapsed_ms'].get(absent))
                self.assertIsNone(result['tail_ms'])
                trace.mark('stopped' if absent in self.tasks else 'empty',
                           self.start + 501, component=absent)
                self.assertNotIn(absent, trace.report()['missing'])
                self.assertCountEqual(trace.report()['violations'], [absent])

    def test_ready_phrase_and_last_audible(self):
        trace = self.episode(())
        for name in self.buffers:
            trace.mark('empty', self.start + 500, component=name)
        result = trace.report()
        self.assertEqual(result['elapsed_ms'], dict.fromkeys(self.buffers, 500))
        self.assertIsNone(result['tail_ms'])
        self.assertIsNone(result['last_audible_ms'])
        self.assertFalse(set(self.tasks) & set(result['missing']))
        for delay in (20, 650, 310):
            trace.mark('audible', self.start + delay)
        self.assertEqual(trace.report()['tail_ms'], 650)
        self.assertFalse(trace.report()['violations'])
