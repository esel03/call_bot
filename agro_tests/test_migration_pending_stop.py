"""Этап 17, N-03, строки 05/07: поздний владелец и требование остановки."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_disputed_links as links
import test_migration_receipt_versions as receipts
import test_migration_v3 as v3
from agrobot.registry import PhoneRegistry
from test_migration_review import C2, EITHER, released, shared
from test_migration_split_history import batch
from test_time_settings import at


class PendingStop(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    claim = links.DisputedLinks.claim
    gates = receipts.MigrationReceipts.gates
    check_history = receipts.MigrationReceipts.check_history

    def test_ownerless_secondary_campaign_bind(self):
        foreign = dict(C2, owner_id='B')
        for mode in ('existing', 'together', 'late', 'attach'):
            with self.subTest(mode=mode):
                self.fresh()
                data = shared()
                data['managers'].append(dict(data['managers'][0], owner_id='B'))
                data['campaigns'].append(dict(data['campaigns'][1], owner_id='B'))
                data['contacts'] = [v3.card(40, v3.Q, **C2), v3.card(39, v3.Q, **foreign)]
                event = links.unknown()
                del event['owner_id'], event['contact_id'], event['request']['scope']['owner_id']
                event['campaign_id'] = 'C2'
                incoming = batch(history=[event])
                if mode == 'existing':
                    data['contacts'].append(v3.card())
                elif mode == 'together':
                    incoming['contacts'].append(v3.card())
                self.transfer(data)
                self.transfer(incoming, 'review')
                if mode == 'late':
                    self.transfer(batch(contacts=[v3.card()]), EITHER)
                elif mode == 'attach':
                    with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                        self.assertEqual(reg.attach('A', 'C1', v3.P)[1:], (41, True))
                cards = ((v3.A, 41), (C2, 40), (foreign, 39))
                initial = self.reasons(*cards)
                before = self.state()
                self.assertFalse(before['journal'])
                self.assertEqual(self.sources('history'), [event, event])
                self.transfer(incoming, 'review')
                self.assertEqual(self.state(), before)
                repeated = self.reasons(*cards)
                claims = tuple(self.claim(*card) for card in cards)
                expected = ('blocked', 'blocked', None)
                self.assertEqual((initial, repeated, claims),
                                 (expected, expected, ('blocked', 'blocked', 'applied')))

    def test_stop_required_evidence(self):
        for origin, reconcile, stop in product(('receipt', 'claim_snapshot', 'refusal'),
                                               (None, False), (None, True)):
            with self.subTest(origin=origin, reconcile=reconcile, stop=stop):
                event = released(10, 0)
                if origin == 'refusal':
                    del event['claim_snapshot']
                    event['request']['expected_version'] = 6
                    event['receipt'].update(outcome='blocked', reason='blocked')
                if reconcile is not None:
                    event['receipt']['reconciliation_required'] = reconcile
                if stop is not None:
                    event['receipt' if origin == 'refusal' else origin]['stop_required'] = stop
                self.check_history([event], conflict=stop is True)
