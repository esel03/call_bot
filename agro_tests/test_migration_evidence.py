"""Этап 17: противоречия источника v3 и область удержания после повтора."""
import json
import unittest
from contextlib import closing
from itertools import product

import test_migration_v3 as v3
from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from test_migration_review import C2, EITHER, released, shared
from test_schema import table
from test_time_settings import at


def move_event(event, actor, cid):
    scope = dict(actor, contact_id=cid)
    event.update(scope)
    event['request']['scope'] = scope
    event['claim_snapshot']['scope'] = scope


def claimed():
    event = v3.event()
    snap = event['claim_snapshot']
    snap.update(command_state='claim', reconciliation=None, last_activity_at=snap['claimed_at'])
    return event


class MigrationEvidence(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer

    def gates(self):
        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
            return (reg.admission(v3.A, 41)['reason'], reg.admission(C2, 42)['reason'],
                    reg.claim(v3.A, v3.command(41, 6))['outcome'])

    def test_release_evidence(self):
        end = at(10).isoformat()
        earlier = at(9, 30).isoformat()
        cases = ('zone', 'previous', 'start', 'ban', 'missing', 'wrong', 'request', 'snapshot',
                 'invalid', 'before', 'after', 'no_end', 'human_type', 'ban_type')
        for case in cases:
            with self.subTest(case=case):
                self.fresh()
                data = shared()
                data['contacts'][0]['claim_version'] = 10
                event = released(10, 0)
                data['history'] = [event]
                payload, snap = event['request']['payload'], event['claim_snapshot']
                expected_end = end
                if case == 'zone':
                    payload['ended_at'] = released(10, 3)['request']['payload']['ended_at']
                elif case == 'previous':
                    payload['human'] = False
                    snap['human_ends']['C1'] = at(8).isoformat()
                elif case == 'ban':
                    payload['banned'] = True
                elif case == 'missing':
                    snap['human_ends'] = {}
                elif case == 'wrong':
                    snap['human_ends']['C1'] = earlier
                elif case == 'request':
                    payload['ended_at'] = earlier
                elif case == 'snapshot':
                    snap['ended_at'] = snap['human_ends']['C1'] = earlier
                elif case == 'invalid':
                    payload['ended_at'] = 'bad-date'
                elif case == 'no_end':
                    del payload['ended_at']
                elif case.endswith('_type'):
                    payload[case.split('_')[0]] = 'no'
                else:
                    expected_end = {'start': at(9), 'before': at(8, 59), 'after': at(10, 1)}[case].isoformat()
                    payload['ended_at'] = snap['ended_at'] = snap['human_ends']['C1'] = expected_end
                statuses = [self.transfer(data, EITHER)['status'] for _ in range(2)]
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertEqual(reg.history(v3.A, 41), [snap])
                self.assertEqual([json.loads(r) for r, in self.sql('SELECT request FROM journal')], [event['request']])
                allowed = case in ('zone', 'previous', 'start')
                row, = self.sql('SELECT banned,last_ended_at FROM recipients')
                self.assertEqual((statuses, self.gates()),
                                 (['applied'] * 2, (None, None, 'applied')) if allowed else
                                 (['review'] * 2, ('blocked',) * 3))
                if case != 'ban_type':
                    self.assertEqual(row[0], int(case == 'ban'))
                if case not in ('before', 'after'):
                    self.assertEqual(row[1], expected_end)

    def test_call_campaign_conflict(self):
        for timing in ('control', 'early', 'late'):
            with self.subTest(timing=timing):
                self.fresh()
                data = shared()
                data['managers'].append(dict(data['managers'][0], manager_id='M2'))
                for key in ('managers', 'campaigns'):
                    data[key].append(dict(data[key][0], owner_id='B'))
                data['contacts'].extend([v3.card(43, owner_id='B'), v3.card(44, v3.Q)])
                call = dict(v3.call(41, 'unknown'), campaign_id='C2')
                if timing != 'control':
                    first = dict(data, calls=[call], contacts=[] if timing == 'late' else data['contacts'])
                    result = self.transfer(first, 'review')
                    self.assertIn(call, [r.get('source') for r in result['after']])
                for _ in range(2):
                    self.transfer(data, EITHER)
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertTrue(reg.admission(dict(v3.A, owner_id='B'), 43)['allowed'])
                    self.assertTrue(reg.admission(v3.A, 44)['allowed'])
                live = dict(dids=v3.PROFILE['dids'], skills=v3.PROFILE['skills'], attempts={}, jobs={}, blocked=False)
                with closing(PublicationStore(self.path)) as store:
                    moves = []
                    for cid in ('C1', 'C2'):
                        edit = dict(managers={}, campaigns={cid: v3.campaign(7, 'M2')})
                        preview = store.preview('A', edit, live)
                        moves.append(bool(preview['token']))
                self.assertEqual((moves, self.gates()), ([True, True], (None, None, 'applied'))
                                 if timing == 'control' else ([False, False], ('blocked',) * 3))

    def test_initial_card_validation(self):
        for error, reverse, risk in product(('version', 'enterprise'), (False, True),
                                            ('local', 'ban', 'time', 'claim', 'invalid')):
            with self.subTest(error=error, reverse=reverse, risk=risk):
                self.fresh()
                data = shared()
                row = data['contacts'][0]
                if error == 'version':
                    del row['version']
                else:
                    row['enterprise'] = 7
                row['spent'] = 2
                if risk == 'ban':
                    row['banned'] = True
                elif risk == 'time':
                    row.update(hold_until=at(14).isoformat(), last_ended_at=at(10).isoformat())
                elif risk == 'claim':
                    row.update(holder=42, claim_version=9)
                    event = claimed()
                    move_event(event, C2, 42)
                    event['claim_snapshot'].update(ended_at=None, human_ends={})
                    data['history'] = [event]
                elif risk == 'invalid':
                    row['claim_version'] = 'unknown'
                if reverse:
                    data['contacts'].reverse()
                for _ in range(2):
                    self.transfer(data, 'review')
                self.assertEqual(self.sql('SELECT contact_id FROM campaign_contacts'), [(42,)])
                record, = self.sql('SELECT spent,banned,hold_until,last_ended_at,holder,claim_version FROM recipients')
                now = at(13)
                with closing(PhoneRegistry(self.path, lambda: now)) as reg:
                    reason = reg.admission(C2, 42)['reason']
                    now = at(14)
                    cmd = dict(v3.command(42, 6), scope=dict(C2, contact_id=42), occurred_at=now.isoformat())
                    outcome = reg.claim(C2, cmd)['outcome']
                if risk == 'invalid':
                    self.assertEqual((reason, outcome), ('blocked', 'blocked'))
                    continue
                expected = (2, int(risk == 'ban'), row.get('hold_until'), row.get('last_ended_at'),
                            row.get('holder'), row['claim_version'])
                gates = {'local': (None, 'applied'), 'time': ('blocked', 'applied'),
                         'ban': ('blocked', 'blocked'), 'claim': ('busy', 'busy')}
                self.assertEqual(((reason, outcome), record), (gates[risk], expected))

    def test_mapping_targets(self):
        for target in ('lots/price', 'absent', 'price', 7):
            with self.subTest(target=target):
                self.fresh()
                data = shared()
                data['contacts'] = []
                first = data['campaigns'][0]
                first['blocks']['schema']['fields'].append(table(dict(key='price', type='number'), key='lots'))
                first['field_mapping'] = {'old': 'price', 'other': target}
                valid = target == 'lots/price'
                for _ in range(2):
                    result = self.transfer(data, EITHER)
                    rows = self.sql('SELECT campaign_id,version FROM published_campaigns ORDER BY campaign_id')
                    self.assertEqual((result['status'], rows), ('applied', [('C1', 7), ('C2', 7)])
                                     if valid else ('review', [('C2', 7)]))
                    if not valid:
                        self.assertTrue(any(i['id'] == 'C1' and 'field_mapping' in i['field'] for i in result['issues']))

    def test_claim_lineage(self):
        for variant, reverse in product(('alone', 'match', 'card', 'reservation_id', 'job_id', 'attempt_id',
                                         'manager_id', 'both'), (False, True)):
            with self.subTest(variant=variant, reverse=reverse):
                self.fresh()
                data = shared()
                claim, release = claimed(), released(12, 0)
                release.update(sequence=18, event_id='released', command_id='free')
                release['receipt'].update(event_id='released', command_id='free')
                release['request']['command_id'] = 'free'
                if variant in ('card', 'both'):
                    move_event(release, C2, 42)
                    release['claim_snapshot']['human_ends'] = {'C2': at(12).isoformat()}
                elif variant != 'alone':
                    claim['request']['expected_version'] = 4
                    claim['receipt']['version'] = 5
                if variant.endswith('_id') or variant == 'both':
                    field = 'reservation_id' if variant == 'both' else variant
                    release['request']['payload'][field] = release['claim_snapshot'][field] = 'other'
                data['contacts'][0]['claim_version'] = 10
                data['history'] = [release] if variant == 'alone' else [claim, release]
                if reverse:
                    data['history'].reverse()
                statuses = [self.transfer(data, EITHER)['status'] for _ in range(2)]
                saved = self.sql('SELECT event_id,claim_snapshot FROM journal ORDER BY sequence')
                self.assertEqual([(eid, json.loads(s)) for eid, s in saved],
                                 [(e['event_id'], e['claim_snapshot']) for e in sorted(data['history'], key=lambda e: e['sequence'])])
                self.assertEqual((statuses, self.gates()), (['applied'] * 2, (None, None, 'applied'))
                                 if variant in ('alone', 'match') else (['review'] * 2, ('blocked',) * 3))
