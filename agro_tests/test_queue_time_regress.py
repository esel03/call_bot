"""N-09, P5–P6: версия TIME владельца и независимые факты допуска."""
import unittest
from contextlib import closing
from datetime import datetime

import test_commands
from agrobot.delivery import update_time
from agrobot.registry import PhoneRegistry
from agrobot.scheduler import tick
from test_queue_fairness import fixture, finish, select
from test_promises import policy, settings
from test_time_settings import at


def poll(f, j, time, delivery=None, **facts):
    with closing(f.connect(f.path)) as db:
        return tick(db, f.jobs[j][1], j, delivery or policy(), time, facts, f.now)


def last(f, j):
    with closing(f.connect(f.path)) as db:
        return dict(db.execute('SELECT * FROM admission_decided WHERE job_id=? ORDER BY rowid DESC',
                               (j,)).fetchone())


class QueueTimeTests(unittest.TestCase):
    def blocked(self, f, j, stage, spent=0):
        cmd = (f.command(j, 'dispatch', line_id='early', result='accepted')
               if stage == 'dispatch' else f.command(j, reservation_id='early'))
        receipt = f.execute(j, cmd)
        self.assertNotEqual(receipt['outcome'], 'applied', (cmd['kind'], f.now, receipt))
        self.assertIsNone(select(f))
        self.assertIsNone(f.claim(j)[0])
        f.used(j, 0)
        snap = f.snap(j)
        self.assertEqual((f.job(j)['state'], f.job(j)['reservation_id']), ('waiting', None))
        self.assertEqual((snap['run']['spent'], snap['calls']), (spent, []))
        self.assertEqual(sum(a['dispatched_at'] is not None for a in snap['attempts']), spent)

    def recover(self, f, j):
        self.assertEqual(select(f)['job_id'], j)
        f.ok(j, reservation_id='fresh')
        f.dispatch(j)
        self.assertEqual(f.job(j)['state'], 'dispatched')

    def test_owner_time(self):
        for stage in ('reserve', 'dispatch', 'retry'):
            with self.subTest(stage=stage):
                f = fixture(self)
                j, = f.group('b', [1], 'B', delivery=policy())
                old = update_time(settings(), {'cross_campaign_minutes': 30}, 4)
                if stage == 'retry':
                    fresh = update_time(old, {'pause_minutes': 20}, 5)
                    self.assertEqual(poll(f, j, fresh)['decision'], 'ready')
                    f.ok(j)
                    j = finish(f, j, 'busy')
                    f.now = at(12, 5)
                    self.assertIsNone(select(f))
                    poll(f, j, old)
                    due, limiter = at(12, 20), 'pause_minutes'
                else:
                    actor = dict(owner_id='A', campaign_id='A')
                    source = test_commands.Fixture()
                    with closing(PhoneRegistry(f.path, f.clock)) as reg:
                        cid = reg.attach(**actor, raw_phone='+44 20 7946 0001')[1]
                        source.now = f.now
                        claim = source.cmd('foreign', 0, 'claim', actor, cid)
                        claim['occurred_at'] = f.now.isoformat()
                        self.assertEqual(reg.claim(actor, claim)['outcome'], 'applied')
                        self.assertEqual(poll(f, j, old)['reason'], 'contact_locked')
                        source.now = f.now = at(12, 5)
                        end = source.cmd('end', 1, 'release', actor, cid, claim_version=1,
                                         ended_at=f.now.isoformat(), human=True)
                        end['occurred_at'] = f.now.isoformat()
                        self.assertEqual(reg.release(actor, end)['outcome'], 'applied')
                    f.now = at(12, 15)
                    self.assertEqual(poll(f, j, old)['dial_not_before'], at(12, 35))
                    f.now = at(12, 35)
                    self.assertEqual(poll(f, j, old)['decision'], 'ready')
                    if stage == 'dispatch':
                        f.ok(j)
                        f.ok(j, 'admit')
                    fresh = update_time(old, {'cross_campaign_minutes': 90}, 5)
                    late = dict(policy(), window_start='14:00')
                    a, = f.group('a', [2], 'A', delivery=late)
                    self.assertEqual(poll(f, a, fresh, late)['dial_not_before'], at(14))
                    due, limiter = at(13, 35), 'cross_campaign_minutes'
                self.blocked(f, j, stage, int(stage == 'retry'))
                row = last(f, j)
                self.assertEqual((row['settings_version'], row['limiter'],
                                  datetime.fromisoformat(row['dial_not_before'])), (6, limiter, due))
                f.now = due
                self.recover(f, j)

    def test_stale_time_new_facts(self):
        for stage in ('paused', 'dispatch'):
            for field, value in (('compatible', False), ('capacity_available', False),
                                 ('released_at', at(12, 10))):
                with self.subTest(stage=stage, field=field):
                    f = fixture(self)
                    j, = f.group('b', [1], delivery=policy())
                    fresh = update_time(settings(), {'pause_minutes': 5}, 4)
                    self.assertEqual(poll(f, j, fresh)['decision'], 'ready')
                    if stage == 'paused':
                        f.ok(j, 'pause', level='campaign')
                    else:
                        f.ok(j)
                        f.ok(j, 'admit')
                    poll(f, j, settings(), **{field: value})
                    if stage == 'paused':
                        f.ok(j, 'resume', level='campaign')
                    self.blocked(f, j, stage)
                    self.assertEqual(last(f, j)['settings_version'], 5)
                    if field == 'released_at':
                        self.assertEqual(datetime.fromisoformat(last(f, j)['dial_not_before']), value)
                        f.now = value
                    else:
                        self.assertEqual(poll(f, j, fresh, **{field: True})['decision'], 'ready')
                    self.recover(f, j)
