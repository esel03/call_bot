"""M-33/34, F5a–c: оба порядка входа в дополнение к гонке ResourceTests."""
import unittest
from datetime import datetime

from test_queue_fairness import fixture, select


class TwoPlacesTests(unittest.TestCase):
    def refused(self, f, job, reason, limiter):
        cmd = f.command(job)
        before, claim, pick = f.snap(job), f.claim(job), select(f)
        receipt = f.execute(job, cmd)
        self.assertEqual(receipt['outcome'], 'blocked')
        after = f.snap(job)
        row, = after['admission_decisions'][len(before['admission_decisions']):]
        self.assertEqual((row['job_id'], row['decision'], row['reason'], row['limiter']),
                         (job, 'hold', reason, limiter))
        self.assertEqual((row['spent_before'], row['spent_after']), (0, 0))
        for key in ('resources', 'reservations', 'attempts', 'calls', 'cards', 'run'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(f.claim(job), claim)
        self.assertIsNone(claim[0])
        self.assertIsNone(f.job(job)['reservation_id'])
        self.assertEqual(f.job(job)['state'], 'waiting')
        self.assertEqual(select(f), pick)
        return cmd, receipt

    def reserve(self, f, job, version):
        pick = select(f)
        self.assertEqual((pick['job_id'], pick['queue_version']), (job, version))
        claim = f.claim(job)
        f.ok(job, reservation_id='new-' + job)
        self.assertEqual(f.claim(job), (f.jobs[job][2], claim[1] + 1))
        self.assertEqual(f.job(job)['reservation_id'], 'new-' + job)
        row = f.snap(job)['admission_decisions'][-1]
        self.assertEqual((row['job_id'], row['decision'], row['reason']), (job, 'ready', 'eligible'))
        audit = row['versions']
        scope = f.jobs[job][1]
        self.assertEqual(audit['cursor'], [scope['owner_id'], scope['campaign_id']])
        self.assertEqual((audit['queue'], audit['weight'], audit['remaining']), (version, 1, 0))

    def test_both_orders_and_replay(self):
        for first in ('A', 'B'):
            with self.subTest(first=first):
                f = fixture(self, manager=2)
                # Порядок создания и имена запусков не задают очередь кампаний.
                b, = f.group('x', [3], 'B')
                waiting, a = f.group('y', [2, 1], 'A')
                self.assertEqual(f.free(a), 2)
                version = select(f)['queue_version']
                if first == 'B':
                    cmd, receipt = self.refused(f, b, 'queue_priority', 'queue')
                    f.used(b, 0)
                self.reserve(f, a, version)
                self.assertEqual(f.free(b), 1)
                if first == 'B':
                    before = f.snap(a), f.snap(b), f.claim(b), select(f)
                    self.assertEqual(f.execute(b, cmd), receipt)
                    self.assertEqual((f.snap(a), f.snap(b), f.claim(b), select(f)), before)
                self.refused(f, waiting, 'queue_priority', 'queue')
                self.reserve(f, b, version + 1)
                manager = f.resources(a)['manager']
                self.assertEqual(manager['used'], 2)
                self.assertIsNone(select(f))
                self.refused(f, waiting, 'capacity', manager['resource_key'])
                for job in (a, b):
                    f.dispatch(job)
                    f.line(job, 'dial_started')
                for job in (a, b):
                    snap = f.snap(job)
                    attempt, = snap['attempts']
                    self.assertEqual(datetime.fromisoformat(attempt['started_at']), f.now)
                    self.assertIsNone(attempt['ended_at'])
                    self.assertEqual(snap['run']['spent'], 1)
                    self.assertEqual(f.claim(job)[0], f.jobs[job][2])
                self.assertEqual(f.free(waiting), 0)
                f.line(b, 'busy')
                self.assertIsNone(f.claim(b)[0])
                self.assertEqual(f.free(waiting), 1)
                self.reserve(f, waiting, version + 2)
                self.assertEqual(f.claim(a)[0], f.jobs[a][2])
                self.assertEqual(f.resources(a)['manager']['used'], 2)
                f.dispatch(waiting)
                f.line(waiting, 'dial_started')
                for job in (a, waiting):
                    f.line(job, 'answered')
                self.assertCountEqual([c['attempt_id'] for c in f.snap(a)['calls']],
                                      [f.job(j)['attempt_id'] for j in (a, waiting)])
                self.assertEqual(f.resources(a)['manager']['used'], 2)
