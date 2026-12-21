"""M-39 / AC-MP-13: поздний отказ не отменяет факт старта линии."""
import unittest
from datetime import datetime

import test_promise_refusal_edges
from test_time_settings import at


class DelayedStartTests(unittest.TestCase):
    def test_refusal_and_delayed_start(self):
        for order in ('start_first', 'proven_cancel', 'refusal_first'):
            for instant in (at(18, 40, 59), at(18, 41)):
                with self.subTest(order=order, started=instant):
                    fixture = test_promise_refusal_edges.PromiseRefusalTests()
                    self.addCleanup(fixture.doCleanups)
                    case, store, refusal = fixture.history()
                    other = case.overlapping('reserve')
                    attempt, = case.snap()['attempts']
                    event = dict(scope=case.scope, source='adapter', profile_id='pbx',
                                 line_id='line', attempt_id=attempt['attempt_id'],
                                 status='dial_started', event_id='current-start',
                                 occurred_at=instant.isoformat())
                    if order == 'start_first':
                        case.now = at(18, 41, 1)
                        receipt = case.db.on_call_event(case.b, event)
                    refused = store.apply_refusal(case.b, refusal)
                    self.assertEqual((refused['outcome'], refused['stop_required']), ('applied', True))
                    if order == 'proven_cancel':
                        case.apply('cancel_before_start', job_id='p', proven=True)
                    case.now = other.now = at(18, 41, 2)
                    if order != 'start_first':
                        receipt = case.db.on_call_event(case.b, event)
                    after = case.snap()
                    self.assertEqual(case.db.on_call_event(case.b, event), receipt)
                    self.assertEqual(case.snap(), after)
                    case.assert_second_plan(case.x, 'q')
                    self.assertEqual(case.rows('SELECT contact_id FROM campaign_contacts WHERE non_target=1'),
                                     [(case.y,)])
                    job, = after['jobs']
                    card, = after['cards']
                    current, = after['attempts']
                    self.assertEqual((job['job_id'], card.get('callback_at')), ('p', None))
                    if order != 'start_first':
                        self.assertEqual(job['state'], 'cancelled')
                    started = current['started_at']
                    if order == 'proven_cancel':
                        self.assertEqual((receipt['outcome'], started, after['run']['spent']),
                                         ('reconcile', None, 0))
                        continue
                    case.still_occupied(other, 'reserve')
                    late = instant == at(18, 41)
                    self.assertEqual((receipt['outcome'], started and datetime.fromisoformat(started),
                                      after['run']['spent'], card.get('violation'),
                                      refused['stop_required'] if not late else card.get('stop_requested')),
                                     ('applied', instant, 1, 'late_start' if late else None, True))
