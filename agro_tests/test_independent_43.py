import unittest

from agrobot.series import Series, analyze, bound, latency, matrix, paired, percentile


class IncompleteSeries(unittest.TestCase):
    def test_empty_vs_started_without_receiver(self):
        series = Series('Т', 'single', {})
        self.assertEqual(analyze(series.data)['status'], 'не запускалось')
        series.mark('start')
        report = analyze(series.data)
        self.assertEqual(report['status'], 'не подтверждено')
        self.assertIn('calibration', report['unconfirmed'])
        self.assertIn('sample_size_or_balance', report['unconfirmed'])
        self.assertEqual(report['system_misses'], [])
        for field in ('rank', 'p90_ns', 'goal_percent'):
            self.assertIsNone(report['latency'][field])
        for field in ('stop_max_ns', 'clear_max_ns'):
            self.assertIsNone(report[field])

    def test_rank_on_actual_marks_without_counting_them_as_replies(self):
        series = Series('Т', 'same', {})
        marks = [series.mark('checkpoint') for _ in range(30)]
        self.assertEqual(percentile(marks[::-1]), (27, marks[26]))
        report = analyze(series.data)
        self.assertEqual(report['latency']['n'], 0)
        self.assertEqual(report['status'], 'не подтверждено')

    def test_uncertainty_at_policy_limits(self):
        for limit in (500_000_000, 2_000_000_000):
            self.assertEqual(bound(limit, 0, limit), 'пройдено')
            self.assertEqual(bound(limit, 1, limit), 'не подтверждено')
            self.assertEqual(bound(limit + 1, 0, limit), 'нарушение')
            self.assertEqual(bound(limit, False, limit), 'не подтверждено')
        with self.assertRaises(ValueError):
            latency([], False)
        self.assertIsNone(latency([], 0)['goal_percent'])

    def test_repeat_cannot_replace_first_or_fill_other_route(self):
        first = Series('Т', 'dual', {})
        repeat = Series('Т', 'dual', {})
        first.mark('start')
        table = matrix([first.data, repeat.data])
        cell = table['Т']['dual']
        self.assertEqual(cell['status'], 'не подтверждено')
        self.assertEqual([r['run_id'] for r in cell['runs']], [first.data['run_id'], repeat.data['run_id']])
        self.assertEqual(table['Л']['dual'], {'status': 'не запускалось', 'runs': []})
        self.assertEqual(table['Т']['campaigns']['runs'], [])
        with self.assertRaises(ValueError):
            matrix([first.data, first.data])

    def test_unfinished_background_is_not_baseline_or_comparison(self):
        base = Series('Л', 'campaigns', {})
        slow = Series('Л', 'campaigns', {}, variant='slow')
        base.mark('start')
        slow.mark('start')
        with self.assertRaises(ValueError):
            matrix([base.data, slow.data])
        with self.assertRaisesRegex(ValueError, 'incomplete evidence'):
            paired(base.data, slow.data)
