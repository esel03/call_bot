"""M-28: актуальность приоритета и согласованность журнала с reserve."""
import unittest
from contextlib import closing

import test_promises
import test_resources
from agrobot.scheduler import tick
from test_time_settings import at


class DecisionTests(unittest.TestCase):
    def test_current_priority_facts(self):
        for previous in (True, False):
            with self.subTest(previous=previous):
                f = test_resources.ResourceTests()
                self.addCleanup(f.doCleanups)
                f.fresh(manager=2)
                a, = f.group('a', [1], slot=at(12, 5), lateness_minutes=5)
                b, = f.group('b', [2], 'C2', slot=at(12, 6), lateness_minutes=5)
                f.now = at(12, 6)
                with closing(f.connect(f.path)) as db:
                    old = tick(db, f.jobs[a][1], a, test_promises.policy(),
                               test_promises.settings(), dict(capacity_available=previous), f.now)
                self.assertEqual(old['reason'], 'eligible' if previous else 'capacity')
                f.used(a, 0)
                receipt = f.execute(a, f.command(a, capacity_available=True))
                decision = f.snap(a)['admission_decisions'][-1]
                self.assertEqual((receipt['outcome'], decision['reason']),
                                 ('applied', 'eligible'), decision['limiter'])
                f.ok(b)
                self.assertEqual(f.resources(a)['manager']['used'], 2)

    def test_legacy_decision(self):
        for protected in (False, True):
            with self.subTest(protected=protected):
                f = test_promises.PromiseQueueTests()
                self.addCleanup(f.doCleanups)
                f.setUp()
                f.competing_jobs(limit=1)
                f.settings['values']['protection_minutes'] = 5
                f.tick(at(18, 26) if protected else at(18, 30))
                if not protected:
                    f.apply('reserve', job_id='p', reservation_id='first')
                before = f.snap()
                resource, = before['resources']
                self.assertEqual(resource['used'], 0 if protected else 1)
                polled = f.tick(f.now, 'q')
                cmd = f.command('reserve', job_id='q', reservation_id='ordinary')
                self.assertEqual(f.db.execute(f.b, cmd)['outcome'], 'blocked')
                after = f.snap()
                for key in ('resources', 'reservations', 'attempts', 'calls', 'cards'):
                    self.assertEqual(after[key], before[key], key)
                records = after['admission_decisions'][len(before['admission_decisions']):]
                f.apply('cancel_slot', job_id='p')
                f.apply('reserve', job_id='q', reservation_id='released')
                self.assertEqual((polled['decision'], [(d['job_id'], d['decision'], d['reason'],
                                  d['limiter']) for d in records]),
                                 ('hold', [('q', 'hold', 'capacity', resource['resource_key'])] * 2))
                for d in records:
                    self.assertEqual(d['versions']['resources'][resource['resource_key']], resource['version'])
                    self.assertIn('next_check_at', d)
