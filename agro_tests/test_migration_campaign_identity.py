"""Этап 17, строки 05–07: неполный ключ журнала и повреждённые ID карточки."""
import json
import unittest
from contextlib import closing
from copy import deepcopy
from itertools import product

import test_migration_disputed_links as links
import test_migration_v3 as v3
from agrobot.migration import migrate_v3
from agrobot.registry import PhoneRegistry
from test_migration_cross_campaign import C3, campaigns
from test_migration_evidence import move_event
from test_migration_review import C2, EITHER, released
from test_migration_split_history import batch
from test_time_settings import at


class CampaignIdentity(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_journal_missing_campaign_key(self):
        for mode in ('first', 'last', 'together', 'running', 'late', 'late_running',
                     'attach', 'disputed', 'other_key', 'other_campaign', 'other_owner'):
            with self.subTest(mode=mode):
                self.fresh()
                data = campaigns()
                actor = v3.A
                if mode == 'other_campaign':
                    actor = C2
                if mode == 'other_owner':
                    actor = dict(v3.A, owner_id='B')
                    data['managers'].append(dict(data['managers'][0], owner_id='B'))
                    data['campaigns'].append(dict(data['campaigns'][0], owner_id='B'))
                late = mode in ('late', 'late_running', 'attach', 'disputed')
                cid = 40 if late else 42  # attach выдаст следующий ID 41
                data['contacts'] = [v3.card(39, v3.Q, **C3), v3.card(cid, v3.Q, claim_version=10)]
                card = v3.card(**actor)
                if not late and mode != 'together':
                    data['contacts'].append(card)
                self.transfer(data)
                pending = links.unknown()
                pending.update(actor)
                pending['request']['scope'].update(actor)
                del pending['campaign_id'], pending['request']['scope']['campaign_id']
                other = released(10, 0)
                move_event(other, v3.A, cid)
                key = 'independent' if mode == 'other_key' else pending['command_id']
                other.update(sequence=18, event_id='second', command_id=key)
                other['request']['command_id'] = key
                other['receipt'].update(event_id='second', command_id=key)
                if mode == 'disputed':
                    del other['claim_snapshot']
                    other['receipt'].update(outcome='unknown', reason='unknown')
                incoming = batch(history=[pending])
                if late:
                    self.transfer(incoming, 'review')
                    self.transfer(batch(history=[other]), 'review' if mode == 'disputed' else 'applied')
                    incoming = batch(contacts=[card])
                elif mode == 'first':
                    self.transfer(incoming, 'review')
                    incoming = batch(history=[other])
                elif mode == 'together':
                    incoming = batch(contacts=[card], history=[pending, other])
                else:
                    self.transfer(batch(history=[other]))
                if mode.endswith('running'):
                    self.running_guard('C3', incoming)
                journal = self.state('journal')
                observations = []
                for new in (True, False):
                    if mode == 'attach':
                        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                            self.assertEqual(reg.attach('A', 'C1', v3.P)[1:], (41, new))
                    else:
                        self.transfer(incoming, EITHER)
                    self.assertIn(pending, self.sources('history'))
                    observations.append(self.reasons((actor, 41), (v3.A, cid), (C3, 39)))
                    if new:
                        before = self.state()
                    else:
                        self.assertEqual(self.state(), before)
                held = None if mode.startswith('other_') else 'blocked'
                self.assertEqual((observations, self.claim(actor, 41), self.claim(v3.A, cid)),
                                 ([('blocked', held, held)] * 2, 'blocked', held or 'applied'))
                self.assertEqual(before['journal'], journal['journal'])
                if mode in ('first', 'together', 'disputed'):
                    self.assertIn(other, self.sources('history'))

    def test_unhashable_source_identity(self):
        for field, value in product(('contact_id', 'owner_id', 'campaign_id'), ([], {'id': 41})):
            with self.subTest(field=field, value=value):
                self.fresh()
                data = campaigns()
                damaged = v3.card(phone=v3.Q)
                damaged[field] = value
                data['contacts'] = [damaged, v3.card(42, **C2)]
                for first in (True, False):
                    source = deepcopy(data)
                    try:
                        result = migrate_v3(self.path, source, issuance_closed=True)
                    except TypeError as exc:
                        self.fail(f'Вместо review для {field}={value!r} перенос прерван: {exc}')
                    self.assertEqual(result['status'], 'review')
                    self.assertTrue(any(i['entity'] == 'contacts' for i in result['issues']))
                    rows = self.sql('''SELECT source,owner_id,campaign_id,contact_id,phone
                                       FROM migration_records WHERE entity='contacts' AND issue<>'' ''')
                    scopes = [scope for raw, *scope in rows if json.loads(raw) == damaged]
                    self.assertIn(['' if field == 'owner_id' else 'A',
                                   '' if field == 'campaign_id' else 'C1',
                                   0 if field == 'contact_id' else 41, v3.Q.replace(' ', '')], scopes)
                    self.assertEqual(self.sql('SELECT contact_id,version FROM campaign_contacts'), [(42, 6)])
                    self.assertEqual(self.reasons((C2, 42)), (None,))
                    if first:
                        before = self.state()
                        for table in ('journal', 'attempt_jobs', 'attempts', 'attempt_calls'):
                            self.assertFalse(before[table])
                    else:
                        self.assertEqual(self.state(), before)
                self.assertEqual(self.claim(C2, 42), 'applied')
