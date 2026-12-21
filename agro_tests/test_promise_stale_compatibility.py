import unittest

import test_promises
from test_time_settings import at


class StaleCompatibilityTests(unittest.TestCase):
    def test_incompatible_fact_blocks_reversible_issue(self):
        for phase, kind, payload in (
                ('waiting', 'reserve', dict(reservation_id='early')),
                ('reserved', 'admit', {}),
                ('admitted', 'dispatch', dict(line_id='early', result='accepted')),
                ('dispatched', None, {})):
            with self.subTest(phase=phase):
                case = test_promises.PromiseQueueTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                case.start(at(18, 40))
                current = dict(test_promises.settings(2), version=5)
                case.settings = current
                self.assertEqual(case.tick(at(18, 40), compatible=True)['decision'], 'ready')
                if phase != 'waiting':
                    case.apply('reserve', job_id='p', reservation_id='slot')
                if phase in ('admitted', 'dispatched'):
                    case.apply('admit', job_id='p')
                if phase == 'dispatched':
                    case.valid_dispatch()

                # Новый ресурсный факт без released_at, но настройки старые (L=5).
                case.settings = test_promises.settings(5)
                result = case.tick(at(18, 41), compatible=False)
                self.assertNotEqual(result['decision'], 'ready')
                reservation = case.snap()['jobs'][0]['reservation_id']
                if phase == 'dispatched':
                    self.assertEqual(reservation, 'slot')
                    case.tick(at(18, 41, 59))
                    self.assertEqual(case.plans(), [('p', 1)])
                    self.assertEqual(case.tick(at(18, 42))['decision'], 'manager_review')
                    self.assertEqual(case.snap()['jobs'][0]['reservation_id'], 'slot')
                    continue

                case.now = at(18, 41, 10)
                cmd = case.command(kind, job_id='p', **payload)
                outcome = case.db.execute(case.b, cmd)['outcome']
                self.assertEqual((outcome, reservation), ('blocked', None), result)
                state = case.snap()
                self.assertEqual((state['run']['spent'], state['calls']), (0, []))
                self.assertEqual(case.plans(), [('p', 1)])
                case.settings = current
                self.assertEqual(case.tick(at(18, 41, 30), compatible=True)['decision'], 'ready')
                case.apply('reserve', job_id='p', reservation_id='restored')
                case.apply('admit', job_id='p')
                case.valid_dispatch()
