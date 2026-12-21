"""Этап 17, первое ревью: повторный перенос и границы удержаний."""
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import timedelta, timezone

import test_migration_v3 as v3
from agrobot.commands import cancel_plans
from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from agrobot.scheduler import tick
from agrobot.storage import connect
from test_promises import policy, settings
from test_queue_fairness import fixture
from test_time_settings import at
from test_tools import rest


C2 = dict(v3.A, campaign_id='C2')
EITHER = ('applied', 'review')


def shared():
    data = v3.source()
    data['campaigns'].append(dict(data['campaigns'][0], campaign_id='C2'))
    data['contacts'] = [v3.card(), v3.card(42, campaign_id='C2')]
    return data


def released(hour, offset):
    event = v3.event()
    zone = timezone(timedelta(hours=offset))
    end = at(hour).astimezone(zone).isoformat()
    start = at(hour - 1).astimezone(zone).isoformat()
    event.update(received_at=end, applied_at=end)
    event['request'].update(kind='release', occurred_at=end)
    event['request']['payload'].update(claim_version=9, human=True, ended_at=end)
    event['claim_snapshot'].update(command_state='release', reconciliation=None, claimed_at=start,
                                   last_activity_at=end, ended_at=end, human_ends={'C1': end})
    return event


class MigrationReview(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer

    def test_claim_consistency(self):
        for fault in (None, 'holder', 'reservation_id', 'job_id', 'manager_id'):
            with self.subTest(fault=fault):
                self.fresh()
                data = shared()
                data['contacts'][0].update(claim_version=9, holder=41 if fault != 'holder' else None)
                event = v3.event()
                snap = event['claim_snapshot']
                snap.update(command_state='claim', reconciliation=None, last_activity_at=snap['claimed_at'])
                if fault == 'reservation_id':
                    del snap[fault]
                elif fault in ('job_id', 'manager_id'):
                    snap[fault] = 'other'
                data['history'] = [event]
                result = self.transfer(data, EITHER)
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    reason = reg.admission(C2, 42)['reason']
                    outcome = reg.claim(v3.A, v3.command(41, 6))['outcome']
                expected = 'blocked' if fault else 'busy'
                self.assertEqual((result['status'], reason, outcome),
                                 ('review' if fault else 'applied', expected, expected))

    def test_orphan_fence(self):
        for missing in ('owner_id', 'campaign_id'):
            with self.subTest(missing=missing):
                self.fresh()
                orphan = v3.call(41, 'unknown')
                del orphan[missing]
                self.transfer(dict(v3.source(), calls=[orphan]), 'review')
                data = shared()
                for key in ('managers', 'campaigns'):
                    data[key].append(dict(data[key][0], owner_id='B'))
                data['contacts'].append(v3.card(43, owner_id='B'))
                for _ in range(2):
                    self.transfer(data, EITHER)
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertTrue(reg.admission(dict(v3.A, owner_id='B'), 43)['allowed'])
                    gates = [reg.admission(actor, cid)['reason'] for actor, cid in ((v3.A, 41), (C2, 42))]
                    self.assertEqual((gates, reg.claim(v3.A, v3.command(41, 6))['outcome']),
                                     (['blocked', 'blocked'], 'blocked'))

    def test_plan_replay(self):
        self.fresh()
        plan = dict(contact_id=41, job_id='old-job', run_id='run', plan_version=2, spent=1)
        data = dict(v3.source(), contacts=[v3.card()], plans=[plan])
        self.transfer(data)
        self.assertEqual(self.sql('SELECT job_id,plan_version,spent FROM active_plans'), [('old-job', 2, 1)])
        with closing(connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM recipients JOIN campaign_contacts USING(recipient_id)').fetchone()
            self.assertEqual(cancel_plans(db, row, now=at(13).isoformat()), (['old-job'], False))
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
        for _ in range(2):
            self.transfer(data, EITHER)
            self.assertEqual(self.sql('SELECT banned FROM recipients'), [(1,)])
            self.assertEqual(self.sql('SELECT * FROM active_plans'), [])

    def test_configuration_links(self):
        for field in ('inputs', 'did'):
            for valid in (True, False):
                with self.subTest(field=field, valid=valid):
                    self.fresh()
                    data = v3.source()
                    blocks = data['campaigns'][0]['blocks']
                    if field == 'inputs':
                        key = 'price' if valid else 'sku'
                        blocks['actions']['tools'] = [dict(rest(), inputs=[key], params={'article': key})]
                    else:
                        did = blocks['delivery'].pop('did')
                        if valid:
                            data['managers'][0]['profile']['default_did'] = did
                    result = self.transfer(data, EITHER)
                    rows = self.sql('SELECT campaign_id,version FROM published_campaigns')
                    self.assertEqual((result['status'], rows), ('applied', [('C1', 7)]) if valid else ('review', []))
                    if not valid:
                        self.assertTrue(any(i['id'] == 'C1' and field in i['field'] for i in result['issues']))

    def test_snapshot_completeness(self):
        fields = ('profile', 'blocks', 'kb_versions')
        for missing in ((), fields, *[(key,) for key in fields]):
            with self.subTest(missing=missing):
                self.fresh()
                data = shared()
                body = dict(v3.A, snapshot_id='old', manager_id='M1', manager_version=2, config_version=5,
                            profile=dict(v3.PROFILE, voice='old'), blocks=deepcopy(data['campaigns'][0]['blocks']),
                            kb_versions={'M1': 1, 'C1': 4})
                for key in missing:
                    del body[key]
                row = dict(owner_id='A', snapshot_id='old', body=body)
                data['history'] = [row]
                result = self.transfer(data, EITHER)
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertTrue(reg.admission(C2, 42)['allowed'])
                    self.assertEqual((result['status'], reg.admission(v3.A, 41)['reason']),
                                     ('review', 'blocked') if missing else ('applied', None))
                with closing(PublicationStore(self.path)) as store:
                    if missing:
                        with self.assertRaises(KeyError):
                            store.snapshot('A', 'old')
                        self.assertIn(row, [r.get('source') for r in result['after']])
                    else:
                        self.assertEqual(store.snapshot('A', 'old'), body)

    def test_time_order(self):
        for offset in (0, 3):
            with self.subTest(offset=offset, gate='claim'):
                self.fresh()
                data = dict(v3.source(), contacts=[v3.card(claim_version=10)], history=[released(10, offset)])
                self.transfer(data)
                cmd = dict(v3.command(41, 6), occurred_at=at(11).isoformat())
                with closing(PhoneRegistry(self.path, lambda: at(11))) as reg:
                    try:
                        receipt = reg.claim(v3.A, cmd)
                    except ValueError as exc:
                        self.fail(f'Захват в 11 UTC после активности в 10 UTC отклонён: {exc}')
                    self.assertEqual(receipt['outcome'], 'applied')
            with self.subTest(offset=offset, gate='scheduler'):
                self.fresh()
                data = dict(v3.source(), contacts=[v3.card(claim_version=12)], history=[released(10, offset)])
                later = released(11, 0)
                later.update(sequence=18, event_id='second', command_id='second')
                later['request'].update(command_id='second', expected_version=7)
                later['request']['payload']['claim_version'] = 11
                later['receipt'].update(command_id='second', event_id='second', version=8)
                later['claim_snapshot']['claim_version'] = 11
                data['contacts'][0]['version'] = 8
                data['history'].append(later)
                self.transfer(data)
                f = fixture(self)
                f.path, f.now = self.path, at(11, 30)
                job, = f.group('run', [1], campaign='C2')
                with closing(connect(self.path)) as db:
                    result = tick(db, f.jobs[job][1], job, policy(), settings(), {}, f.now)
                self.assertEqual(result['dial_not_before'], at(12))

    def test_local_review_scope(self):
        for edit in (dict(version=5), dict(enterprise='Прежнее')):
            for reverse in (False, True):
                with self.subTest(edit=edit, reverse=reverse):
                    self.fresh()
                    data = shared()
                    if reverse:
                        data['contacts'].reverse()
                    self.transfer(data)
                    next(c for c in data['contacts'] if c['contact_id'] == 41).update(edit)
                    data['contacts'].reverse()
                    self.transfer(data, 'review')
                    self.assertEqual(self.sql('SELECT version,enterprise FROM campaign_contacts WHERE contact_id=41'),
                                     [(6, 'Агро')])
                    with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                        self.assertEqual(reg.admission(v3.A, 41)['reason'], 'blocked')
                        cmd = dict(v3.command(42, 6), scope=dict(C2, contact_id=42))
                        self.assertEqual((reg.admission(C2, 42)['reason'], reg.claim(C2, cmd)['outcome']),
                                         (None, 'applied'))
