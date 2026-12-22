"""Этап 17, строки 05–07: адрес и ключи события, повтор разбора после привязки."""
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


class MigrationFragments(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_journal_snapshot_address(self):
        for origin, mode in product(('claim_snapshot', 'receipt'),
                                    ('existing', 'together', 'late', 'attach', 'running')):
            with self.subTest(origin=origin, mode=mode):
                self.fresh()
                data = shared()
                peer = 40 if mode == 'attach' else 42
                data['contacts'] = [v3.card(peer, **C2), v3.card(39, v3.Q)]
                if mode in ('existing', 'running'):
                    data['contacts'].append(v3.card())
                self.transfer(data)
                event = v3.event() if origin == 'claim_snapshot' else links.unknown()
                event[origin]['scope'] = dict(v3.A, contact_id=41)
                del event['contact_id'], event['request']['scope']['contact_id']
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
                cards = ((v3.A, 41), (C2, peer), (v3.A, 39))
                before = self.state()
                self.assertFalse(before['journal'])
                self.assertEqual(self.sources('history'), [event])
                self.assertEqual(self.reasons(*cards), ('blocked', 'blocked', None))
                self.transfer(incoming, 'review')
                self.assertEqual(self.state(), before)
                self.assertEqual(tuple(self.claim(*card) for card in cards),
                                 ('blocked', 'blocked', 'applied'))

    def test_journal_divergent_identities(self):
        for field, mode in product(('command_id', 'event_id'),
                                   ('first', 'last', 'together', 'reverse', 'running', 'distinct')):
            with self.subTest(field=field, mode=mode):
                self.fresh()
                data = campaigns()
                data['contacts'] = [v3.card(), v3.card(42, v3.Q, claim_version=10),
                                    v3.card(43, v3.Q, **C3)]
                self.transfer(data)
                pending, other = links.unknown(), released(10, 0)
                move_event(other, v3.A, 42)
                other.update(sequence=18, command_id='release42', event_id='second')
                other['request']['command_id'] = other['command_id']
                other['receipt'].update(command_id=other['command_id'], event_id=other['event_id'])
                nested = 'independent' if mode == 'distinct' else other[field]
                pending['receipt'][field] = nested
                if field == 'command_id':
                    pending['request'][field] = nested
                incoming = batch(history=[pending])
                if mode == 'first':
                    self.transfer(incoming, 'review')
                    incoming = batch(history=[other])
                elif mode in ('together', 'reverse'):
                    incoming['history'].insert(0 if mode == 'reverse' else 1, other)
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
                if mode in ('first', 'together', 'reverse'):
                    self.assertIn(other, self.sources('history'))

    def test_late_call_record_replay(self):
        for entity, late in product(('calls', 'plans'), (True, False)):
            with self.subTest(entity=entity, late=late):
                self.fresh()
                data = shared()
                data['contacts'][1]['phone'] = v3.Q
                if late:
                    data['contacts'].pop(0)
                self.transfer(data)
                row = (v3.call(41, 'unknown') if entity == 'calls' else
                       dict(v3.A, contact_id=41, job_id='old-job', plan_version=2, spent=1))
                incoming = batch(**{entity: [row]})
                self.transfer(incoming, 'review')
                if late:
                    self.transfer(batch(contacts=[v3.card()]), EITHER)
                before = self.state()
                self.assertFalse(before['active_plans'])
                self.assertFalse(before['journal'])
                for _ in range(2):
                    self.assertEqual(self.sources(entity), [row])
                    self.assertEqual(self.reasons((v3.A, 41), (C2, 42)), ('blocked', None))
                    self.transfer(incoming, 'review')
                    self.assertEqual(self.sources(entity), [row])
                    self.assertEqual(self.state(), before)
