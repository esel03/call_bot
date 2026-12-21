"""M-28: во время паузы ограничитель допуска — не время и не ёмкость."""
import unittest
from datetime import datetime

import test_resources


class InactiveTests(unittest.TestCase):
    def test_inactive_limiter(self):
        for entry in ('tick', 'reserve'):
            for case in ('ready', 'capacity', 'future'):
                with self.subTest(entry=entry, case=case):
                    f = test_resources.ResourceTests()
                    self.addCleanup(f.doCleanups)
                    f.fresh(manager=1)
                    slot = test_resources.at(12, 5) if case == 'future' else None
                    job, = f.group('a', [1], slot=slot)
                    if case == 'capacity':
                        # Сохранить недоступность до паузы для обоих входов.
                        f.deny(job, capacity_available=False)
                        self.assertEqual(f.snap(job)['admission_decisions'][-1]['reason'], 'capacity')
                    f.ok(job, 'pause')
                    before, claim = f.snap(job), f.claim(job)
                    if entry == 'tick':
                        self.assertEqual(f.tick(job)['decision'], 'hold')
                    else:
                        f.deny(job)
                    after = f.snap(job)
                    self.assertEqual(f.claim(job), claim)
                    self.assertIsNone(f.job(job)['reservation_id'])
                    for key in ('resources', 'reservations', 'attempts', 'calls', 'cards'):
                        self.assertEqual(after[key], before[key], key)
                    self.assertEqual(after['run']['spent'], 0)
                    refusal, = after['admission_decisions'][len(before['admission_decisions']):]
                    self.assertEqual((refusal['job_id'], refusal['decision'], refusal['reason']),
                                     (job, 'hold', 'inactive'))
                    self.assertEqual(datetime.fromisoformat(refusal['dial_not_before']), slot or f.now)
                    self.assertIsNone(refusal['next_check_at'])

                    f.ok(job, 'resume')
                    if case == 'capacity':
                        f.deny(job)
                        self.assertEqual(f.snap(job)['admission_decisions'][-1]['limiter'], 'capacity_available')
                    if slot:
                        self.assertEqual(f.tick(job)['decision'], 'wait')
                        f.now = slot
                    if entry == 'tick' and case != 'capacity':
                        self.assertEqual(f.tick(job)['decision'], 'ready')
                    f.ok(job, capacity_available=True)
                    self.assertEqual(f.snap(job)['admission_decisions'][-1]['reason'], 'eligible')
                    self.assertEqual(f.claim(job)[0], f.jobs[job][2])
                    f.used(job, 1)
                    self.assertEqual(refusal['limiter'], 'inactive')
