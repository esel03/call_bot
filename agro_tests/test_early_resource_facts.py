"""M-28: обновление ресурсов до срока и на паузе переживает повтор без фактов."""
import unittest
from contextlib import closing
from datetime import datetime
from itertools import product

import test_resources
from agrobot.scheduler import tick


class EarlyFactsTests(unittest.TestCase):
    def test_early_resource_facts(self):
        cases = (
            ('compatible', {'compatible': False}, {'compatible': True}),
            ('capacity_available', {'capacity_available': False}, {'capacity_available': True}),
            ('compute', {'resources': ['compute'], 'capacities': {'compute': 0}},
             {'resources': ['compute'], 'capacities': {'compute': 1}}),
        )
        for entry, gate, restored, case in product(('tick', 'reserve'), ('future', 'pause'),
                                                   (False, True), cases):
            key, unavailable, available = case
            with self.subTest(entry=entry, gate=gate, restored=restored, key=key):
                f = test_resources.ResourceTests()
                self.addCleanup(f.doCleanups)
                f.fresh(manager=1)
                slot = test_resources.at(12, 5) if gate == 'future' else None
                job, = f.group('a', [1], slot=slot)

                def update(facts):
                    with closing(f.connect(f.path)) as db:
                        return tick(db, f.jobs[job][1], job, test_resources.policy(),
                                    test_resources.settings(), facts, f.now)

                if not slot:
                    f.ok(job, 'pause')
                update(unavailable if restored else available)
                before, claim = f.snap(job), f.claim(job)
                change = available if restored else unavailable
                if entry == 'tick':
                    update(change)
                else:
                    f.deny(job, **change)
                after = f.snap(job)
                for field in ('resources', 'reservations', 'attempts', 'calls', 'cards'):
                    self.assertEqual(after[field], before[field], field)
                self.assertEqual(f.claim(job), claim)
                self.assertIsNone(claim[0])
                early, = after['admission_decisions'][len(before['admission_decisions']):]
                self.assertEqual(datetime.fromisoformat(early['dial_not_before']), slot or f.now)
                self.assertIn(early['decision'], ('wait', 'hold'))
                if slot:
                    f.now = slot
                else:
                    self.assertEqual((early['decision'], early['reason'], early['limiter']),
                                     ('hold', 'inactive', 'inactive'))
                    f.ok(job, 'resume')

                # Ни tick, ни команда повтора не должны подменить сохранённые факты.
                if restored:
                    f.ok(job)
                else:
                    f.deny(job)
                    refusal = f.snap(job)['admission_decisions'][-1]
                    reason = 'incompatible' if key == 'compatible' else 'capacity'
                    self.assertEqual((refusal['decision'], refusal['reason'], refusal['limiter']),
                                     ('hold', reason, key))
                    self.assertIsNone(refusal['next_check_at'])
                    self.assertEqual(f.claim(job), claim)
                    if entry == 'tick':
                        self.assertEqual(update(available)['decision'], 'ready')
                        f.ok(job)
                    else:
                        f.ok(job, **available)
                final = f.snap(job)['admission_decisions'][-1]
                self.assertEqual((final['decision'], final['reason']), ('ready', 'eligible'))
                self.assertEqual(f.claim(job), (f.jobs[job][2], claim[1] + 1))
                f.used(job, 1)
