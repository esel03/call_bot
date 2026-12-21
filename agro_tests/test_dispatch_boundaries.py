"""Этап 19, D10–D12: последний допуск и обратный маршрут после close."""
import gc
import unittest
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Event
from unittest.mock import patch

import test_dispatch as d
from agrobot.dispatch import DispatchStore, LiveRights


class Deferred(Future):
    def exception(self, timeout=None):
        if not self.done():
            raise TimeoutError
        return super().exception(timeout)


class Boundaries(d.Fixture, unittest.TestCase):
    def submit(self, source):
        with closing(DispatchStore(self.f.path, self.f.clock, self.line, source)) as gate:
            return gate.dispatch(self.actor, deepcopy(self.cmd))

    def refusal(self, result, reason, decision):
        self.assertEqual(self.line.log, [])
        self.assertEqual((result['outcome'], result['reason'], result['attempt_id']),
                         ('blocked', reason, None))
        state = self.state()
        self.assertEqual((state['calls'], state['run']['spent']), ([], 0))
        self.f.used(self.j, 0)
        self.assertIsNone(self.f.claim(self.j)[0])
        events = [e for e in state['journal'] if e['kind'] == 'dispatch']
        self.assertEqual([(e['event_id'], e['outcome'], e['reason'], e['version']) for e in events],
                         [(result['event_id'], 'blocked', reason, result['version'])])
        rows = state['admission_decisions'][len(self.before['admission_decisions']):]
        self.assertEqual([(r['decision'], r['reason'], r['limiter']) for r in rows],
                         [(decision, reason, reason)])
        row = rows[0]
        self.assertEqual(datetime.fromisoformat(row['occurred_at']), self.f.now)
        self.assertEqual(row['plan_version'], self.cmd['payload']['plan_version'])
        self.assertTrue(row['versions'])
        self.assertIsNone(row['next_check_at'])
        if decision == 'manager_review':
            self.assertEqual(state['cards'][0]['action'], 'manager_review')
            self.assertEqual(self.sql('SELECT job_id FROM active_plans'), [])
        else:
            self.assertEqual(state['cards'], self.before['cards'])
            self.assertEqual(self.f.job(self.j)['state'], 'waiting')

    def test_live_rights_fence(self):
        class Untrusted(LiveRights):
            def __call__(source, scope):
                return deepcopy(self.live)

        for kind in ('callback', 'subclass', 'foreign'):
            with self.subTest(source=kind):
                self.fresh()
                source = {'callback': lambda scope: deepcopy(self.live),
                          'subclass': Untrusted(), 'foreign': self.rights}[kind]
                self.assertTrue(self.rights.replace(dict(self.scope, owner_id='B'), 9, self.live))
                receipt = self.submit(source)
                self.refusal(receipt, 'unconfirmed' if kind == 'foreign' else 'rights', 'hold')
                self.assertEqual(self.state()['attempts'], [])

        for field, value in (('skills', ['stock']), ('dids', [d.OTHER])):
            with self.subTest(revoked=field):
                self.fresh(source=('A', d.PHONE), slot=True)
                replace = self.rights.replace
                self.assertTrue(replace(self.scope, 1, self.live))
                denied = dict(self.live, **{field: value})
                self.assertTrue(replace(self.scope, 2, denied))
                denied[field].clear()
                self.rights(self.scope)[field].append(self.live[field][0])
                self.assertEqual(self.rights(self.scope)[field], ['stock'] if field == 'skills' else [d.OTHER])
                for stale in (1, 2):
                    self.assertFalse(replace(self.scope, stale, self.live))
                self.refusal(self.submit(self.rights), 'rights', 'hold')
                self.assertTrue(replace(self.scope, 3, self.live))
                self.reserve()
                self.f.now = d.at(18, 35) - timedelta(microseconds=1)
                reply, entered, writing = Future(), Event(), Event()
                order = []
                dial = self.line.dial

                def transfer(*args):
                    entered.set()
                    self.assertTrue(writing.wait(3))
                    dial(*args)
                    order.append('sent')
                    return reply

                def revoke():
                    writing.set()
                    changed = replace(self.scope, 4, dict(self.live, **{field: []}))
                    order.append('revoked')
                    return changed

                self.line.dial = transfer
                with ThreadPoolExecutor(2) as pool:
                    sending = pool.submit(self.submit, self.rights)
                    try:
                        self.assertTrue(entered.wait(3))
                        writer = pool.submit(revoke)
                        self.assertTrue(writer.result(3))
                        self.assertEqual(order, ['sent', 'revoked'])
                        self.assertFalse(sending.done())
                    finally:
                        reply.set_result(dict(line_id='live', result='accepted'))
                    result = sending.result(3)
                self.assertEqual(result['outcome'], 'applied')
                self.assertEqual(self.state()['attempts'][0]['line_id'], 'live')
                log = self.line.log
                del dial, transfer
                self.line = None
                gc.collect()
                self.ban()
                aid = result['attempt_id']
                self.assertEqual(log, [('dial', d.PHONE, d.DID, aid), ('stop', 'live'), ('reconcile', aid)])

    def test_time_fence(self):
        deadline = d.at(18, 35)
        for phase in ('before', 'write', 'last_read', 'commit'):
            for cause, instant, decision in (
                ('inside', deadline - timedelta(microseconds=1), 'ready'),
                ('lateness_minutes', deadline, 'manager_review'),
                ('window', d.at(19), 'wait'), ('run_end', d.at(13), 'manager_review')):
                with self.subTest(phase=phase, cause=cause):
                    self.fresh(slot=cause in ('inside', 'lateness_minutes'),
                               **({'ends_at': instant.isoformat()} if cause == 'run_end' else {}))
                    self.assertTrue(self.rights.replace(self.scope, 1, self.live))
                    if phase == 'before':
                        self.f.now = instant
                    written = Event()
                    read = LiveRights.__call__

                    def trace(sql):
                        statement = sql.strip().upper()
                        if statement.startswith('INSERT INTO DISPATCH_RECEIPTS'):
                            written.set()
                            if phase == 'write':
                                self.f.now = instant
                        if written.is_set() and phase == 'commit' and statement == 'COMMIT':
                            self.f.now = instant

                    def observe(source, scope):
                        snapshot = read(source, scope)
                        if written.is_set() and phase == 'last_read':
                            self.f.now = instant
                        return snapshot

                    with closing(DispatchStore(self.f.path, self.f.clock, self.line, self.rights)) as gate:
                        gate._db.set_trace_callback(trace)
                        with patch.object(LiveRights, '__call__', observe):
                            result = gate.dispatch(self.actor, deepcopy(self.cmd))
                        gate._db.set_trace_callback(None)
                        self.assertEqual(self.f.now, instant)
                        self.assertEqual(gate.dispatch(self.actor, deepcopy(self.cmd)), result)
                    state = self.state()
                    if cause == 'inside':
                        self.assertEqual(result['outcome'], 'applied')
                        self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, result['attempt_id'])])
                        self.assertEqual(state['run']['spent'], 0)
                        self.f.used(self.j, 1)
                        continue
                    self.refusal(result, cause, decision)
                    if phase == 'commit':
                        for attempt in state['attempts']:
                            self.assertEqual(attempt['status'], 'cancelled')
                            self.assertIsNone(attempt['started_at'])
                    else:
                        self.assertEqual(state['attempts'], [])
                    if cause == 'lateness_minutes':
                        card = state['cards'][0]
                        self.assertTrue(card['urgent'])
                        self.assertEqual(card['time_agreement'], self.before['cards'][0]['time_agreement'])

    def detached(self, future=None):
        self.line = d.Line(self)
        if future is not None:
            dial = self.line.dial

            def transfer(*args):
                dial(*args)
                return future

            self.line.dial = transfer
        result = self.send(restart=True)
        self.assertEqual(result['outcome'], 'applied')
        log, ref = self.line.log, weakref.ref(self.line)
        self.line = None
        return result, log, ref

    def test_recovery_route(self):
        for mode in ('accepted', 'answered', 'unproven', 'reuse', 'late', 'other_db', 'ended'):
            with self.subTest(mode=mode):
                self.fresh(source=('A', d.PHONE))
                future = Deferred() if mode in ('late', 'reuse') else None
                result, log, ref = self.detached(future)
                aid = result['attempt_id']
                line = 'line-' + self.j
                if mode in ('answered', 'ended'):
                    self.f.line(self.j, 'dial_started')
                    self.f.line(self.j, 'answered' if mode == 'answered' else 'busy')
                    self.assertEqual(self.state()['run']['spent'], 1)
                if mode == 'ended':
                    gc.collect()
                    self.assertIsNone(ref())
                    self.ban()
                    self.assertEqual(len(log), 1)
                    continue
                if mode in ('unproven', 'reuse'):
                    proof = mode == 'reuse'
                    cmd = self.f.command(self.j, 'cancel_before_start', proven=proof,
                                         claim_version=self.tokens['claim_version'],
                                         reservation_id=self.tokens['reservation_id'])
                    outcome = self.f.execute(self.j, cmd)['outcome']
                    self.assertEqual(outcome, 'applied' if proof else 'blocked')
                    self.f.used(self.j, 0 if proof else 1)
                    if proof:
                        gc.collect()
                        with self.subTest(stage='cancelled'):
                            self.assertIsNone(ref(), 'Future удерживает отменённый маршрут')
                        self.reserve()
                        new, current, ref = self.detached()
                        self.assertEqual(new['attempt_id'], aid)
                        self.assertNotEqual(new['event_id'], result['event_id'])
                        future.set_result(dict(line_id='obsolete', result='accepted'))
                        self.assertEqual(self.state()['attempts'][0]['line_id'], line)
                        self.assertEqual(log[1:], [('reconcile', aid)])
                        log = current
                if mode == 'other_db':
                    # Точная копия с теми же event_id и attempt_id, но другим маршрутом.
                    other = Boundaries()
                    self.addCleanup(other.doCleanups)
                    other.fresh(source=('A', d.PHONE))
                    with closing(self.f.connect(self.f.path)) as src, closing(self.f.connect(other.f.path)) as dst:
                        src.backup(dst)
                    other.event = deepcopy(self.event)
                    with closing(DispatchStore(other.f.path, other.f.clock, other.line, other.rights)):
                        other.ban()
                    self.assertEqual(other.line.log, [('stop', line), ('reconcile', aid)])
                    self.assertEqual(len(log), 1)
                gc.collect()
                first = self.ban()
                self.assertTrue(first['reconciliation_required'])
                expected = [('dial', d.PHONE, d.DID, aid)]
                if mode == 'late':
                    expected += [('reconcile', aid), ('reconcile', aid)]
                    self.assertEqual(log, expected)
                    future.set_result(dict(line_id='late', result='accepted'))
                    expected.append(('stop', 'late'))
                else:
                    self.assertTrue(first['stop_required'])
                    expected += [('stop', line), ('reconcile', aid)]
                self.assertEqual(log, expected)
                self.assertEqual(self.ban(), first)
                self.assertEqual(log, expected)
                self.assertEqual(self.state()['run']['spent'], int(mode == 'answered'))
