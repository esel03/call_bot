"""N-12, D2/D3/D11: прогноз до передачи и время после последнего расчёта."""
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import patch

import test_dispatch as d
from agrobot import resources
from agrobot.dispatch import DispatchStore


US = timedelta(microseconds=1)
T = d.at(18, 30)
PROTECT = d.at(18, 28)
D = d.at(18, 35)


class AdmissionTests(d.Fixture, unittest.TestCase):
    def crossing(self, phase, instant, *, rank_at=None):
        written = committed = False
        rank = resources.prioritize
        self.assertTrue(self.rights.replace(self.scope, 1, self.live))

        def trace(sql):
            nonlocal written, committed
            if self.line.log:
                return  # не двигать часы на записи ответа линии
            sql = sql.strip().upper()
            if sql.startswith('INSERT INTO DISPATCH_RECEIPTS'):
                written = True
                if phase == 'write':
                    self.f.now = instant
            elif written and sql == 'COMMIT':
                committed = True
                if phase == 'commit':
                    self.f.now = instant
                elif phase == 'rank':
                    self.f.now = rank_at
            elif committed and phase == 'read' and sql.startswith('SELECT'):
                self.f.now = instant

        def calculate(*args, **kwargs):
            result = rank(*args, **kwargs)
            if committed and phase == 'rank' and not self.line.log:
                self.f.now = instant
            return result

        with closing(DispatchStore(self.f.path, self.f.clock, self.line, self.rights)) as gate:
            gate._db.set_trace_callback(trace)
            with patch.object(resources, 'prioritize', calculate):
                receipt = gate.dispatch(self.actor, deepcopy(self.cmd))
            gate._db.set_trace_callback(None)
            self.assertEqual(gate.dispatch(self.actor, deepcopy(self.cmd)), receipt)
        if phase in ('write', 'commit'):
            self.assertEqual(self.f.now, instant)
        return receipt

    def check_result(self, receipt, reason, other=None, priority=False):
        state = self.state()
        allowed = reason == 'eligible'
        self.assertEqual(state['run']['spent'], 0)
        self.assertEqual(self.sql('SELECT event_id, reason FROM dispatch_receipts'),
                         [(receipt['event_id'], receipt['reason'])])
        rows = state['admission_decisions'][len(self.before['admission_decisions']):]
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.line.log, [('dial', d.PHONE, d.DID, receipt['attempt_id'])]
                         if allowed else [], receipt)
        outcome = 'applied' if allowed else 'blocked'
        self.assertEqual((receipt['outcome'], receipt['reason']), (outcome, reason))
        events = [e for e in state['journal'] if e['kind'] == 'dispatch']
        self.assertEqual([(e['event_id'], e['outcome'], e['reason'], e['version']) for e in events],
                         [(receipt['event_id'], outcome, reason, receipt['version'])])
        self.f.used(self.j, int(allowed))
        if allowed:
            self.assertTrue(receipt['attempt_id'])
            return
        self.assertIsNone(receipt['attempt_id'])
        self.assertIsNone(self.f.claim(self.j)[0])
        self.assertEqual(state['calls'], [])
        for attempt in state['attempts']:
            self.assertEqual((attempt['status'], attempt['started_at']), ('cancelled', None))
        row = rows[0]
        self.assertEqual(datetime.fromisoformat(row['occurred_at']), self.f.now)
        self.assertEqual(row['plan_version'], self.cmd['payload']['plan_version'])
        self.assertTrue(row['versions'])
        decision = {'capacity': 'hold', 'window': 'wait', 'lateness_minutes': 'manager_review'}[reason]
        self.assertEqual((row['decision'], row['reason']), (decision, reason))
        if reason == 'capacity':
            shared = {r['resource_key'] for r in self.f.resources(other).values()}
            self.assertIn(row['limiter'], {'priority'} if priority else shared)
        else:
            self.assertEqual(row['limiter'], reason)
            self.assertIsNone(row['next_check_at'])
        if decision == 'manager_review':
            card = state['cards'][0]
            self.assertEqual(card['action'], 'manager_review')
            self.assertTrue(card['urgent'])
            self.assertEqual(card['time_agreement'], self.before['cards'][0]['time_agreement'])
            self.assertEqual(self.sql('SELECT job_id FROM active_plans WHERE job_id=?', self.j), [])
        else:
            self.assertEqual(state['cards'], self.before['cards'])
            self.assertEqual(self.f.job(self.j)['state'], 'waiting')

    def test_intent_forecast_contamination(self):
        for phase in ('write', 'commit'):
            for phone, places, edge, expected in (
                (1, 1, PROTECT, 'capacity'), (2, 1, PROTECT, 'capacity'),
                (1, 2, PROTECT, 'eligible'), (2, 2, PROTECT, 'eligible'),
                # В T получатель C1 уже захвачен; другой номер доступен C2.
                (1, 2, T, 'eligible'), (2, 2, T, 'capacity')):
                with self.subTest(phase=phase, phone=phone, places=places, edge=edge):
                    self.fresh(capacity=places)
                    other, = self.f.group('P', [phone], 'C2', slot=T)
                    cards = self.f.snap(other)['cards']
                    self.f.now = edge - US
                    receipt = self.crossing(phase, edge)
                    self.assertEqual(self.f.snap(other)['cards'], cards)
                    self.check_result(receipt, expected, other, priority=edge == T)
                    if expected == 'capacity':
                        self.f.now = T
                        self.f.ok(other)

    def test_final_clock_gap(self):
        for edge, reason in ((D, 'lateness_minutes'), (d.at(19), 'window'), (PROTECT, 'capacity')):
            for offset in (-1, 0, 1):
                with self.subTest(phase='read', edge=edge, offset=offset):
                    self.fresh(slot=edge == D)
                    other = None
                    if edge == PROTECT:
                        other, = self.f.group('P', [2], 'C2', slot=T)
                    self.f.now = edge - 2 * US
                    receipt = self.crossing('read', edge + offset * US)
                    # Если обход БД устранён, часы остаются внутри разрешённого интервала.
                    self.check_result(receipt, reason if self.f.now >= edge else 'eligible', other)

        # Собственное обещание: при равном D выигрывает более раннее T.
        rival = d.at(18, 31)
        for phase, minutes, instant in (('commit', 3, rival), ('commit', 4, rival),
                                        ('rank', 5, D - US), ('rank', 5, D), ('rank', 5, D + US)):
            with self.subTest(phase=phase, minutes=minutes, instant=instant):
                self.fresh(slot=True, capacity=2)
                other, = self.f.group('P', [2], 'C2', slot=rival, lateness_minutes=minutes)
                self.f.now = rival - US
                receipt = self.crossing(phase, instant, rank_at=rival)
                expected = 'capacity' if minutes == 3 else 'eligible'
                if self.f.now >= D:
                    expected = 'lateness_minutes'
                self.check_result(receipt, expected, other, priority=True)
