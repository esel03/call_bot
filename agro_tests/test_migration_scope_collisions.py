"""Этап 17: границы удержания при неполной и раздельной поставке v3."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_split_history as split
import test_migration_v3 as v3
from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from test_migration_review import C2, EITHER, released, shared
from test_time_settings import at


class ScopeCollisions(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = split.SplitHistory.sources
    reasons = split.SplitHistory.reasons
    running_guard = split.SplitHistory.running_guard
    gates = split.SplitHistory.gates

    def test_ownerless_campaign_conflict(self):
        for late, run in product((False, True), (None, 'C1', 'C2', 'control')):
            with self.subTest(late=late, run=run):
                self.fresh()
                data = shared()
                data['managers'].append(dict(data['managers'][0], manager_id='M2'))
                cards = data.pop('contacts')
                self.transfer(dict(data, contacts=[v3.card(44, v3.Q)]))
                call = dict(v3.call(41, 'unknown'), campaign_id='C2')
                del call['owner_id']
                link = split.batch(contacts=[cards[0]])
                pending = split.batch(calls=[call])
                if late and run != 'control':
                    self.transfer(pending, 'review')
                    incoming = link
                else:
                    self.transfer(link)
                    incoming = pending
                if run in ('C1', 'C2'):
                    # C2 ещё не содержит того же номера: защита именно по кампании.
                    self.running_guard(run, incoming)
                if run != 'control':
                    for _ in range(2):
                        self.transfer(incoming, EITHER if late else 'review')
                    self.assertIn(call, self.sources('calls'))
                self.transfer(split.batch(contacts=cards[1:]), EITHER)
                self.assertEqual(self.reasons((v3.A, 44)), (None,))
                live = dict(dids=v3.PROFILE['dids'], skills=v3.PROFILE['skills'],
                            attempts={}, jobs={}, blocked=False)
                with closing(PublicationStore(self.path)) as store:
                    moves = []
                    for cid in ('C1', 'C2'):
                        edit = dict(managers={}, campaigns={cid: v3.campaign(7, 'M2')})
                        moves.append(bool(store.preview('A', edit, live)['token']))
                expected = ([True, True], (None, None, 'applied')) if run == 'control' else (
                    [False, False], ('blocked',) * 3)
                self.assertEqual((moves, self.gates()), expected)

    def test_local_alias_overreach(self):
        for replay in (False, True):
            with self.subTest(replay=replay):
                self.fresh()
                self.transfer(dict(shared(), contacts=[v3.card(40)]))
                alias = v3.card(41)
                incoming = split.batch(contacts=[alias])
                self.transfer(incoming, 'review')
                if replay:
                    self.transfer(incoming, 'review')
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertEqual(reg.attach('A', 'C1', v3.Q)[1:], (41, True))
                    other = reg.attach('A', 'C2', v3.P)[1]
                self.assertIn(alias, self.sources('contacts'))
                reasons = self.reasons((v3.A, 40), (v3.A, 41), (C2, other))
                version, = self.sql('SELECT version FROM campaign_contacts WHERE contact_id=41')[0]
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    outcome = reg.claim(v3.A, v3.command(41, version))['outcome']
                self.assertEqual((reasons, outcome), (('blocked', None, None), 'applied'))

    def test_split_journal_collision(self):
        for key, reverse, running in product(('event_id', 'sequence', 'command_id', 'distinct'),
                                             (False, True), (False, True)):
            if running and key == 'distinct':
                continue
            with self.subTest(key=key, reverse=reverse, running=running):
                self.fresh()
                data = shared()
                actor = v3.A if key == 'command_id' else C2
                data['contacts'] = [v3.card(claim_version=10),
                                    v3.card(42, v3.Q, **actor, claim_version=10)]
                self.transfer(data)
                first, second = released(10, 0), released(10, 0)
                scope = dict(actor, contact_id=42)
                second.update(scope)
                second['request']['scope'] = scope
                snap = second['claim_snapshot']
                snap.update(scope=scope, human_ends={actor['campaign_id']: snap['ended_at']})
                for field in ('job_id', 'reservation_id', 'attempt_id'):
                    second['request']['payload'][field] = snap[field] = 'other-' + field
                for field, value in (('event_id', 'other-event'), ('sequence', 18), ('command_id', 'other')):
                    if field != key:
                        second[field] = value
                second['request']['command_id'] = second['command_id']
                second['receipt'].update(command_id=second['command_id'], event_id=second['event_id'])
                if reverse:
                    first, second = second, first
                cards = ((v3.A, 41), (actor, 42))
                for _ in range(2):
                    self.transfer(split.batch(history=[first]))
                    self.assertEqual(self.reasons(*cards), (None, None))
                original = self.state('journal')
                incoming = split.batch(history=[second])
                if running:
                    self.running_guard(first['campaign_id'], incoming)
                conflict = key != 'distinct'
                for _ in range(2):
                    self.transfer(incoming, 'review' if conflict else 'applied')
                    if conflict:
                        self.assertEqual(self.state('journal'), original)
                        self.assertIn(second, self.sources('history'))
                    else:
                        self.assertEqual(len(self.state('journal')['journal']), 2)
                reasons = self.reasons(*cards)
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    outcomes = []
                    for owner, cid in cards:
                        cmd = v3.command(cid, 6)
                        cmd['scope'].update(owner)
                        outcomes.append(reg.claim(owner, cmd)['outcome'])
                self.assertEqual((reasons, outcomes), (('blocked',) * 2, ['blocked'] * 2)
                                 if conflict else ((None, None), ['applied'] * 2))
