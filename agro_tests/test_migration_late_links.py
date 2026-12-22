"""Этап 17, матрица 05–07: поздние связи и достоверность журнала v3."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_disputed_links as links
import test_migration_v3 as v3
from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from test_migration_evidence import move_event
from test_migration_review import C2, EITHER, released, shared
from test_migration_split_history import batch
from test_time_settings import at


class LateLinks(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_attach_late_call_collision(self):
        for reverse, mode in product((False, True), ('collision', 'other_call', 'other_owner')):
            with self.subTest(reverse=reverse, mode=mode):
                self.fresh()
                data = shared()
                data['managers'].append(dict(data['managers'][0], manager_id='M2'))
                self.transfer(dict(data, contacts=[v3.card(40)]))
                done = v3.call(40, 'completed')
                pending = dict(v3.call(41, 'unknown'), campaign_id='C2',
                               attempt_id='later', job_id='other-job')
                del pending['owner_id']
                if mode == 'other_call':
                    pending['call_id'] = 'unrelated'
                actor = dict(C2, owner_id='B') if mode == 'other_owner' else C2
                for row in ([pending, done] if reverse else [done, pending]):
                    self.transfer(batch(calls=[row]), 'review' if row is pending else 'applied')
                self.assertEqual(self.reasons((v3.A, 40)), (None,))
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    for new in (True, False):
                        self.assertEqual(reg.attach(actor['owner_id'], 'C2', v3.Q)[1:], (41, new))
                for row in (done, pending):
                    self.assertIn(row, self.sources('calls'))
                live = dict(dids=v3.PROFILE['dids'], skills=v3.PROFILE['skills'],
                            attempts={}, jobs={}, blocked=False)
                edit = dict(managers={}, campaigns={'C1': v3.campaign(7, 'M2')})
                with closing(PublicationStore(self.path)) as store:
                    movable = bool(store.preview('A', edit, live)['token'])
                free = mode != 'collision'
                self.assertEqual((movable, self.reasons((v3.A, 40), (actor, 41)),
                                  self.claim(actor, 41), self.claim(v3.A, 40)),
                                 (free, (None if free else 'blocked', 'blocked'),
                                  'blocked', 'applied' if free else 'blocked'))

    def test_late_journal_command_key(self):
        for reverse, path, mode in product((False, True), ('attach', 'transfer'),
                                           ('same', 'distinct', 'running', 'disputed', 'disputed_running')):
            if path == 'attach' and mode.endswith('running'):
                continue
            with self.subTest(reverse=reverse, path=path, mode=mode):
                self.fresh()
                self.transfer(dict(shared(), contacts=[v3.card(39, v3.Q, **C2),
                                                       v3.card(40, v3.Q, claim_version=10)]))
                pending = links.unknown()
                del pending['owner_id'], pending['request']['scope']['owner_id']
                other = released(10, 0)
                move_event(other, v3.A, 40)
                key = 'independent' if mode == 'distinct' else pending['command_id']
                other.update(sequence=18, event_id='second', command_id=key)
                other['request']['command_id'] = key
                other['receipt'].update(command_id=key, event_id='second')
                unpublished = mode.startswith('disputed')
                if unpublished:
                    del other['claim_snapshot']
                    other['receipt'].update(outcome='unknown', reason='unknown')
                for row in ([other, pending] if reverse else [pending, other]):
                    disputed = row is pending or unpublished
                    self.transfer(batch(history=[row]), 'review' if disputed else 'applied')
                journal = self.state('journal')
                self.assertEqual(len(journal['journal']), int(not unpublished))
                incoming = batch(contacts=[v3.card()])
                if mode.endswith('running'):
                    self.running_guard('C2', incoming)
                observations = []
                for new in (True, False):
                    if path == 'attach':
                        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                            self.assertEqual(reg.attach('A', 'C1', v3.P)[1:], (41, new))
                    else:
                        self.transfer(incoming, EITHER)
                    self.assertEqual(self.state('journal'), journal)
                    self.assertIn(pending, self.sources('history'))
                    if unpublished:
                        self.assertIn(other, self.sources('history'))
                    observations.append(self.reasons((v3.A, 41), (v3.A, 40), (C2, 39)))
                held = None if mode == 'distinct' else 'blocked'
                self.assertEqual((observations, self.claim(v3.A, 41), self.claim(v3.A, 40)),
                                 ([('blocked', held, held)] * 2, 'blocked', held or 'applied'))

    def test_journal_conflicting_contact_scope(self):
        for (outer, inner), mode in product(((41, 42), (42, 41)), ('split', 'running', 'same')):
            with self.subTest(outer=outer, mode=mode):
                self.fresh()
                data = shared()
                data['campaigns'].append(dict(data['campaigns'][0], campaign_id='C3'))
                c3 = dict(v3.A, campaign_id='C3')
                data['contacts'] = [v3.card(), v3.card(42, v3.Q), v3.card(43, **C2),
                                    v3.card(44, v3.Q, **c3), v3.card(45, '+442079460003')]
                self.transfer(data)
                foreign = dict(v3.A, owner_id='B')
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    foreign_ids = [reg.attach('B', 'C1', phone)[1] for phone in (v3.P, v3.Q)]
                event = links.unknown()
                event['contact_id'] = outer
                event['request']['scope']['contact_id'] = outer if mode == 'same' else inner
                incoming = batch(history=[event])
                if mode == 'running':
                    self.running_guard('C3' if inner == 42 else 'C2', incoming)
                self.transfer(incoming, 'review')
                before = self.state()
                self.transfer(incoming, 'review')
                self.assertEqual(self.state(), before)
                self.assertIn(event, self.sources('history'))
                self.assertEqual(self.sql('SELECT event_id FROM journal'), [])
                cards = ((v3.A, 41), (v3.A, 42), (C2, 43), (c3, 44), (v3.A, 45),
                         *((foreign, cid) for cid in foreign_ids))
                pair = tuple('blocked' if mode != 'same' or cid == outer else None for cid in (41, 42))
                self.assertEqual((self.reasons(*cards), self.claim(v3.A, inner)),
                                 (pair * 2 + (None, None, None), 'applied' if mode == 'same' else 'blocked'))

    def test_journal_context_types(self):
        versions = ('manager_version', 'config_version', 'plan_version', 'reservation_version')
        identifiers = ('manager_id', 'run_id', 'job_id', 'reservation_id', 'attempt_id', 'call_id')
        cases = [(field, value, type(value) is int and value == 0)
                 for field, value in product(versions, (0, True, -1, 1.0, '1'))]
        cases.extend((field, value, False) for field, value in product(identifiers, (' ', 1)))
        cases.extend([('run_id', 'omitted', True), ('manager_version', 'missing', True)])
        for field, value, valid in cases:
            refusal = field in identifiers or field == 'plan_version'
            with self.subTest(field=field, value=value, refusal=refusal):
                self.fresh()
                data = shared()
                event = released(10, 0)
                if refusal:
                    del event['claim_snapshot']
                    event['receipt'].update(outcome='blocked', reason='blocked')
                    event['request']['expected_version'] = 6
                else:
                    data['contacts'][0]['claim_version'] = 10
                payload = event['request']['payload']
                if value in ('missing', 'omitted'):
                    del payload[field]
                    if value == 'missing':
                        payload['missing'] = {field: 'legacy'}
                else:
                    payload[field] = value
                if not valid or value == 'omitted':
                    cmd = v3.command(41, 6)
                    if value == 'omitted':
                        del cmd['payload'][field]
                    else:
                        cmd['payload'][field] = value
                    self.transfer(data)
                    with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                        with self.assertRaises(ValueError):
                            reg.claim(v3.A, cmd)
                    self.assertEqual(self.sql('SELECT event_id FROM journal'), [])
                data['history'] = [event]
                statuses = [self.transfer(data, EITHER)['status'] for _ in range(2)]
                published = self.sql('SELECT event_id FROM journal')
                observed = (statuses, published, self.reasons((v3.A, 41), (C2, 42)), self.claim(v3.A, 41))
                self.assertEqual(observed, (['applied'] * 2, [(event['event_id'],)], (None, None), 'applied')
                                 if valid else (['review'] * 2, [], ('blocked', 'blocked'), 'blocked'))
                if not valid:
                    self.assertIn(event, self.sources('history'))
