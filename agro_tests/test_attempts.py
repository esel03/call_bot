"""Этап 11. Локальный словарь: версия на run, snapshot со списками и журналом.
R-045/049/060/061/068, M-05/06/35/36. Никаких вызовов провайдера.
"""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from threading import Barrier


class AttemptTests(unittest.TestCase):
    def setUp(self):
        from agrobot.attempts import AttemptStore
        from agrobot.registry import PhoneRegistry
        self.store = AttemptStore
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'attempt.db')
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        self.clock = lambda: self.now
        self.ids = count(1)
        self.actor = dict(owner_id='A', campaign_id='C1')
        self.scope = dict(self.actor, run_id='RUN-1')
        with closing(PhoneRegistry(self.path, self.clock)) as reg:
            self.p, self.q = [reg.attach(**self.actor, raw_phone='+44207946012' + n)[1]
                              for n in ('3', '4')]
        self.db = self.store(self.path, self.clock)
        self.addCleanup(lambda: self.db.close())
        self.params = dict(selection=[self.p, self.q], starts_at=self.now.isoformat(),
                           ends_at=(self.now + timedelta(hours=8)).isoformat(), limit=2,
                           attempt_limit=2, busy_minutes=5, no_answer_minutes=9, pause_minutes=3,
                           profile_id='pbx', source='adapter')
        self.card = dict(stage='Б2', activity='active', positions=[dict(item_id='i1', price=17)],
                         context={'question': 'Сколько осталось?'})
        self.create = self.command('create_run', version=0, **deepcopy(self.params))
        self.first = self.apply(self.create)

    def reopen(self):
        self.db.close()
        self.db = self.store(self.path, self.clock)

    def snap(self):
        return self.db.snapshot(self.actor, self.scope)

    def business(self):
        s = self.snap()
        return deepcopy({k: s[k] for k in ('run', 'jobs', 'attempts', 'calls', 'cards')})

    def command(self, kind, version=None, **data):
        if version is None:
            version = self.snap()['version']
        return dict(command_id=f'c{next(self.ids)}', scope=self.scope.copy(), kind=kind,
                    expected_version=version, occurred_at=self.now.isoformat(), payload=data)

    def apply(self, cmd):
        r = self.db.execute(self.actor, deepcopy(cmd))
        self.assertEqual((r['outcome'], r['version']), ('applied', cmd['expected_version'] + 1))
        self.assertTrue(r['event_id'])
        self.assertEqual(self.snap()['version'], r['version'])
        return r

    def do(self, kind, **data):
        return self.apply(self.command(kind, **data))

    def blocked(self, kind, **data):
        before = self.business()
        r = self.db.execute(self.actor, self.command(kind, **data))
        self.assertNotEqual(r['outcome'], 'applied')
        self.assertEqual(self.business(), before)

    def one(self, group, **where):
        row, = [x for x in self.snap()[group] if all(x[k] == v for k, v in where.items())]
        return row

    def axes(self, line, action, spent, contact=None):
        card = self.one('cards', contact_id=contact or self.p)
        self.assertEqual((card['line'], card['action'], self.snap()['run']['spent']),
                         (line, action, spent))
        if not contact:
            self.assertEqual({k: card[k] for k in self.card}, self.card)
        if line != 'answered':
            self.assertEqual([x for x in self.snap()['calls'] if x['contact_id'] == (contact or self.p)], [])

    def job(self, jid='j1', contact=None, basis='initial', **extra):
        proof = {}
        if basis in ('callback_evening', 'schedule_date'):
            last = dict(local_date=self.now.date().isoformat(), local_time=self.now.strftime('%H:%M'),
                        timezone='UTC', repeated=True, confirmed=True, readback_ref='R1', confirmation_ref='U1')
            proof['agreement'] = dict(agreed_at=(self.now - timedelta(minutes=1)).isoformat(), revisions=[last])
        self.do('create_job', job_id=jid, contact_id=contact or self.p, basis=basis, **proof,
                due_at=self.now.isoformat(), plan_version=1, card=dict(deepcopy(self.card), **extra))
        j = self.one('jobs', job_id=jid)
        self.assertEqual((j['contact_id'], j['basis'], j['plan_version'], j['attempt_id']),
                         (contact or self.p, basis, 1, None))

    def reserve(self, jid='j1', rid='res1'):
        self.do('reserve', job_id=jid, reservation_id=rid)
        self.assertEqual(self.one('jobs', job_id=jid)['reservation_id'], rid)

    def admit(self, jid='j1'):
        self.do('admit', job_id=jid)
        aid = self.one('jobs', job_id=jid)['attempt_id']
        self.assertTrue(aid)
        self.one('attempts', attempt_id=aid, job_id=jid)
        return aid

    def dispatch(self, jid='j1', result='accepted'):
        self.do('dispatch', job_id=jid, line_id='line-' + jid, result=result)

    def prepare(self, result='accepted'):
        self.job()
        self.reserve()
        aid = self.admit()
        self.dispatch(result=result)
        self.axes('queued', None, 0)
        return aid

    def event(self, status, jid='j1', **changes):
        e = dict(scope=self.scope.copy(), source='adapter', profile_id='pbx', line_id='line-' + jid,
                 attempt_id=self.one('jobs', job_id=jid)['attempt_id'], status=status,
                 occurred_at=self.now.isoformat(), event_id=f'e{next(self.ids)}')
        e.update(changes)
        return e

    def send(self, e):
        r = self.db.on_call_event(self.actor, deepcopy(e))
        self.assertEqual(r['version'], self.snap()['version'])
        return r['outcome']

    def transition(self, status, jid='j1'):
        e = self.event(status, jid)
        self.assertEqual(self.send(e), 'applied')
        return e

    def test_run_replay_stale_and_foreign(self):
        self.reopen()
        run = self.snap()['run']
        for key in ('selection', 'starts_at', 'ends_at', 'limit'):
            self.assertEqual(run[key], self.params[key])
        self.assertEqual((run['run_id'], run['spent']), ('RUN-1', 0))
        self.assertEqual(self.db.execute(self.actor, self.create), self.first)
        before = self.business()
        for actor in (dict(self.actor, owner_id='B'), dict(self.actor, campaign_id='C2')):
            for r in (self.db.snapshot(actor, self.scope), self.db.execute(actor, self.create)):
                self.assertEqual(r['outcome'], 'forbidden')
                self.assertNotIn('selection', str(r))
        self.assertEqual(self.db.execute(self.actor, self.command('pause', 0))['outcome'], 'stale')
        self.assertEqual(self.business(), before)

    def test_two_live_lines_pause_after_dispatch_and_resume(self):
        a = self.prepare()
        self.transition('dial_started')
        self.axes('dialing', None, 1)
        self.transition('ringing')
        self.axes('ringing', None, 1)
        self.job('j2', self.q, positions=[dict(item_id='i2', price=31)])
        self.reserve('j2', 'res2')
        b = self.admit('j2')
        self.assertNotEqual(a, b)
        self.dispatch('j2')
        self.transition('dial_started', 'j2')
        self.transition('answered', 'j2')
        self.axes('ringing', None, 2)
        self.do('pause')
        self.assertEqual(self.snap()['run']['state'], 'paused')
        self.transition('answered')
        self.axes('answered', None, 2)
        self.axes('answered', None, 2, self.q)
        calls = self.snap()['calls']
        self.assertEqual(len(calls), 2)
        self.assertEqual({(c['contact_id'], c['attempt_id']) for c in calls}, {(self.p, a), (self.q, b)})
        self.assertEqual(len({c['call_id'] for c in calls if c['call_id']}), 2)
        self.assertEqual(self.one('cards', contact_id=self.q)['positions'], [dict(item_id='i2', price=31)])
        self.do('resume')
        self.reopen()
        run = self.snap()['run']
        self.assertEqual((run['run_id'], run['state'], run['spent']), ('RUN-1', 'running', 2))
        self.assertEqual(self.snap()['calls'], calls)

    def test_lost_ack_held_late_start_once_and_utc(self):
        aid = self.prepare('unknown')
        self.reopen()
        self.assertEqual(self.one('jobs', job_id='j1')['reservation_id'], 'res1')
        self.blocked('dispatch', job_id='j1', line_id='line-j1', result='accepted')
        self.blocked('cancel_before_start', job_id='j1', proven=False)
        started = self.now
        e = self.event('dial_started', occurred_at='2026-12-18T15:00:00+03:00')
        self.now += timedelta(minutes=4)
        self.assertEqual(self.send(e), 'applied')
        self.axes('dialing', None, 1)
        row = self.snap()['journal'][-1]
        for key, expected in [('occurred_at', started), ('received_at', self.now), ('applied_at', self.now)]:
            t = datetime.fromisoformat(row[key])
            self.assertEqual(t.utcoffset(), timedelta(0))
            self.assertEqual(t, expected)
        self.assertEqual(datetime.fromisoformat(self.one('attempts', attempt_id=aid)['started_at']), started)
        before = self.business()
        self.reopen()
        self.db.on_call_event(self.actor, e)
        self.send(dict(e, event_id='other'))
        self.assertEqual(self.business(), before)
        self.blocked('cancel_before_start', job_id='j1', proven=True)

    def retry(self, status, minutes):
        self.prepare()
        self.transition('dial_started')
        self.transition('ringing')
        self.now += timedelta(seconds=20)
        terminal = self.event(status)
        due = self.now + timedelta(minutes=minutes)
        self.now += timedelta(seconds=40)
        self.assertEqual(self.send(terminal), 'applied')
        self.axes(status, 'retry', 1)
        before = self.business()
        self.db.on_call_event(self.actor, terminal)
        self.send(dict(terminal, event_id='again'))
        n = len(self.snap()['journal'])
        self.send(self.event('ringing'))
        self.assertEqual(len(self.snap()['journal']), n + 1)
        self.assertEqual(self.business(), before)
        self.assertEqual(len(self.snap()['jobs']), 2)
        j = self.one('jobs', basis='retry')
        self.assertNotEqual(j['job_id'], 'j1')
        self.assertIsNone(j['attempt_id'])
        self.assertEqual(datetime.fromisoformat(j['due_at']), due)
        self.now = due - timedelta(seconds=1)
        self.blocked('reserve', job_id=j['job_id'], reservation_id='early')
        self.now = due
        self.reserve(j['job_id'], 'res2')
        self.axes(status, 'retry', 1)
        return j['job_id']

    def test_busy_five_minutes_then_limit_two(self):
        jid = self.retry('busy', 5)
        aid = self.admit(jid)
        self.assertNotEqual(aid, self.one('jobs', job_id='j1')['attempt_id'])
        self.axes('queued', None, 1)
        self.dispatch(jid)
        self.transition('dial_started', jid)
        self.transition('no_answer', jid)
        self.axes('no_answer', 'manager_review', 2)
        self.assertEqual(len(self.snap()['jobs']), 2)

    def test_no_answer_nine_minutes_pause_cancel_reuse_id(self):
        jid = self.retry('no_answer', 9)
        self.do('pause')
        self.assertIsNone(self.one('jobs', job_id=jid)['reservation_id'])
        self.axes('no_answer', 'retry', 1)
        self.blocked('reserve', job_id=jid, reservation_id='paused')
        self.do('resume')
        self.reserve(jid, 'res3')
        plan = self.one('jobs', job_id=jid)
        aid = self.admit(jid)
        self.axes('queued', None, 1)
        self.dispatch(jid, 'unknown')
        self.do('cancel_before_start', job_id=jid, proven=True)
        self.reopen()
        self.axes('no_answer', 'retry', 1)
        j = self.one('jobs', job_id=jid)
        self.assertEqual((j['attempt_id'], j['reservation_id']), (aid, None))
        for key in ('due_at', 'plan_version', 'basis'):
            self.assertEqual(j[key], plan[key])
        self.reserve(jid, 'res4')
        self.assertEqual(self.admit(jid), aid)
        self.assertEqual(len(self.snap()['attempts']), 2)

    def test_unknown_dispatch_proven_cancel_after_callback_expiry(self):
        self.now = self.now.replace(hour=18, minute=40)
        self.card['stage'] = 'Б5'
        self.job(basis='callback_evening', action='callback_evening', line='answered',
                 callback_at=self.now.isoformat())
        self.reserve()
        aid = self.admit()
        self.dispatch(result='unknown')
        self.axes('queued', None, 0)
        history = self.snap()['journal']
        self.now += timedelta(minutes=6)
        self.do('cancel_before_start', job_id='j1', proven=True)
        self.reopen()
        self.axes('answered', 'manager_review', 0)
        card = self.one('cards')
        self.assertIs(card['urgent'], True)
        self.assertIsNone(card.get('callback_at'))
        job = self.one('jobs')
        self.assertEqual((job['state'], job['reservation_id'], job['attempt_id']),
                         ('cancelled', None, aid))
        attempt = self.one('attempts', attempt_id=aid)
        self.assertEqual((attempt['status'], attempt['started_at']), ('cancelled', None))
        self.assertEqual(self.snap()['journal'][:-1], history)
        self.assertEqual(self.snap()['calls'], [])
        self.blocked('reserve', job_id='j1', reservation_id='expired')

    def test_explicit_only_slot_removal(self):
        self.now = self.now.replace(hour=18, minute=40)
        self.card['stage'] = 'Б5'
        self.job(basis='callback_evening', action='callback_evening', line='answered')
        self.axes('answered', 'callback_evening', 0)
        self.do('cancel_slot', job_id='j1')
        self.axes('answered', 'complete', 0)
        self.blocked('reserve', job_id='j1', reservation_id='late')
        self.assertEqual(self.snap()['attempts'], [])

    def test_proposal_first_and_promised_start_share_contact_budget(self):
        # Допущение II.3: считаем и обещанный старт, но не старт другого контакта.
        self.now = self.now.replace(hour=18, minute=40)
        self.job(basis='callback_evening', action='callback_evening', line='answered')
        self.reserve()
        self.admit()
        self.dispatch()
        self.transition('dial_started')
        self.job('j2', self.q)
        self.reserve('j2', 'res2')
        self.admit('j2')
        self.dispatch('j2')
        self.transition('dial_started', 'j2')
        self.transition('busy')
        self.axes('busy', 'retry', 2)
        j = self.one('jobs', basis='retry', contact_id=self.p)
        self.now += timedelta(minutes=5)
        self.reserve(j['job_id'], 'res3')
        self.admit(j['job_id'])
        self.dispatch(j['job_id'])
        self.transition('dial_started', j['job_id'])
        self.transition('busy', j['job_id'])
        self.axes('busy', 'manager_review', 3)
        self.assertEqual(len(self.snap()['jobs']), 3)

    def review(self, status):
        self.prepare()
        self.transition('dial_started')
        self.transition(status)
        self.axes(status, 'manager_review', 1)
        self.assertEqual(len(self.snap()['jobs']), 1)
        before = self.business()
        self.assertEqual(self.send(self.event('answered')), 'reconcile')
        self.assertEqual(self.business(), before)

    def test_rejected_not_verbal_refusal(self):
        self.review('rejected')

    def test_failed_after_start_not_retry(self):
        self.review('failed')

    def test_unkeyed_or_out_of_order_requires_reconciliation(self):
        self.prepare()
        before = self.business()
        e = self.event('dial_started')
        del e['event_id']
        for invalid in (e, self.event('busy'), self.event('answered')):
            self.assertEqual(self.send(invalid), 'reconcile')
            self.assertEqual(self.business(), before)
        self.blocked('dispatch', job_id='j1', line_id='line-j1', result='accepted')

    def test_second_busy_before_start_holds_due_retry_after_restart(self):
        self.prepare()
        self.now += timedelta(seconds=5)
        self.transition('dial_started')
        self.now += timedelta(seconds=5)
        self.transition('busy')
        before = self.business()
        outcome = self.send(self.event('busy', occurred_at='2026-12-18T12:00:04Z'))
        with self.subTest(check='chronology'):
            self.assertEqual(outcome, 'reconcile')
        self.now += timedelta(minutes=5)
        self.reopen()
        self.assertEqual(self.business(), before)
        self.axes('busy', 'retry', 1)
        retry = self.one('jobs', basis='retry')
        self.assertEqual(datetime.fromisoformat(retry['due_at']), self.now)
        self.blocked('reserve', job_id=retry['job_id'], reservation_id='held')

    def test_second_busy_after_start_but_before_ringing(self):
        self.prepare()
        self.transition('dial_started')
        self.now += timedelta(seconds=5)
        self.transition('ringing')
        self.now += timedelta(seconds=5)
        self.transition('busy')
        before = self.business()
        outcome = self.send(self.event('busy', occurred_at='2026-12-18T12:00:04Z'))
        self.assertEqual(self.business(), before)
        self.axes('busy', 'retry', 1)
        self.assertEqual(outcome, 'reconcile')

    def test_valid_duplicate_late_ringing_and_original_receipt(self):
        self.prepare()
        self.transition('dial_started')
        self.now += timedelta(seconds=5)
        self.transition('ringing')
        event = self.event('busy')  # Граница: исход одновременно с гудками.
        receipt = self.db.on_call_event(self.actor, deepcopy(event))
        self.assertEqual(receipt['outcome'], 'applied')
        before = self.business()
        self.assertEqual(self.send(dict(event, event_id='new-id')), 'duplicate')
        self.now += timedelta(seconds=1)
        self.assertEqual(self.send(self.event('ringing')), 'late')
        self.assertEqual([e['outcome'] for e in self.snap()['journal'][-2:]], ['duplicate', 'late'])
        self.assertEqual(self.business(), before)
        self.do('pause')
        self.reopen()
        current = self.snap()
        self.assertGreater(current['version'], receipt['version'])
        self.assertEqual(self.db.on_call_event(self.actor, event), receipt)
        self.assertEqual(self.snap(), current)
        self.axes('busy', 'retry', 1)

    def test_terminal_conflict_holds_contact_in_another_run(self):
        self.review('failed')
        self.reopen()
        self.scope['run_id'] = 'RUN-2'
        self.apply(self.command('create_run', version=0, **deepcopy(self.params)))
        self.job('new')
        self.blocked('reserve', job_id='new', reservation_id='held')
        self.job('other', self.q)
        self.reserve('other', 'free')
        self.assertEqual(self.snap()['attempts'], [])
        self.assertEqual(self.snap()['run']['spent'], 0)

    def test_sequence_and_end_before_started_at(self):
        self.prepare()
        self.now += timedelta(seconds=5)
        e = self.event('dial_started', sequence=1)
        del e['event_id']
        self.assertEqual(self.send(e), 'applied')
        self.db.on_call_event(self.actor, e)
        self.axes('dialing', None, 1)
        before = self.business()
        bad = self.event('busy', occurred_at='2026-12-18T12:00:04Z')
        self.assertEqual(self.send(bad), 'reconcile')
        self.assertEqual(self.business(), before)

    def test_foreign_line_or_actor_cannot_start(self):
        self.prepare()
        e = self.event('dial_started')
        before = self.business()
        other = dict(self.actor, owner_id='B')
        self.assertEqual(self.db.on_call_event(other, e)['outcome'], 'forbidden')
        for field in ('source', 'line_id', 'attempt_id', 'profile_id'):
            with self.subTest(field=field):
                bad = self.event('dial_started', **{field: 'foreign'})
                self.assertNotEqual(self.db.on_call_event(self.actor, bad)['outcome'], 'applied')
                self.assertEqual(self.business(), before)

    def test_racing_answers_and_replay_after_restart(self):
        self.prepare()
        self.transition('dial_started')
        e = self.event('answered')
        gate = Barrier(2, timeout=5)

        def deliver(_):
            with closing(self.store(self.path, self.clock)) as db:
                gate.wait()
                return db.on_call_event(self.actor, deepcopy(e))

        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(deliver, range(2)))
        self.assertIn('applied', [r['outcome'] for r in receipts])
        self.axes('answered', None, 1)
        self.assertTrue(self.one('calls')['call_id'])
        before = self.business()
        self.reopen()
        self.db.on_call_event(self.actor, e)
        self.send(dict(e, event_id='other-id'))
        self.assertEqual(self.business(), before)
        self.assertEqual(len(self.snap()['cards']), 1)
        self.assertEqual(len(self.snap()['jobs']), 1)

    def test_journal_abort_rolls_back_start_and_receipt(self):
        self.prepare()
        e = self.event('dial_started')
        before = self.snap()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("""CREATE TRIGGER qa_abort AFTER INSERT ON attempt_events
                            BEGIN SELECT RAISE(ABORT, 'qa journal failure'); END""")
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'qa journal failure'):
                self.db.on_call_event(self.actor, deepcopy(e))
            conn.execute('DROP TRIGGER qa_abort')
        self.reopen()
        self.assertEqual(self.snap(), before)
        self.assertEqual(self.send(e), 'applied')
        self.axes('dialing', None, 1)
