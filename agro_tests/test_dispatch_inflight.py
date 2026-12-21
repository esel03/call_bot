"""Этап 19: изменение приоритета до dial и запрет во время сверки."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Event

import test_dispatch as d
from agrobot.dispatch import DispatchStore


class InflightTests(d.Fixture, unittest.TestCase):
    def test_promise_fence(self):
        target = d.at(18, 30)
        for cause, boundary, capacity in (('protection', d.at(18, 28), 1), ('priority', target, 2)):
            for phase in ('inside', 'before', 'write', 'commit'):
                with self.subTest(cause=cause, phase=phase):
                    self.fresh(capacity=capacity)
                    other, = self.f.group('P', [2], 'C2', slot=target)
                    cards = self.f.snap(other)['cards']
                    self.f.now = boundary if phase == 'before' else boundary - timedelta(microseconds=1)
                    self.assertTrue(self.rights.replace(self.scope, 1, self.live))
                    written = Event()

                    def advance(sql):
                        statement = sql.strip().upper()
                        if statement.startswith('INSERT INTO DISPATCH_RECEIPTS'):
                            written.set()
                            if phase == 'write':
                                self.f.now = boundary
                        if written.is_set() and phase == 'commit' and statement == 'COMMIT':
                            self.f.now = boundary

                    with closing(DispatchStore(self.f.path, self.f.clock, self.line, self.rights)) as gate:
                        gate._db.set_trace_callback(advance)
                        receipt = gate.dispatch(self.actor, deepcopy(self.cmd))
                        gate._db.set_trace_callback(None)
                        self.assertEqual(gate.dispatch(self.actor, deepcopy(self.cmd)), receipt)
                    state = self.state()
                    self.assertEqual(state['run']['spent'], 0)
                    self.assertEqual(self.f.snap(other)['cards'], cards)
                    self.assertIsNone(self.f.claim(other)[0])
                    if phase == 'inside':
                        self.assertEqual(receipt['outcome'], 'applied')
                        self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, receipt['attempt_id'])])
                        self.f.used(self.j, 1)
                        continue
                    self.assertEqual(self.f.now, boundary)
                    self.assertEqual(self.line.log, [], receipt)
                    self.assertEqual((receipt['outcome'], receipt['reason'], receipt['attempt_id']),
                                     ('blocked', 'capacity', None))
                    self.f.used(self.j, 0)
                    self.assertIsNone(self.f.claim(self.j)[0])
                    self.assertEqual(self.f.job(self.j)['state'], 'waiting')
                    self.assertEqual(state['cards'], self.before['cards'])
                    rows = state['admission_decisions'][len(self.before['admission_decisions']):]
                    self.assertEqual([(r['decision'], r['reason'], datetime.fromisoformat(r['occurred_at']))
                                      for r in rows], [('hold', 'capacity', boundary)])
                    if cause == 'priority':
                        self.assertEqual(rows[0]['limiter'], 'priority')
                    else:
                        shared = {r['resource_key'] for r in self.f.resources(other).values()}
                        self.assertIn(rows[0]['limiter'], shared)
                    self.f.now = target
                    self.f.ok(other)

    def test_stop_during_reconcile(self):
        for finish in (False, True):
            with self.subTest(finish=finish):
                self.fresh(source=('A', d.PHONE))
                self.line.result = 'unknown'
                entered, release = Event(), Event()
                reconcile = self.line.reconcile

                def pending(aid):
                    result = reconcile(aid)
                    entered.set()
                    if not release.wait(10):
                        raise TimeoutError('reconcile')
                    return result

                self.line.reconcile = pending
                with ThreadPoolExecutor(1) as pool:
                    sent = pool.submit(self.send)
                    try:
                        self.assertTrue(entered.wait(5))
                        aid = self.f.job(self.j)['attempt_id']
                        first = [('dial', d.PHONE, d.DID, aid), ('reconcile', aid)]
                        self.assertEqual(self.line.log, first)
                        ban = self.ban()
                        self.assertEqual(ban['outcome'], 'applied')
                        self.assertTrue(ban['stop_required'] and ban['reconciliation_required'])
                        immediate = self.line.log.copy()
                        self.assertEqual(self.ban(), ban)
                        self.assertEqual(self.line.log, immediate)
                        if finish:
                            self.f.line(self.j, 'dial_started')
                            self.f.line(self.j, 'busy')
                    finally:
                        release.set()
                    self.assertEqual(sent.result()['attempt_id'], aid)
                stop = ('stop', 'line-' + self.j)
                self.assertEqual(immediate, first + [stop], f'после сверки: {self.line.log}')
                self.assertEqual(self.line.log.count(stop), 1)
                self.assertEqual(self.state()['run']['spent'], int(finish))
                after = self.line.log.copy()
                self.assertEqual(self.ban(), ban)
                self.assertEqual(self.line.log, after)
