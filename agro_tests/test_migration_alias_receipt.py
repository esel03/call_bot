"""Этап 17: исходный ID вызова, область команды и сверка по квитанции."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_guards as guards
import test_migration_v3 as v3
from agrobot.registry import PhoneRegistry
from test_migration_evidence import claimed
from test_migration_review import C2, released, shared
from test_time_settings import at


class MigrationAliasReceipt(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    journal_gates = guards.MigrationGuards.journal_gates
    isolated = guards.MigrationGuards.isolated

    def test_contact_id_alias(self):
        orders = ('joint', 'call_first', 'card_first')
        for status, order in [(None, 'local'), *product(('unknown', 'active'), orders)]:
            with self.subTest(status=status, order=order):
                self.fresh()
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    _, cid, created = reg.attach('A', 'C1', v3.P)
                    self.assertTrue(created)
                    self.assertEqual(cid, 1)
                data = shared()
                data['contacts'][0]['phone'] = guards.FORMATTED
                calls = [v3.call(41, status)] if status else []
                call_only = dict(data, contacts=[], calls=calls)
                batches = {'local': [data], 'joint': [dict(data, calls=calls)],
                           'call_first': [call_only, data], 'card_first': [data, call_only]}
                reasons = []
                for _ in range(2):
                    for batch in batches[order]:
                        self.transfer(batch, 'review')
                    with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                        self.assertEqual(reg.admission(v3.A, cid)['reason'], 'blocked')
                        reasons.append(reg.admission(C2, 42)['reason'])
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.isolated(reg)
                    cmd = dict(v3.command(42, 6), scope=dict(C2, contact_id=42))
                    outcome = reg.claim(C2, cmd)['outcome']
                self.assertEqual((*reasons, outcome), ('blocked',) * 3 if status else (None, None, 'applied'))

    def check_event(self, event, conflict):
        self.fresh()
        data = shared()
        active = event['request']['kind'] == 'claim'
        data['contacts'][0].update(claim_version=9 if active else 10, holder=41 if active else None)
        data['history'] = [event]
        self.journal_gates(data, 'review' if conflict else 'applied',
                           'blocked' if conflict else ('busy' if active else None))

    def test_payload_scope(self):
        variants = [dict(v3.A, contact_id=41), {'contact_id': 42}, {'campaign_id': 'C2'}, {'owner_id': 'B'}]
        for kind, fields in product(('claim', 'release'), variants):
            with self.subTest(kind=kind, fields=fields):
                event = claimed() if kind == 'claim' else released(10, 0)
                event['request']['payload'].update(fields)
                self.check_event(event, fields != variants[0])

    def test_receipt_reconciliation(self):
        for required in (False, True):
            with self.subTest(required=required):
                event = released(10, 0)
                event['receipt']['reconciliation_required'] = required
                self.check_event(event, required)
