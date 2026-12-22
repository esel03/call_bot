"""Этап 19: шесть переходов из первого ревью, только локальная линия."""
import unittest
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from threading import Event

import test_dispatch as d


class Pending(Future):
    """Не блокируем стенд: конечный срок истекает сразу по модельным часам."""
    def result(self, timeout=None):
        if timeout is None:
            raise AssertionError('ожидание ответа dial без срока и без сверки')
        return super().result(timeout=0)


class DispatchRegress(d.Fixture, unittest.TestCase):
    def test_snapshot_refresh(self):
        self.fresh(versions=True)
        old = self.config
        version = self.tokens['admission_version']
        self.publish(3, 7)
        self.assertEqual(self.send()['reason'], 'publication')
        self.assertEqual(self.line.log, [])
        self.f.used(self.j, 0)
        self.config = self.p.confirm(self.p.reserve('A', 'C1', self.live), self.live)
        self.assertEqual((self.config['manager_version'], self.config['config_version']), (4, 8))
        self.f.ok(self.j, reservation_id='renewed', snapshot_id=self.config['snapshot_id'])
        first, current = self.state()['reservations']
        self.tokens = {key: current[key] for key in self.tokens}
        self.assertGreater(self.tokens['admission_version'], version)
        self.assertEqual(first['snapshot']['snapshot_id'], old['snapshot_id'])
        self.assertEqual(current['snapshot']['snapshot_id'], self.config['snapshot_id'], 'резерв остался на 3/7')
        self.plan(8)
        self.cmd = self.f.command(self.j, 'dispatch', **self.tokens, revision=8,
                                  plan_version=self.f.job(self.j)['plan_version'], snapshot_id=self.config['snapshot_id'])
        result = self.send()
        self.assertEqual(result['outcome'], 'applied', result)
        self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, result['attempt_id'])])
        self.assertEqual(self.state()['run']['spent'], 0)

    def publish(self, mv=None, cv=None):
        if not hasattr(self, 'delivery'):
            return super().publish(mv, cv)
        m = d.pub.manager(mv, dids=[d.DID, d.OTHER], limit=self.ceiling, timezone='UTC')
        c = d.pub.campaign(cv)
        c['blocks']['schema']['fields'][0].update(ask_in_call=True, required_for_completion=True)
        c['blocks']['delivery'] = deepcopy(self.delivery)
        preview = self.p.preview('A', d.pub.changes(m, c), self.live)
        self.assertEqual(preview['errors'], [])
        result = self.p.publish('A', 'full', preview['token'], self.live)
        self.assertEqual(result['status'], 'config_published', result)

    def test_delivery_binding(self):
        for case in ('stricter', 'window_end', 'attempt_limit', 'busy_minutes', 'no_answer_minutes',
                     'manager', 'campaign'):
            with self.subTest(case=case):
                run = dict(line_id='pbx', did=d.DID, days=[1, 2, 3, 4, 5], timezone='UTC',
                           window_start='09:00', window_end='19:00', evening_start='16:00',
                           busy_minutes=5, no_answer_minutes=9, attempt_limit=2, weight=1, limit=2)
                self.ceiling = 1 if case == 'manager' else 2
                changes = dict(window_end=dict(window_end='17:00'), busy_minutes=dict(busy_minutes=6),
                               no_answer_minutes=dict(no_answer_minutes=10), attempt_limit=dict(attempt_limit=1),
                               manager=dict(limit=1), campaign=dict(limit=1), stricter=dict(window_end='20:00'))
                self.delivery = dict(run, **changes[case])
                self.fresh(delivery=run, capacity=2 if case in ('manager', 'campaign') else 1)
                self.assertEqual(self.config['delivery'], self.delivery)
                f = self.f
                if case in ('manager', 'campaign'):
                    peer, = f.group('peer', [2], 'C2' if case == 'manager' else 'C1')
                    f.ok(peer)
                    self.assertEqual(f.resources(self.j)[case]['used'], 2)
                elif case in ('busy_minutes', 'no_answer_minutes', 'attempt_limit'):
                    initial = self.send()
                    if initial['outcome'] == 'blocked':
                        # Несовместимый резерв можно отклонить уже до первой передачи.
                        self.assertTrue(initial['reason'])
                        self.assertEqual(self.line.log, [])
                        self.assertEqual(self.state()['attempts'], [])
                        f.used(self.j, 0)
                        continue
                    self.assertEqual(initial['outcome'], 'applied')
                    status = 'no_answer' if case == 'no_answer_minutes' else 'busy'
                    f.line(self.j, 'dial_started')
                    f.line(self.j, status)
                    retry, = [j for j in self.state()['jobs'] if j['basis'] == 'retry']
                    f.jobs[retry['job_id']] = f.jobs[self.j]
                    self.j = retry['job_id']
                    f.now += timedelta(minutes=run[status + '_minutes'])
                    self.reserve()
                    self.line = d.Line(self)
                else:
                    f.now = d.at(18)
                result = self.send()
                if case == 'stricter':
                    self.assertEqual(result['outcome'], 'applied', result)
                    self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, result['attempt_id'])])
                    continue
                self.assertEqual(self.line.log, [], result)
                self.assertEqual(result['outcome'], 'blocked')
                state = self.state()
                self.assertEqual(state['admission_decisions'][-1]['reason'], result['reason'])
                self.assertEqual(state['run']['spent'], self.before['run']['spent'])
                self.assertEqual(state['attempts'], self.before['attempts'])
                self.assertIsNone(f.claim(self.j)[0])
                if case in ('manager', 'campaign'):
                    self.assertEqual(f.resources(peer)[case]['used'], 1)
                    self.assertEqual(f.claim(peer)[0], f.jobs[peer][2])
                else:
                    f.used(self.j, 0)

    def test_live_rights_fence(self):
        from unittest.mock import patch
        from agrobot.dispatch import DispatchStore, LiveRights
        snapshot = LiveRights.__call__
        for key, revoked in (('dids', [d.OTHER]), ('skills', ['stock'])):
            with self.subTest(key=key):
                self.fresh()
                read, changed = Event(), Event()
                original = deepcopy(self.live[key])

                # Моделируем публикацию изменённых входных данных на границе чтения.
                # Меняется только стенд. Состояние прав проходит через штатный replace.
                def observe(source, scope):
                    self.assertEqual(scope, self.scope)
                    self.rights_version += 1
                    self.assertTrue(source.replace(scope, self.rights_version, self.live))
                    result = snapshot(source, scope)
                    read.set()
                    return result

                def clock():
                    if read.is_set():
                        self.assertTrue(changed.wait(5))
                    return self.f.now

                def revoke():
                    self.assertTrue(read.wait(5))
                    self.live[key] = revoked
                    changed.set()

                with (ThreadPoolExecutor(1) as pool, patch.object(LiveRights, '__call__', observe),
                      closing(DispatchStore(self.f.path, clock, self.line, self.rights)) as gate):
                    writer = pool.submit(revoke)
                    result = gate.dispatch(self.actor, deepcopy(self.cmd))
                    writer.result()
                self.assertEqual(self.line.log, [], result)
                self.assertEqual((result['outcome'], result['reason']), ('blocked', 'rights'))
                self.assertEqual(self.state()['attempts'], [])
                self.assertEqual(self.state()['run']['spent'], 0)
                self.f.used(self.j, 0)
                self.live[key] = original
                self.reserve()
                aid = self.send()['attempt_id']
                self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, aid)])

    def test_recovery_route(self):
        from agrobot.dispatch import DispatchStore
        for early in (False, True):
            with self.subTest(ban_before_restart=early):
                self.fresh(source=('A', d.PHONE))
                aid = self.send(restart=True)['attempt_id']
                self.assertEqual(self.state()['attempts'][0]['line_id'], 'line-' + self.j)
                log = self.line.log
                self.line = d.Line(self)
                self.line.log = log
                if early:
                    self.ban()
                with closing(DispatchStore(self.f.path, self.f.clock, self.line, self.rights)):
                    receipt = self.ban()
                    self.assertTrue(receipt['stop_required'] and receipt['reconciliation_required'])
                    self.assertEqual(self.ban(), receipt)
                    self.assertEqual(log, [('dial', d.PHONE, d.DID, aid), ('stop', 'line-' + self.j),
                                           ('reconcile', aid)])
                    self.assertEqual(self.state()['run']['spent'], 0)

    def test_future_loss(self):
        for mode in ('cancelled', 'pending'):
            with self.subTest(mode=mode):
                self.fresh()
                reply = Pending() if mode == 'pending' else Future()
                dial = self.line.dial

                def submit(*args):
                    dial(*args)
                    if mode == 'cancelled':
                        reply.cancel()
                    return reply

                self.line.dial = submit
                try:
                    receipt = self.send()
                except CancelledError:
                    self.fail(f'CancelledError вместо квитанции и сверки: {self.line.log}')
                aid = receipt['attempt_id']
                self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, aid), ('reconcile', aid)])
                self.assertEqual(self.send(), receipt)
                self.send(self.f.command(self.j, 'dispatch', **self.cmd['payload']))
                self.assertEqual(len(self.line.observed), 1)
                self.assertEqual(self.f.claim(self.j), (self.cid, self.tokens['claim_version']))
                self.f.used(self.j, 1)
                self.assertEqual(self.state()['run']['spent'], 0)
                self.assertIsNone(self.state()['attempts'][0]['started_at'])

    def test_unbound_generation(self):
        for reuse in (False, True):
            with self.subTest(reuse=reuse):
                self.fresh()
                f, j = self.f, self.j
                if reuse:
                    self.line.line_id = 'closed'
                    first = self.send()['attempt_id']
                    old = self.tokens
                    f.ok(j, 'cancel_before_start', proven=True, reservation_id=old['reservation_id'],
                         claim_version=old['claim_version'])
                    f.used(j, 0)
                    self.reserve()
                    self.assertGreater(self.tokens['admission_version'], old['admission_version'])
                self.line.result = 'lost'
                aid = self.send()['attempt_id']
                if reuse:
                    self.assertEqual(aid, first)
                self.assertIn(('reconcile', aid), self.line.log)
                self.assertEqual(self.state()['run']['spent'], 0)
                f.now += timedelta(seconds=2)
                event = dict(scope=self.scope, status='dial_started', attempt_id=aid, line_id='new',
                             source='adapter', profile_id='pbx', occurred_at=f.now.isoformat())
                with closing(f.store(f.path, f.clock)) as db:
                    outcomes = [db.on_call_event(self.actor, dict(event, event_id=e))['outcome']
                                for e in ('start', 'repeat')]
                state = self.state()
                self.assertEqual((outcomes, state['run']['spent']), (['applied', 'duplicate'], 1))
                attempt, = state['attempts']
                self.assertEqual((attempt['attempt_id'], attempt['line_id'], attempt['started_at']),
                                 (aid, 'new', event['occurred_at']))
                self.assertEqual(len(self.line.observed), 2 if reuse else 1)
