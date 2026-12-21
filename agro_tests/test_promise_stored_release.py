import unittest
from contextlib import closing

import test_promises
from test_time_settings import at


class StoredReleaseTests(unittest.TestCase):
    def test_recheck_foreign_end_before_promised_time(self):
        # N-18: при паузе 3 минуты только первый отбой оставляет секунду до D.
        for path in ('stale_tick', 'reserve', 'pause', 'resume'):
            for ended in (at(18, 28, 59), at(18, 29), at(18, 29, 30)):
                with self.subTest(path=path, ended=ended):
                    case = test_promises.PromiseQueueTests()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    case.start(at(18, 30), minutes=5)
                    case.settings = dict(test_promises.settings(2), version=5)
                    case.tick(at(18, 28))
                    if path == 'resume':
                        case.apply('pause')
                    proof = case.snap()['cards'][0]['time_agreement']
                    with closing(case.registry(case.path, case.clock)) as reg:
                        lock = case.cmd('lock', 0, 'claim')
                        self.assertEqual(reg.claim(case.a, lock)['outcome'], 'applied')
                        case.now = ended
                        free = case.cmd('free', 1, 'release', claim_version=1,
                                        ended_at=ended.isoformat(), human=False, banned=False)
                        free['occurred_at'] = ended.isoformat()
                        self.assertEqual(reg.release(case.a, free)['outcome'], 'applied')
                    self.assertEqual(case.plans(), [('p', 1)])

                    if path == 'stale_tick':
                        case.settings = test_promises.settings(5)
                        result = case.tick(ended)
                    elif path == 'reserve':
                        cmd = case.command('reserve', job_id='p', reservation_id='early')
                        result = case.db.execute(case.b, cmd)
                        self.assertEqual(result['outcome'], 'blocked')
                    else:
                        _, result = case.apply(path)

                    case.idle()
                    card, = case.snap()['cards']
                    self.assertEqual(card['time_agreement'], proof)
                    if ended >= at(18, 29):
                        self.assertEqual((case.plans(), card['action'], card.get('urgent'),
                                          card.get('callback_at')),
                                         ([], 'manager_review', True, None), result)
                        continue

                    self.assertEqual(case.plans(), [('p', 1)])
                    if path == 'pause':
                        case.apply('resume')
                    case.now = at(18, 31, 58)
                    cmd = case.command('reserve', job_id='p', reservation_id='too-soon')
                    self.assertEqual(case.db.execute(case.b, cmd)['outcome'], 'blocked')
                    case.now = at(18, 31, 59)
                    case.apply('reserve', job_id='p', reservation_id='inside')
