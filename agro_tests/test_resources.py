"""Этап 15: M-01/27/28/31, N-10. Только локальные команды и события.
Словарь примеров: resource_limits по типам, resources — строки kind,
resource_key, version, limit, used. availability принимает строки run/job.
"""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from itertools import count
from pathlib import Path
from threading import Barrier

from test_promises import policy, revision, settings
from test_time_settings import at


KINDS = ('platform', 'compute', 'owner', 'oats', 'did', 'manager', 'campaign', 'run')


class ResourceTests(unittest.TestCase):
    def fresh(self, **limits):
        from agrobot.attempts import AttemptStore
        from agrobot.storage import connect
        self.store, self.connect = AttemptStore, connect
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'places.db')
        self.now, self.ids = at(12), count()
        self.clock = lambda: self.now
        self.limits = dict(dict.fromkeys(KINDS[:-1], 12), **limits)
        self.run_limit = self.limits.pop('run', None)
        self.jobs = {}

    def group(self, run, people, campaign='C1', owner='A', manager='M1', slot=None, **extra):
        from agrobot.registry import PhoneRegistry
        actor = dict(owner_id=owner, campaign_id=campaign)
        scope = dict(actor, run_id=run)
        with closing(PhoneRegistry(self.path, self.clock)) as reg:
            contacts = [reg.attach(**actor, raw_phone=f'+44 20 7946 {n:04d}')[1] for n in people]
        names = [f'{run}-{n:02d}' for n in people]
        for name, cid in zip(names, contacts):
            self.jobs[name] = actor, scope, cid
        if self.run_limit is not None:
            extra['limit'] = self.run_limit
        self.ok(names[0], 'create_run', selection=contacts, starts_at=self.now.isoformat(),
                manager_id=manager, did='+44' + '2079460999', profile_id='pbx', source='adapter',
                resource_limits=self.limits, attempt_limit=2, busy_minutes=5, no_answer_minutes=9,
                pause_minutes=0, protection_minutes=2, **extra)
        for name, cid in zip(names, contacts):
            card = dict(activity='active', stage='Б2')
            data = {}
            due = self.now
            if slot and name == names[0]:
                due = slot
                card.update(action='callback_evening', callback_at=slot.isoformat(), stage='Б4')
                last = revision(slot.strftime('%H:%M'), timezone='UTC', readback_ref='r', confirmation_ref='u')
                data['agreement'] = dict(agreed_at=self.now.isoformat(), revisions=[last])
            self.ok(name, 'create_job', job_id=name, contact_id=cid, card=card, plan_version=1,
                    basis=card.get('action', 'initial'), due_at=due.isoformat(), **data)
        return names

    def snap(self, j):
        actor, scope, _ = self.jobs[j]
        with closing(self.store(self.path, self.clock)) as db:
            return db.snapshot(actor, scope)

    def command(self, j, kind='reserve', **data):
        if kind not in ('create_run', 'pause', 'resume', 'set_limit'):
            data.setdefault('job_id', j)
        if kind == 'reserve':
            data.setdefault('reservation_id', 'r-' + j)
        return dict(scope=self.jobs[j][1], command_id=f'cmd{next(self.ids)}', kind=kind,
                    expected_version=0 if kind == 'create_run' else self.snap(j)['version'],
                    occurred_at=self.now.isoformat(), payload=data)

    def execute(self, j, cmd, gate=None):
        with closing(self.store(self.path, self.clock)) as db:
            if gate:
                gate.wait()
            return db.execute(self.jobs[j][0], cmd)

    def ok(self, j, kind='reserve', **data):
        r = self.execute(j, self.command(j, kind, **data))
        self.assertEqual(r['outcome'], 'applied', (j, kind, r))
        self.assertTrue(r['event_id'])
        return r

    def job(self, j):
        return next(x for x in self.snap(j)['jobs'] if x['job_id'] == j)

    def claim(self, j):
        with closing(self.connect(self.path)) as db:
            return tuple(db.execute('''SELECT holder,claim_version FROM recipients
                JOIN campaign_contacts USING(recipient_id) WHERE contact_id=?''', (self.jobs[j][2],)).fetchone())

    def resources(self, j):
        s = self.snap(j)
        self.assertIn('resources', s.keys(), 'нет реестра ресурсов в snapshot')
        rows = s['resources']
        self.assertCountEqual([row['kind'] for row in rows], KINDS if self.run_limit else KINDS[:-1])
        return {row['kind']: row for row in rows}

    def used(self, j, n):
        for kind, row in self.resources(j).items():
            self.assertEqual(row['used'], n, kind)

    def free(self, j):
        from agrobot.resources import availability
        with closing(self.connect(self.path)) as db:
            run = db.execute('SELECT * FROM attempt_runs WHERE run_id=?', (self.jobs[j][1]['run_id'],)).fetchone()
            job = db.execute('SELECT * FROM attempt_jobs WHERE run=? AND job_id=?', (run['id'], j)).fetchone()
            return availability(db, run, job, self.now)['free']

    def deny(self, j, **data):
        before, claim = self.snap(j), self.claim(j)
        r = self.execute(j, self.command(j, **data))
        self.assertNotEqual(r['outcome'], 'applied', (j, r))
        after = self.snap(j)
        for key in ('attempts', 'calls', 'cards', 'run', 'reservations', 'resources'):
            self.assertEqual(after.get(key), before.get(key), key)
        self.assertEqual(self.claim(j), claim)
        self.assertIsNone(self.job(j)['reservation_id'])

    def release(self, j):
        self.ok(j, 'release', reservation_id=self.job(j)['reservation_id'], claim_version=self.claim(j)[1])
        self.assertIsNone(self.claim(j)[0])
        self.assertIsNone(self.job(j)['reservation_id'])

    def race(self, a, b):
        gate = Barrier(2, timeout=10)
        with ThreadPoolExecutor(2) as pool:
            futures = {j: pool.submit(self.execute, j, self.command(j), gate) for j in (a, b)}
            return [j for j, f in futures.items() if f.result()['outcome'] == 'applied']

    def dispatch(self, j, result='accepted'):
        self.ok(j, 'admit')
        self.ok(j, 'dispatch', line_id='line-' + j, result=result)

    def line(self, j, status):
        actor, scope, _ = self.jobs[j]
        event = dict(scope=scope, event_id=f'e{next(self.ids)}', status=status, line_id='line-' + j,
                     attempt_id=self.job(j)['attempt_id'], occurred_at=self.now.isoformat(),
                     source='adapter', profile_id='pbx')
        with closing(self.store(self.path, self.clock)) as db:
            self.assertEqual(db.on_call_event(actor, event)['outcome'], 'applied')

    def change(self, j, n, kind='manager'):
        old = self.resources(j)[kind]
        self.ok(j, 'set_limit', resource_key=old['resource_key'], resource_version=old['version'], limit=n)
        new = self.resources(j)[kind]
        self.assertEqual(new['limit'], n)
        self.assertGreater(new['version'], old['version'])
        return old

    def tick(self, j):
        from agrobot.scheduler import tick
        with closing(self.connect(self.path)) as db:
            return tick(db, self.jobs[j][1], j, policy(), settings(), {}, self.now)

    def available(self, j, value):
        from agrobot.scheduler import tick
        with closing(self.connect(self.path)) as db:
            result = tick(db, self.jobs[j][1], j, policy(), settings(),
                          dict(capacity_available=value), self.now)
        self.assertEqual(result['reason'], 'eligible' if value else 'capacity')

    def test_last_place_race(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                self.fresh(**{kind: 1})
                if kind == 'run':
                    a, b = self.group('x', [1, 2])
                else:
                    a, = self.group('x', [1])
                    b, = self.group('y', [2], 'C1' if kind == 'campaign' else 'C2')
                winners = self.race(a, b)
                self.assertEqual(len(winners), 1, winners)
                win, = winners
                lose = a if win == b else b
                self.assertIsNone(self.claim(lose)[0])
                self.assertIsNone(self.job(lose)['reservation_id'])
                self.deny(lose, resources=[kind], capacities={kind: 100})
                self.used(win, 1)
                self.assertEqual(self.free(lose), 0)
                rows = self.resources(lose)
                for key, row in rows.items():
                    self.assertEqual(row['used'], int(key != 'campaign' or kind in ('campaign', 'run')), key)
                d = self.snap(lose)['admission_decisions'][-1]
                self.assertEqual(d['job_id'], lose)
                self.assertTrue(d['reason'])
                self.assertIn(d['limiter'], (kind, rows[kind]['resource_key']))
                self.assertTrue(d['versions'])
                self.assertIn('next_check_at', d)
                self.release(win)
                self.used(lose, 0)
                self.assertEqual(self.free(lose), 1)
                if kind in ('campaign', 'run'):
                    # Победитель опять первый по ID. Проверяем место у соседа.
                    self.available(win, False)
                self.ok(lose, reservation_id='after')

    def test_same_number_only_one_dispatch(self):
        self.fresh()
        a, = self.group('x', [1])
        b, = self.group('y', [1], 'C2', manager='M2')
        wins = self.race(a, b)
        self.assertEqual(len(wins), 1, wins)
        win, = wins
        lose = b if win == a else a
        self.assertEqual(self.claim(lose)[0], self.jobs[win][2])
        self.deny(lose)
        self.assertEqual(self.snap(lose)['attempts'], [])
        self.assertEqual(self.snap(lose)['run']['spent'], 0)
        self.assertEqual(self.resources(lose)['manager']['used'], 0)
        self.dispatch(win)
        self.line(win, 'dial_started')
        self.assertEqual(sum(e['kind'] == 'dispatch' and e['outcome'] == 'applied'
                             for j in (a, b) for e in self.snap(j)['journal']), 1)

    def test_manager_across_campaigns_and_parallel_calls(self):
        self.fresh(manager=2)
        a, waiting = self.group('x', [1, 2])
        b, = self.group('y', [3], 'C2')
        winners = self.race(a, b)
        self.assertIn(a, winners)
        if b not in winners:
            # При захвате транзакции C2 первой обязателен отказ до выдачи C1.
            self.assertEqual(winners, [a])
            self.assertEqual(self.snap(b)['admission_decisions'][-1]['reason'], 'queue_priority')
            self.assertIsNone(self.claim(b)[0])
            self.assertFalse(self.snap(b)['reservations'])
            self.assertEqual(self.resources(b)['manager']['used'], 1)
            self.ok(b, reservation_id='after-queue')
        self.assertCountEqual([j for j in (a, b) if self.claim(j)[0] == self.jobs[j][2]], [a, b])
        for j in (a, b):
            self.dispatch(j)
            self.line(j, 'dial_started')
        self.deny(waiting)
        self.assertEqual(self.resources(waiting)['manager']['used'], 2)
        self.line(b, 'busy')
        self.ok(waiting, reservation_id='next')
        self.dispatch(waiting)
        self.line(waiting, 'dial_started')
        for j in (a, waiting):
            self.line(j, 'answered')
        self.assertEqual(len(self.snap(a)['calls']), 2)
        self.assertEqual(self.resources(a)['manager']['used'], 2)

    def test_manager_substitution(self):
        self.fresh()
        j, = self.group('x', [1])
        self.deny(j, manager_id='M2')
        self.ok(j)

    def test_owner_isolation_and_global_capacity(self):
        for kind in ('owner', 'manager', 'did', 'oats', 'campaign', 'platform', 'compute'):
            with self.subTest(kind=kind):
                self.fresh(**{kind: 1})
                a, = self.group('x', [1])
                b, = self.group('y', [1], owner='B')
                self.ok(a)
                if kind in ('platform', 'compute'):
                    self.deny(b)
                    self.release(a)
                self.ok(b)
                self.assertEqual(self.claim(b)[0], self.jobs[b][2])

    def test_missing_capacity(self):
        for kind in KINDS[:-1]:
            with self.subTest(kind=kind):
                self.fresh()
                del self.limits[kind]
                j, = self.group('x', [1])
                self.deny(j)
                self.assertEqual(self.free(j), 0)

    def test_invalid_capacity(self):
        for n in (0, -1, 1.5, True):
            with self.subTest(limit=n):
                self.fresh(manager=n)
                try:
                    j, = self.group('x', [1])
                except ValueError:
                    continue
                self.deny(j)

    def test_replay_generation_and_restart(self):
        self.fresh(manager=2)
        j, other = self.group('x', [1, 2])
        cmd, stale = self.command(j), self.command(other)
        receipt = self.execute(j, cmd)
        self.assertEqual(receipt['outcome'], 'applied')
        self.assertEqual(self.execute(j, cmd), receipt)
        self.assertEqual(self.execute(other, stale)['outcome'], 'stale')
        self.assertIsNone(self.claim(other)[0])
        holder, v = self.claim(j)
        self.assertEqual(holder, self.jobs[j][2])
        self.used(j, 1)
        old = dict(reservation_id='r-' + j, claim_version=v)
        release = self.command(j, 'release', **old)
        r = self.execute(j, release)
        self.assertEqual(r['outcome'], 'applied')
        self.used(j, 0)
        self.ok(j, reservation_id='new')
        current = self.claim(j)
        self.assertGreater(current[1], v)
        self.assertEqual(self.execute(j, release), r)
        for target, rid, version in ((j, old['reservation_id'], v), (j, 'new', v), (other, 'new', current[1])):
            self.execute(target, self.command(target, 'release', reservation_id=rid, claim_version=version))
            self.assertEqual(self.claim(j), current)
            self.assertEqual(self.job(j)['reservation_id'], 'new')
            self.used(j, 1)
        self.assertEqual(len(self.snap(j)['reservations']), 2)

    def test_single_charge_through_answer(self):
        self.fresh(run=1)
        j, = self.group('x', [1])
        self.ok(j)
        self.tick(j)
        self.dispatch(j)
        for status in ('dial_started', 'ringing', 'answered'):
            self.line(j, status)
            self.assertEqual(self.job(j)['reservation_id'], 'r-' + j)
            self.used(j, 1)
            self.assertEqual(len(self.snap(j)['reservations']), 1)
            self.assertEqual(self.snap(j)['run']['spent'], 1)

    def test_unknown_survives_pause_until_proof(self):
        self.fresh(manager=1)
        a, = self.group('x', [1])
        b, = self.group('y', [2], 'C2')
        self.ok(a)
        self.dispatch(a, 'unknown')
        self.ok(a, 'pause')
        self.execute(a, self.command(a, 'release', reservation_id='r-' + a, claim_version=self.claim(a)[1]))
        self.deny(b)
        self.assertEqual(self.claim(a)[0], self.jobs[a][2])
        self.ok(a, 'cancel_before_start', proven=True)
        self.assertIsNone(self.claim(a)[0])
        self.assertEqual(self.snap(a)['run']['spent'], 0)
        self.ok(b)

    def test_pre_dispatch_cleanup(self):
        from agrobot.commands import cancel_plans
        for path in ('pause', 'expiry', 'ban'):
            with self.subTest(path=path):
                self.fresh(manager=2)
                j, = self.group('x', [1], ends_at=at(13).isoformat())
                other, waiting = self.group('y', [2, 3], 'C2')
                self.ok(j)
                self.ok(other)
                self.ok(j, 'admit')
                if path == 'pause':
                    self.ok(j, 'pause')
                elif path == 'expiry':
                    self.now = at(13)
                    self.tick(j)
                else:
                    with closing(self.connect(self.path)) as db, db:
                        db.execute('BEGIN IMMEDIATE')
                        source = db.execute('''SELECT * FROM recipients JOIN campaign_contacts USING(recipient_id)
                                               WHERE contact_id=?''', (self.jobs[j][2],)).fetchone()
                        cancel_plans(db, source)
                self.assertIsNone(self.job(j)['reservation_id'])
                self.assertIsNone(self.claim(j)[0])
                self.assertEqual(self.snap(j)['run']['spent'], 0)
                self.assertEqual(self.job(other)['reservation_id'], 'r-' + other)
                self.assertEqual(self.resources(other)['manager']['used'], 1)
                if path == 'pause':
                    self.ok(j, 'resume')
                    self.ok(j, reservation_id='again')
                else:
                    self.ok(waiting)

    def test_promise_protection_not_claim(self):
        self.fresh(manager=1)
        p, = self.group('x', [1], slot=at(12, 5))
        q, = self.group('y', [2], 'C2')
        self.now = at(12, 2, 59)
        self.ok(q)
        self.release(q)
        self.now = at(12, 3)
        self.deny(q, reservation_id='second')
        self.assertIsNone(self.claim(p)[0])
        self.used(p, 0)
        self.now = at(12, 5)
        self.ok(p)
        self.ok(p, 'cancel_slot')
        self.ok(q, reservation_id='third')

    def test_ten_shared_places(self):
        self.fresh(manager=10)
        first = self.group('x', range(1, 7), delivery=dict(policy(), weight=6))
        second = self.group('y', range(7, 12), 'C2', delivery=dict(policy(), weight=5))
        for j in first + second[:-1]:
            self.ok(j)
        self.deny(second[-1])
        self.release(first[0])
        self.ok(second[-1])
        self.assertEqual(self.resources(second[-1])['manager']['used'], 10)

    def test_reduce_active_three_to_two(self):
        self.fresh(manager=3)
        a, b, c, d, e = self.group('x', range(1, 6))
        for j in (a, b, c):
            self.ok(j)
            self.dispatch(j)
            self.line(j, 'dial_started')
        self.change(a, 2)
        for j in (a, b, c):
            self.line(j, 'ringing')
        for n, j in ((3, a), (2, b)):
            self.used(d, n)
            self.assertEqual(self.free(d), 0)
            self.deny(d, reservation_id=f'd{n}')
            self.line(j, 'busy')
        self.assertEqual(self.free(d), 1)
        self.ok(d)
        self.deny(e)
        self.line(c, 'answered')

    def test_revoke_low_priority_and_version_guard(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.fresh(manager=4)
                p, a, b, u = self.group('x', range(1, 5), slot=at(12, 5))
                self.now = at(12, 5)
                self.ok(p)
                if reverse:
                    # Ограничиваем доступность до очереди выдачи, сохраняя due_at и ID.
                    self.available(a, False)
                    self.available(b, False)
                for j in ([u, b, a] if reverse else [a, b, u]):
                    if reverse and j in (a, b):
                        self.available(j, True)
                    self.ok(j)
                self.dispatch(u, 'unknown')
                old = self.change(a, 3)
                self.assertIsNone(self.claim(b)[0])
                self.assertIsNone(self.job(b)['reservation_id'])
                for j in (a, p, u):
                    self.assertEqual(self.claim(j)[0], self.jobs[j][2])
                stale = self.command(a, 'set_limit', resource_key=old['resource_key'],
                                     resource_version=old['version'], limit=4)
                self.assertNotEqual(self.execute(a, stale)['outcome'], 'applied')
                self.deny(b, reservation_id='retry')
                self.change(a, 4)
                self.assertIsNone(self.claim(b)[0])
                self.ok(b, reservation_id='after')

    def test_limit_raise_cannot_bypass_recipient(self):
        self.fresh(manager=1)
        a, = self.group('x', [1])
        b, c = self.group('y', [1, 2], 'C2')
        self.ok(a)
        self.dispatch(a)
        self.line(a, 'dial_started')
        self.line(a, 'answered')
        self.change(a, 2)
        self.deny(b)
        self.ok(c)
        self.change(c, 1)
        self.assertIsNone(self.claim(c)[0])
        self.assertEqual(self.claim(a)[0], self.jobs[a][2])
        self.assertEqual(self.job(a)['state'], 'connected')
        self.assertEqual(self.resources(a)['manager']['used'], 1)

    def test_journal_failure_rolls_back_whole_admission(self):
        self.fresh(manager=1)
        j, = self.group('x', [1])
        cmd = self.command(j)
        before = self.snap(j), self.claim(j)
        with closing(self.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER qa_abort BEFORE INSERT ON attempt_events
                          WHEN NEW.kind='reserve' BEGIN SELECT RAISE(ABORT,'qa_abort'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa_abort'):
                self.execute(j, cmd)
            db.execute('DROP TRIGGER qa_abort')
        self.assertEqual((self.snap(j), self.claim(j)), before)
        self.assertEqual(self.execute(j, cmd)['outcome'], 'applied')
        self.used(j, 1)
