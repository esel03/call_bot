"""Этап 17, N-03, строки 05/07: доказательства адреса спорной команды."""
import unittest
from contextlib import closing
from itertools import product

import test_migration_disputed_links as links
import test_migration_v3 as v3
from agrobot.registry import PhoneRegistry
from test_migration_evidence import move_event
from test_migration_review import C2, EITHER, released, shared
from test_migration_split_history import batch
from test_time_settings import at


class JournalScope(unittest.TestCase):
    fresh = v3.MigrationTests.fresh
    sql = v3.MigrationTests.sql
    state = v3.MigrationTests.state
    transfer = v3.MigrationTests.transfer
    sources = links.DisputedLinks.sources
    reasons = links.DisputedLinks.reasons
    running_guard = links.DisputedLinks.running_guard
    claim = links.DisputedLinks.claim

    def test_late_secondary_journal_scope(self):
        for path, order in product(('transfer', 'attach'), ('early', 'late', 'foreign', 'running')):
            if path == 'attach' and order == 'running':
                continue
            with self.subTest(path=path, order=order):
                self.fresh()
                # При attach следующий автоматически выданный ID должен быть 41.
                inner = 40 if path == 'attach' else 42
                data = shared()
                data['contacts'] = [v3.card(39, v3.Q, **C2), v3.card(inner, v3.Q)]
                self.transfer(data)
                event = links.unknown()
                del event['owner_id']
                event['request']['scope']['contact_id'] = inner
                if order == 'foreign':
                    event['request']['scope']['owner_id'] = 'B'
                history = batch(history=[event])
                incoming = batch(contacts=[v3.card()])
                if order != 'early':
                    self.transfer(history, 'review')
                if order == 'running':
                    self.running_guard('C2', incoming)
                observed = []
                for new in (True, False):
                    if path == 'attach':
                        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                            self.assertEqual(reg.attach('A', 'C1', v3.P)[1:], (41, new))
                    else:
                        self.transfer(incoming, EITHER)
                    if new and order == 'early':
                        self.transfer(history, 'review')
                    # Один источник может храниться для обеих областей.
                    sources = self.sources('history')
                    self.assertTrue(sources)
                    for source in sources:
                        self.assertEqual(source, event)
                    self.assertEqual(self.sql('SELECT event_id FROM journal'), [])
                    observed.append(self.reasons((v3.A, 41), (v3.A, inner), (C2, 39)))
                hold = None if order == 'foreign' else 'blocked'
                self.assertEqual((observed, self.claim(v3.A, 41), self.claim(v3.A, inner)),
                                 ([('blocked', hold, hold)] * 2, 'blocked', hold or 'applied'))

    def test_journal_scope_id_type(self):
        for cid, nested in ((41, 41), (1, 1), (41, 41.0), (1, True)):
            with self.subTest(cid=cid, nested=nested):
                self.fresh()
                data = shared()
                data['contacts'][0].update(contact_id=cid, claim_version=10)
                event = released(10, 0)
                move_event(event, v3.A, cid)
                # Не менять область снимка вместе с областью запроса.
                event['request']['scope'] = dict(v3.A, contact_id=nested)
                data['history'] = [event]
                statuses = [self.transfer(data, EITHER)['status'] for _ in range(2)]
                published = self.sql('SELECT event_id FROM journal')
                observed = (statuses, published, self.reasons((v3.A, cid), (C2, 42)), self.claim(v3.A, cid))
                if type(nested) is int:
                    self.assertEqual(observed, (['applied'] * 2, [('old-event',)], (None, None), 'applied'))
                else:
                    self.assertEqual(observed, (['review'] * 2, [], ('blocked', 'blocked'), 'blocked'))
                    self.assertEqual(self.sources('history'), [event])
                    saved = self.sources('history')[0]
                    self.assertIs(type(saved['request']['scope']['contact_id']), type(nested))
                    self.assertIs(type(saved['claim_snapshot']['scope']['contact_id']), int)
