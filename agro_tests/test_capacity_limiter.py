"""M-28: фактический ограничитель отказа и повтор после восстановления."""
import unittest
from contextlib import closing

import test_resources
from agrobot.scheduler import tick


class LimiterTests(unittest.TestCase):
    def test_capacity_limiter(self):
        cases = (
            ('flag', dict(capacity_available=False), 'capacity_available'),
            ('zero', dict(resources=['compute'], capacities={'compute': 0}), 'compute'),
            ('unknown', dict(resources=['compute'], capacities={}), 'compute'),
            ('second', dict(resources=['platform', 'compute'],
                            capacities={'platform': 1, 'compute': 0}), 'compute'),
            ('order', dict(resources=['platform', 'compute'],
                           capacities={'platform': 0, 'compute': 0}), 'platform'),
            ('incompatible', dict(compatible=False), 'compatible'),
            ('both', dict(compatible=False, capacity_available=False), 'compatible'),
            ('busy', dict(capacity_available=False), 'manager'),
        )
        for entry in ('tick', 'reserve'):
            for case, facts, expected in cases:
                with self.subTest(entry=entry, case=case):
                    f = test_resources.ResourceTests()
                    self.addCleanup(f.doCleanups)
                    f.fresh(manager=1)
                    job, = f.group('a', [1])
                    if case == 'busy':
                        other, = f.group('b', [2], 'C0')  # занять место раньше проверяемой C1
                        f.ok(other)
                        expected = f.resources(job)['manager']['resource_key']
                    before, claim = f.snap(job), f.claim(job)
                    if entry == 'tick':
                        with closing(f.connect(f.path)) as db:
                            result = tick(db, f.jobs[job][1], job, test_resources.policy(),
                                          test_resources.settings(), facts, f.now)
                        self.assertEqual(result['decision'], 'hold')
                    else:
                        f.deny(job, **facts)
                    after = f.snap(job)
                    self.assertEqual(f.claim(job), claim)
                    for key in ('resources', 'reservations', 'attempts', 'calls', 'cards'):
                        self.assertEqual(after[key], before[key], key)
                    refusal, = after['admission_decisions'][len(before['admission_decisions']):]
                    reason = 'incompatible' if expected == 'compatible' else 'capacity'
                    self.assertEqual((refusal['job_id'], refusal['decision'], refusal['reason']),
                                     (job, 'hold', reason))
                    if case == 'busy':
                        f.release(other)
                    restored = dict(compatible=True, capacity_available=True,
                                    capacities={'platform': 1, 'compute': 1})
                    if entry == 'tick':
                        with closing(f.connect(f.path)) as db:
                            result = tick(db, f.jobs[job][1], job, test_resources.policy(),
                                          test_resources.settings(), restored, f.now)
                        self.assertEqual(result['decision'], 'ready')
                        f.used(job, 0)
                    f.ok(job, **restored)
                    self.assertEqual(f.snap(job)['admission_decisions'][-1]['reason'], 'eligible')
                    self.assertIsNotNone(f.claim(job)[0])
                    f.used(job, 1)
                    self.assertEqual(refusal['limiter'], expected)
