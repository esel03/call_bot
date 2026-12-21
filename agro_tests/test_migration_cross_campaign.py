"""Этап 17, N-03, строки 05/07: разные кампании в адресах одного события."""
import unittest

import test_migration_disputed_links as links
import test_migration_v3 as v3
from test_migration_evidence import move_event
from test_migration_review import C2, EITHER, released, shared
from test_migration_split_history import batch


C3 = dict(v3.A, campaign_id='C3')
R = '+44' + '2079460003'


def campaigns():
    data = shared()
    data['campaigns'].append(dict(data['campaigns'][0], campaign_id='C3'))
    data['contacts'] = [v3.card(), v3.card(42, v3.Q, **C2)]
    return data


class CrossCampaign(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_journal_partial_conflicting_scope(self):
        for mode in ('matching', 'early', 'late', 'running'):
            with self.subTest(mode=mode):
                self.fresh()
                data = campaigns()
                data['contacts'].extend([v3.card(43, **C3), v3.card(44, R)])
                event = links.unknown()
                del event['contact_id']
                if mode != 'matching':
                    event.update(C2)
                incoming = batch(history=[event])
                if mode == 'late':
                    card = data['contacts'].pop(0)
                self.transfer(data)
                if mode == 'running':
                    self.running_guard('C3', incoming)
                self.transfer(incoming, 'review')
                if mode == 'late':
                    incoming = batch(contacts=[card])
                    self.transfer(incoming, EITHER)
                before = self.state()
                self.transfer(incoming, EITHER)
                self.assertEqual(self.state(), before)
                self.assertIn(event, self.sources('history'))
                self.assertEqual(self.sql('SELECT event_id FROM journal'), [])
                gates = self.reasons((v3.A, 41), (C2, 42), (C3, 43), (v3.A, 44))
                outer = None if mode == 'matching' else 'blocked'
                self.assertEqual((gates, self.claim(C3, 43), self.claim(v3.A, 44)),
                                 (('blocked', outer, 'blocked', None), 'blocked', 'applied'))

    def test_journal_secondary_command_key(self):
        for mode in ('together', 'pending_first', 'release_first', 'running', 'distinct', 'foreign'):
            with self.subTest(mode=mode):
                self.fresh()
                data = campaigns()
                owner = 'B' if mode == 'foreign' else 'A'
                if owner == 'B':
                    data['managers'].append(dict(data['managers'][0], owner_id=owner))
                    data['campaigns'].extend(dict(c, owner_id=owner) for c in data['campaigns'][1:])
                actor, neighbor = dict(C2, owner_id=owner), dict(C3, owner_id=owner)
                data['contacts'].extend([v3.card(43, R, **actor, claim_version=10),
                                         v3.card(44, R, **neighbor)])
                self.transfer(data)
                pending = links.unknown()
                pending['request']['scope'] = dict(C2, contact_id=42)
                other = released(10, 0)
                move_event(other, actor, 43)
                snap = other['claim_snapshot']
                snap['human_ends'] = {'C2': snap['ended_at']}
                key = 'independent' if mode == 'distinct' else pending['command_id']
                other.update(sequence=18, event_id='release43', command_id=key)
                other['request']['command_id'] = key
                other['receipt'].update(command_id=key, event_id='release43')
                if mode == 'together':
                    incoming = batch(history=[pending, other])
                elif mode in ('release_first', 'running'):
                    self.transfer(batch(history=[other]))
                    self.assertEqual(self.reasons((actor, 43)), (None,))
                    incoming = batch(history=[pending])
                else:
                    self.transfer(batch(history=[pending]), 'review')
                    incoming = batch(history=[other])
                if mode == 'running':
                    self.running_guard('C3', incoming)
                journal = self.state('journal')
                statuses = [self.transfer(incoming, EITHER)['status'] for _ in range(2)]
                raw = self.sources('history')
                self.assertIn(pending, raw)
                published = self.sql('SELECT event_id FROM journal')
                after = self.state('journal')
                gates = self.reasons((v3.A, 41), (C2, 42), (actor, 43), (neighbor, 44))
                outcome = self.claim(actor, 43)
                if mode in ('distinct', 'foreign'):
                    self.assertEqual((statuses, published, gates, outcome), (['applied'] * 2,
                                     [('release43',)], ('blocked', 'blocked', None, None), 'applied'))
                else:
                    self.assertEqual((statuses, published, gates, outcome),
                                     (['review'] * 2, [('release43',)] if journal['journal'] else [],
                                      ('blocked',) * 4, 'blocked'))
                    self.assertEqual(after, journal)
                    if not journal['journal']:
                        self.assertIn(other, raw)
