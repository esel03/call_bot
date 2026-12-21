"""Этап 17: частичные поставки v3 и доказательства освобождения номера."""
import json
import unittest
from contextlib import closing
from itertools import product

import test_migration_receipt_versions as receipts
import test_migration_v3 as v3
from agrobot.commands import CommandStore
from agrobot.registry import PhoneRegistry
from test_migration_review import C2, EITHER, released, shared
from test_time_settings import at


def batch(**rows):
    return dict(v3.source(), managers=[], campaigns=[], **rows)


class SplitHistory(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    gates = receipts.MigrationReceipts.gates
    check_history = receipts.MigrationReceipts.check_history

    def sources(self, entity):
        return [json.loads(s) for s, in self.sql(
            'SELECT source FROM migration_records WHERE entity=?', (entity,))]

    def reasons(self, *cards):
        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
            return tuple(reg.admission(actor, cid)['reason'] for actor, cid in cards)

    def running_guard(self, campaign, incoming):
        self.sql('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                    VALUES ('A',?,'live',?,'running')''', (campaign, json.dumps({'manager_id': 'M1'})))
        before = self.state()
        status = self.transfer(incoming, (*EITHER, 'blocked'))['status']
        self.assertEqual((status, self.state() == before), ('blocked', True))
        self.sql("UPDATE attempt_runs SET state='paused' WHERE run_id='live'")

    def test_split_plan_job(self):
        for reverse, mode in product((False, True), ('distinct', 'split', 'running')):
            with self.subTest(reverse=reverse, mode=mode):
                self.fresh()
                data = shared()
                data['contacts'][1]['phone'] = v3.Q
                self.transfer(data)
                first, second = (42, 41) if reverse else (41, 42)
                plan = dict(contact_id=first, job_id='a', run_id='first', plan_version=2, spent=1)
                other = dict(plan, contact_id=second, run_id='second', job_id='b' if mode == 'distinct' else 'a')
                self.transfer(batch(plans=[plan]))
                cards = ((v3.A, 41), (C2, 42))
                self.assertEqual(self.reasons(*cards), (None, None))
                incoming = batch(plans=[other])
                if mode == 'running':
                    self.running_guard('C2' if reverse else 'C1', incoming)
                for _ in range(2):
                    self.transfer(incoming, 'applied' if mode == 'distinct' else 'review')
                    for row in (plan, other):
                        self.assertIn(row, self.sources('plans'))
                    self.assertEqual(self.reasons(*cards), (None, None) if mode == 'distinct' else ('blocked', 'blocked'))

    def test_late_call_owner(self):
        for reverse, mode in product((False, True), ('distinct', 'split', 'running')):
            with self.subTest(reverse=reverse, mode=mode):
                self.fresh()
                data = shared()
                p, q = data.pop('contacts')
                q['phone'] = v3.Q
                self.transfer(dict(data, contacts=[q]))
                unknown = v3.call(41, 'unknown')
                del unknown['owner_id']
                done = dict(v3.call(42, 'completed'), campaign_id='C2', attempt_id='second', job_id='b')
                if mode == 'distinct':
                    done['call_id'] = 'another'
                link, completed = batch(contacts=[p]), batch(calls=[done])
                if reverse:
                    self.transfer(completed)
                self.transfer(batch(calls=[unknown]), 'review')
                if not reverse:
                    self.transfer(link, EITHER)
                incoming = link if reverse else completed
                if mode == 'running':
                    self.running_guard('C2' if reverse else 'C1', incoming)
                for _ in range(2):
                    status = self.transfer(incoming, EITHER)['status']
                    for row in (unknown, done):
                        self.assertIn(row, self.sources('calls'))
                    reasons = self.reasons((v3.A, 41), (C2, 42))
                    if mode == 'distinct':
                        self.assertEqual(reasons, ('blocked', None))
                    else:
                        self.assertEqual((status, reasons), ('review', ('blocked', 'blocked')))

    def test_alias_id_reuse(self):
        for order in ('no_call', 'attach_first', 'call_first'):
            with self.subTest(order=order):
                self.fresh()
                self.transfer(dict(shared(), contacts=[v3.card(40)]))
                alias = v3.card(41)
                self.transfer(batch(contacts=[alias]), 'review')
                call = v3.call(41, 'unknown')
                if order == 'call_first':
                    self.transfer(batch(calls=[call]), 'review')
                with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                    self.assertEqual(reg.attach('A', 'C1', v3.Q)[1:], (41, True))
                    p = reg.attach('A', 'C2', v3.P)[1]
                    q = reg.attach('A', 'C2', v3.Q)[1]
                    foreign = reg.attach('B', 'C1', v3.P)[1]
                if order == 'attach_first':
                    self.transfer(batch(calls=[call]), 'review')
                self.assertIn(alias, self.sources('contacts'))
                if order != 'no_call':
                    self.assertIn(call, self.sources('calls'))
                reasons = self.reasons((C2, p), (C2, q), (dict(v3.A, owner_id='B'), foreign))
                self.assertEqual(reasons, (None, None, None) if order == 'no_call' else ('blocked', 'blocked', None))

    def test_inherited_end_bound(self):
        for field, stamp in product(('C1', 'C2', 'ended_at'), (at(8), at(9), at(9, 30))):
            with self.subTest(field=field, stamp=stamp):
                event = released(10, 0)
                payload, snap = event['request']['payload'], event['claim_snapshot']
                payload['human'] = False
                if field == 'ended_at':
                    del payload['ended_at']
                    snap.update(ended_at=stamp.isoformat(), human_ends={})
                else:
                    snap['human_ends'] = {field: stamp.isoformat()}
                self.check_history([event], stamp > at(9))
        with self.subTest(human=True):
            self.check_history([released(10, 0)], False)

    def test_journal_missing_shape(self):
        for missing in ({'call_id': 'not_connected'}, None, 'missing', []):
            with self.subTest(missing=missing):
                self.fresh()
                event = released(10, 0)
                event['request']['payload']['missing'] = missing
                data = shared()
                data['contacts'][0]['claim_version'] = 10
                data['history'] = [event]
                valid = isinstance(missing, dict)
                statuses = [self.transfer(data, EITHER)['status'] for _ in range(2)]
                with closing(CommandStore(self.path, lambda: at(13))) as store:
                    try:
                        events = store.events(v3.A, event['request']['scope'])
                    except AttributeError as exc:
                        self.fail(f'{statuses}: CommandStore.events не читает журнал: {exc}')
                if valid:
                    self.assertEqual(statuses, ['applied'] * 2)
                    self.assertEqual([(e['event_id'], e['missing']) for e in events], [('old-event', missing)])
                else:
                    self.assertEqual(statuses, ['review'] * 2)
                    self.assertEqual(events, [])
                    self.assertIn(event, self.sources('history'))
                    self.assertEqual(self.gates(), ('blocked',) * 3)
