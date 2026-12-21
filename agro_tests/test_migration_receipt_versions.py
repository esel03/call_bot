"""Этап 17, N-03: доказательство отказа и версии карточки в журнале v3."""
import json
import unittest
from itertools import product

import test_migration_evidence as evidence
import test_migration_v3 as v3
from test_migration_review import EITHER, released, shared


class MigrationReceipts(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    gates = evidence.MigrationEvidence.gates

    def check_history(self, events, conflict):
        self.fresh()
        data = shared()
        data['history'] = events
        if any(e.get('claim_snapshot') for e in events):
            data['contacts'][0]['claim_version'] = 10
        statuses = []
        for _ in range(2):
            statuses.append(self.transfer(data, EITHER)['status'])
            self.assertEqual(self.sql('SELECT version FROM campaign_contacts WHERE contact_id=41'), [(6,)])
            raw = [json.loads(s) for s, in self.sql("SELECT source FROM migration_records WHERE entity='history'")]
            rows = self.sql('SELECT * FROM journal ORDER BY sequence')
            columns = [r[1] for r in self.sql('PRAGMA table_info(journal)')]
            saved = [dict(zip(columns, row)) for row in rows]
            for row in saved:
                for key in ('request', 'receipt', 'claim_snapshot'):
                    if row[key] is not None:
                        row[key] = json.loads(row[key])
            for event in events:
                matches = [row for row in saved if row['event_id'] == event['event_id']]
                if not matches:
                    self.assertTrue(conflict)
                    self.assertIn(event, raw)
                else:
                    self.assertEqual([{k: row[k] for k in event} for row in matches], [event])
            self.assertLessEqual(len(saved), len(events))
        expected = (['review'] * 2, ('blocked',) * 3) if conflict else (['applied'] * 2, (None, None, 'applied'))
        self.assertEqual((statuses, self.gates()), expected)

    def test_receipt_outcome(self):
        refusals = ('stale', 'blocked', 'busy')
        for kind, outcome in product(('claim', 'release'), (*refusals, 'unknown', None, 'applied')):
            with self.subTest(kind=kind, outcome=outcome):
                event = evidence.claimed() if kind == 'claim' else released(10, 0)
                event.pop('claim_snapshot')
                receipt = event['receipt']
                if outcome is None:
                    del receipt['outcome']
                else:
                    receipt.update(outcome=outcome, reason=outcome)
                if outcome not in ('stale', 'applied'):
                    event['request']['expected_version'] = 6
                self.check_history([event], outcome not in refusals)

    def test_receipt_card_version(self):
        for expected, version, conflict in ((5, 6, False), (3, 4, False), (6, 7, True), (5, 5, True)):
            with self.subTest(expected=expected, version=version):
                event = released(10, 0)
                event['request']['expected_version'] = expected
                event['receipt']['version'] = version
                self.check_history([event], conflict)

        for (first, last), reverse in product(((3, 6), (5, 6), (6, 6), (6, 5)), (False, True)):
            with self.subTest(first=first, last=last, reverse=reverse):
                claim, release = evidence.claimed(), released(12, 0)
                release.update(sequence=19, command_id='free', event_id='released')
                release['request']['command_id'] = 'free'
                release['receipt'].update(command_id='free', event_id='released')
                for event, version in ((claim, first), (release, last)):
                    event['request']['expected_version'] = version - 1
                    event['receipt']['version'] = version
                self.check_history([release, claim] if reverse else [claim, release], first >= last)
