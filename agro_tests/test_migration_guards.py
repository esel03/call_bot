"""Этап 17: удержания без опубликованной карточки и сверка журнала v3."""
import json
import unittest
from contextlib import closing
from itertools import product

import test_migration_v3 as v3
from agrobot.registry import PhoneRegistry
from test_migration_evidence import claimed, move_event
from test_migration_review import C2, EITHER, released, shared
from test_time_settings import at


FORMATTED = '+44 20 7946 0001'


class MigrationGuards(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer

    def isolated(self, reg):
        for owner, phone in [('B', v3.P), ('A', v3.Q)]:
            _, cid, _ = reg.attach(owner, 'C1', phone)
            self.assertTrue(reg.admission(dict(v3.A, owner_id=owner), cid)['allowed'])

    def test_unpublished_call_phone(self):
        for status, order in product(('unknown', 'active'), ('none', 'joint', 'call_first', 'card_first')):
            with self.subTest(status=status, order=order):
                self.fresh()
                data = shared()
                card = data['contacts'][0]
                card['phone'] = FORMATTED
                if status == 'unknown':
                    del card['version']
                else:
                    card['enterprise'] = 7
                calls = [v3.call(41, status)]
                call_only = dict(data, contacts=[], calls=calls)
                batches = {'none': [data], 'joint': [dict(data, calls=calls)],
                           'call_first': [call_only, data], 'card_first': [data, call_only]}
                reasons = []
                for _ in range(2):
                    for batch in batches[order]:
                        self.transfer(batch, 'review')
                    self.assertEqual(self.sql('SELECT contact_id FROM campaign_contacts'), [(42,)])
                    with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                        reasons.append(reg.admission(C2, 42)['reason'])
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.isolated(reg)
                    cmd = dict(v3.command(42, 6), scope=dict(C2, contact_id=42))
                    outcome = reg.claim(C2, cmd)['outcome']
                self.assertEqual((*reasons, outcome), (None, None, 'applied') if order == 'none' else ('blocked',) * 3)

    def test_local_hold_reimport(self):
        for phone in (v3.P, FORMATTED):
            with self.subTest(phone=phone):
                self.fresh()
                data = shared()
                card = data['contacts'][0]
                card['non_target'] = True
                del card['version']
                self.transfer(data, 'review')
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    rid, cid, created = reg.attach('A', 'C1', phone)
                    self.assertTrue(created)
                    self.assertNotEqual(cid, 41)
                    first = reg.admission(v3.A, cid)['reason']
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertEqual(reg.attach('A', 'C1', v3.P), (rid, cid, False))
                    self.isolated(reg)
                    self.assertTrue(reg.admission(C2, 42)['allowed'])
                    second = reg.admission(v3.A, cid)['reason']
                    version, = self.sql('SELECT version FROM campaign_contacts WHERE contact_id=?', (cid,))[0]
                    outcome = reg.claim(v3.A, v3.command(cid, version))['outcome']
                self.assertEqual((first, second, outcome), ('blocked',) * 3)

    def journal_gates(self, data, expected, reason):
        statuses = [self.transfer(data, EITHER)['status'] for _ in range(2)]
        rows = self.sql('SELECT request,receipt,claim_snapshot FROM journal ORDER BY sequence')
        events = sorted(data['history'], key=lambda e: e['sequence'])
        self.assertEqual([tuple(map(json.loads, row)) for row in rows],
                         [(e['request'], e['receipt'], e['claim_snapshot']) for e in events])
        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
            reasons = (reg.admission(v3.A, 41)['reason'], reg.admission(C2, 42)['reason'])
            outcome = reg.claim(v3.A, v3.command(41, 6))['outcome']
        self.assertEqual((statuses, reasons, outcome), ([expected] * 2, (reason, reason), reason or 'applied'))

    def test_command_state_evidence(self):
        for kind, field in product(('release', 'claim'), (None, 'reconciliation', 'command_state')):
            with self.subTest(kind=kind, field=field):
                self.fresh()
                data = shared()
                active = kind == 'claim'
                data['contacts'][0].update(claim_version=9 if active else 10, holder=41 if active else None)
                event = claimed() if active else released(10, 0)
                if field:
                    event['request']['payload'][field] = 'pending' if field == 'reconciliation' else 'unknown'
                data['history'] = [event]
                self.journal_gates(data, 'review' if field else 'applied',
                                   'blocked' if field else ('busy' if active else None))

    def test_claim_chronology(self):
        for previous, reverse, gap in product((9, 10, 11), (False, True), (False, True)):
            with self.subTest(previous=previous, reverse=reverse, gap=gap):
                self.fresh()
                data = shared()
                data['contacts'][0]['claim_version'] = 12
                old = released(previous, 3 if previous <= 10 else -3)
                move_event(old, C2, 42)
                old['claim_snapshot']['human_ends'] = {'C2': old['applied_at']}
                start, end = at(10).isoformat(), at(10, 30).isoformat()
                claim, release = claimed(), released(11, 0)
                claim['claim_snapshot'].update(ended_at=None, human_ends={})
                release['request']['payload'].update(claim_version=11, ended_at=end)
                release['claim_snapshot'].update(ended_at=end, human_ends={'C1': end})
                for event, seq, key, time, version in [(claim, 18, 'take', start, 5), (release, 19, 'free', end, 6)]:
                    event.update(sequence=seq, command_id=key, event_id=key, received_at=time, applied_at=time)
                    event['request'].update(command_id=key, occurred_at=time, expected_version=version - 1)
                    event['receipt'].update(command_id=key, event_id=key, version=version)
                    event['claim_snapshot'].update(claim_version=11, claimed_at=start, last_activity_at=time)
                data['history'] = [old, release] if gap else [old, claim, release]
                if reverse:
                    data['history'].reverse()
                self.journal_gates(data, 'review' if previous > 10 else 'applied',
                                   'blocked' if previous > 10 else None)
