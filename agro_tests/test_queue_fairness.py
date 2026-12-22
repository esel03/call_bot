"""M-33/34, AC-MP-08. Только подтверждённые исходы синтетической линии."""
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import test_resources
from agrobot import scheduler
from agrobot.commands import cancel_plans
from test_promises import policy, settings
from test_time_settings import at


def fixture(case, **limits):
    f = test_resources.ResourceTests()
    case.addCleanup(f.doCleanups)
    f.fresh(**limits)
    return f


def select(f):
    with closing(f.connect(f.path)) as db:
        f.assertTrue(hasattr(scheduler, 'select_next'), 'нет scheduler.select_next')
        return scheduler.select_next(db, f.now)


def ban(f, j):
    with closing(f.connect(f.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        source = db.execute('SELECT * FROM recipients JOIN campaign_contacts USING(recipient_id) '
                            'WHERE contact_id=?', (f.jobs[j][2],)).fetchone()
        cancel_plans(db, source, now=f.now.isoformat())


def finish(f, j, status):
    f.dispatch(j)
    f.line(j, 'dial_started')
    f.line(j, 'ringing')
    f.line(j, status)
    if status in ('busy', 'no_answer'):
        retry, = [r['job_id'] for r in f.snap(j)['jobs'] if r['basis'] == 'retry'
                  and r['contact_id'] == f.jobs[j][2] and r['state'] == 'waiting']
        f.jobs[retry] = f.jobs[j]
        return retry


class FairnessTests(unittest.TestCase):
    def chosen(self, f, j):
        pick = select(f)
        self.assertIsInstance(pick, dict)
        for field, value in dict(f.jobs[j][1], job_id=j).items():
            self.assertEqual(pick[field], value, pick)
        self.assertEqual(select(f), pick)
        self.assertIsNone(f.claim(j)[0])
        return pick['queue_version']

    def test_weighted_restart(self):
        f = fixture(self, platform=1)
        b = f.group('b', range(11, 17), 'B')
        delivery = dict(policy(), weight=2)
        a = f.group('a', [1], 'A', delivery=delivery) + f.group('z', range(2, 7), 'A', delivery=delivery)
        versions = []
        for j in (a[0], a[1], b[0], a[2], a[3], b[1]):
            versions.append(self.chosen(f, j))
            f.ok(j)
            self.assertIsNone(select(f))
            f.used(j, 1)
            row = f.snap(j)['admission_decisions'][-1]
            self.assertEqual((row['job_id'], row['decision'], row['reason']), (j, 'ready', 'eligible'))
            self.assertEqual((row['spent_before'], row['spent_after']), (0, 0))
            finish(f, j, 'failed')
            f.used(j, 0)
        self.assertEqual(len(set(versions)), 6)
        for j, weight in ((a[0], 2), (b[0], 1)):
            audit = f.snap(j)['admission_decisions'][0]['versions']
            self.assertIn('cursor', str(audit))
            self.assertIn('weight', str(audit))
            self.assertIn('queue', str(audit))
            self.assertEqual(f.snap(j)['run']['delivery'].get('weight', 1), weight)

    def test_skip_and_restore(self):
        for reason in ('did', 'capacity_available', 'contact_locked'):
            with self.subTest(reason=reason):
                f = fixture(self)
                if reason == 'contact_locked':
                    h, = f.group('h', [1], 'C0')
                    f.ok(h)
                a, = f.group('a', [1], delivery=dict(policy(), weight=2))
                b, = f.group('b', [2], 'C2')
                def poll(n):
                    facts = {'resources': ['did'], 'capacities': {'did': n}} if reason == 'did' else {}
                    if reason == 'capacity_available':
                        facts[reason] = bool(n)
                    with closing(f.connect(f.path)) as db:
                        return scheduler.tick(db, f.jobs[a][1], a, dict(policy(), weight=2), settings(), facts, f.now)
                self.assertEqual(poll(0)['reason'], 'contact_locked' if reason == 'contact_locked' else 'capacity')
                row = f.snap(a)['admission_decisions'][-1]
                self.assertTrue(row['limiter'])
                if reason != 'contact_locked':
                    self.assertEqual(row['limiter'], reason)
                before = f.claim(a)
                self.chosen(f, b)
                f.ok(b)
                self.assertEqual(f.claim(a), before)
                self.assertFalse(f.snap(a)['reservations'])
                f.release(b)
                if reason == 'contact_locked':
                    f.ok(h, 'pause')
                    f.now = at(12, 15)
                self.assertEqual(poll(1)['decision'], 'ready')
                self.chosen(f, a)
                f.ok(a)
                f.release(a)
                self.chosen(f, a)

    def test_class_due_and_id(self):
        f = fixture(self, platform=1)
        delivery = dict(policy(), weight=12)
        retries = []
        for i, minute in enumerate((0, 5, 5, 6, 8)):
            f.now = at(12, minute)
            j, = f.group(f'r{i}', [i + 1], delivery=delivery)
            f.ok(j)
            retries.append(finish(f, j, 'busy' if i else 'no_answer'))
        initial, = f.group('initial', [10], delivery=delivery)
        f.now = at(12, 11)
        for j in [*sorted(retries[1:3]), retries[3], retries[0], initial]:
            self.chosen(f, j)
            f.ok(j)
            finish(f, j, 'failed')
        self.assertIsNone(select(f))
        f.now = at(12, 13)
        self.chosen(f, retries[4])

    def test_displaced_after_round(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                f = fixture(self, platform=1)
                retries = []
                for i in (1, 2, 3):
                    j, = f.group(str(i), [i])
                    f.ok(j)
                    retries.append(finish(f, j, 'busy'))
                old, = f.group('z', [4])
                f.now = at(12, 1)
                f.group('a', [5])
                f.now = at(12, 5)
                first, second, _ = sorted(retries)
                self.chosen(f, first)
                f.ok(first)
                finish(f, first, 'failed')
                if cancelled:
                    ban(f, old)
                p, = f.group('p', [6], 'C2', slot=at(12, 6))
                f.now = at(12, 6)
                f.deny(second if cancelled else old)
                f.ok(p)
                f.ok(p, 'cancel_slot')
                self.chosen(f, second if cancelled else old)
                f.ok(second if cancelled else old)

    def test_addressed_bypass(self):
        for neighbor in (False, True):
            with self.subTest(neighbor=neighbor):
                f = fixture(self, platform=1)
                a, late = f.group('a', [1, 2])
                b, = f.group('b', [3], 'C2')
                j = b if neighbor else late
                f.deny(j)
                self.assertEqual(f.snap(j)['run']['spent'], 0)
                self.assertFalse(f.snap(j)['reservations'])
                self.assertIsNone(f.claim(j)[0])
                self.assertEqual(f.job(j)['state'], 'waiting')
                f.ok(a)
                f.release(a)
                f.ok(b)

    def test_abort_does_not_move_cursor(self):
        f = fixture(self, platform=1)
        a, = f.group('a', [1])
        b, = f.group('b', [2], 'C2')
        cmd = f.command(a)
        before = f.snap(a), f.claim(a)
        with closing(f.connect(f.path)) as db:
            db.execute("""CREATE TRIGGER qa_abort BEFORE INSERT ON attempt_events
                          WHEN NEW.kind='reserve' BEGIN SELECT RAISE(ABORT,'qa_abort'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa_abort'):
                f.execute(a, cmd)
            db.execute('DROP TRIGGER qa_abort')
        self.assertEqual((f.snap(a), f.claim(a)), before)
        self.assertEqual(f.execute(a, cmd)['outcome'], 'applied')
        f.release(a)
        self.chosen(f, b)

    def test_racing_reserve_replay(self):
        f = fixture(self, platform=1)
        a, = f.group('a', [1], delivery=dict(policy(), weight=2))
        b, = f.group('b', [2], 'C2')
        version = self.chosen(f, a)
        gate = Barrier(2, timeout=10)
        cmds = [f.command(a, reservation_id=rid) for rid in ('one', 'two')]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda cmd: f.execute(a, cmd, gate), cmds))
        winner, = [i for i, r in enumerate(results) if r['outcome'] == 'applied']
        f.used(a, 1)
        before = f.snap(a)
        self.assertEqual(len(before['reservations']), 1)
        self.assertEqual(f.execute(a, cmds[winner]), results[winner])
        self.assertEqual(f.snap(a), before)
        f.release(a)
        self.assertNotEqual(self.chosen(f, a), version)
        f.ok(a, reservation_id='three')
        f.release(a)
        self.chosen(f, b)
