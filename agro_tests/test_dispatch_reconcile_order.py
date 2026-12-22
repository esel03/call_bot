"""D5/D8/D12: поздняя привязка линии при незаконченной сверке."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import test_dispatch as d
from test_dispatch_boundaries import Deferred


class ReconcileOrder(d.Fixture, unittest.TestCase):
    def deferred_dial(self):
        reply = Deferred()
        dial = self.line.dial

        def submit(*args):
            dial(*args)
            return reply

        self.line.dial = submit
        return reply

    def test_late_line_and_ban_during_reconcile(self):
        for ban_first in (False, True):
            with self.subTest(ban_first=ban_first):
                self.fresh(source=('A', d.PHONE))
                old_line = self.line
                obsolete = self.deferred_dial()
                old = self.send(restart=True)
                aid = old['attempt_id']
                first = [('dial', d.PHONE, d.DID, aid), ('reconcile', aid)]
                self.assertEqual(old_line.log, first)
                self.f.ok(self.j, 'cancel_before_start', proven=True,
                          reservation_id=self.tokens['reservation_id'],
                          claim_version=self.tokens['claim_version'])
                self.f.used(self.j, 0)
                self.reserve()
                self.line = d.Line(self)
                current = self.deferred_dial()
                entered, release = Event(), Event()
                reconcile = self.line.reconcile

                def pending(attempt_id):
                    result = reconcile(attempt_id)
                    entered.set()
                    if not release.wait(10):
                        raise TimeoutError('не снят барьер сверки')
                    return result

                self.line.reconcile = pending
                stopped = first + [('stop', 'current')]
                with ThreadPoolExecutor(1) as pool:
                    sent = pool.submit(self.send)
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertEqual(self.line.log, first)
                        if ban_first:
                            ban = self.ban()
                        obsolete.set_result(dict(line_id='obsolete', result='accepted'))
                        self.assertIsNone(self.state()['attempts'][0]['line_id'])
                        self.assertEqual(self.line.log, first)
                        current.set_result(dict(line_id='current', result='accepted'))
                        self.assertEqual(self.line.log, stopped if ban_first else first)
                        if not ban_first:
                            ban = self.ban()
                        self.assertEqual(ban['outcome'], 'applied')
                        self.assertTrue(ban['reconciliation_required'])
                        self.assertEqual(self.ban(), ban)
                        self.assertEqual(self.line.log, stopped)
                        self.assertFalse(sent.done())
                        state = self.state()
                        attempt, = state['attempts']
                        self.assertEqual((attempt['attempt_id'], attempt['line_id'],
                                          attempt['started_at'], state['run']['spent']),
                                         (aid, 'current', None, 0))
                        self.f.used(self.j, 1)
                    finally:
                        release.set()
                    receipt = sent.result()
                self.assertEqual(receipt['attempt_id'], aid)
                self.assertNotEqual(receipt['event_id'], old['event_id'])
                self.assertEqual(self.send(), receipt)
                self.assertEqual(self.ban(), ban)
                self.assertEqual(self.line.log, stopped + [('reconcile', aid)])
                self.assertEqual(old_line.log, first)
                self.assertEqual(self.state()['run']['spent'], 0)
