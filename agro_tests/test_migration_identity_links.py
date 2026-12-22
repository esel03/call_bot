"""Этап 17, строки 05–07: связи при неполном адресе и ошибке реестра."""
import unittest
from contextlib import closing

import test_migration_disputed_links as links
import test_migration_v3 as v3
from agrobot.publication import PublicationStore
from test_migration_cross_campaign import C3, R, campaigns
from test_migration_evidence import move_event
from test_migration_review import C2, EITHER, released
from test_migration_split_history import batch


class IdentityLinks(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_journal_missing_outer_identity(self):
        for mode in ('early', 'late', 'running', 'key_first', 'key_last', 'distinct'):
            with self.subTest(mode=mode):
                self.fresh()
                data = campaigns()
                foreign = dict(v3.A, owner_id='B')
                data['managers'].append(dict(data['managers'][0], owner_id='B'))
                data['campaigns'].append(dict(data['campaigns'][0], owner_id='B'))
                data['contacts'].extend([v3.card(43, **C3), v3.card(44, R, claim_version=10),
                                         v3.card(45, **foreign)])
                if mode == 'late':
                    card = data['contacts'].pop(0)
                self.transfer(data)
                event = links.unknown()
                del event['owner_id'], event['contact_id']
                event['campaign_id'] = 'C2'
                incoming = batch(history=[event])
                release = released(10, 0)
                move_event(release, v3.A, 44)
                key = 'independent' if mode == 'distinct' else event['command_id']
                release.update(command_id=key, event_id='release44', sequence=18)
                release['request']['command_id'] = key
                release['receipt'].update(command_id=key, event_id='release44')
                if mode in ('key_first', 'distinct'):
                    self.transfer(batch(history=[release]))
                if mode == 'running':
                    self.running_guard('C3', incoming)
                journal = self.state('journal')
                self.transfer(incoming, 'review')
                if mode == 'late':
                    self.transfer(batch(contacts=[card]), EITHER)
                if mode == 'key_last':
                    self.transfer(batch(history=[release]), EITHER)
                gates = self.reasons((v3.A, 41), (C3, 43), (v3.A, 44), (foreign, 45))
                before = self.state()
                self.transfer(incoming, 'review')
                self.assertEqual(self.state(), before)
                self.assertIn(event, self.sources('history'))
                held = 'blocked' if mode.startswith('key_') else None
                self.assertEqual((gates, self.claim(C3, 43), self.claim(foreign, 45)),
                                 (('blocked', 'blocked', held, None), 'blocked', 'applied'))
                self.assertEqual(before['journal'], journal['journal'])
                if mode == 'key_last':
                    self.assertIn(release, self.sources('history'))

    def test_invalid_registry_card_link(self):
        for mode in ('card_first', 'done_first', 'running', 'distinct', 'valid'):
            with self.subTest(mode=mode):
                self.fresh()
                data = campaigns()
                data['managers'].append(dict(data['managers'][0], manager_id='M2'))
                data['contacts'] = [v3.card(40), v3.card(43, v3.Q, **C3)]
                self.transfer(data)
                pending = dict(v3.call(41, 'unknown'), campaign_id='C2',
                               attempt_id='second', job_id='second-job')
                del pending['owner_id']
                done = v3.call(40, 'completed')
                if mode == 'distinct':
                    done['call_id'] = 'independent'
                self.transfer(batch(calls=[pending]), 'review')
                card = v3.card(41, v3.Q, **C2, spent=0 if mode == 'valid' else -1)
                first, last = batch(contacts=[card]), batch(calls=[done])
                if mode == 'done_first':
                    first, last = last, first
                self.transfer(first, EITHER)
                self.assertEqual(self.reasons((v3.A, 40)), (None,))
                if mode == 'running':
                    self.running_guard('C3', last)
                self.transfer(last, EITHER)
                before = self.state()
                self.transfer(last, EITHER)
                self.assertEqual(self.state(), before)
                self.assertFalse(before['journal'])
                for row in (pending, done):
                    self.assertIn(row, self.sources('calls'))
                if mode != 'valid':
                    self.assertIn(card, self.sources('contacts'))
                    self.assertFalse(self.sql('SELECT 1 FROM campaign_contacts WHERE contact_id=41'))
                live = dict(dids=v3.PROFILE['dids'], skills=v3.PROFILE['skills'],
                            attempts={}, jobs={}, blocked=False)
                edit = dict(managers={}, campaigns={'C1': v3.campaign(7, 'M2')})
                with closing(PublicationStore(self.path)) as store:
                    movable = bool(store.preview('A', edit, live)['token'])
                free = mode == 'distinct'
                self.assertEqual((movable, self.reasons((v3.A, 40), (C3, 43)), self.claim(v3.A, 40)),
                                 (free, (None if free else 'blocked', 'blocked'),
                                  'applied' if free else 'blocked'))
