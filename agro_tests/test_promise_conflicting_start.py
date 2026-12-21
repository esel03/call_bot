"""N-18: повтор старта и противоречие после окончания линии."""
import unittest

import test_promises
from test_time_settings import at


class ConflictingStartTests(unittest.TestCase):
    def test_start_after_terminal_holds_recipient(self):
        for mode in ('same_start', 'reverse', 'after_terminal'):
            with self.subTest(mode=mode):
                case = test_promises.PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                other = case.overlapping('reserve')
                proof = other.snap()['cards'][0]['time_agreement']
                attempt, = case.snap()['attempts']
                line = dict(scope=case.scope, source='adapter', profile_id='pbx',
                            line_id='line', attempt_id=attempt['attempt_id'])

                def deliver(status, second, key):
                    event = dict(line, status=status, event_id=key,
                                 occurred_at=at(18, 40, second).isoformat())
                    receipt = case.db.on_call_event(case.b, event)
                    self.assertEqual(case.db.on_call_event(case.b, event), receipt)
                    return receipt['outcome']

                if mode == 'reverse':
                    self.assertEqual(deliver('dial_started', 3, 'start'), 'applied')
                    outcome = deliver('failed', 2, 'end')
                else:
                    case.progress_call('dial_started')
                    self.assertEqual(deliver('failed', 2, 'end'), 'applied')
                    outcome = deliver('dial_started', 1 if mode == 'same_start' else 3, 'new-start')
                snapshot = case.snap()
                self.assertEqual((snapshot['run']['spent'], snapshot['calls']), (1, []))
                if mode != 'reverse':
                    self.assertEqual(snapshot['jobs'][0]['state'], 'finished')

                # Общая пауза прошла, но срок соседнего обещания ещё не истёк.
                case.now = other.now = at(18, 43, 30)
                decision = other.tick(case.now, 'q')['decision']
                if mode == 'same_start':
                    self.assertEqual((outcome, decision), ('duplicate', 'ready'))
                    other.apply('reserve', job_id='q', reservation_id='released')
                    continue

                cmd = other.command('reserve', job_id='q', reservation_id='second')
                reserve = case.db.execute(other.b, cmd)['outcome']
                case.now = other.now = at(18, 44)
                self.assertEqual(other.tick(case.now, 'q')['decision'], 'manager_review')
                card, = other.snap()['cards']
                self.assertEqual((card.get('urgent'), card.get('callback_at'), card['time_agreement']),
                                 (True, None, proof))
                other.idle()
                self.assertEqual((outcome, decision, reserve), ('reconcile', 'hold', 'blocked'))
