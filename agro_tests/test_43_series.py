import json
from pathlib import Path
import tempfile
import unittest

from agrobot.series import FAIL, MS, NOT_RUN, PASS, UNKNOWN, Series, analyze, bound, latency, matrix


class SeriesTests(unittest.TestCase):
    def test_order_statistic_not_interpolation_or_goal_gate(self):
        # Arithmetic boundary vectors, not receiver measurements.
        values = [2000 * MS + 1] * 3 + [2000 * MS] * 26 + [1500 * MS]
        result = latency(values, 0)
        self.assertEqual((result['rank'], result['p90_ns'], result['within_goal']), (27, 2000 * MS, 1))
        self.assertEqual(result['status'], PASS)
        self.assertEqual(latency(values, 1)['status'], UNKNOWN)
        values[3] += 1
        self.assertEqual(latency(values, 0)['status'], FAIL)
        self.assertEqual(latency(values[1:], 0)['status'], UNKNOWN)
        self.assertIsNone(latency([], 0)['goal_percent'])
        self.assertIsNone(latency([], 0)['p90_ns'])
        self.assertEqual(bound(500 * MS, 0, 500 * MS), PASS)
        self.assertEqual(bound(500 * MS + 1, 1, 500 * MS), UNKNOWN)
        self.assertEqual(bound(500 * MS + 2, 1, 500 * MS), FAIL)
        self.assertEqual(bound(False, 0, 500 * MS), UNKNOWN)

    def test_missing_is_not_zero_or_a_system_failure(self):
        series = Series('Т', 'dual', {})
        self.assertEqual(analyze(series.data)['status'], NOT_RUN)
        start = series.mark('capture')
        series.add('loss', 'interrupt', 'left', start_ns=start, sessions=[], outcome='lost')
        self.assertEqual(analyze(series.data)['status'], UNKNOWN)
        series.add('skip', 'knowledge', 'right', start_ns=None, sessions=[], outcome='system_miss')
        result = analyze(series.data)
        self.assertEqual(result['system_misses'], ['skip'])
        self.assertIn('loss', result['unconfirmed'])
        self.assertEqual(result['status'], FAIL)
        self.assertIsNone(result['clear_max_ns'])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            saved = series.save(directory)
            with self.assertRaises(FileExistsError):
                series.save(directory)
            repeat = Series('Т', 'dual', {})
            table = matrix([json.loads(saved.read_text(encoding='utf-8')), repeat.data])
            self.assertEqual(table['Т']['dual']['status'], FAIL)
            self.assertEqual(len(table['Т']['dual']['runs']), 2)
            self.assertEqual(table['Л']['dual']['status'], NOT_RUN)
            self.assertEqual(table['Т']['same']['status'], NOT_RUN)
