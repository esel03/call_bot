import unittest

import test_promises
from test_time_settings import at


class ReadmitReleaseTests(unittest.TestCase):
    def dispatched(self):
        case = test_promises.PromiseQueueTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.start(at(18, 40), end='19:00', minutes=5)
        proof = case.snap()['cards'][0]['time_agreement']
        self.assertEqual(case.tick(at(18, 40))['decision'], 'ready')
        case.apply('reserve', job_id='p', reservation_id='first')
        case.apply('admit', job_id='p')
        case.valid_dispatch()
        return case, proof

    def test_same_version_release_limits_direct_reserve(self):
        for instant, expected in ((at(18, 42), 'blocked'), (at(18, 44), 'applied')):
            with self.subTest(instant=instant):
                case, proof = self.dispatched()
                case.tick(at(18, 41), released_at=at(18, 44))
                case.apply('cancel_before_start', job_id='p', proven=True)
                case.now = instant
                cmd = case.command('reserve', job_id='p', reservation_id='second')
                self.assertEqual(case.db.execute(case.b, cmd)['outcome'], expected)
                state = case.snap()
                self.assertEqual(state['jobs'][0]['reservation_id'],
                                 'second' if expected == 'applied' else None)
                self.assertEqual((state['run']['spent'], state['calls']), (0, []))
                self.assertEqual(state['cards'][0]['time_agreement'], proof)
                self.assertEqual(case.plans(), [('p', 1)])

    def test_cancel_reviews_release_at_new_deadline_immediately(self):
        for paused in (False, True):
            with self.subTest(paused=paused):
                case, proof = self.dispatched()
                case.settings = dict(test_promises.settings(2), version=5)
                case.tick(at(18, 41), released_at=at(18, 42))
                if paused:
                    case.apply('pause')
                self.assertEqual(case.plans(), [('p', 1)])
                case.apply('cancel_before_start', job_id='p', proven=True)
                state = case.snap()
                self.assertEqual(state['attempts'][0]['status'], 'cancelled')
                self.assertEqual((state['run']['spent'], state['calls']), (0, []))
                self.assertIsNone(state['jobs'][0]['reservation_id'])
                card, = state['cards']
                self.assertEqual(card['time_agreement'], proof)
                self.assertEqual((case.plans(), card['action'], card.get('urgent'), card.get('callback_at')),
                                 ([], 'manager_review', True, None))
