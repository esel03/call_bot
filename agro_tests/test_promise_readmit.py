import unittest

import test_promises
from test_time_settings import at


class ReadmitTests(unittest.TestCase):
    def test_direct_reserve_after_proven_cancel_uses_latest_lateness(self):
        for minutes, instant, expected in (
                (2, at(18, 41, 59), 'applied'),
                (2, at(18, 42), 'blocked'),
                (2, at(18, 43), 'blocked'),
                (9, at(18, 43), 'applied'),
                (9, at(18, 45), 'blocked')):
            with self.subTest(minutes=minutes, instant=instant):
                case = test_promises.PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.start(at(18, 40), end='19:00', minutes=5)
                proof = case.snap()['cards'][0]['time_agreement']
                self.assertEqual(case.tick(at(18, 40))['decision'], 'ready')
                case.apply('reserve', job_id='p', reservation_id='first')
                case.apply('admit', job_id='p')
                case.valid_dispatch()
                case.settings = dict(test_promises.settings(minutes), version=5)
                case.tick(at(18, 41))
                case.apply('cancel_before_start', job_id='p', proven=True)
                self.assertEqual(case.snap()['attempts'][0]['status'], 'cancelled')
                self.assertEqual(case.plans(), [('p', 1)])

                # Без нового tick прямой допуск уже должен знать версию 5.
                case.now = instant
                cmd = case.command('reserve', job_id='p', reservation_id='second')
                result = case.db.execute(case.b, cmd)
                self.assertEqual(result['outcome'], expected)
                state = case.snap()
                job, = state['jobs']
                card, = state['cards']
                self.assertEqual((state['run']['spent'], state['calls']), (0, []))
                self.assertEqual(card['time_agreement'], proof)
                if expected == 'applied':
                    self.assertEqual(job['reservation_id'], 'second')
                    self.assertEqual(case.plans(), [('p', 1)])
                else:
                    self.assertEqual((job['reservation_id'], case.plans()), (None, []))
                    self.assertEqual((card['action'], card.get('urgent'), card.get('callback_at')),
                                     ('manager_review', True, None))
