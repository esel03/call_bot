"""N-18 / M-39: события переданной линии после локального отказа."""
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime

import test_promise_refusal_edges
from test_time_settings import at


class RefusalTerminalTests(unittest.TestCase):
    def dispatched(self):
        fixture = test_promise_refusal_edges.PromiseRefusalTests()
        self.addCleanup(fixture.doCleanups)
        case, store, refusal = fixture.history()
        other = case.overlapping('reserve')
        attempt, = case.snap()['attempts']
        line = dict(scope=case.scope, source='adapter', profile_id='pbx', line_id='line',
                    attempt_id=attempt['attempt_id'])
        return case, other, store, refusal, line

    def deliver(self, case, line, status, instant):
        event = dict(line, status=status, event_id='current-' + status, occurred_at=instant.isoformat())
        receipt = case.db.on_call_event(case.b, event)
        after = case.snap()
        self.assertEqual(case.db.on_call_event(case.b, event), receipt)
        self.assertEqual(case.snap(), after)
        return receipt['outcome']

    def test_terminal_release(self):
        for order in ('failed_first', 'conflict', 'started_first', 'refusal_first'):
            with self.subTest(order=order):
                case, other, store, refusal, line = self.dispatched()
                if order == 'refusal_first':
                    self.assertEqual(store.apply_refusal(case.b, refusal)['outcome'], 'applied')
                self.assertEqual(self.deliver(case, line, 'dial_started', at(18, 40, 1)), 'applied')
                if order == 'started_first':
                    self.assertEqual(store.apply_refusal(case.b, refusal)['outcome'], 'applied')
                case.still_occupied(other, 'reserve')
                ended = at(18, 40, 2)
                outcome = self.deliver(case, line, 'failed', ended)
                if order in ('failed_first', 'conflict'):
                    self.assertEqual(store.apply_refusal(case.b, refusal)['outcome'], 'applied')
                if order == 'conflict':
                    self.assertEqual(self.deliver(case, line, 'answered', at(18, 40, 3)), 'reconcile')
                after = case.snap()
                current, = after['attempts']
                self.assertEqual((after['run']['spent'], len(after['jobs']), after['calls']), (1, 1, []))
                self.assertEqual(case.rows('SELECT contact_id FROM campaign_contacts WHERE non_target=1'),
                                 [(case.y,)])
                case.assert_second_plan(case.x, 'q')
                case.now = other.now = at(18, 43, 1)
                case.still_occupied(other, 'reserve')
                case.now = other.now = at(18, 43, 2)
                decision = other.tick(case.now, 'q')['decision']
                stamp = current['ended_at']
                self.assertEqual((outcome, stamp and datetime.fromisoformat(stamp), decision),
                                 ('applied', ended, 'hold' if order == 'conflict' else 'ready'))
                if order == 'conflict':
                    case.still_occupied(other, 'reserve')
                else:
                    other.apply('reserve', job_id='q', reservation_id='released')

    def test_migrated_deadline(self):
        from agrobot.storage import migrate

        case, other, store, refusal, line = self.dispatched()
        # Воссоздаём формат v15 перед отказом: срок ещё не хранился на попытке.
        with closing(sqlite3.connect(case.path)) as db, db:
            db.execute('ALTER TABLE attempts DROP COLUMN dispatch_deadline')
            db.execute('PRAGMA user_version=15')
        self.assertEqual(store.apply_refusal(case.b, refusal)['outcome'], 'applied')
        self.assertEqual(case.rows("SELECT job_id FROM scheduler_state WHERE job_id='p'"), [])
        migrate(case.path)
        case.now = other.now = at(18, 41, 2)
        outcome = self.deliver(case, line, 'dial_started', at(18, 41))
        after = case.snap()
        card, = after['cards']
        job, = after['jobs']
        self.assertEqual((job['state'], card.get('callback_at')), ('cancelled', None))
        case.assert_second_plan(case.x, 'q')
        case.still_occupied(other, 'reserve')
        if outcome == 'reconcile':
            self.assertIn('reconcile', [row['outcome'] for row in after['journal']])
        else:
            self.assertEqual((outcome, after['run']['spent'], card.get('violation'),
                              card.get('stop_requested')), ('applied', 1, 'late_start', True))
