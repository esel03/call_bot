"""Этап 13. R-066/067/068/071, N-05/06/07/11/15. UTC, синтетическая линия.
Локальный контракт наблюдения: таблица admission_decided, активные сроки
scheduler_state(job_id,next_check_at); facts.capacity_available — наличие места.
"""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from itertools import count

from test_commands import Fixture
from test_time_settings import DEFAULTS, at


class SchedulerTests(Fixture):
    def setUp(self):
        super().setUp()
        from agrobot.attempts import AttemptStore
        from agrobot.storage import connect
        self.connect = connect
        self.store_b = AttemptStore(self.path, self.clock)
        self.addCleanup(self.store_b.close)
        self.scope = dict(self.b, run_id='B-run')
        self.ids = count()
        self.settings = dict(version=4, values=DEFAULTS.copy())
        self.delivery = dict(days=[1, 2, 3, 4, 5], timezone='UTC', window_start='09:00',
                             window_end='19:00', evening_start='18:00', weight=3, limit=1,
                             attempt_limit=2, busy_minutes=5, no_answer_minutes=9)
        self.jid = 'ordinary'
        self.card = dict(stage='Б2', activity='active', context={'question': 'Сколько осталось?'})

    def snap(self):
        return self.store_b.snapshot(self.b, self.scope)

    def do(self, kind, **payload):
        version = 0 if kind == 'create_run' else self.snap()['version']
        cmd = dict(scope=self.scope, command_id=f'b{next(self.ids)}', kind=kind,
                   expected_version=version, occurred_at=self.now.isoformat(), payload=payload)
        r = self.store_b.execute(self.b, cmd)
        self.assertEqual(r['outcome'], 'applied', r)

    def start(self, now=at(12), end=None, due=None, pause=3):
        self.now = now
        self.do('create_run', selection=[self.y], starts_at=now.isoformat(),
                ends_at=end.isoformat() if end else None, profile_id='pbx', source='adapter',
                limit=1, attempt_limit=2, busy_minutes=5, no_answer_minutes=9, pause_minutes=pause)
        self.do('create_job', job_id=self.jid, contact_id=self.y, basis='initial',
                due_at=(due or now).isoformat(), plan_version=1, card=self.card.copy())

    def sql(self, stmt):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(stmt).fetchall()

    def business(self):
        return [self.sql('SELECT * FROM ' + table + ' ORDER BY rowid') for table in
                ('attempt_cards', 'attempts', 'attempt_calls', 'active_plans', 'recipients')] + [
                    self.sql('SELECT job_id,state,plan_version,reservation_id,attempt_id FROM attempt_jobs'),
                    self.sql('SELECT state,spent,settings FROM attempt_runs')]

    def registry_event(self, version, now, **data):
        self.now = now
        kind = 'release' if data else 'claim'
        cmd = self.cmd(f'foreign-{version}', version, kind, **data)
        cmd['occurred_at'] = now.isoformat()
        with closing(self.registry(self.path, self.clock)) as reg:
            r = getattr(reg, kind)(self.a, cmd)
            self.assertEqual(r['outcome'], 'applied', r)
            if data.get('banned'):
                self.assertEqual(reg.release(self.a, cmd), r)

    def end(self, now=at(12, 5), version=1, human=True, banned=False):
        self.registry_event(version, now, claim_version=version, ended_at=now.isoformat(),
                            human=human, banned=banned)

    def tick(self, now, **facts):
        from agrobot.scheduler import tick
        with closing(self.connect(self.path)) as db:
            r = tick(db, self.scope.copy(), self.jid, self.delivery.copy(), self.settings, facts, now)
        self.assertEqual(r['job_id'], self.jid)
        self.assertIn('reason', r)
        for k in ('next_check_at', 'checked_at', 'dial_not_before'):
            if r[k] is not None:
                self.assertEqual(r[k].utcoffset(), timedelta(0))
        return r

    def expect(self, now, decision, dial, check=None, **facts):
        r = self.tick(now, **facts)
        self.assertEqual((r['decision'], r['dial_not_before'], r['next_check_at']),
                         (decision, dial, check), r)
        if decision != 'ready':
            self.assertTrue(r['reason'])
        return r

    def conflict(self, due=at(12, 15), now=at(12)):
        self.registry_event(0, now)
        before = self.business()
        r = self.tick(now, contact_locked=False)
        self.assertEqual((r['decision'], r['reason'], r['next_check_at'], r['checked_at']),
                         ('wait', 'contact_locked', due, None))
        self.assertNotIn('job-foreign', str(r))
        self.assertEqual(self.business(), before)

    def history(self):
        with closing(self.connect(self.path)) as db:
            return [dict(row) for row in db.execute(
                'SELECT * FROM admission_decided WHERE job_id=? ORDER BY rowid', (self.jid,))]

    def checked(self, due, actual, dial):
        rows = self.history()
        initial = rows[0]
        self.assertEqual(initial['reason'], 'contact_locked')
        self.assertIsNone(initial['checked_at'])
        self.assertTrue(initial['conflict_id'])
        self.assertEqual(datetime.fromisoformat(initial['next_check_at']), due)
        executed, = [e for e in rows if e['checked_at'] is not None]
        self.assertNotEqual(initial['event_id'], executed['event_id'])
        self.assertEqual(executed['conflict_id'], initial['conflict_id'])
        self.assertEqual((executed['plan_version'], executed['settings_version']),
                         (1, self.settings['version']))
        self.assertTrue(executed['limiter'])
        self.assertTrue(executed['reason'])
        for field, t in [('checked_at', actual), ('dial_not_before', dial)]:
            stamp = datetime.fromisoformat(executed[field])
            self.assertEqual(stamp.utcoffset(), timedelta(0))
            self.assertEqual(stamp, t)

    def alternate(self):
        self.settings = dict(version=5, values=dict(DEFAULTS, pause_minutes=5,
                                                    recheck_minutes=7, cross_campaign_minutes=30))

    def scale(self, due, dial):
        self.start()
        self.conflict(due)
        self.end()
        before = self.business()
        r = self.expect(at(12, 6), 'wait', dial, due)
        self.assertIsNone(r['checked_at'])
        self.assertEqual(self.expect(due, 'wait', dial)['checked_at'], due)
        self.checked(due, due, dial)
        self.expect(dial - timedelta(seconds=1), 'wait', dial)
        self.expect(dial, 'ready', dial)
        self.assertEqual(self.business(), before)

    def test_e21_default(self):
        self.scale(at(12, 15), at(13, 5))

    def test_e21_short_check_inside_pause(self):
        self.alternate()
        self.scale(at(12, 7), at(12, 35))

    def test_late_check_no_capacity_and_missed_call_preserves_human_end(self):
        self.start()
        self.conflict()
        self.end()
        self.registry_event(2, at(12, 10))
        self.end(at(12, 14), 3, human=False)
        before = self.business()
        r = self.tick(at(12, 17), capacity_available=False)
        self.assertEqual((r['checked_at'], r['next_check_at'], r['dial_not_before']),
                         (at(12, 17), None, at(13, 5)))
        self.checked(at(12, 15), at(12, 17), at(13, 5))
        self.assertIn(self.tick(at(13, 5), capacity_available=False)['decision'], ('hold', 'wait'))
        self.expect(at(13, 5), 'ready', at(13, 5), capacity_available=True)
        self.assertEqual(self.business(), before)

    def test_change_recomputes_from_source_not_old_deadline(self):
        self.start()
        self.conflict()
        self.end()
        self.alternate()
        self.expect(at(12, 6), 'wait', at(12, 35), at(12, 7))
        self.assertEqual(self.expect(at(12, 7), 'wait', at(12, 35))['checked_at'], at(12, 7))

    def repeated(self, due, following):
        self.start()
        self.conflict(due)
        before = self.business()
        r = self.tick(due)
        self.assertEqual((r['reason'], r['checked_at'], r['next_check_at']),
                         ('contact_locked', due, following))
        for now in (due, due + timedelta(seconds=1)):
            self.assertEqual(self.tick(now)['next_check_at'], following)
        self.assertEqual(sum(row['checked_at'] is not None for row in self.history()), 1)
        self.assertEqual(self.business(), before)

    def test_repeated_lock(self):
        self.repeated(at(12, 15), at(12, 30))

    def test_repeated_short_lock(self):
        self.alternate()
        self.repeated(at(12, 7), at(12, 14))

    def test_racing_timer_deliveries(self):
        self.start()
        self.conflict()
        self.end()
        before = self.business()
        def worker(i, gate):
            gate.wait()
            return self.tick(at(12, 15))['dial_not_before']
        self.assertEqual(self.race(worker), [at(13, 5), at(13, 5)])
        self.checked(at(12, 15), at(12, 15), at(13, 5))
        self.assertEqual(self.business(), before)

    def test_abort_history_keeps_pending_check(self):
        self.start()
        self.conflict()
        self.end()
        before = self.business(), self.history()
        self.sql("CREATE TRIGGER qa_abort BEFORE INSERT ON admission_decided "
                 "BEGIN SELECT RAISE(ABORT,'qa history'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa history'):
            self.tick(at(12, 15))
        self.assertEqual((self.business(), self.history()), before)
        self.sql('DROP TRIGGER qa_abort')
        self.assertEqual(self.tick(at(12, 16))['checked_at'], at(12, 16))
        self.checked(at(12, 15), at(12, 16), at(13, 5))

    def test_ban_removes_timer_before_next_tick(self):
        self.start()
        self.conflict()
        pending = 'SELECT next_check_at FROM scheduler_state WHERE next_check_at IS NOT NULL'
        self.assertEqual(len(self.sql(pending)), 1)
        self.end(banned=True)
        self.assertEqual(self.sql(pending), [])
        self.assertEqual(self.sql('SELECT job_id FROM active_plans'), [])
        self.assertEqual(self.snap()['jobs'][0]['state'], 'cancelled')
        before = self.business()
        for now in (at(12, 15), at(13, 5)):
            self.expect(now, 'cancelled', None, forbidden=False)
        self.assertFalse(any(e['checked_at'] for e in self.history()))
        self.assertEqual(self.business(), before)

    def test_contact_zone_half_open_and_weekend(self):
        self.start(at(5, 59, 59))
        for now, decision, dial in [(at(5, 59, 59), 'wait', at(6)), (at(6), 'ready', at(6)),
                                    (at(15, 59, 59), 'ready', at(15, 59, 59)),
                                    (at(16), 'wait', at(6, day=21))]:
            self.expect(now, decision, dial, contact_timezone='Europe/Moscow')

    def test_check_survives_close_at_dial_boundary(self):
        self.delivery.update(window_end='13:05', evening_start='13:00')
        self.start()
        self.conflict()
        self.end()
        result = self.expect(at(12, 15), 'wait', at(9, day=21))
        self.assertEqual(result['checked_at'], at(12, 15))

    def test_no_window_before_exclusive_run_end(self):
        self.start(at(19), end=at(9, day=21))
        self.expect(at(19), 'manager_review', None)
        self.assertEqual(self.snap()['cards'][0]['action'], 'manager_review')
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])

    def test_unknown_release_then_maximum(self):
        self.start(due=at(12, 20))
        self.expect(at(12), 'hold', None, released_at=None)
        self.expect(at(12), 'wait', at(12, 20), released_at=at(12, 10))
        self.expect(at(12), 'wait', at(12, 25), released_at=at(12, 25))

    def finish(self, status, ended):
        jid = self.jid
        self.do('reserve', job_id=jid, reservation_id='r-' + jid)
        self.do('admit', job_id=jid)
        self.do('dispatch', job_id=jid, line_id='l-' + jid, result='accepted')
        aid = self.snap()['attempts'][-1]['attempt_id']
        for state in ('dial_started', 'ringing', status):
            if state == status:
                self.now = ended
            event = dict(scope=self.scope, source='adapter', profile_id='pbx', line_id='l-' + jid,
                         attempt_id=aid, status=state, event_id=f'e{next(self.ids)}',
                         occurred_at=self.now.isoformat())
            self.assertEqual(self.store_b.on_call_event(self.b, event)['outcome'], 'applied')
        before = self.business()
        self.store_b.on_call_event(self.b, event)
        self.assertEqual(self.business(), before)

    def retry(self, status, due):
        self.start()
        self.finish(status, at(12, 1))
        first, retry = self.snap()['jobs']
        self.assertNotEqual(first['job_id'], retry['job_id'])
        self.assertEqual((retry['basis'], datetime.fromisoformat(retry['due_at'])), ('retry', due))
        self.jid = retry['job_id']
        card, = self.snap()['cards']
        self.assertEqual(card, dict(self.card, line=status, action='retry', contact_id=self.y))
        before = self.business()
        self.expect(due - timedelta(seconds=1), 'wait', due)
        self.expect(due, 'ready', due)
        self.assertEqual(self.business(), before)
        self.now = due
        self.finish(status, due + timedelta(seconds=20))
        self.review(2)

    def review(self, spent):
        s = self.snap()
        self.assertEqual((s['run']['spent'], len(s['jobs']), len(s['attempts']), s['calls']),
                         (spent, spent, spent, []))
        self.assertEqual(s['cards'][0]['action'], 'manager_review')
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
        self.expect(self.now, 'manager_review', None, attempts=0)
        self.assertEqual(self.snap()['attempts'], s['attempts'])

    def test_busy_five_minutes(self):
        self.retry('busy', at(12, 6))

    def test_no_answer_nine_minutes(self):
        self.retry('no_answer', at(12, 10))

    def test_busy_retry_keeps_axes_under_lock(self):
        self.start()
        self.finish('busy', at(12, 1))
        self.jid = self.snap()['jobs'][1]['job_id']
        self.conflict(at(12, 21), at(12, 6))
        self.end(at(12, 20), human=False)
        before = self.business()
        self.expect(at(12, 21), 'wait', at(12, 23))
        self.assertEqual(self.business(), before)

    def test_failed(self):
        self.start()
        self.finish('failed', at(12, 1))
        self.review(1)

    def test_rejected(self):
        self.start()
        self.finish('rejected', at(12, 1))
        self.review(1)

    def checkpoint(self):
        return (self.snap(), self.business(), self.history(), self.sql('SELECT * FROM scheduler_state'))

    def blocked_command(self, kind, now, bump=1):
        self.now = now
        version = self.snap()['version']
        extra = {'reserve': dict(reservation_id='late'), 'admit': {},
                 'dispatch': dict(line_id='late-line', result='accepted')}
        cmd = dict(scope=self.scope, command_id=f'late-{next(self.ids)}', kind=kind,
                   expected_version=version, occurred_at=now.isoformat(),
                   payload=dict(job_id=self.jid, **extra[kind]))
        receipt = self.store_b.execute(self.b, cmd)
        after = self.checkpoint()
        self.assertEqual(self.store_b.execute(self.b, cmd), receipt)
        self.assertEqual(self.checkpoint(), after)
        event = after[0]['journal'][-1]
        self.assertEqual((event['kind'], event['outcome'], event['version'], after[0]['version']),
                         (kind, 'blocked', version + bump, version + bump))
        self.assertEqual(receipt, dict(event_id=event['event_id'], outcome='blocked', version=version + bump))

    def prepare(self, admitted=True):
        self.expect(self.now, 'ready', self.now)
        self.do('reserve', job_id=self.jid, reservation_id='early')
        if admitted:
            self.do('admit', job_id=self.jid)
        return self.snap()

    def released(self, before, state, card):
        s = self.snap()
        self.assertEqual(s['version'], before['version'] + 1)
        self.assertEqual(s['run'], before['run'])
        self.assertEqual(s['calls'], [])
        self.assertEqual(s['jobs'], before['jobs'][:-1] + [dict(before['jobs'][-1], state=state,
                                                               reservation_id=None)])
        attempts = before['attempts'].copy()
        if before['jobs'][-1]['state'] == 'admitted':
            attempts[-1] = dict(attempts[-1], status='cancelled')
        self.assertEqual(s['attempts'], attempts)
        self.assertEqual(s['cards'], [card])
        event = self.history()[-1]
        self.assertEqual(json.loads(event['axes_after']),
                         {k: card.get(k) for k in ('line', 'stage', 'action', 'activity')})
        self.assertEqual((event['spent_before'], event['spent_after']), (s['run']['spent'],) * 2)

    def close_window(self, kind=None, admitted=True, boundary=at(19), end=at(19, 5)):
        self.start(at(18, 59), end=end)
        card = self.snap()['cards'][0]
        before = self.prepare(admitted)
        if kind:
            self.blocked_command(kind, boundary)
        else:
            self.expect(boundary, 'manager_review', None)
        self.released(before, 'cancelled', dict(card, action='manager_review'))
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
        self.assertEqual(self.sql('SELECT * FROM scheduler_state'), [])
        after = self.checkpoint()
        self.expect(boundary, 'manager_review', None)
        self.assertEqual(self.checkpoint(), after)
        self.assertEqual(sum(e['decision'] == 'manager_review' for e in self.history()), 1)

    def test_tick_at_close_after_reserve(self):
        self.close_window(admitted=False)

    def test_tick_at_close_after_admit(self):
        self.close_window()

    def test_direct_admit_at_close(self):
        self.close_window('admit', admitted=False)

    def test_direct_dispatch_at_close(self):
        self.close_window('dispatch')

    def test_dispatch_at_exclusive_run_end_inside_window(self):
        self.close_window('dispatch', boundary=at(18, 59, 59), end=at(18, 59, 59))

    def test_reserve_without_tick_no_remaining_window(self):
        self.start(at(19), end=at(19, 5))
        before = self.snap()
        self.blocked_command('reserve', at(19))
        self.released(before, 'cancelled', dict(before['cards'][0], action='manager_review'))
        self.assertEqual([e['decision'] for e in self.history()], ['manager_review'])
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
        self.assertEqual(self.sql('SELECT * FROM scheduler_state'), [])

    def test_dispatch_review_journal_failure_rolls_back_then_retries(self):
        self.start(at(18, 59), end=at(19, 5))
        card = self.snap()['cards'][0]
        before = self.prepare()
        original = self.checkpoint()
        self.sql("CREATE TRIGGER qa_review BEFORE INSERT ON admission_decided "
                 "BEGIN SELECT RAISE(ABORT,'qa review'); END")
        self.now = at(19)
        cmd = dict(scope=self.scope, command_id='retry-dispatch', kind='dispatch',
                   expected_version=before['version'], occurred_at=self.now.isoformat(),
                   payload=dict(job_id=self.jid, line_id='late-line', result='accepted'))
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa review'):
            self.store_b.execute(self.b, cmd)
        self.assertEqual(self.checkpoint(), original)
        self.sql('DROP TRIGGER qa_review')
        self.assertEqual(self.store_b.execute(self.b, cmd)['outcome'], 'blocked')
        self.released(before, 'cancelled', dict(card, action='manager_review'))
        self.assertEqual(sum(e['decision'] == 'manager_review' for e in self.history()), 1)

    def test_busy_retry_reopens_monday_with_same_attempt(self):
        self.start(at(18, 50))
        self.finish('busy', at(18, 54))
        self.jid = self.snap()['jobs'][-1]['job_id']
        card = dict(self.card, contact_id=self.y, line='busy', action='retry')
        self.now = at(18, 59)
        before = self.prepare()
        self.blocked_command('dispatch', at(19))
        self.released(before, 'waiting', card)
        self.assertEqual(self.sql('SELECT job_id,spent FROM active_plans'), [(self.jid, 1)])
        monday = at(9, day=21)
        self.assertEqual(datetime.fromisoformat(self.history()[-1]['dial_not_before']), monday)
        self.expect(monday - timedelta(seconds=1), 'wait', monday)
        self.now = monday
        resumed = self.prepare()
        self.assertEqual(resumed['attempts'], before['attempts'])
        self.do('dispatch', job_id=self.jid, line_id='monday', result='accepted')
        self.assertEqual(self.snap()['run']['spent'], 1)

    def test_ready_then_claim_records_conflict_on_reserve(self):
        self.start()
        self.expect(at(12), 'ready', at(12))
        self.registry_event(0, at(12))
        before = self.business()
        self.blocked_command('reserve', at(12), bump=0)
        self.assertEqual(self.business(), before)
        event = self.history()[-1]
        self.assertEqual(event['reason'], 'contact_locked')
        self.assertEqual(datetime.fromisoformat(event['next_check_at']), at(12, 15))
        self.end(human=False)
        self.expect(at(12, 14), 'wait', at(12, 15), at(12, 15))
        self.assertEqual(self.expect(at(12, 15), 'ready', at(12, 15))['checked_at'], at(12, 15))

    def test_foreign_conversation_after_admit_delays_dispatch(self):
        self.start()
        card = self.snap()['cards'][0]
        before = self.prepare()
        self.registry_event(0, at(12, 1))
        self.end()
        self.blocked_command('dispatch', at(12, 9))
        self.released(before, 'waiting', card)
        self.assertEqual(datetime.fromisoformat(self.history()[-1]['dial_not_before']), at(13, 5))
        self.expect(at(13, 5), 'ready', at(13, 5))

    def test_old_conflict_and_plan_cannot_consume_current_timer(self):
        self.start(at(11, 50))
        self.finish('busy', at(11, 55))
        self.jid = self.snap()['jobs'][-1]['job_id']
        self.conflict()
        old = self.history()[-1]['conflict_id']
        current = self.tick(at(12, 15), conflict_id=old, plan_version=2)['conflict_id']
        self.assertNotEqual(old, current)
        for cid, plan in ((old, 2), (current, 1)):
            before = self.checkpoint()
            result = self.tick(at(12, 30), conflict_id=cid, plan_version=plan)
            self.assertEqual((result['reason'], result['checked_at']), ('stale_timer', None))
            after = self.checkpoint()
            self.assertEqual(after[:2] + after[3:], before[:2] + before[3:])
            self.assertEqual(after[2][:-1], before[2])
            e = after[2][-1]
            self.assertEqual((e['reason'], e['conflict_id'], e['plan_version'], e['checked_at']),
                             ('stale_timer', cid, plan, None))
        valid = self.tick(at(12, 30), conflict_id=current, plan_version=2)
        self.assertEqual((valid['checked_at'], valid['next_check_at']), (at(12, 30), at(12, 45)))

    def test_shorter_common_pause_does_not_extend_busy_interval(self):
        self.start(pause=10)
        self.finish('busy', at(12, 1))
        retry = self.snap()['jobs'][-1]
        self.jid = retry['job_id']
        self.assertEqual(datetime.fromisoformat(retry['due_at']), at(12, 6))
        self.settings = dict(version=3, values=dict(DEFAULTS, pause_minutes=10))
        self.expect(at(12, 5), 'wait', at(12, 11))
        self.settings = dict(version=4, values=DEFAULTS.copy())
        self.expect(at(12, 6), 'ready', at(12, 6))

    def test_close_does_not_revoke_dispatched_call(self):
        self.start(at(18, 59), end=at(19, 5))
        self.prepare()
        self.do('dispatch', job_id=self.jid, line_id='sent', result='accepted')
        before = self.checkpoint()
        self.expect(at(19), 'hold', None)
        self.assertEqual(self.checkpoint(), before)
