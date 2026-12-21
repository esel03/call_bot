import unittest

import test_promise_readmit_events
import test_promises
from test_time_settings import at


class StaleReleaseTests(unittest.TestCase):
    def test_release_after_cancel_uses_latest_policy(self):
        deadline = at(18, 42)
        inside = at(18, 41, 50)
        for phase in ('waiting', 'reserved', 'admitted'):
            for release, paused in ((deadline, False), (deadline, True), (inside, False), (None, False)):
                with self.subTest(phase=phase, release=release, paused=paused):
                    fixture = test_promise_readmit_events.ReadmitEventTests()
                    self.addCleanup(fixture.doCleanups)
                    case = fixture.cancelled(shorten=True)
                    proof = case.snap()['cards'][0]['time_agreement']
                    if phase != 'waiting':
                        case.apply('reserve', job_id='p', reservation_id='second')
                    if phase == 'admitted':
                        case.apply('admit', job_id='p')
                    if paused:
                        case.apply('pause')
                    self.assertEqual(case.plans(), [('p', 1)])

                    # Версия опроса старая, но факт освобождения новый.
                    case.settings = test_promises.settings(5)
                    result = case.tick(at(18, 41, 10), released_at=release)
                    immediate = case.snap()
                    card, = immediate['cards']
                    plans = case.plans()
                    case.now = at(18, 41, 30)
                    cmd = case.command('reserve', job_id='p', reservation_id='early')
                    early = case.db.execute(case.b, cmd)['outcome']
                    for state in (immediate, case.snap()):
                        self.assertEqual((state['run']['spent'], state['calls']), (0, []))
                        self.assertEqual(state['cards'][0]['time_agreement'], proof)
                    self.assertEqual((plans, immediate['jobs'][0]['reservation_id'], early),
                                     ([] if release == deadline else [('p', 1)], None, 'blocked'), result)
                    self.assertIsNone(case.snap()['jobs'][0]['reservation_id'])
                    if release == deadline:
                        self.assertEqual((card['action'], card.get('urgent'), card.get('callback_at')),
                                         ('manager_review', True, None))
                        self.assertEqual(case.plans(), [])
                        continue

                    case.now = inside
                    cmd = case.command('reserve', job_id='p', reservation_id='on-time')
                    outcome = case.db.execute(case.b, cmd)['outcome']
                    self.assertEqual(outcome, 'applied' if release == inside else 'blocked')
                    if release is None:
                        case.settings = dict(test_promises.settings(2), version=5)
                        self.assertEqual(case.tick(inside, released_at=inside)['decision'], 'ready')
                        case.apply('reserve', job_id='p', reservation_id='verified')
                    final = case.snap()
                    self.assertEqual(case.plans(), [('p', 1)])
                    self.assertEqual(final['cards'][0]['time_agreement'], proof)
                    self.assertEqual((final['run']['spent'], final['calls']), (0, []))
