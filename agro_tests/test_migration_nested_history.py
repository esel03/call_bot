"""Этап 17, строки 05–07: частичные адреса, вложенные ключи и повтор спора."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_disputed_links as links
import test_migration_v3 as v3
from agrobot.registry import PhoneRegistry
from test_migration_cross_campaign import C3, campaigns
from test_migration_evidence import move_event
from test_migration_review import C2, EITHER, released, shared
from test_migration_split_history import batch
from test_time_settings import at


class NestedHistory(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_journal_partial_nested_address(self):
        for missing, mode in product(('campaign_id', 'owner_id'),
                                     ('existing', 'together', 'late', 'attach', 'running')):
            with self.subTest(missing=missing, mode=mode):
                self.fresh()
                data = shared()
                foreign = dict(v3.A, owner_id='B')
                for table in ('managers', 'campaigns'):
                    data[table].append(dict(data[table][0], owner_id='B'))
                data['contacts'] = [v3.card(39, **foreign), v3.card(40, **C2)]
                if mode in ('existing', 'running'):
                    data['contacts'].append(v3.card())
                self.transfer(data)
                event = links.unknown()
                del event['contact_id'], event[missing], event['request']['scope'][missing]
                incoming = batch(history=[event])
                if mode == 'running':
                    self.running_guard('C2', incoming)
                if mode == 'together':
                    incoming['contacts'].append(v3.card())
                self.transfer(incoming, 'review')
                if mode == 'late':
                    self.transfer(batch(contacts=[v3.card()]), EITHER)
                if mode == 'attach':
                    with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                        self.assertEqual(reg.attach('A', 'C1', v3.P)[1:], (41, True))
                cards = ((v3.A, 41), (C2, 40), (foreign, 39))
                expected = ('blocked', 'blocked', None)
                self.assertEqual(self.reasons(*cards), expected)
                self.assertIn(event, self.sources('history'))
                before = self.state()
                self.assertFalse(before['journal'])
                self.transfer(incoming, 'review')
                self.assertEqual(self.state(), before)
                self.assertEqual(tuple(self.claim(*card) for card in cards),
                                 ('blocked', 'blocked', 'applied'))

    def test_journal_nested_command_identity(self):
        for field, invalid, mode in product(('command_id', 'event_id'), (None, {}),
                                            ('first', 'last', 'together', 'running', 'distinct')):
            with self.subTest(field=field, invalid=invalid, mode=mode):
                self.fresh()
                data = campaigns()
                data['contacts'] = [v3.card(), v3.card(42, v3.Q, claim_version=10),
                                    v3.card(43, v3.Q, **C3)]
                self.transfer(data)
                pending, other = links.unknown(), released(10, 0)
                move_event(other, v3.A, 42)
                other.update(sequence=18, command_id='release42', event_id='second')
                if mode != 'distinct':
                    other[field] = pending[field]
                other['request']['command_id'] = other['command_id']
                other['receipt'].update(command_id=other['command_id'], event_id=other['event_id'])
                if invalid is None:
                    del pending[field]
                else:
                    pending[field] = invalid
                incoming = batch(history=[pending])
                if mode == 'first':
                    self.transfer(incoming, 'review')
                    incoming = batch(history=[other])
                elif mode == 'together':
                    incoming['history'].append(other)
                else:
                    self.transfer(batch(history=[other]))
                if mode == 'running':
                    self.running_guard('C3', incoming)
                journal = self.state('journal')
                self.transfer(incoming, EITHER)
                before = self.state()
                self.transfer(incoming, EITHER)
                self.assertEqual(self.state(), before)
                self.assertIn(pending, self.sources('history'))
                held = None if mode == 'distinct' else 'blocked'
                reasons = self.reasons((v3.A, 41), (v3.A, 42), (C3, 43))
                self.assertEqual((reasons, self.claim(v3.A, 42)),
                                 (('blocked', held, held), held or 'applied'))
                self.assertEqual(before['journal'], journal['journal'])
                if mode in ('first', 'together'):
                    self.assertIn(other, self.sources('history'))

    def test_invalid_event_late_replay(self):
        for mode in ('late', 'existing', 'conflicting'):
            with self.subTest(mode=mode):
                self.fresh()
                data = shared()
                card = data['contacts'].pop(0)
                event = dict(links.unknown(), sequence=[])
                if mode == 'conflicting':
                    event['request']['scope'].update(C2, contact_id=42)
                    data['contacts'][0]['phone'] = v3.Q
                else:
                    del event['campaign_id'], event['request']['scope']['campaign_id']
                if mode != 'late':
                    data['contacts'].append(card)
                self.transfer(data)
                incoming = batch(history=[event])
                self.transfer(incoming, 'review')
                if mode == 'late':
                    self.transfer(batch(contacts=[card]), EITHER)
                before = self.state()
                self.assertFalse(before['journal'])
                count = 2 if mode == 'conflicting' else 1
                for _ in range(2):
                    self.assertEqual(self.sources('history'), [event] * count)
                    self.assertEqual(self.reasons((v3.A, 41), (C2, 42)), ('blocked', 'blocked'))
                    self.transfer(incoming, 'review')
                    self.assertEqual(self.sources('history').count(event), count)
                    self.assertEqual(self.state(), before)
