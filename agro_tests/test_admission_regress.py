"""Этап 15: регрессии допуска M-28, N-10 и отзыва M-31."""
import unittest
from contextlib import closing

import test_resources
from test_promises import policy, settings
from test_time_settings import at
from agrobot import resources
from agrobot.registry import PhoneRegistry
from agrobot.scheduler import tick


class AdmissionTests(unittest.TestCase):
    def fixture(self):
        f = test_resources.ResourceTests()
        self.addCleanup(f.doCleanups)
        f.fresh(manager=2)
        return f

    def poll(self, f, j, minutes=5, **facts):
        with closing(f.connect(f.path)) as db:
            return tick(db, f.jobs[j][1], j, policy(), settings(minutes), facts, f.now)

    def test_release_bound(self):
        for bound in (None, at(12, 5)):
            with self.subTest(bound=bound):
                f = self.fixture()
                j, = f.group('x', [1])
                decision = self.poll(f, j, released_at=bound)
                self.assertIn(decision['decision'], ('hold', 'wait'))
                f.deny(j)
                f.used(j, 0)
                f.now = at(12, 5)
                self.assertEqual(self.poll(f, j, released_at=f.now)['decision'], 'ready')
                f.ok(j)

    def legacy(self, f):
        actor = dict(owner_id='A', campaign_id='C2')
        with closing(PhoneRegistry(f.path, f.clock)) as registry:
            cid = registry.attach(**actor, raw_phone='+44 20 7946 0001')[1]
        j = 'old'
        f.jobs[j] = actor, dict(actor, run_id='legacy'), cid
        f.ok(j, 'create_run', selection=[cid], starts_at=f.now.isoformat(), profile_id='pbx',
             source='adapter', attempt_limit=2, busy_minutes=5, no_answer_minutes=9, pause_minutes=0)
        f.ok(j, 'create_job', contact_id=cid, card=dict(activity='active', stage='Б2'),
             basis='initial', plan_version=1, due_at=f.now.isoformat())
        return j

    def test_legacy_exclusion(self):
        for legacy_first in (True, False):
            with self.subTest(legacy_first=legacy_first):
                f = self.fixture()
                old = self.legacy(f)
                new, other = f.group('x', [1, 2])
                first, second = (old, new) if legacy_first else (new, old)
                f.ok(first)
                f.dispatch(first)
                f.line(first, 'dial_started')
                f.line(first, 'answered')
                self.assertEqual(f.job(first)['state'], 'connected')
                f.deny(second)
                f.ok(other)
                self.assertEqual(f.job(first)['state'], 'connected')

    def test_cancel_generation(self):
        f = self.fixture()
        j, = f.group('x', [1])
        f.ok(j)
        f.dispatch(j, 'unknown')
        proof = dict(proven=True, line_id='line-' + j, claim_version=f.claim(j)[1],
                     reservation_id=f.job(j)['reservation_id'])
        f.ok(j, 'cancel_before_start', **proof)
        f.used(j, 0)
        f.ok(j, reservation_id='second')
        f.ok(j, 'admit')
        f.ok(j, 'dispatch', line_id='second-line', result='unknown')
        claim = f.claim(j)
        self.assertGreater(claim[1], proof['claim_version'])
        f.execute(j, f.command(j, 'cancel_before_start', **proof))
        self.assertEqual((f.job(j)['state'], f.claim(j)), ('dispatched', claim))
        f.used(j, 1)
        f.ok(j, 'cancel_before_start', proven=True, line_id='second-line',
             claim_version=claim[1], reservation_id='second')
        f.used(j, 0)

    def test_direct_version(self):
        f = self.fixture()
        j, = f.group('x', [1])
        initial = f.snap(j)['version']
        versions = []
        for operation in (resources.reserve, resources.release, resources.reserve):
            args = (f.claim(j)[1],) if operation is resources.release else ()
            with closing(f.connect(f.path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                run = db.execute('SELECT * FROM attempt_runs WHERE run_id=?', ('x',)).fetchone()
                job = db.execute('SELECT * FROM attempt_jobs WHERE run=? AND job_id=?',
                                 (run['id'], j)).fetchone()
                self.assertEqual(operation(db, run, job, 'same', *args, f.now), 'applied')
            versions.append(f.snap(j)['version'])
            if operation is resources.release:
                self.assertEqual(versions, [initial + 1, initial + 2])
        self.assertEqual(versions[-1], initial + 3)
        self.assertCountEqual([r['admission_version'] for r in f.snap(j)['reservations']],
                              [initial + 1, initial + 3])
        f.release(j)
        self.assertEqual(f.snap(j)['version'], initial + 4)

    def test_expired_release(self):
        for revoke in (False, True):
            for promised, instant in ((True, at(12, 10)), (True, at(12, 10, 1)), (False, at(13))):
                with self.subTest(revoke=revoke, promised=promised, instant=instant):
                    f = self.fixture()
                    j, = f.group('x', [1], slot=at(12, 5) if promised else None,
                                 lateness_minutes=5, ends_at=at(13).isoformat())
                    if revoke:
                        other, = f.group('y', [2], 'C0')  # сосед занимает место до C1
                        f.ok(other)
                        f.dispatch(other, 'unknown')
                    f.now = at(12, 5)
                    f.ok(j)
                    f.now = instant
                    if revoke:
                        f.change(other, 1)
                        self.assertEqual(f.job(other)['state'], 'dispatched')
                    else:
                        f.release(j)
                    self.assertIsNone(f.claim(j)[0])
                    card = f.snap(j)['cards'][0]
                    with closing(f.connect(f.path)) as db:
                        plans = db.execute('SELECT job_id FROM active_plans WHERE contact_id=?',
                                           (f.jobs[j][2],)).fetchall()
                    self.assertEqual((f.job(j)['state'], card.get('action'), len(plans)),
                                     ('cancelled', 'manager_review', 0))
                    if promised:
                        self.assertIs(card.get('urgent'), True)

    def test_effective_priority(self):
        f = self.fixture()
        a, = f.group('a', [1], slot=at(12, 5), lateness_minutes=5)
        b, = f.group('b', [2], 'C2', slot=at(12, 6), lateness_minutes=5)
        f.now = at(12, 5)
        f.ok(a)
        f.now = at(12, 6)
        f.ok(b)
        # D(a) = 12:10, D(b) меняется с 12:11 на 12:08 после резервирования.
        self.poll(f, b, minutes=2)
        self.assertEqual([f.job(j)['state'] for j in (a, b)], ['reserved', 'reserved'])
        f.change(a, 1)
        self.assertEqual([f.job(j)['state'] for j in (a, b)], ['waiting', 'reserved'])
        self.assertEqual((f.claim(a)[0], f.claim(b)[0]), (None, f.jobs[b][2]))
