import unittest

import test_promises
from test_time_settings import at


class ReadmitEventTests(unittest.TestCase):
    def cancelled(self, *, shorten=False):
        case = test_promises.PromiseQueueTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.start(at(18, 40), end='19:00', minutes=5)
        self.assertEqual(case.tick(at(18, 40))['decision'], 'ready')
        case.apply('reserve', job_id='p', reservation_id='first')
        case.apply('admit', job_id='p')
        case.valid_dispatch()
        case.now = at(18, 41)
        if shorten:
            case.settings = dict(test_promises.settings(2), version=5)
            case.tick(case.now)
        case.apply('cancel_before_start', job_id='p', proven=True)
        self.assertEqual(case.snap()['attempts'][0]['status'], 'cancelled')
        self.assertEqual(case.plans(), [('p', 1)])
        return case

    def test_stale_tick_at_latest_deadline(self):
        for paused in (False, True):
            with self.subTest(paused=paused):
                case = self.cancelled(shorten=True)
                proof = case.snap()['cards'][0]['time_agreement']
                if paused:
                    case.apply('pause')
                case.settings = test_promises.settings(5)
                case.tick(at(18, 41, 59))
                self.assertEqual(case.plans(), [('p', 1)])
                result = case.tick(at(18, 42))
                state = case.snap()
                card, = state['cards']
                self.assertEqual((state['run']['spent'], state['calls'], card['time_agreement']),
                                 (0, [], proof))
                self.assertEqual((result['decision'], case.plans(), card['action'],
                                  card.get('urgent'), card.get('callback_at')),
                                 ('manager_review', [], 'manager_review', True, None), result)

    def test_previous_line_start_before_second_dispatch(self):
        for line, expected in (('foreign', ('forbidden', 'applied')),
                               ('line', ('reconcile', 'blocked'))):
            with self.subTest(line=line):
                case = self.cancelled()
                aid = case.snap()['jobs'][0]['attempt_id']
                case.apply('reserve', job_id='p', reservation_id='second')
                case.apply('admit', job_id='p')
                self.assertEqual(case.snap()['jobs'][0]['attempt_id'], aid)
                case.now = at(18, 41, 1)
                event = dict(scope=case.scope, source='adapter', profile_id='pbx',
                             line_id=line, attempt_id=aid, status='dial_started',
                             event_id='late-start', occurred_at=at(18, 40, 59).isoformat())
                receipt = case.db.on_call_event(case.b, event)
                cmd = case.command('dispatch', job_id='p', line_id='line-B', result='accepted')
                dispatch = case.db.execute(case.b, cmd)
                state = case.snap()
                self.assertEqual((len(state['attempts']), state['run']['spent'], state['calls']),
                                 (1, 0, []))
                self.assertEqual((receipt['outcome'], dispatch['outcome']), expected)
