"""N-18: освобождение получателя требует непротиворечивого конца линии."""
import unittest
from datetime import datetime, timedelta, timezone

import test_promises
from test_time_settings import at


class TerminalTimeTests(unittest.TestCase):
    def test_conflicting_terminal_time_holds_recipient(self):
        statuses = ('busy', 'no_answer', 'failed', 'rejected')
        for status in statuses:
            pairs = [(2, status, 2), (2, status, 29), (29, status, 2)]
            pairs.extend((2, other, 2) for other in statuses if other != status)
            for first, following, second in pairs:
                with self.subTest(end=(status, first), next_end=(following, second)):
                    case = test_promises.PromiseQueueTests()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    other = case.overlapping('reserve')
                    proof = other.snap()['cards'][0]['time_agreement']
                    case.progress_call('dial_started')
                    attempt, = case.snap()['attempts']
                    end = dict(scope=case.scope, source='adapter', profile_id='pbx',
                               line_id='line', attempt_id=attempt['attempt_id'], status=status,
                               event_id='end', occurred_at=at(18, 40, first).isoformat())
                    receipt = case.db.on_call_event(case.b, end)
                    self.assertEqual(receipt['outcome'], 'applied')
                    before, plans = case.snap(), case.plans()
                    # Сравниваем моменты, а не строковые представления зон.
                    local = at(18, 40, second).astimezone(timezone(timedelta(hours=3)))
                    event = dict(end, status=following, event_id='next', occurred_at=local.isoformat())
                    result = case.db.on_call_event(case.b, event)
                    self.assertEqual(case.db.on_call_event(case.b, event), result)
                    self.assertEqual(case.db.on_call_event(case.b, end), receipt)
                    after = case.snap()
                    current, = after['attempts']
                    self.assertEqual((current['status'], datetime.fromisoformat(current['ended_at'])),
                                     (status, at(18, 40, first)))
                    self.assertEqual((after['run']['spent'], after['calls']), (1, []))
                    self.assertEqual((after['jobs'], case.plans()), (before['jobs'], plans))

                    case.now = other.now = at(18, 43, 10)
                    decision = other.tick(case.now, 'q')['decision']
                    cmd = other.command('reserve', job_id='q', reservation_id='second')
                    reserve = case.db.execute(other.b, cmd)['outcome']
                    observed = (result['outcome'], decision, reserve)
                    if status == following and first == second:
                        self.assertEqual(observed, ('duplicate', 'ready', 'applied'))
                        continue

                    # В 18:43:30 обе возможные паузы прошли, а конфликт не снят.
                    case.now = other.now = at(18, 43, 30)
                    later = other.tick(case.now, 'q')['decision']
                    case.now = other.now = at(18, 44)
                    self.assertEqual(other.tick(case.now, 'q')['decision'], 'manager_review')
                    card, = other.snap()['cards']
                    self.assertEqual((card.get('urgent'), card.get('callback_at'), card['time_agreement']),
                                     (True, None, proof))
                    other.idle()
                    self.assertEqual((*observed, later), ('reconcile', 'hold', 'blocked', 'hold'))
