"""Этап 17, матрица 05/07: устойчивость связей при частичном переносе."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_split_history as split
import test_migration_v3 as v3
from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from test_migration_evidence import claimed, move_event
from test_migration_review import C2, EITHER, released, shared
from test_time_settings import at


def unknown():
    row = claimed()
    del row['claim_snapshot']
    row['receipt'].update(outcome='unknown', reason='unknown')
    return row


class DisputedLinks(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = split.SplitHistory.sources
    reasons = split.SplitHistory.reasons
    running_guard = split.SplitHistory.running_guard

    def claim(self, actor, cid):
        version, = self.sql('SELECT version FROM campaign_contacts WHERE contact_id=?', (cid,))[0]
        cmd = v3.command(cid, version)
        cmd['scope'].update(actor)
        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
            return reg.claim(actor, cmd)['outcome']

    def test_disputed_journal_key(self):
        for key, mode in product(('event_id', 'sequence', 'command_id', 'distinct'),
                                 ('split', 'together', 'running')):
            if mode == 'running' and key in ('distinct', 'command_id'):
                continue
            with self.subTest(key=key, mode=mode):
                self.fresh()
                actor = v3.A if key == 'command_id' else C2
                data = shared()
                data['contacts'] = [v3.card(), v3.card(42, v3.Q, **actor, claim_version=10)]
                self.transfer(data)
                first, second = unknown(), released(10, 0)
                move_event(second, actor, 42)
                snap = second['claim_snapshot']
                snap['human_ends'] = {actor['campaign_id']: snap['ended_at']}
                for field in ('job_id', 'reservation_id', 'attempt_id'):
                    second['request']['payload'][field] = snap[field] = 'new-' + field
                for field, value in (('event_id', 'second'), ('sequence', 18), ('command_id', 'release42')):
                    if field != key:
                        second[field] = value
                second['request']['command_id'] = second['command_id']
                second['receipt'].update(command_id=second['command_id'], event_id=second['event_id'])
                incoming = split.batch(history=[second])
                if mode == 'together':
                    incoming['history'].insert(0, first)
                else:
                    for _ in range(2):
                        self.transfer(split.batch(history=[first]), 'review')
                        self.assertEqual(self.sql('SELECT event_id FROM journal'), [])
                        self.assertEqual(self.reasons((v3.A, 41), (actor, 42)), ('blocked', None))
                if mode == 'running':
                    self.running_guard('C1', incoming)
                statuses = [self.transfer(incoming, EITHER)['status'] for _ in range(2)]
                raw = self.sources('history')
                self.assertIn(first, raw)
                published = self.sql('SELECT event_id FROM journal')
                reasons = self.reasons((v3.A, 41), (actor, 42))
                outcome = self.claim(actor, 42)
                if key == 'distinct':
                    self.assertEqual(statuses, ['review' if mode == 'together' else 'applied'] * 2)
                    self.assertEqual((published, reasons, outcome), ([('second',)], ('blocked', None), 'applied'))
                else:
                    self.assertEqual((statuses, second in raw, published, reasons, outcome),
                                     (['review'] * 2, True, [], ('blocked', 'blocked'), 'blocked'))

    def test_journal_missing_contact_scope(self):
        for mode in ('complete', 'missing', 'running'):
            with self.subTest(mode=mode):
                self.fresh()
                data = shared()
                data['contacts'].append(v3.card(43, v3.Q))
                self.transfer(data)
                event = unknown()
                if mode != 'complete':
                    del event['contact_id']
                incoming = split.batch(history=[event])
                if mode == 'running':
                    self.running_guard('C2', incoming)
                for _ in range(2):
                    self.transfer(incoming, 'review')
                    self.assertIn(event, self.sources('history'))
                    self.assertEqual(self.sql('SELECT event_id FROM journal'), [])
                reasons = self.reasons((v3.A, 41), (C2, 42), (v3.A, 43))
                self.assertEqual((reasons, self.claim(C2, 42), self.claim(v3.A, 43)),
                                 (('blocked', 'blocked', None), 'blocked', 'applied'))

    def test_ownerless_hold_stability(self):
        for mode in ('alias_only', 'attach', 'replay'):
            with self.subTest(mode=mode):
                self.fresh()
                self.transfer(dict(shared(), contacts=[v3.card(39, **C2), v3.card(40)]))
                alias = v3.card(41)
                self.transfer(split.batch(contacts=[alias]), 'review')
                call = dict(v3.call(41, 'unknown'), campaign_id='C2')
                del call['owner_id']
                pending = split.batch(calls=[call])
                held = mode != 'alias_only'
                if held:
                    self.transfer(pending, 'review')
                self.assertEqual(self.reasons((C2, 39)), ('blocked' if held else None,))
                foreign = dict(v3.A, owner_id='B')
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertEqual(reg.attach('B', 'C1', v3.P)[1:], (41, True))
                    p = reg.attach('A', 'C2', v3.P)[1]
                    q = reg.attach('A', 'C2', v3.Q)[1]
                if mode == 'replay':
                    self.transfer(pending, 'review')
                self.assertIn(alias, self.sources('contacts'))
                if held:
                    self.assertIn(call, self.sources('calls'))
                reasons = self.reasons((v3.A, 40), (C2, p), (C2, q), (foreign, 41))
                self.assertEqual((reasons, self.claim(C2, p)),
                                 (('blocked', 'blocked', None, None), 'blocked') if held else
                                 (('blocked', None, None, None), 'applied'))

    def test_split_call_identity(self):
        for fields, reverse in product(((), ('status',), ('attempt_id',), ('job_id',),
                                        ('attempt_id', 'job_id')), (False, True)):
            with self.subTest(fields=fields, reverse=reverse):
                self.fresh()
                data = shared()
                data['managers'].append(dict(data['managers'][0], manager_id='M2'))
                data['contacts'].append(v3.card(43, v3.Q))
                self.transfer(data)
                first = v3.call(41, 'completed')
                second = dict(first, **{k: 'reconciled' if k == 'status' else 'other-' + k for k in fields})
                if reverse:
                    first, second = second, first
                self.transfer(split.batch(calls=[first]))
                self.assertEqual(self.reasons((v3.A, 41), (C2, 42)), (None, None))
                incoming = split.batch(calls=[second])
                statuses = [self.transfer(incoming, EITHER)['status'] for _ in range(2)]
                for row in (first, second):
                    self.assertIn(row, self.sources('calls'))
                live = dict(dids=v3.PROFILE['dids'], skills=v3.PROFILE['skills'],
                            attempts={}, jobs={}, blocked=False)
                edit = dict(managers={}, campaigns={'C1': v3.campaign(7, 'M2')})
                with closing(PublicationStore(self.path)) as store:
                    movable = bool(store.preview('A', edit, live)['token'])
                reasons = self.reasons((v3.A, 41), (C2, 42), (v3.A, 43))
                conflict = bool(set(fields) & {'attempt_id', 'job_id'})
                self.assertEqual((statuses, movable, reasons, self.claim(C2, 42)),
                                 (['review'] * 2, False, ('blocked', 'blocked', None), 'blocked') if conflict else
                                 (['applied'] * 2, True, (None, None, None), 'applied'))
