"""Этап 15: первый конфликт, противоречивая отмена и отзыв на границе срока."""
import unittest
from contextlib import closing

import test_resources
from test_time_settings import at
from agrobot.commands import cancel_plans


class TransitionTests(unittest.TestCase):
    def fixture(self, limit=2):
        f = test_resources.ResourceTests()
        self.addCleanup(f.doCleanups)
        f.fresh(manager=limit)
        return f

    def test_active_lock_timer(self):
        for stage in ('reserved', 'started', 'connected'):
            with self.subTest(stage=stage):
                f = self.fixture()
                first, = f.group('x', [1])
                waiting, = f.group('y', [1], 'C2')
                f.ok(first)
                if stage != 'reserved':
                    f.dispatch(first)
                    f.line(first, 'dial_started')
                if stage == 'connected':
                    f.line(first, 'answered')
                self.assertEqual(f.job(first)['state'], stage)
                result = f.tick(waiting)
                self.assertEqual((result['reason'], result['next_check_at']),
                                 ('contact_locked', at(12, 15)))
                if stage == 'reserved':
                    f.release(first)
                elif stage == 'started':
                    f.line(first, 'busy')
                f.now = at(12, 14, 59)
                f.deny(waiting)
                self.assertFalse(f.snap(waiting)['attempts'])
                f.now = at(12, 15)
                check = f.tick(waiting)
                self.assertEqual(check['checked_at'], f.now)
                if stage == 'connected':
                    self.assertEqual(check['next_check_at'], at(12, 30))
                elif stage == 'reserved':
                    f.ok(waiting)

    def test_contradictory_cancel(self):
        for banned in (False, True):
            for contradiction in (False, True):
                with self.subTest(banned=banned, contradiction=contradiction):
                    f = self.fixture(1)
                    j, other = f.group('x', [1, 2])
                    f.ok(j)
                    f.dispatch(j, 'unknown')
                    actor, scope, cid = f.jobs[j]
                    claim = f.claim(j)
                    proof = dict(proven=True, line_id='line-' + j, claim_version=claim[1],
                                 reservation_id=f.job(j)['reservation_id'])
                    if contradiction:
                        event = dict(scope=scope, event_id='answer', status='answered',
                                     line_id=proof['line_id'], attempt_id=f.job(j)['attempt_id'],
                                     occurred_at=f.now.isoformat(), source='adapter', profile_id='pbx')
                        with closing(f.store(f.path, f.clock)) as store:
                            self.assertEqual(store.on_call_event(actor, event)['outcome'], 'reconcile')
                    if banned:
                        with closing(f.connect(f.path)) as db, db:
                            db.execute('BEGIN IMMEDIATE')
                            source = db.execute('''SELECT * FROM recipients JOIN campaign_contacts
                                USING(recipient_id) WHERE contact_id=?''', (cid,)).fetchone()
                            cancel_plans(db, source)
                        self.assertEqual(f.job(j)['state'], 'cancelled')
                    f.used(j, 1)
                    f.execute(j, f.command(j, 'cancel_before_start', **proof))
                    if contradiction:
                        held = f.claim(j)
                        used = f.resources(j)['manager']['used']
                        result = f.execute(other, f.command(other))
                        self.assertEqual((held, used, result['outcome'] == 'applied'), (claim, 1, False))
                        f.used(j, 1)
                    else:
                        f.used(j, 0)
                        if not banned:
                            # После доказанной отмены первый job снова готов и старше.
                            f.available(j, False)
                        f.ok(other)

    def test_expired_priority(self):
        for promised in (True, False):
            for instant in (at(12, 9, 59), at(12, 10), at(12, 10, 1)):
                with self.subTest(promised=promised, instant=instant):
                    f = self.fixture()
                    # При равных основаниях a-01 выше z-02 по job_id.
                    end = at(13) if promised else at(12, 10)
                    early, = f.group('a', [1], slot=at(12, 5) if promised else None,
                                     lateness_minutes=5, ends_at=end.isoformat())
                    normal, = f.group('z', [2], 'C2')
                    f.now = at(12, 5)
                    f.ok(early)
                    f.ok(normal)
                    keep = f.claim(normal)
                    f.now = instant
                    f.change(normal, 1)
                    states = (f.job(early)['state'], f.job(normal)['state'])
                    if instant < at(12, 10):
                        self.assertEqual(states, ('reserved', 'waiting'))
                    else:
                        self.assertEqual(states, ('cancelled', 'reserved'))
                        self.assertIsNone(f.claim(early)[0])
                        self.assertEqual(f.claim(normal), keep)
                        self.assertEqual(f.snap(early)['cards'][0]['action'], 'manager_review')
                        with closing(f.connect(f.path)) as db:
                            self.assertIsNone(db.execute('SELECT 1 FROM active_plans WHERE contact_id=?',
                                                         (f.jobs[early][2],)).fetchone())
                    self.assertEqual(f.resources(normal)['manager']['used'], 1)
