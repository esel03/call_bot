"""Этап 14: AC-F-06/16, AC-MP-09/13, NТ7. Локальный словарь примеров:
agreement.revisions в порядке реплик, agreed_at — момент последней сверки.
T,D — UTC datetime; capacities — уже свободные места, order — кандидаты
на выдачу (не резервы). Хранение через существующие create_job/cancel_slot.
"""
import sqlite3
import unittest
from contextlib import closing
from copy import copy, deepcopy
from datetime import datetime, timedelta
from itertools import count

from test_commands import Fixture
from test_time_settings import DEFAULTS, at


TODAY = 'callback_evening'
FUTURE = 'schedule_date'
POSITIONS = [{'item_id': 'grain', 'price': 17}]


def policy(end='19:00'):
    return dict(days=list(range(1, 8)), timezone='UTC', window_start='09:00', window_end=end,
                evening_start='18:00', attempt_limit=2, busy_minutes=5, no_answer_minutes=9,
                weight=1, limit=2)


def settings(minutes=5):
    return dict(version=4, values=dict(DEFAULTS, lateness_minutes=minutes))


def revision(hour='18:40', date='2026-12-18', **changes):
    return dict(dict(local_date=date, local_time=hour, repeated=True, confirmed=True), **changes)


class AgreementTests(unittest.TestCase):
    def build(self, last, *, agreed=at(10), now=None, delivery=None, minutes=2, **facts):
        from agrobot.promises import build_promise
        agreement = dict(agreed_at=agreed, revisions=[revision('18:30'), last])
        inputs = dict(contact_timezone='Europe/Moscow', busy=True)
        inputs.update(facts)
        return build_promise(agreement, delivery or policy(), settings(minutes), inputs, now or agreed)

    def test_last_full_readback_contact_zone_and_window(self):
        r = self.build(revision(), delivery=policy('18:41'))
        self.assertEqual((r['decision'], r['action'], r['stage'], r['T'], r['D']),
                         ('schedule', TODAY, 'Б4', at(15, 40), at(15, 41)))
        self.assertEqual((r['local_date'], r['timezone'], r['offset']),
                         ('2026-12-18', 'Europe/Moscow', '+03:00'))
        self.assertEqual(r['T'].utcoffset(), timedelta(0))
        self.assertEqual(r['D'].utcoffset(), timedelta(0))

    def test_today_daytime_and_future_even_after_local_midnight(self):
        for date, hour, processed, action, target in [
                ('2026-12-18', '14:00', at(10), TODAY, at(11)),
                ('2026-12-19', '10:00', at(21, 1), FUTURE, at(7, day=19)),
                ('2026-12-19', '18:40', at(21, 1), FUTURE, at(15, 40, day=19))]:
            with self.subTest(date=date, hour=hour):
                r = self.build(revision(hour, date), now=processed, stage='Б5', positions=deepcopy(POSITIONS))
                self.assertEqual((r['action'], r['T'], r['stage'], r['positions']),
                                 (action, target, 'Б5', POSITIONS))

    def test_contact_not_harvest_and_campaign_fallback(self):
        r = self.build(revision('10:00', '2026-12-19'), contact_timezone=None, busy=False,
                       stage='Б3', harvest_date='2026-12-25')
        self.assertEqual((r['stage'], r['action'], r['T'], r['D']),
                         ('Б3', FUTURE, at(10, day=19), at(10, 2, day=19)))

    def review(self, r):
        self.assertEqual((r['action'], r['urgent'], r.get('T')), ('manager_review', True, None))
        self.assertTrue(r['reason'])

    def test_no_fallback_to_old_confirmation_or_harvest(self):
        for last in [revision(confirmed=False), revision(repeated=False), revision(date=None)]:
            with self.subTest(last=last):
                self.review(self.build(last, harvest_date='2026-12-19'))

    def test_unknown_zone_gap_fold(self):
        for zone, date in [('No/SuchZone', '2027-01-03'), ('Europe/Berlin', '2027-03-28'),
                           ('Europe/Berlin', '2027-10-31')]:
            with self.subTest(zone=zone, date=date):
                self.review(self.build(revision('02:30', date), contact_timezone=zone,
                                       delivery=dict(policy(), window_start='01:00')))

    def test_outside_window_offer_not_assignment(self):
        r = self.build(revision('19:00'))
        self.assertEqual((r['decision'], r.get('T')), ('offer', None))
        self.assertNotIn(r.get('action'), (TODAY, FUTURE))

    def test_budget_ban_and_known_impossibility(self):
        for restrictions in [dict(attempts=2), dict(released_at=at(15, 42)),
                             dict(run_end=at(15, 40)), dict(ended_at=at(15, 39))]:
            with self.subTest(restrictions=restrictions):
                self.review(self.build(revision(), agreed=at(15, 39), **restrictions))
        r = self.build(revision(), forbidden=True)
        self.assertNotIn(r.get('action'), (TODAY, FUTURE))
        self.assertIsNone(r.get('T'))
        self.assertTrue(r['reason'])

    def test_shorter_run_and_positive_lateness(self):
        self.assertEqual(self.build(revision(), run_end=at(15, 40, 30))['D'], at(15, 40, 30))
        for minutes in (0, -1):
            with self.subTest(minutes=minutes), self.assertRaises(ValueError):
                self.build(revision(), minutes=minutes)


class PriorityTests(unittest.TestCase):
    def job(self, jid, start=30, end=35, action=TODAY, **flags):
        return dict(dict(job_id=jid, action=action, T=at(18, start), D=at(18, end),
                         state='waiting', resources=['line', 'did']), **flags)

    def rank(self, jobs, now, free=1, **options):
        from agrobot.promises import prioritize
        capacities = free if isinstance(free, dict) else dict(line=free, did=free)
        before = deepcopy((jobs, capacities))
        r = prioritize(jobs, capacities, now, **options)
        self.assertEqual((jobs, capacities), before)
        return r

    def ordinary(self):
        return self.job('ordinary', action=None, T=None, D=None)

    def test_deadline_then_time_then_id_and_no_head_of_line_blocking(self):
        jobs = [self.ordinary(), self.job('z', 30, 34, FUTURE), self.job('b', 30, 35),
                self.job('a', 30, 35, FUTURE), self.job('c', 29, 35),
                self.job('blocked', 29, 33, resources=['line', 'other-did']),
                self.job('early', 36, 39), self.job('expired', 27, 32),
                self.job('done', state='completed'), self.job('ban', forbidden=True)]
        for order in (jobs, jobs[::-1]):
            self.assertEqual(self.rank(order, at(18, 32), free=10)['order'],
                             ['z', 'c', 'a', 'b', 'ordinary'])

    def test_protection_edges_and_immediate_cancellation(self):
        slot = self.job('p')
        for now, options, state, protected in [
                (at(18, 27, 59), {}, 'waiting', 0), (at(18, 28), {}, 'waiting', 1),
                (at(18, 26), dict(protection_minutes=5), 'waiting', 1),
                (at(18, 27), dict(protection_minutes=5), 'cancelled', 0)]:
            with self.subTest(now=now):
                r = self.rank([self.ordinary(), dict(slot, state=state)], now, **options)
                self.assertEqual(r['protected'], dict(line=protected, did=protected))
                self.assertEqual(r['remaining'], dict(line=1-protected, did=1-protected))
                self.assertEqual(r['order'], [] if protected else ['ordinary'])
                self.assertEqual(r['at_risk'], 0)

    def test_missing_line_protects_did_once(self):
        slot = self.job('p', resources=['did', 'did', 'line'])
        jobs = [slot, deepcopy(slot), dict(self.ordinary(), resources=['did'])]
        r = self.rank(jobs, at(18, 29), free={'did': 1})
        self.assertEqual((r['protected']['did'], r['remaining']['did'], r['at_risk'], r['order']),
                         (1, 0, 1, []))

    def test_missing_line_at_target_does_not_delay_neighbor(self):
        jobs = [self.job('p'), self.ordinary(), self.job('neighbor', resources=['did'])]
        r = self.rank(jobs, at(18, 30), free={'did': 1})
        self.assertEqual((r['order'], r['protected']['did'], r['remaining']['did']),
                         (['neighbor'], 0, 1))

    def test_deduplicate_exclude_reserves_and_count_incomplete_sets_once(self):
        a = self.job('a', resources=['line', 'did', 'did'])
        jobs = [a, deepcopy(a), self.job('r', state='reserved', reservation_id='issued'),
                self.job('bad', compatible=False), self.job('talk', state='talking')]
        r = self.rank(jobs, at(18, 29), free=2)
        self.assertEqual((r['protected'], r['remaining'], r['at_risk']),
                         (dict(line=1, did=1), dict(line=1, did=1), 0))
        r = self.rank(jobs + [self.job('b')], at(18, 29))
        self.assertEqual((r['protected'], r['at_risk']), (dict(line=1, did=1), 1))
        r = self.rank([a], at(18, 29), free=0)
        self.assertEqual((r['protected'], r['at_risk']), (dict(line=0, did=0), 1))
        r = self.rank([a, self.job('b')], at(18, 29), free=dict(line=3, did=1))
        self.assertEqual((r['protected'], r['remaining'], r['at_risk']),
                         (dict(line=2, did=1), dict(line=1, did=0), 1))


class PromiseQueueTests(Fixture):
    def setUp(self):
        super().setUp()
        from agrobot.attempts import AttemptStore
        self.store_type = AttemptStore
        self.db = AttemptStore(self.path, self.clock)
        self.addCleanup(self.db.close)
        self.scope = dict(self.b, run_id='promises')
        self.ids = count()

    def snap(self):
        return self.db.snapshot(self.b, self.scope)

    def command(self, kind, **data):
        return dict(command_id=f'p{next(self.ids)}', scope=self.scope, kind=kind, payload=data,
                    expected_version=0 if kind == 'create_run' else self.snap()['version'],
                    occurred_at=self.now.isoformat())

    def apply(self, kind, **data):
        cmd = self.command(kind, **data)
        result = self.db.execute(self.b, cmd)
        self.assertEqual(result['outcome'], 'applied', result)
        return cmd, result

    def open_run(self, end='19:00', minutes=5, selection=None, **window):
        self.delivery = dict(policy(end), **window)
        self.settings = settings(minutes)
        self.apply('create_run', selection=selection or [self.y], starts_at=self.now.isoformat(), ends_at=None,
                   profile_id='pbx', source='adapter', limit=self.delivery['limit'], attempt_limit=2, busy_minutes=5,
                   no_answer_minutes=9, pause_minutes=3, lateness_minutes=minutes, delivery=self.delivery)

    def start(self, target=at(18, 30), end='19:00', minutes=5, action=TODAY, positions=True, job_id='p'):
        self.open_run(end, minutes)
        last = revision(target.strftime('%H:%M'), target.date().isoformat(), timezone='UTC',
                        readback_ref='R1', confirmation_ref='U1')
        card = dict(line='answered', stage='Б5' if positions else 'Б4', activity='active',
                    positions=POSITIONS if positions else [], action=action, callback_at=target.isoformat())
        return self.apply('create_job', job_id=job_id, contact_id=self.y, basis=action, card=card,
                          agreement=dict(agreed_at=self.now.isoformat(), revisions=[last]),
                          due_at=target.isoformat(), plan_version=1)

    def tick(self, now, job_id='p', **facts):
        from agrobot.scheduler import tick
        from agrobot.storage import connect
        self.now = now
        with closing(connect(self.path)) as db:
            return tick(db, self.scope, job_id, self.delivery, self.settings, facts, now)

    def plans(self):
        from agrobot.storage import connect
        with closing(connect(self.path)) as db:
            return [tuple(row) for row in db.execute('SELECT job_id,plan_version FROM active_plans')]

    def idle(self):
        s = self.snap()
        job, = s['jobs']
        self.assertEqual((s['attempts'], s['calls'], s['run']['spent'], job['reservation_id']),
                         ([], [], 0, None))

    def sql(self, stmt, *args):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(stmt, args)

    def moscow(self, goods=False, **changes):
        self.open_run(end='18:41', minutes=2)
        self.sql('UPDATE campaign_contacts SET timezone=? WHERE contact_id=?', 'Europe/Moscow', self.y)
        self.now = at(14, 1)
        first = revision('18:30', timezone='Europe/Moscow', readback_ref='R1', confirmation_ref='U1')
        last = dict(first, local_time='18:40', change_ref='U2', readback_ref='R2', confirmation_ref='U3')
        last.update(changes)
        card = dict(line='answered', stage='Б5' if goods else 'Б2', activity='active', busy_reported=True,
                    busy_source='TR19:U1', positions=deepcopy(POSITIONS) if goods else [], action=TODAY)
        return self.command('create_job', job_id='p', contact_id=self.y, basis=TODAY, card=card,
                            due_at=at(15, 40).isoformat(), plan_version=1,
                            agreement=dict(agreed_at=self.now.isoformat(), revisions=[first, last]))

    def rejected(self, cmd, goods=False):
        receipt = self.db.execute(self.b, cmd)
        before = self.snap()
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual(self.snap(), before)
        self.now = datetime.fromisoformat(cmd['payload']['due_at'])
        reserve = self.command('reserve', job_id='p', reservation_id='unsafe')
        result = self.db.execute(self.b, reserve)
        s = self.snap()
        self.assertEqual((receipt['outcome'], result['outcome'], self.plans()), ('review', 'blocked', []))
        v = cmd['expected_version'] + 1
        self.assertEqual((receipt['version'], s['version'], before['journal'][-1]['version']), (v, v, v))
        for state in (before, s):
            self.assertEqual((state['jobs'], state['attempts'], state['calls'], state['run']['spent']),
                             ([], [], [], 0))
        card, = s['cards']
        self.assertEqual((card['line'], card['stage'], card['action'], card['activity'], card['positions']),
                         ('answered', 'Б5' if goods else 'Б4', 'manager_review', 'active', POSITIONS if goods else []))
        self.assertIs(card['urgent'], True)
        self.assertTrue(card['reason'])
        self.assertIsNone(card.get('callback_at'))
        return card

    def test_e19_busy_no_agreement(self):
        cmd = self.moscow()
        del cmd['payload']['agreement']
        card = self.rejected(cmd)
        self.assertEqual(card['reason'], 'busy_without_agreed_time')
        self.db.execute(self.b, self.command('create_job', **cmd['payload']))
        self.assertEqual(self.snap()['cards'], [card])
        self.assertEqual((self.snap()['jobs'], self.plans()), ([], []))

    def test_callback_is_not_consent(self):
        cmd = self.moscow(goods=True)
        data = cmd['payload']
        del data['agreement']
        data['card']['callback_at'] = data['due_at']
        self.rejected(cmd, goods=True)

    def test_interrupted_readback(self):
        self.rejected(self.moscow(repeated=False))

    def test_old_confirmation_not_enough(self):
        self.rejected(self.moscow(confirmed=False, confirmation_ref=None))

    def test_reused_readback_and_consent(self):
        self.rejected(self.moscow(readback_ref='R1', confirmation_ref='U1'))

    def test_change_is_not_consent(self):
        self.rejected(self.moscow(confirmation_ref='U2'))

    def test_padded_old_consent(self):
        self.rejected(self.moscow(confirmation_ref=' U1 '))

    def test_padding_in_prior_revision(self):
        cmd = self.moscow(readback_ref='R1')
        cmd['payload']['agreement']['revisions'][0]['readback_ref'] = ' R1 '
        self.rejected(cmd)

    def test_reuse_across_evidence_roles(self):
        self.rejected(self.moscow(change_ref=' U1 ', confirmation_ref=' R1 '))

    def test_return_to_first_hour_requires_new_consent(self):
        cmd = self.moscow()
        data = cmd['payload']
        history = data['agreement']['revisions']
        history.append(dict(history[0], change_ref='U4', readback_ref='R3', confirmation_ref=' U1 '))
        data['due_at'] = at(15, 30).isoformat()
        self.rejected(cmd)

    def test_fresh_evidence_after_confirmed_first_hour(self):
        cmd = self.moscow()
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'applied')
        proof = self.snap()['cards'][0]['time_agreement']
        self.assertEqual([proof[k] for k in ('change_ref', 'readback_ref', 'confirmation_ref')],
                         ['U2', 'R2', 'U3'])
        self.assertEqual((datetime.fromisoformat(proof['T']), self.plans()), (at(15, 40), [('p', 1)]))

    def test_numeric_confirmation_not_boolean(self):
        self.rejected(self.moscow(confirmed=1))

    def test_missing_readback_evidence(self):
        self.rejected(self.moscow(readback_ref='  '))

    def test_missing_change_evidence(self):
        self.rejected(self.moscow(change_ref=None))

    def test_missing_confirmation_evidence(self):
        self.rejected(self.moscow(confirmation_ref=''))

    def test_zone_mismatch_even_at_same_offset(self):
        self.rejected(self.moscow(timezone='Europe/Minsk'))

    def test_naive_agreement(self):
        cmd = self.moscow()
        cmd['payload']['agreement']['agreed_at'] = '2026-12-18T14:01:00'
        self.rejected(cmd)

    def test_old_target(self):
        cmd = self.moscow()
        cmd['payload']['due_at'] = at(15, 30).isoformat()
        self.rejected(cmd)

    def test_old_callback(self):
        cmd = self.moscow()
        cmd['payload']['card']['callback_at'] = at(15, 30).isoformat()
        self.rejected(cmd)

    def test_wrong_action(self):
        cmd = self.moscow()
        cmd['payload']['basis'] = cmd['payload']['card']['action'] = FUTURE
        self.rejected(cmd)

    def test_offer_at_window_end(self):
        cmd = self.moscow(local_time='18:41')
        cmd['payload']['due_at'] = at(15, 41).isoformat()
        receipt = self.db.execute(self.b, cmd)
        self.assertEqual((receipt['outcome'], self.snap()['jobs'], self.plans()), ('offer', [], []))
        self.assertFalse(any(c.get('callback_at') for c in self.snap()['cards']))

    def test_review_ownership_and_journal_rollback(self):
        cmd = self.moscow(confirmed=False)
        self.sql('INSERT INTO active_plans(contact_id,run_id,job_id,plan_version) VALUES (?,?,?,?)',
                 self.y, 'other', 'p', 1)
        before = self.snap()
        self.forbidden(self.db.execute(self.a, cmd))
        self.assertEqual(self.snap(), before)
        stale = dict(cmd, command_id='old', expected_version=0)
        self.assertEqual(self.db.execute(self.b, stale)['outcome'], 'stale')
        self.assertEqual(self.db.execute(self.b, dict(cmd, command_id='foreign'))['outcome'], 'conflict')
        self.assertEqual((self.snap()['cards'], self.plans()), ([], [('p', 1)]))
        self.sql('UPDATE active_plans SET run_id=? WHERE contact_id=?', self.scope['run_id'], self.y)
        before = self.snap()
        self.sql("""CREATE TRIGGER fail_event BEFORE INSERT ON attempt_events
                    BEGIN SELECT RAISE(ABORT, 'qa event failure'); END""")
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'qa event failure'):
            self.db.execute(self.b, cmd)
        self.assertEqual(self.snap(), before)
        self.assertEqual(self.plans(), [('p', 1)])
        self.sql('DROP TRIGGER fail_event')
        self.rejected(cmd)

    def create_e20(self, goods):
        cmd = self.moscow(goods)
        data = cmd['payload']
        data['card']['busy_source'] = 'TR20:U1'
        data['agreement']['revisions'][0] = revision('18:30', timezone='Europe/Moscow',
                                                    repeated=False, confirmed=False, proposal_ref='R1')
        receipt = self.db.execute(self.b, cmd)
        self.assertEqual(receipt['outcome'], 'applied')
        s = self.snap()
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual(self.snap(), s)
        card, = s['cards']
        job, = s['jobs']
        self.assertEqual((job['basis'], datetime.fromisoformat(job['due_at']), self.plans()),
                         (TODAY, at(15, 40), [('p', 1)]))
        self.assertIn('time_agreement', card)
        proof = card['time_agreement']
        self.assertEqual([datetime.fromisoformat(proof[k]) for k in ('agreed_at', 'T', 'D')],
                         [at(14, 1), at(15, 40), at(15, 41)])
        self.assertEqual([proof[k] for k in ('local_date', 'local_time', 'timezone', 'offset',
                                             'change_ref', 'readback_ref', 'confirmation_ref')],
                         ['2026-12-18', '18:40', 'Europe/Moscow', '+03:00', 'U2', 'R2', 'U3'])
        self.assertEqual((card['action'], datetime.fromisoformat(card['callback_at'])), (TODAY, at(15, 40)))
        return card, proof

    def e20(self, goods):
        card, proof = self.create_e20(goods)
        self.now = at(15, 30)
        early = self.command('reserve', job_id='p', reservation_id='old')
        self.assertEqual(self.db.execute(self.b, early)['outcome'], 'blocked')
        self.apply('cancel_slot', job_id='p')
        after, = self.snap()['cards']
        self.assertEqual((after['action'], after.get('callback_at'), after['time_agreement'], self.plans()),
                         ('complete', None, proof, []))
        for c in (card, after):
            self.assertEqual((c['stage'], c['positions']), ('Б5', POSITIONS) if goods else ('Б4', []))
        self.idle()

    def test_e20_goods(self):
        self.e20(True)

    def test_e20_busy(self):
        self.e20(False)

    def test_incompatible_at_issue(self):
        self.start()
        self.assertNotEqual(self.tick(at(18, 30), compatible=False)['decision'], 'ready')
        cmd = self.command('reserve', job_id='p', reservation_id='bad')
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.idle()
        self.assertEqual(self.tick(self.now, compatible=True)['decision'], 'ready')
        self.apply('reserve', job_id='p', reservation_id='good')

    def competing_jobs(self, limit=2):
        with closing(self.registry(self.path, self.clock)) as reg:
            other = reg.attach(**self.b, raw_phone='+44 20 7946 0124')[1]
        self.open_run(selection=[self.y, other], limit=limit)
        proof = dict(agreed_at=self.now.isoformat(), revisions=[revision('18:30', timezone='UTC',
                      readback_ref='R1', confirmation_ref='U1')])
        self.apply('create_job', job_id='p', contact_id=self.y, basis=TODAY, agreement=proof,
                   card=dict(activity='active', action=TODAY, line='answered', stage='Б4'),
                   plan_version=1, due_at=at(18, 30).isoformat())
        self.apply('create_job', job_id='q', contact_id=other, basis='initial', card=dict(activity='active'),
                   plan_version=1, due_at=self.now.isoformat())

    def test_five_minute_protection_released_by_cancel(self):
        self.competing_jobs()
        self.settings['values']['protection_minutes'] = 5
        resources = dict(resources=['did', 'line'], capacities=dict(did=1, line=1))
        self.tick(at(18, 26), **resources)
        cmd = self.command('reserve', job_id='q', reservation_id='ordinary', **resources)
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.assertEqual([j['reservation_id'] for j in self.snap()['jobs']], [None, None])
        self.now = at(18, 27)
        self.apply('cancel_slot', job_id='p')
        self.apply('reserve', job_id='q', reservation_id='released', **resources)
        self.assertEqual([j['reservation_id'] for j in self.snap()['jobs']], [None, 'released'])

    def test_corrupt_confirmation_releases_protection_without_tick(self):
        self.competing_jobs()
        resources = dict(resources=['did', 'line'], capacities=dict(did=1, line=1))
        self.tick(at(18, 28), **resources)
        self.remove_confirmation()
        self.apply('reserve', job_id='q', reservation_id='ordinary', **resources)
        self.assertEqual([j['reservation_id'] for j in self.snap()['jobs']], [None, 'ordinary'])

    def test_protected_did_and_line_at_issue(self):
        self.competing_jobs()
        free = dict(did=1, line=1, spare=1)
        self.tick(at(18, 28), resources=['did', 'line'], capacities=free)
        for shared in ('did', 'line'):
            cmd = self.command('reserve', job_id='q', reservation_id=shared,
                               resources=[shared, 'spare'], capacities=free)
            self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
            self.assertEqual([j['reservation_id'] for j in self.snap()['jobs']], [None, None])
        self.apply('cancel_slot', job_id='p')
        self.apply('reserve', job_id='q', reservation_id='released', resources=['did', 'line'], capacities=free)

    def test_late_start_busy_never_retries(self):
        self.start()
        self.now = at(18, 34, 59)
        self.apply('reserve', job_id='p', reservation_id='ok')
        self.apply('admit', job_id='p')
        self.apply('dispatch', job_id='p', line_id='line', result='accepted')
        for status, instant in [('dial_started', at(18, 35)), ('busy', at(18, 35, 1))]:
            self.now = instant
            event = dict(scope=self.scope, source='adapter', profile_id='pbx', line_id='line',
                         attempt_id=self.snap()['attempts'][0]['attempt_id'], status=status,
                         event_id=status, occurred_at=instant.isoformat())
            self.assertEqual(self.db.on_call_event(self.b, event)['outcome'], 'applied')
            s = self.snap()
            card, = s['cards']
            self.assertEqual((card['violation'], card['stop_requested'], card['urgent'], card['action']),
                             ('late_start', True, True, 'manager_review'))
            self.assertEqual((s['run']['spent'], len(s['attempts']), [j['job_id'] for j in s['jobs']],
                              self.plans(), card.get('callback_at')), (1, 1, ['p'], [], None))

    def test_corrected_agreement_one_job(self):
        from agrobot.promises import build_promise
        result = build_promise(dict(agreed_at=self.now, revisions=[revision('18:30'), revision()]),
                               policy(), settings(), dict(busy=True), self.now)
        self.start(result['T'], action=result['action'], positions=False)
        job, = self.snap()['jobs']
        self.assertEqual((job['basis'], datetime.fromisoformat(job['due_at'])), (TODAY, at(18, 40)))
        self.assertEqual(self.plans(), [('p', 1)])
        self.idle()

    def test_replay_stale(self):
        cmd, receipt = self.start(at(18, 40), positions=False)
        before = self.snap()
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual(self.snap(), before)
        stale = self.command('cancel_slot', job_id='p')
        stale['expected_version'] = cmd['expected_version']
        self.assertEqual(self.db.execute(self.b, stale)['outcome'], 'stale')
        job, = self.snap()['jobs']
        self.assertEqual((job['basis'], datetime.fromisoformat(job['due_at'])), (TODAY, at(18, 40)))
        self.assertEqual(self.plans(), [('p', 1)])
        self.idle()

    def test_slot_edges_and_expiry(self):
        self.start(at(18, 40), '18:41', 2)
        decisions = [self.tick(t)['decision'] for t in
                     (at(18, 39, 59), at(18, 40), at(18, 40, 59), at(18, 41))]
        self.assertNotEqual(decisions[0], 'ready')
        self.assertEqual(decisions[1:], ['ready', 'ready', 'manager_review'])
        self.assertEqual(self.plans(), [])
        self.idle()

    def test_reserve_cannot_bypass_window_end(self):
        self.start(at(18, 40), '18:41', 2)
        self.now = at(18, 41)
        cmd = self.command('reserve', job_id='p', reservation_id='late')
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.idle()

    def test_dispatch_rechecks_deadline_after_admission(self):
        self.start(at(18, 40), '18:41', 2)
        self.now = at(18, 40, 59)
        self.apply('reserve', job_id='p', reservation_id='in-time')
        self.apply('admit', job_id='p')
        self.now = at(18, 41)
        cmd = self.command('dispatch', job_id='p', line_id='line', result='accepted')
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.assertEqual(self.snap()['run']['spent'], 0)
        self.assertEqual(self.snap()['calls'], [])

    def test_foreign_lock_then_release_without_fifteen_minutes(self):
        self.start()
        self.tick(at(18, 29))
        self.idle()
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd('lock', 0, 'claim'))['outcome'], 'applied')
            waiting = self.tick(at(18, 30))
            self.assertNotEqual(waiting['decision'], 'ready')
            self.assertIsNone(waiting['next_check_at'])
            self.now = at(18, 32)
            cmd = self.cmd('free', 1, 'release', claim_version=1, ended_at=self.now.isoformat(),
                           human=False, banned=False)
            cmd['occurred_at'] = self.now.isoformat()
            self.assertEqual(reg.release(self.a, cmd)['outcome'], 'applied')
        # Реальный отбой накладывает ещё N-05; нулевая пауза изолирует N-18.
        self.settings = dict(version=5, values=dict(DEFAULTS, pause_minutes=0))
        r = self.tick(self.now)
        self.assertEqual((r['decision'], r['dial_not_before']), ('ready', at(18, 32)))
        self.idle()

    def test_capacity_release_and_actual_start(self):
        self.start()
        self.assertNotEqual(self.tick(at(18, 30), capacity_available=False)['decision'], 'ready')
        self.idle()
        self.assertEqual(self.tick(at(18, 32), capacity_available=True)['decision'], 'ready')
        self.apply('reserve', job_id='p', reservation_id='ok')
        self.apply('admit', job_id='p')
        self.apply('dispatch', job_id='p', line_id='line', result='accepted')
        job, = self.snap()['jobs']
        event = dict(scope=self.scope, source='adapter', profile_id='pbx', line_id='line',
                     attempt_id=job['attempt_id'], status='dial_started', event_id='dial',
                     occurred_at=self.now.isoformat())
        self.assertEqual(self.db.on_call_event(self.b, event)['outcome'], 'applied')
        self.assertEqual(self.snap()['run']['spent'], 1)

    def missed(self, end, deadline):
        self.start(end=end)
        self.tick(at(18, 30), capacity_available=False)
        self.apply('pause')
        self.tick(deadline - timedelta(seconds=1))
        self.assertEqual(self.plans(), [('p', 1)])
        self.assertEqual(self.tick(deadline)['decision'], 'manager_review')
        self.tick(at(18, 45))
        self.assertEqual(self.plans(), [])
        self.idle()
        s = self.snap()
        card, = s['cards']
        job, = s['jobs']
        self.assertEqual((job['state'], datetime.fromisoformat(job['due_at'])), ('cancelled', at(18, 30)))
        self.assertEqual((card['action'], card['urgent'], card.get('callback_at'), card['positions']),
                         ('manager_review', True, None, POSITIONS))
        self.assertEqual(s['run']['state'], 'paused')

    def test_direct_reserve_at_deadline_before_availability_check(self):
        for blocker in ('paused', 'full'):
            with self.subTest(blocker=blocker):
                case = PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.competing_jobs(limit=1)
                if blocker == 'paused':
                    case.apply('pause')
                else:
                    case.apply('reserve', job_id='q', reservation_id='occupied')
                before = case.snap()
                self.assertIn(('p', 1), case.plans())
                case.now = at(18, 35)
                cmd = case.command('reserve', job_id='p', reservation_id='late')
                receipt = case.db.execute(case.b, cmd)
                self.assertEqual(receipt['outcome'], 'blocked')
                after = case.snap()
                self.assertEqual(case.plans(), [('q', 1)])
                self.assertEqual(after['jobs'][1], before['jobs'][1])
                self.assertEqual((after['jobs'][0]['state'], after['run']['spent'], after['attempts']),
                                 ('cancelled', 0, []))
                card, = [c for c in after['cards'] if c.get('time_agreement')]
                self.assertEqual((card['action'], card['urgent'], card.get('callback_at')),
                                 ('manager_review', True, None))
                self.assertEqual(case.db.execute(case.b, cmd), receipt)
                self.assertEqual(case.snap(), after)

    def test_paused_lateness(self):
        self.missed('19:00', at(18, 35))

    def test_paused_short_window(self):
        self.missed('18:33', at(18, 33))

    def test_future_day_and_concurrent_cancellation(self):
        self.start(at(18, 40, day=19), action=FUTURE, positions=False)
        self.tick(at(18, 39, day=19))
        self.assertEqual(self.snap()['cards'][0]['action'], FUTURE)
        commands = [self.command('cancel_slot', job_id='p') for _ in range(2)]

        def cancel(i, gate):
            with closing(self.store_type(self.path, self.clock)) as db:
                gate.wait()
                return db.execute(self.b, commands[i])['outcome']

        self.assertCountEqual(self.race(cancel), ['applied', 'stale'])
        self.assertEqual(self.snap()['cards'][0]['action'], 'complete')
        self.assertEqual(self.plans(), [])
        self.assertNotEqual(self.tick(at(18, 40, day=19))['decision'], 'ready')
        self.idle()

    def zone(self, name):
        self.sql('UPDATE campaign_contacts SET timezone=? WHERE contact_id=?', name, self.y)

    def rows(self, query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchall()

    def decisions(self):
        return self.rows('''SELECT decision,reason,dial_not_before,spent_before,spent_after
                            FROM admission_decided WHERE job_id='p' ORDER BY rowid''')

    def reviewed(self, before, reason=None):
        s = self.snap()
        job, = s['jobs']
        card, = s['cards']
        self.assertEqual((s['version'], s['run']['spent'], s['calls'], self.plans()),
                         (before['version'] + 1, 0, [], []))
        self.assertEqual((job['state'], job['reservation_id'], job['due_at']),
                         ('cancelled', None, before['jobs'][0]['due_at']))
        self.assertEqual((card['action'], card.get('urgent'), card.get('callback_at')),
                         ('manager_review', True, None))
        self.assertEqual((card['stage'], card['positions'], card.get('time_agreement')),
                         ('Б5', POSITIONS, before['cards'][0].get('time_agreement')))
        self.assertEqual([(a['attempt_id'], a['status'], a['dispatched_at']) for a in s['attempts']],
                         [(a['attempt_id'], 'cancelled', None) for a in before['attempts']])
        self.assertEqual(self.rows('SELECT job_id FROM scheduler_state'), [])
        if reason:
            self.assertEqual(self.decisions()[-1], ('manager_review', reason, None, 0, 0))

    def review_tick(self, now, reason, **facts):
        before = self.snap()
        result = self.tick(now, **facts)
        self.assertEqual((result['decision'], result['reason'], result['dial_not_before']),
                         ('manager_review', reason, None))
        self.reviewed(before, reason)
        after = self.snap(), self.decisions()
        self.assertEqual(self.tick(now)['decision'], 'manager_review')
        self.assertEqual((self.snap(), self.decisions()), after)

    def test_new_york_at_original_window_end(self):
        self.start(at(18, 40), '18:41', 2)
        self.zone('America/New_York')
        self.review_tick(at(18, 41), 'agreement_mismatch')

    def test_future_london_same_offset_inside_slot(self):
        self.start(at(18, 40, day=19), '18:41', 2, FUTURE)
        self.zone('Europe/London')
        self.review_tick(at(18, 40, 59, day=19), 'agreement_mismatch')

    def test_missing_proof_cannot_be_replaced_by_facts(self):
        self.start()
        proof = self.snap()['cards'][0]['time_agreement']
        self.sql("UPDATE attempt_cards SET card=json_remove(card,'$.time_agreement')")
        self.review_tick(at(18, 30), 'agreement_mismatch', time_agreement=proof)

    def test_corrupt_agreement_has_no_dial_or_protection_deadline(self):
        from agrobot.delivery import calculate_timing
        self.start()
        proof = self.snap()['cards'][0]['time_agreement']
        for key, value in [('T', at(18, 31).isoformat()), ('D', None), ('D', 'broken'),
                           ('D', at(18, 30).isoformat()), ('local_date', '2026-12-19'),
                           ('local_time', '18:31'), ('offset', '+01:00'), ('timezone', 'Europe/London')]:
            with self.subTest(key=key, value=value):
                bounds = dict(promised_at=at(18, 30), due_at=at(18, 30),
                              time_agreement={**proof, key: value})
                r = calculate_timing(self.delivery, self.settings, bounds, at(18, 30))
                self.assertEqual((r['reason'], r['dial_not_before'], r.get('D')),
                                 ('agreement_mismatch', None, None))

    def reject_command(self, cmd, reason='agreement_mismatch'):
        before, prior = self.snap(), self.decisions()
        receipt = self.db.execute(self.b, cmd)
        self.assertEqual((receipt['outcome'], receipt['version']), ('blocked', before['version'] + 1))
        self.reviewed(before, reason)
        self.assertEqual(self.decisions(), prior + [('manager_review', reason, None, 0, 0)])
        after = self.snap()
        entry, = [e for e in after['journal'] if e['event_id'] == receipt['event_id']]
        self.assertEqual((entry['kind'], entry['request']['command_id'], entry['outcome'], entry['version']),
                         (cmd['kind'], cmd['command_id'], 'blocked', receipt['version']))
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual((self.snap(), self.decisions()), (after, prior + [('manager_review', reason, None, 0, 0)]))

    def reserve_slot(self, admit=False):
        self.start(at(18, 40), '18:41', 2)
        self.now = at(18, 40)
        self.apply('reserve', job_id='p', reservation_id='slot')
        if admit:
            self.apply('admit', job_id='p')

    def test_zone_changed_after_reserve(self):
        self.reserve_slot()
        self.zone('America/New_York')
        self.reject_command(self.command('admit', job_id='p'))

    def test_zone_changed_after_admit_without_tick(self):
        self.reserve_slot(admit=True)
        self.assertIsNone(self.snap()['cards'][0]['action'])
        self.zone('Europe/London')
        self.reject_command(self.command('dispatch', job_id='p', line_id='line', result='accepted'))

    def remove_confirmation(self):
        self.sql("UPDATE attempt_cards SET card=json_remove(card,'$.time_agreement.confirmation_ref')")

    def reject_dispatch(self):
        self.reject_command(self.command('dispatch', job_id='p', line_id='line', result='accepted'))

    def replace_due(self, value):
        # Потеря соответствия принятому create_job, не новая договорённость.
        self.sql("UPDATE attempt_jobs SET due_at=? WHERE job_id='p'", value)

    def dispatch_with_changed_due(self, value):
        self.reserve_slot(admit=True)
        self.replace_due(value)
        self.reject_dispatch()

    def test_dispatch_naive_due(self):
        self.dispatch_with_changed_due('2026-12-18T18:45:00')

    def test_dispatch_unparseable_due(self):
        self.dispatch_with_changed_due('not-a-date')

    def test_dispatch_empty_due(self):
        self.dispatch_with_changed_due('')

    def test_dispatch_substituted_future_due(self):
        self.dispatch_with_changed_due(at(18, 45).isoformat())

    def test_unverified_time_has_no_protection_or_dial(self):
        from agrobot.delivery import calculate_timing
        bounds = dict(promised_at=None, time_agreement=None, due_at=None)
        result = calculate_timing(policy(), settings(), bounds, at(18, 28))
        self.assertEqual((result['reason'], result.get('D'), result['dial_not_before']),
                         ('agreement_mismatch', None, None))

    def test_tick_invalid_due_after_admission(self):
        self.reserve_slot(admit=True)
        self.replace_due('broken')
        self.review_tick(self.now, 'agreement_mismatch')

    def test_paused_tick_naive_due_before_target(self):
        self.start()
        self.apply('pause')
        self.replace_due('2026-12-18T18:30:00')
        self.review_tick(at(18, 28), 'agreement_mismatch')
        self.assertEqual(self.snap()['run']['state'], 'paused')

    def test_pause_revokes_admitted_invalid_due_without_tick(self):
        self.reserve_slot(admit=True)
        self.replace_due('broken')
        before = self.snap()
        cmd, receipt = self.apply('pause')
        self.reviewed(before)
        after = self.snap()
        self.assertEqual(after['run']['state'], 'paused')
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual(self.snap(), after)

    def test_invalid_due_rollback_before_receipt_and_replay(self):
        self.reserve_slot(admit=True)
        self.replace_due('broken')
        self.rollback_revocation()

    def test_invalid_forecast_releases_shared_did_without_tick(self):
        self.competing_jobs()
        resources = dict(resources=['did'], capacities=dict(did=1))
        self.tick(at(18, 28), **resources)
        cmd = self.command('reserve', job_id='q', reservation_id='first', **resources)
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.replace_due('broken')
        self.apply('reserve', job_id='q', reservation_id='ordinary', **resources)
        s = self.snap()
        self.assertEqual([(j['job_id'], j['reservation_id']) for j in s['jobs']],
                         [('p', None), ('q', 'ordinary')])
        self.assertEqual((s['attempts'], s['calls'], s['run']['spent']), ([], [], 0))

    def test_dispatch_changed_basis_cannot_hide_promise(self):
        self.reserve_slot(admit=True)
        self.sql("UPDATE attempt_jobs SET basis='initial' WHERE job_id='p'")
        self.reject_dispatch()

    def test_extended_proof_cannot_reopen_original_deadline(self):
        self.expanded()
        self.assertEqual(self.tick(at(18, 40, 59))['decision'], 'ready')
        self.apply('reserve', job_id='p', reservation_id='slot')
        self.apply('admit', job_id='p')
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.time_agreement.D',?)",
                 at(18, 42).isoformat())
        self.now = at(18, 41)
        self.reject_dispatch()

    def test_late_start_without_previous_action_then_busy(self):
        self.reserve_slot()
        proof = self.snap()['cards'][0]['time_agreement']
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.action',null)")
        self.apply('admit', job_id='p')
        self.assertIsNone(self.snap()['attempts'][0]['previous_action'])
        self.apply('dispatch', job_id='p', line_id='line', result='accepted')
        for s in self.call_events(at(18, 41)):
            card, = s['cards']
            self.assertEqual((card.get('violation'), card.get('stop_requested'), card.get('urgent'),
                              card['action'], card.get('callback_at'), card['time_agreement']),
                             ('late_start', True, True, 'manager_review', None, proof))
            self.assertEqual((len(s['attempts']), [j['job_id'] for j in s['jobs']], self.plans()),
                             (1, ['p'], []))

    def test_valid_early_reserve_preserves_plan(self):
        self.start()
        self.now = at(18, 29, 59)
        before = self.snap()
        cmd = self.command('reserve', job_id='p', reservation_id='early')
        receipt = self.db.execute(self.b, cmd)
        self.assertEqual((receipt['outcome'], receipt['version']), ('blocked', before['version']))
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        after = self.snap()
        for key in ('jobs', 'cards', 'version'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(self.plans(), [('p', 1)])
        self.idle()
        self.now = at(18, 30)
        self.apply('reserve', job_id='p', reservation_id='on-time')

    def test_removed_confirmation_at_direct_dispatch(self):
        self.reserve_slot(admit=True)
        self.remove_confirmation()
        self.reject_dispatch()

    def test_blank_readback_before_admit(self):
        self.reserve_slot()
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.time_agreement.readback_ref','  ')")
        self.reject_command(self.command('admit', job_id='p'))

    def test_numeric_confirmation_before_dispatch(self):
        self.reserve_slot(admit=True)
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.time_agreement.confirmation_ref',1)")
        self.reject_dispatch()

    def admit_e20(self):
        self.create_e20(True)
        self.now = at(15, 40)
        self.apply('reserve', job_id='p', reservation_id='slot')
        self.apply('admit', job_id='p')

    def test_e20_removed_change_at_dispatch(self):
        self.admit_e20()
        self.sql("UPDATE attempt_cards SET card=json_remove(card,'$.time_agreement.change_ref')")
        self.reject_dispatch()

    def test_e20_prior_confirmation_at_dispatch(self):
        self.admit_e20()
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.time_agreement.confirmation_ref','U1')")
        self.reject_dispatch()

    def valid_dispatch(self):
        proof = self.snap()['cards'][0]['time_agreement']
        cmd, result = self.apply('dispatch', job_id='p', line_id='line', result='accepted')
        s = self.snap()
        attempt, = s['attempts']
        self.assertEqual((datetime.fromisoformat(attempt['dispatched_at']), s['run']['spent'],
                          s['cards'][0]['time_agreement']), (self.now, 0, proof))
        self.assertEqual(self.db.execute(self.b, cmd), result)
        self.assertEqual(self.snap(), s)

    def test_dispatch_after_e20_correction(self):
        self.admit_e20()
        self.valid_dispatch()

    def check_pending_review(self, proof):
        s = self.snap()
        job, = s['jobs']
        card, = s['cards']
        self.assertEqual((job['state'], job['reservation_id'], s['run']['spent'], self.plans()),
                         ('dispatched', 'slot', 0, []))
        self.assertEqual((card['action'], card['urgent'], card.get('callback_at'), card['time_agreement']),
                         ('manager_review', True, None, proof))

    def test_resume_after_deadline_without_tick(self):
        self.reserve_slot(admit=True)
        self.valid_dispatch()
        proof = self.snap()['cards'][0]['time_agreement']
        self.apply('pause')
        self.assertEqual(self.plans(), [('p', 1)])
        self.now = at(18, 41, 1)
        cmd, result = self.apply('resume')
        self.assertEqual(self.snap()['run']['state'], 'running')
        self.check_pending_review(proof)
        before = self.snap()
        self.assertEqual(self.db.execute(self.b, cmd), result)
        self.assertEqual(self.snap(), before)

    def unresolved_dispatch(self):
        self.reserve_slot(admit=True)
        self.valid_dispatch()
        proof = self.snap()['cards'][0]['time_agreement']
        self.apply('pause')
        self.assertEqual(self.tick(at(18, 41))['decision'], 'manager_review')
        s = self.snap()
        job, = s['jobs']
        card, = s['cards']
        self.assertEqual((s['run']['state'], s['run']['spent'], job['state'], job['reservation_id']),
                         ('paused', 0, 'dispatched', 'slot'))
        self.assertEqual((card['action'], card.get('urgent'), card.get('callback_at'),
                          card['time_agreement'], self.plans()), ('manager_review', True, None, proof, []))
        self.assertEqual(self.rows('SELECT decision,dial_not_before FROM scheduler_state'),
                         [('manager_review', None)])

    def second_run(self, actor, contact, target=at(18, 50), job_id='p'):
        # Общие БД, часы и последовательность команд, отдельный контекст запуска.
        other = copy(self)
        other.b, other.y = actor, contact
        other.scope = dict(actor, run_id='B')
        other.start(target, job_id=job_id)
        other.idle()
        self.assert_second_plan(contact, job_id)
        return other

    def assert_second_plan(self, contact, job_id='p'):
        self.assertEqual(self.rows('SELECT contact_id,run_id,job_id,plan_version,spent FROM active_plans'),
                         [(contact, 'B', job_id, 1, 0)])

    def held_until_proven(self, actor, contact):
        self.unresolved_dispatch()
        other = self.second_run(actor, contact)
        self.now = other.now = at(18, 50)
        decision = other.tick(self.now)
        cmd = other.command('reserve', job_id='p', reservation_id='unsafe')
        result = self.db.execute(actor, cmd)
        self.assertEqual((decision['decision'], decision['dial_not_before'], result['outcome']),
                         ('hold', None, 'blocked'))
        other.idle()
        self.assert_second_plan(contact)
        self.cancel_old_dispatch(other)

    def cancel_old_dispatch(self, other):
        before = other.snap()
        cmd, result = self.apply('cancel_before_start', job_id='p', proven=True)
        s = self.snap()
        self.assertEqual((s['run']['spent'], s['jobs'][0]['reservation_id'], s['attempts'][0]['status']),
                         (0, None, 'cancelled'))
        self.assert_second_plan(other.y)
        self.assertEqual(self.db.execute(self.b, cmd), result)
        self.assertEqual((self.snap(), other.snap()), (s, before))
        self.assert_second_plan(other.y)
        self.now = other.now = at(18, 50)
        self.assertEqual(other.tick(self.now)['decision'], 'ready')
        other.apply('reserve', job_id='p', reservation_id='new')
        self.assertEqual(other.snap()['jobs'][0]['reservation_id'], 'new')

    def test_proven_cancel_does_not_remove_replacement_plan(self):
        self.unresolved_dispatch()
        self.cancel_old_dispatch(self.second_run(self.b, self.y))

    def test_same_contact_waits_for_proven_cancel(self):
        self.held_until_proven(self.b, self.y)

    def test_same_recipient_other_campaign_waits_for_proven_cancel(self):
        self.held_until_proven(self.a, self.x)

    def initial_job(self, jid):
        self.open_run()
        self.apply('create_job', job_id=jid, contact_id=self.y, basis='initial',
                   card=dict(activity='active'), plan_version=1, due_at=self.now.isoformat())

    def overlapping(self, kind, *, result='accepted', ordinary=None, foreign=False):
        # B готов раньше, но ещё не передан. Оба запуска используют часы self.clock.
        actor, contact = (self.other, self.z) if foreign else (self.a, self.x)
        if ordinary in ('B', 'both'):
            other = copy(self)
            other.b, other.y, other.scope = actor, contact, dict(actor, run_id='B')
            other.initial_job('q')
        else:
            other = self.second_run(actor, contact, at(18, 39), 'q')
        self.now = other.now = at(18, 39)
        if kind in ('admit', 'dispatch'):
            other.apply('reserve', job_id='q', reservation_id='earlier')
        if kind == 'dispatch':
            other.apply('admit', job_id='q')
        if ordinary in ('A', 'both'):
            self.initial_job('p')
            self.now = at(18, 40)
            self.apply('reserve', job_id='p', reservation_id='slot')
            self.apply('admit', job_id='p')
        else:
            self.reserve_slot(admit=True)
        cmd, receipt = self.apply('dispatch', job_id='p', line_id='line', result=result)
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual(self.snap()['jobs'][0]['state'], 'dispatched')
        self.now = other.now = at(18, 40, 30)
        return other

    def progress_call(self, through):
        aid = self.snap()['attempts'][0]['attempt_id']
        for sec, status in enumerate(('dial_started', 'ringing', 'answered'), 1):
            event = dict(scope=self.scope, source='adapter', profile_id='pbx', line_id='line',
                         attempt_id=aid, status=status, event_id=status,
                         occurred_at=at(18, 40, sec).isoformat())
            receipt = self.db.on_call_event(self.b, event)
            self.assertEqual(receipt['outcome'], 'applied')
            self.assertEqual(self.db.on_call_event(self.b, event), receipt)
            if status == through:
                break
        s = self.snap()
        self.assertEqual((s['jobs'][0]['state'], s['run']['spent'], len(s['calls'])),
                         ('connected', 1, 1) if through == 'answered' else ('started', 1, 0))

    def still_occupied(self, other, kind):
        before, active = other.snap(), self.snap()
        plans = self.rows('SELECT * FROM active_plans ORDER BY contact_id')
        if kind == 'tick':
            check = other.tick(self.now, job_id='q')
            self.assertEqual((check['decision'], check['dial_not_before']), ('hold', None))
        else:
            data = {'reserve': dict(reservation_id='second'), 'admit': {},
                    'dispatch': dict(line_id='second', result='accepted')}[kind]
            cmd = other.command(kind, job_id='q', **data)
            receipt = self.db.execute(other.b, cmd)
            self.assertEqual(self.db.execute(other.b, cmd), receipt)
            self.assertEqual(receipt['outcome'], 'blocked')
        after = other.snap()
        for key in ('attempts', 'calls', 'jobs', 'cards'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['run']['spent'], 0)
        self.assertEqual(self.rows('SELECT * FROM active_plans ORDER BY contact_id'), plans)
        self.assertEqual(self.snap(), active)

    def test_accepted_before_first_poll(self):
        for kind in ('reserve', 'admit', 'dispatch', 'tick'):
            with self.subTest(kind=kind):
                case = PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.still_occupied(case.overlapping(kind), kind)

    def test_unknown_before_first_poll(self):
        other = self.overlapping('dispatch', result='unknown')
        self.still_occupied(other, 'dispatch')

    def test_deadline_before_first_poll(self):
        other = self.overlapping('dispatch')
        self.now = other.now = at(18, 41)
        self.still_occupied(other, 'dispatch')

    def test_started_before_first_poll(self):
        other = self.overlapping('admit')
        self.progress_call('dial_started')
        self.still_occupied(other, 'admit')

    def test_ringing_across_start_deadline(self):
        other = self.overlapping('dispatch')
        self.progress_call('ringing')
        self.now = other.now = at(18, 41)
        self.still_occupied(other, 'dispatch')

    def test_connected_keeps_number(self):
        for ordinary, kind in ((None, 'dispatch'), ('A', 'tick'), ('B', 'reserve')):
            with self.subTest(ordinary=ordinary, kind=kind):
                case = PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                other = case.overlapping(kind, ordinary=ordinary)
                case.progress_call('answered')
                case.still_occupied(other, kind)

    def test_local_refusal_does_not_confirm_hangup(self):
        from agrobot.refusals import RefusalStore
        other = self.overlapping('dispatch')
        self.progress_call('answered')
        event = dict(scope=self.scope, contact_id=self.y, event_id='local', reason='non_target',
                     quote='Не наш профиль', occurred_at=self.now.isoformat(),
                     attempt_id=self.snap()['attempts'][0]['attempt_id'],
                     audio_ref='a.wav', transcript_ref='t.txt')
        with closing(RefusalStore(self.path, self.clock)) as store:
            result = store.apply_refusal(self.b, event)
        self.assertEqual(result['outcome'], 'applied')
        self.assertEqual(self.snap()['jobs'][0]['state'], 'cancelled')
        self.assert_second_plan(self.x, 'q')
        self.still_occupied(other, 'dispatch')

    def test_conflicting_answer_holds_recipient_after_pause(self):
        for kind in ('tick', 'reserve', 'admit', 'dispatch'):
            with self.subTest(kind=kind):
                case = PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                other = case.overlapping(kind)
                case.progress_call('dial_started')
                for sec, status, expected in ((2, 'failed', 'applied'), (3, 'answered', 'reconcile')):
                    event = dict(scope=case.scope, source='adapter', profile_id='pbx', line_id='line',
                                 attempt_id=case.snap()['attempts'][0]['attempt_id'], status=status,
                                 event_id=status, occurred_at=at(18, 40, sec).isoformat())
                    receipt = case.db.on_call_event(case.b, event)
                    self.assertEqual(receipt['outcome'], expected)
                    self.assertEqual(case.db.on_call_event(case.b, event), receipt)
                s = case.snap()
                self.assertEqual((s['jobs'][0]['state'], s['run']['spent'], s['calls']), ('finished', 1, []))
                # Пауза 3 минуты уже прошла, но D второго слота 18:44 ещё впереди.
                case.now = other.now = at(18, 43, 30)
                case.still_occupied(other, kind)

    def test_connected_without_own_plan(self):
        other = self.overlapping('dispatch', ordinary='both')
        self.progress_call('answered')
        self.sql('DELETE FROM active_plans WHERE contact_id=?', self.y)
        self.assert_second_plan(self.x, 'q')
        self.still_occupied(other, 'dispatch')

    def test_occupied_promise_does_not_block_neighbor(self):
        other = copy(self)
        other.b, other.y, other.scope = self.a, self.x, dict(self.a, run_id='B')
        other.competing_jobs()
        self.initial_job('first')
        self.now = other.now = at(18, 30)
        self.apply('reserve', job_id='first', reservation_id='slot')
        self.apply('admit', job_id='first')
        self.apply('dispatch', job_id='first', line_id='line', result='accepted')
        # У p наступило T, но получатель занят. Свободное место нужно отдать q.
        other.apply('reserve', job_id='q', reservation_id='neighbor')
        self.assertEqual({j['job_id']: j['reservation_id'] for j in other.snap()['jobs']},
                         {'p': None, 'q': 'neighbor'})

    def test_second_deadline_during_conversation(self):
        other = self.overlapping('reserve')
        self.progress_call('answered')
        active = self.snap()
        proof = other.snap()['cards'][0]['time_agreement']
        other.apply('pause')
        self.now = at(18, 44)
        self.assertEqual(other.tick(self.now, job_id='q')['decision'], 'manager_review')
        card, = other.snap()['cards']
        self.assertEqual((card['urgent'], card['time_agreement'], self.plans()), (True, proof, [('p', 1)]))
        other.idle()
        self.assertEqual(self.snap(), active)

    def test_proven_cancel_reopens_second_slot_immediately(self):
        other = self.overlapping('reserve', result='unknown')
        self.still_occupied(other, 'reserve')
        self.apply('cancel_before_start', job_id='p', proven=True)
        self.assertEqual(self.snap()['run']['spent'], 0)
        other.apply('reserve', job_id='q', reservation_id='new')
        other.apply('admit', job_id='q')
        other.apply('dispatch', job_id='q', line_id='second', result='accepted')

    def test_other_owner_can_dispatch_during_conversation(self):
        other = self.overlapping('dispatch', foreign=True)
        self.progress_call('answered')
        active = self.snap()
        other.apply('dispatch', job_id='q', line_id='second', result='accepted')
        self.assertEqual(self.snap(), active)

    def recheck_after_old_deadline(self, kind):
        # B уже получил резерв до истечения A. Новый tick в B не вызываем.
        other = self.second_run(self.a, self.x, at(18, 39), 'q')
        self.now = other.now = at(18, 39)
        other.apply('reserve', job_id='q', reservation_id='earlier')
        if kind == 'dispatch':
            other.apply('admit', job_id='q')
        self.reserve_slot(admit=True)
        self.valid_dispatch()
        self.apply('pause')
        self.assertEqual(self.tick(at(18, 41))['decision'], 'manager_review')
        other.now = self.now
        before = other.snap()
        data = dict(line_id='second', result='accepted') if kind == 'dispatch' else {}
        cmd = other.command(kind, job_id='q', **data)
        receipt = self.db.execute(self.a, cmd)
        self.assertEqual(receipt['outcome'], 'blocked')
        self.assertEqual(self.db.execute(self.a, cmd), receipt)
        after = other.snap()
        for key in ('attempts', 'calls', 'jobs', 'cards'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['run']['spent'], 0)
        self.assert_second_plan(self.x, 'q')

    def test_recheck_unresolved_at_admit(self):
        self.recheck_after_old_deadline('admit')

    def test_recheck_unresolved_at_dispatch(self):
        self.recheck_after_old_deadline('dispatch')

    def test_unresolved_dispatch_does_not_block_other_owner(self):
        self.unresolved_dispatch()
        other = self.second_run(self.other, self.z)
        self.now = at(18, 50)
        self.assertEqual(other.tick(self.now)['decision'], 'ready')
        other.apply('reserve', job_id='p', reservation_id='independent')
        self.assertEqual(self.snap()['jobs'][0]['reservation_id'], 'slot')

    def test_reconciliation_does_not_extend_second_deadline(self):
        self.unresolved_dispatch()
        other = self.second_run(self.b, self.y)
        self.now = at(18, 55)
        self.assertEqual(other.tick(self.now)['decision'], 'manager_review')
        self.assertEqual((other.snap()['cards'][0]['urgent'], self.plans()), (True, []))
        other.idle()

    def delayed_start(self, instant, late):
        self.unresolved_dispatch()
        other = self.second_run(self.b, self.y)
        before = other.snap()
        self.now = at(18, 50)
        for status in ('dial_started', 'busy'):
            event = dict(scope=self.scope, source='adapter', profile_id='pbx', line_id='line',
                         attempt_id=self.snap()['attempts'][0]['attempt_id'], status=status,
                         event_id=status, occurred_at=instant.isoformat())
            receipt = self.db.on_call_event(self.b, event)
            self.assertEqual(receipt['outcome'], 'applied')
            s = self.snap()
            self.assertEqual(self.db.on_call_event(self.b, event), receipt)
            self.assertEqual(self.snap(), s)
            self.assertEqual((s['run']['spent'], len(s['attempts']), [j['job_id'] for j in s['jobs']]),
                             (1, 1, ['p']))
            card, = s['cards']
            self.assertIs(card.get('stop_requested', False), late)
            self.assertEqual(card.get('violation'), 'late_start' if late else None)
            self.assertEqual(other.snap(), before)
            self.assert_second_plan(self.y)
            instant += timedelta(seconds=1)

    def test_delayed_start_just_inside_slot_then_busy(self):
        self.delayed_start(at(18, 40, 59), False)

    def test_delayed_start_at_deadline_then_busy(self):
        self.delayed_start(at(18, 41), True)

    def test_dispatch_single_revision_without_change_ref(self):
        self.reserve_slot(admit=True)
        self.assertNotIn('change_ref', self.snap()['cards'][0]['time_agreement'])
        self.valid_dispatch()

    def test_invalid_proof_before_target_has_no_deadline(self):
        from agrobot.delivery import calculate_timing
        self.start()
        proof = self.snap()['cards'][0]['time_agreement']
        for key, value in [('agreed_at', '2026-12-18T12:00:00'),
                           ('agreed_at', at(18, 29).isoformat()),
                           ('readback_ref', ''), ('confirmation_ref', 1)]:
            with self.subTest(key=key, value=value):
                bounds = dict(promised_at=at(18, 30), due_at=at(18, 30),
                              time_agreement={**proof, key: value})
                result = calculate_timing(self.delivery, self.settings, bounds, at(18, 28))
                self.assertEqual((result['reason'], result.get('D'), result['dial_not_before']),
                                 ('agreement_mismatch', None, None))

    def test_future_agreed_at_before_protection(self):
        self.start()
        proof = self.snap()['cards'][0]['time_agreement']
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.time_agreement.agreed_at',?)",
                 at(18, 29).isoformat())
        self.review_tick(at(18, 28), 'agreement_mismatch', time_agreement=proof)

    def altered_agreed_at(self, value):
        self.reserve_slot(admit=True)
        self.sql("UPDATE attempt_cards SET card=json_set(card,'$.time_agreement.agreed_at',?)", value)
        self.reject_dispatch()

    def test_naive_agreed_at_dispatch(self):
        self.altered_agreed_at('2026-12-18T12:00:00')

    def test_agreed_at_equals_target(self):
        self.altered_agreed_at(at(18, 40).isoformat())

    def test_agreed_after_target(self):
        self.altered_agreed_at(at(18, 40, 1).isoformat())

    def test_valid_but_substituted_agreed_at_dispatch(self):
        self.altered_agreed_at(at(12, 1).isoformat())

    def test_confirmation_revocation_rollback_and_replay(self):
        self.reserve_slot(admit=True)
        self.remove_confirmation()
        self.rollback_revocation()

    def test_revocation_rollback_and_replay(self):
        self.reserve_slot(admit=True)
        self.zone('America/New_York')
        self.rollback_revocation()

    def rollback_revocation(self):
        cmd = self.command('dispatch', job_id='p', line_id='line', result='accepted')

        def state():
            return self.snap(), self.plans(), self.decisions(), self.rows('SELECT * FROM scheduler_state')

        before = state()
        self.sql("""CREATE TRIGGER fail_event BEFORE INSERT ON attempt_events
                    BEGIN SELECT RAISE(ABORT, 'qa event failure'); END""")
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'qa event failure'):
            self.db.execute(self.b, cmd)
        self.assertEqual(state(), before)
        self.sql('DROP TRIGGER fail_event')
        self.reject_command(cmd)

    def test_removed_contact_zone_after_ready(self):
        self.assertEqual(self.db.execute(self.b, self.moscow(goods=True))['outcome'], 'applied')
        self.assertEqual(self.tick(at(15, 40))['decision'], 'ready')
        self.zone(None)
        self.reject_command(self.command('reserve', job_id='p', reservation_id='slot'))

    def test_contact_zone_overrides_changed_campaign(self):
        self.assertEqual(self.db.execute(self.b, self.moscow(goods=True))['outcome'], 'applied')
        proof = self.snap()['cards'][0]['time_agreement']
        self.delivery['timezone'] = 'America/New_York'
        self.assertEqual(self.tick(at(15, 40))['decision'], 'ready')
        self.apply('reserve', job_id='p', reservation_id='slot')
        self.assertEqual(self.snap()['cards'][0]['time_agreement'], proof)

    def expanded(self):
        self.start(at(18, 40), '18:41', 2)
        self.delivery['window_end'] = '19:00'

    def test_expanded_window(self):
        self.expanded()
        self.assertEqual(self.tick(at(18, 40, 59))['decision'], 'ready')
        self.review_tick(at(18, 41), 'agreement_deadline')

    def test_expanded_lateness(self):
        self.start(at(18, 40), minutes=2)
        self.settings = dict(settings(5), version=5)
        self.review_tick(at(18, 42), 'agreement_deadline')

    def test_shorter_lateness(self):
        self.start(at(18, 40))
        self.settings = dict(settings(2), version=5)
        self.review_tick(at(18, 42), 'lateness_minutes')

    def test_shorter_window(self):
        self.start(at(18, 40))
        self.delivery['window_end'] = '18:41'
        self.review_tick(at(18, 41), 'window_end')

    def test_release_exactly_at_original_deadline(self):
        self.expanded()
        self.review_tick(at(18, 40), 'agreement_deadline', released_at=at(18, 41))

    def test_unknown_release_on_pause(self):
        self.expanded()
        self.apply('pause')
        self.assertEqual(self.tick(at(18, 40), released_at=None)['decision'], 'hold')
        self.review_tick(at(18, 41), 'agreement_deadline')
        self.assertEqual(self.snap()['run']['state'], 'paused')

    def stale_deadline(self):
        self.reserve_slot(admit=True)
        self.sql("UPDATE scheduler_state SET timing_policy=json_set(timing_policy,'$.deadline',?)",
                 at(18, 42).isoformat())
        self.now = at(18, 41)
        return self.snap()

    def test_pause_at_original_deadline_with_stale_snapshot(self):
        before = self.stale_deadline()
        self.apply('pause')
        self.reviewed(before)

    def test_cancel_at_original_deadline_with_stale_snapshot(self):
        before = self.stale_deadline()
        self.apply('cancel_before_start', job_id='p', proven=True)
        self.reviewed(before)

    def test_lateness_version_at_dispatch_not_event_delivery(self):
        for shrink_before, instant, late in (
                (False, at(18, 42), False), (False, at(18, 44, 59), False),
                (False, at(18, 45), True), (True, at(18, 41, 59), False),
                (True, at(18, 42), True)):
            with self.subTest(shrink_before=shrink_before, instant=instant):
                case = PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.start(at(18, 40))
                proof = case.snap()['cards'][0]['time_agreement']
                self.assertEqual(case.tick(at(18, 40))['decision'], 'ready')
                case.apply('reserve', job_id='p', reservation_id='slot')
                case.apply('admit', job_id='p')
                if shrink_before:
                    case.settings = dict(settings(2), version=5)
                    case.tick(at(18, 40, 1))
                case.valid_dispatch()
                case.settings = dict(settings(9 if shrink_before else 2), version=6)
                deadline = at(18, 42) if shrink_before else at(18, 45)
                if not shrink_before:
                    case.tick(at(18, 42))
                case.tick(deadline - timedelta(seconds=1))
                self.assertEqual(case.plans(), [('p', 1)])
                self.assertEqual(case.tick(deadline)['decision'], 'manager_review')
                case.check_pending_review(proof)
                for s in case.call_events(instant, received=at(18, 46)):
                    card, = s['cards']
                    self.assertIs(card.get('stop_requested', False), late)
                    self.assertEqual(card.get('violation'), 'late_start' if late else None)
                    self.assertEqual((len(s['attempts']), len(s['jobs']), case.plans()), (1, 1, []))

    def call_events(self, instant, received=None):
        for status in ('dial_started', 'busy'):
            self.now = received or instant
            event = dict(scope=self.scope, source='adapter', profile_id='pbx', line_id='line',
                         attempt_id=self.snap()['attempts'][0]['attempt_id'], status=status,
                         event_id=status, occurred_at=instant.isoformat())
            result = self.db.on_call_event(self.b, event)
            self.assertEqual(result['outcome'], 'applied')
            s = self.snap()
            self.assertEqual(self.db.on_call_event(self.b, event), result)
            self.assertEqual(self.snap(), s)
            self.assertEqual(s['run']['spent'], 1)
            yield s
            instant += timedelta(seconds=1)

    def test_berlin_spring_gap_closes_window_before_lateness(self):
        self.open_run('02:30', 2, window_start='01:00', evening_start='01:30')
        self.zone('Europe/Berlin')
        target = datetime.fromisoformat('2027-03-28T00:59:00+00:00')
        deadline = datetime.fromisoformat('2027-03-28T01:00:00+00:00')
        last = revision('01:59', '2027-03-28', timezone='Europe/Berlin',
                        readback_ref='R1', confirmation_ref='U1')
        self.apply('create_job', job_id='p', contact_id=self.y, basis=FUTURE, plan_version=1,
                   due_at=target.isoformat(), card=dict(activity='active', action=FUTURE,
                   line='answered', stage='Б5', positions=POSITIONS),
                   agreement=dict(agreed_at=self.now.isoformat(), revisions=[last]))
        proof = self.snap()['cards'][0]['time_agreement']
        self.assertEqual([datetime.fromisoformat(proof[k]) for k in ('T', 'D')], [target, deadline])
        self.now = target
        self.apply('reserve', job_id='p', reservation_id='slot')
        self.apply('admit', job_id='p')
        self.valid_dispatch()
        for s in self.call_events(deadline):
            card, = s['cards']
            self.assertEqual((card.get('violation'), card.get('stop_requested'), card.get('urgent'),
                              card['action'], card.get('callback_at'), card['time_agreement']),
                             ('late_start', True, True, 'manager_review', None, proof))
            self.assertEqual((len(s['attempts']), len(s['jobs']), self.plans()), (1, 1, []))

    def test_late_start_after_expansion(self):
        self.expanded()
        proof = self.snap()['cards'][0]['time_agreement']
        self.assertEqual(self.tick(at(18, 40, 59))['decision'], 'ready')
        self.apply('reserve', job_id='p', reservation_id='slot')
        self.apply('admit', job_id='p')
        self.apply('dispatch', job_id='p', line_id='line', result='accepted')
        for s in self.call_events(at(18, 41)):
            card, = s['cards']
            self.assertEqual((card.get('violation'), card.get('stop_requested'), card.get('urgent'),
                              card['action'], card.get('callback_at'), card['time_agreement']),
                             ('late_start', True, True, 'manager_review', None, proof))
            self.assertEqual((len(s['attempts']), len(s['jobs']), self.plans()), (1, 1, []))

    def test_ordinary_retry_not_bound_by_historical_agreement(self):
        self.start(minutes=2)
        self.now = at(18, 30)
        self.apply('reserve', job_id='p', reservation_id='slot')
        self.apply('admit', job_id='p')
        self.apply('dispatch', job_id='p', line_id='line', result='accepted')
        _, finished = self.call_events(self.now)
        retry = finished['jobs'][1]
        self.assertEqual((retry['basis'], datetime.fromisoformat(retry['due_at'])), ('retry', at(18, 35, 1)))
        self.now = at(18, 35, 1)
        self.apply('reserve', job_id=retry['job_id'], reservation_id='again')

    def test_partial_capacities_do_not_steal_did(self):
        self.competing_jobs()
        self.tick(at(18, 28), resources=['did', 'line'], capacities=dict(did=1, line=1))
        cmd = self.command('reserve', job_id='q', reservation_id='ordinary',
                           resources=['did', 'spare'], capacities=dict(did=1, spare=1))
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.assertEqual([j['reservation_id'] for j in self.snap()['jobs']], [None, None])

    def test_invalid_promise_no_longer_protects_did(self):
        self.competing_jobs()
        self.tick(at(18, 28), resources=['did'], capacities=dict(did=1))
        self.zone('Europe/London')
        self.apply('reserve', job_id='q', reservation_id='ordinary', resources=['did'], capacities=dict(did=1))
        self.assertEqual([j['reservation_id'] for j in self.snap()['jobs']], [None, 'ordinary'])

    def test_capacity_release_without_tick(self):
        self.start()
        self.assertEqual(self.tick(at(18, 30), capacity_available=False)['decision'], 'hold')
        self.now = at(18, 32)
        self.apply('reserve', job_id='p', reservation_id='slot', capacity_available=True)
        self.assertEqual(self.snap()['jobs'][0]['reservation_id'], 'slot')

    def test_release_bound_survives_reserve(self):
        self.start()
        self.assertEqual(self.tick(at(18, 30), released_at=at(18, 34))['dial_not_before'], at(18, 34))
        self.now = at(18, 32)
        cmd = self.command('reserve', job_id='p', reservation_id='early')
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.idle()
        self.now = at(18, 34)
        self.apply('reserve', job_id='p', reservation_id='slot')

    def test_release_restores_priority_before_next_tick(self):
        self.competing_jobs()
        self.settings['values']['pause_minutes'] = 0
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd('lock', 0, 'claim'))['outcome'], 'applied')
            self.assertEqual(self.tick(at(18, 30))['reason'], 'contact_locked')
            self.now = at(18, 32)
            cmd = self.cmd('free', 1, 'release', claim_version=1, ended_at=self.now.isoformat(),
                           human=False, banned=False)
            cmd['occurred_at'] = self.now.isoformat()
            self.assertEqual(reg.release(self.a, cmd)['outcome'], 'applied')
        ordinary = self.command('reserve', job_id='q', reservation_id='ordinary')
        self.assertEqual(self.db.execute(self.b, ordinary)['outcome'], 'blocked')
        self.apply('reserve', job_id='p', reservation_id='slot')

    def test_offer_preserves_preliminary_plan_and_version(self):
        cmd = self.moscow(local_time='18:41')
        cmd['payload']['due_at'] = at(15, 41).isoformat()
        self.sql('INSERT INTO active_plans(contact_id,run_id,job_id,plan_version) VALUES (?,?,?,?)',
                 self.y, self.scope['run_id'], 'p', 1)
        before, plans = self.snap(), self.rows('SELECT * FROM active_plans')
        receipt = self.db.execute(self.b, cmd)
        self.assertEqual((receipt['outcome'], receipt['version']), ('offer', before['version']))
        after = self.snap()
        self.assertEqual(dict(after, journal=before['journal']), before)
        self.assertEqual(self.db.execute(self.b, cmd), receipt)
        self.assertEqual((self.snap(), self.rows('SELECT * FROM active_plans')), (after, plans))
