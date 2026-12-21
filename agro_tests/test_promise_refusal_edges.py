"""N-18, M-39: отказ, фактическое освобождение номера и независимый срок."""
import unittest
from contextlib import closing
from copy import copy

import test_promises
from test_time_settings import at


class PromiseRefusalTests(unittest.TestCase):
    def history(self):
        from agrobot.refusals import RefusalStore

        case = test_promises.PromiseQueueTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        old = copy(case)
        old.scope = dict(case.b, run_id='previous')
        old.initial_job('old')
        old.apply('reserve', job_id='old', reservation_id='first')
        old.apply('admit', job_id='old')
        old.apply('dispatch', job_id='old', line_id='old-line', result='accepted')
        aid = old.snap()['attempts'][0]['attempt_id']
        for sec, status in enumerate(('dial_started', 'failed'), 1):
            case.now = at(12, 0, sec)
            event = dict(scope=old.scope, source='adapter', profile_id='pbx', line_id='old-line',
                         attempt_id=aid, status=status, event_id=status, occurred_at=case.now.isoformat())
            self.assertEqual(case.db.on_call_event(case.b, event)['outcome'], 'applied')
        refusal = dict(scope=old.scope, contact_id=case.y, event_id='late', reason='non_target',
                       quote='Не наш профиль', occurred_at=case.now.isoformat(), attempt_id=aid,
                       audio_ref='a.wav', transcript_ref='t.txt')
        store = RefusalStore(case.path, case.clock)
        self.addCleanup(store.close)
        case.now = at(13)
        return case, store, refusal

    def test_local_refusal_then_proven_cancel(self):
        for mode in ('started', 'deadline', 'release'):
            with self.subTest(mode=mode):
                case, store, event = self.history()
                other = case.overlapping('reserve')
                if mode == 'started':
                    case.progress_call('dial_started')
                refused = store.apply_refusal(case.b, event)
                self.assertEqual(refused['outcome'], 'applied')
                before = case.snap()
                self.assertEqual(before['jobs'][0]['state'], 'cancelled')
                case.assert_second_plan(case.x, 'q')
                cmd = case.command('cancel_before_start', job_id='p', proven=False)
                self.assertEqual(case.db.execute(case.b, cmd)['outcome'], 'blocked')
                case.still_occupied(other, 'reserve')
                if mode == 'deadline':
                    proof = other.snap()['cards'][0]['time_agreement']
                    case.now = other.now = at(18, 44)
                    self.assertEqual(other.tick(case.now, 'q')['decision'], 'manager_review')
                    card, = other.snap()['cards']
                    self.assertEqual((card.get('urgent'), card.get('callback_at'), card['time_agreement']),
                                     (True, None, proof))
                    other.idle()
                    self.assertEqual(case.plans(), [])
                    continue
                cmd = case.command('cancel_before_start', job_id='p', proven=True)
                receipt = case.db.execute(case.b, cmd)
                after = case.snap()
                self.assertEqual(case.db.execute(case.b, cmd), receipt)
                self.assertEqual(store.apply_refusal(case.b, event), refused)
                self.assertEqual(case.snap(), after)
                for key in ('jobs', 'cards', 'calls'):
                    self.assertEqual(after[key], before[key])
                self.assertEqual(case.rows('SELECT non_target FROM campaign_contacts WHERE non_target=1'), [(1,)])
                case.assert_second_plan(case.x, 'q')
                if mode == 'started':
                    self.assertEqual(receipt['outcome'], 'blocked')
                    self.assertEqual(after['attempts'], before['attempts'])
                    self.assertEqual(after['run']['spent'], 1)
                    case.still_occupied(other, 'reserve')
                    continue
                reserve = other.command('reserve', job_id='q', reservation_id='second')
                result = case.db.execute(other.b, reserve)
                self.assertEqual((receipt['outcome'], after['attempts'][0]['status'],
                                  after['run']['spent'], result['outcome']),
                                 ('applied', 'cancelled', 0, 'applied'))
                other.apply('admit', job_id='q')
                other.apply('dispatch', job_id='q', line_id='second', result='accepted')

    def test_pending_refusal_keeps_deadline(self):
        for kind, paused, early in [('reserve', False, False), ('admit', False, False),
                                    ('dispatch', False, False), ('reserve', True, False),
                                    ('reserve', True, True)]:
            with self.subTest(kind=kind, paused=paused, impossible=early):
                case, store, event = self.history()
                event.update(reason='do_not_call', quote='Не звоните')
                case.start(at(18, 30), minutes=5)
                case.settings = dict(test_promises.settings(2), version=5)
                case.tick(at(18, 28))
                if paused:
                    case.apply('pause')
                if early:
                    # Общая пауза 3 минуты от отбоя заканчивается ровно на D.
                    with closing(case.registry(case.path, case.clock)) as reg:
                        self.assertEqual(reg.claim(case.a, case.cmd('lock', 0, 'claim'))['outcome'], 'applied')
                        case.now = at(18, 29)
                        free = case.cmd('free', 1, 'release', claim_version=1,
                                        ended_at=case.now.isoformat(), human=False, banned=False)
                        free['occurred_at'] = case.now.isoformat()
                        self.assertEqual(reg.release(case.a, free)['outcome'], 'applied')
                else:
                    case.now = at(18, 30)
                    if kind != 'reserve':
                        case.apply('reserve', job_id='p', reservation_id='slot')
                    if kind == 'dispatch':
                        case.apply('admit', job_id='p')
                before = case.snap()
                case.sql("""CREATE TRIGGER rollback_event BEFORE INSERT ON refusal_events
                            BEGIN SELECT RAISE(ROLLBACK,'qa event'); END""")
                self.assertEqual(store.apply_refusal(case.b, event)['outcome'], 'reconcile')
                case.sql('DROP TRIGGER rollback_event')
                self.assertEqual(case.snap(), before)
                data = {'reserve': dict(reservation_id='new'), 'admit': {},
                        'dispatch': dict(line_id='new', result='accepted')}[kind]
                for instant in ([at(18, 29, 1)] if early else [at(18, 31, 59), at(18, 32)]):
                    case.now = instant
                    cmd = case.command(kind, job_id='p', **data)
                    result = case.db.execute(case.b, cmd)
                    self.assertEqual(result['outcome'], 'blocked')
                    self.assertEqual(case.db.execute(case.b, cmd), result)
                    self.assertEqual(case.rows('SELECT event_id FROM refusal_holds'), [('late',)])
                    if instant == at(18, 31, 59):
                        self.assertEqual(case.plans(), [('p', 1)])
                        self.assertEqual(case.snap()['jobs'], before['jobs'])
                after = case.snap()
                card, = after['cards']
                self.assertEqual((after['run']['spent'], after['calls'], card['time_agreement']),
                                 (0, [], before['cards'][0]['time_agreement']))
                self.assertEqual((case.plans(), after['jobs'][0]['state'], card['action'],
                                  card.get('urgent'), card.get('callback_at')),
                                 ([], 'cancelled', 'manager_review', True, None))
                self.assertIsNone(after['jobs'][0]['reservation_id'])
                self.assertEqual([(a['attempt_id'], a['status'], a['dispatched_at'])
                                  for a in after['attempts']],
                                 [(a['attempt_id'], 'cancelled', None) for a in before['attempts']])
                self.assertEqual(store.apply_refusal(case.b, event)['outcome'], 'applied')
                self.assertEqual(case.rows('SELECT event_id FROM refusal_holds'), [])
                self.assertEqual(case.plans(), [])
