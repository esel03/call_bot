"""R-064/R-065, N-01/N-02: локальная часть AC-F-03 и NТ9."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier


PHONE = '+12025550123'
FORMATTED = '+1 (202) 555-0123'


class RegistryTests(unittest.TestCase):
    def setUp(self):
        from agrobot.registry import PhoneRegistry
        self.registry = PhoneRegistry
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / 'phones.sqlite')

    def rows(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchall()

    def test_campaign_identity_and_distinct_numbers(self):
        with closing(self.registry(self.path)) as reg:
            first = reg.attach('A', 'C1', FORMATTED)
            self.assertIsInstance(first, tuple)
            recipient, contact, created = first
            self.assertIs(type(recipient), int)
            self.assertIs(type(contact), int)
            self.assertIs(created, True)
            repeat = reg.attach('A', 'C1', PHONE)
            self.assertEqual(repeat, (recipient, contact, False))
            self.assertIs(repeat[2], False)
            same, other, created = reg.attach('A', 'C2', PHONE)
            self.assertEqual(same, recipient)
            self.assertNotEqual(other, contact)
            self.assertIs(created, True)
            new, third, created = reg.attach('A', 'C1', '+12025550124')
            self.assertNotEqual(new, recipient)
            self.assertNotIn(third, (contact, other))
            self.assertIs(created, True)
        self.assertEqual(self.rows('SELECT owner_id, phone_e164 FROM recipients ORDER BY phone_e164'),
                         [('A', PHONE), ('A', '+12025550124')])
        self.assertCountEqual(self.rows('SELECT campaign_id, recipient_id FROM campaign_contacts'),
                              [('C1', recipient), ('C2', recipient), ('C1', new)])

    def test_invalid_input_leaves_no_rows(self):
        with closing(self.registry(self.path)) as reg:
            for raw in ('', '   ', '2025550123', '+1202x5550123', '+999123456789',
                        '+4912345678901234'):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    reg.attach('A', 'C1', raw)
        for table in ('recipients', 'campaign_contacts'):
            self.assertEqual(self.rows(f'SELECT * FROM {table}'), [])

    def test_invalid_international_numbers_preserve_only_recipient(self):
        with closing(self.registry(self.path)) as reg:
            rid, cid, created = reg.attach('A', 'C1', '+44 20 7946 0123')
            self.assertIs(created, True)
            self.assertEqual(self.rows('SELECT owner_id, phone_e164 FROM recipients'),
                             [('A', '+442079460123')])
            before = {table: self.rows(f'SELECT * FROM {table}')
                      for table in ('recipients', 'campaign_contacts')}
            for raw in ('+12', '+71', '+44 (0)20 7946 0123'):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    reg.attach('A', 'C2', raw)
                for table, rows in before.items():
                    with self.subTest(raw=raw, table=table):
                        self.assertEqual(self.rows(f'SELECT * FROM {table}'), rows)
        with closing(self.registry(self.path)) as reg:
            self.assertEqual(reg.attach('A', 'C1', '+442079460123'), (rid, cid, False))

    def test_reimport_and_reopen_preserve_protection(self):
        with closing(self.registry(self.path)) as reg:
            rid, cid, _ = reg.attach('A', 'C1', PHONE)
        state = (1, '2030-01-01T10:00:00Z', 17, 3, 'отказ; повтор')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE recipients SET banned=?, hold_until=?, claim_version=?, spent=?, history=?', state)
            db.execute('UPDATE campaign_contacts SET non_target=1')
        with closing(self.registry(self.path)) as reg:
            self.assertEqual(reg.attach('A', 'C1', FORMATTED), (rid, cid, False))
            same, second, created = reg.attach('A', 'C2', PHONE)
            self.assertEqual((same, created), (rid, True))
            self.assertNotEqual(second, cid)
            independent, third, created = reg.attach('B', 'C3', PHONE)
            self.assertNotEqual(independent, rid)
            self.assertIs(created, True)
        with closing(self.registry(self.path)) as reg:
            for owner, campaign, recipient, contact in (
                ('A', 'C1', rid, cid), ('A', 'C2', rid, second), ('B', 'C3', independent, third)
            ):
                self.assertEqual(reg.attach(owner, campaign, FORMATTED), (recipient, contact, False))
        self.assertEqual(self.rows("SELECT banned, hold_until, claim_version, spent, history FROM recipients WHERE owner_id='A'"), [state])
        self.assertEqual(self.rows("SELECT banned, spent FROM recipients WHERE owner_id='B'"), [(0, 0)])
        self.assertEqual(self.rows('SELECT campaign_id, non_target FROM campaign_contacts ORDER BY campaign_id'),
                         [('C1', 1), ('C2', 0), ('C3', 0)])

    def test_concurrent_attach_reads_winner(self):
        with closing(self.registry(self.path)):
            pass
        jobs = [('A', 'C1', PHONE), ('A', 'C1', FORMATTED),
                ('A', 'C2', FORMATTED), ('B', 'C3', PHONE)]
        start = Barrier(len(jobs), timeout=10)

        def attach(args):
            with closing(self.registry(self.path)) as reg:
                start.wait()
                return reg.attach(*args)

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            first, repeat, second, independent = pool.map(attach, jobs)
        self.assertEqual(first[:2], repeat[:2])
        self.assertCountEqual([first[2], repeat[2]], [True, False])
        self.assertEqual(first[0], second[0])
        self.assertNotEqual(first[1], second[1])
        self.assertNotEqual(first[0], independent[0])
        self.assertIs(second[2], True)
        self.assertIs(independent[2], True)
        self.assertCountEqual(self.rows('SELECT owner_id, phone_e164 FROM recipients'),
                              [('A', PHONE), ('B', PHONE)])
        self.assertCountEqual(self.rows('SELECT campaign_id, recipient_id FROM campaign_contacts'),
                              [('C1', first[0]), ('C2', first[0]), ('C3', independent[0])])

    def test_contact_failure_rolls_back_recipient_then_retry(self):
        with closing(self.registry(self.path)) as reg, closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TRIGGER reject_contact BEFORE INSERT ON campaign_contacts
                          BEGIN SELECT RAISE(ABORT, 'contact failed'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                reg.attach('A', 'C1', PHONE)
            self.assertEqual(self.rows('SELECT * FROM recipients'), [])
            self.assertEqual(self.rows('SELECT * FROM campaign_contacts'), [])
            db.execute('DROP TRIGGER reject_contact')
            rid, cid, created = reg.attach('A', 'C1', FORMATTED)
            self.assertIs(created, True)
            self.assertEqual(reg.attach('A', 'C1', PHONE), (rid, cid, False))
        self.assertEqual(self.rows('SELECT owner_id, phone_e164 FROM recipients'), [('A', PHONE)])
        self.assertEqual(self.rows('SELECT campaign_id, recipient_id FROM campaign_contacts'), [('C1', rid)])

    def test_wal_unique_keys_and_foreign_key(self):
        with closing(self.registry(self.path)) as reg:
            reg.attach('A', 'C1', PHONE)
        self.assertEqual(self.rows('PRAGMA journal_mode'), [('wal',)])
        for table, key in [('recipients', {'owner_id', 'phone_e164'}),
                           ('campaign_contacts', {'campaign_id', 'recipient_id'})]:
            indexes = self.rows(f'''SELECT name FROM pragma_index_list('{table}')
                                    WHERE "unique"=1 AND partial=0''')
            with closing(sqlite3.connect(self.path)) as db:
                keys = [{row[0] for row in db.execute('SELECT name FROM pragma_index_info(?)', index)}
                        for index in indexes]
            self.assertIn(key, keys)
        self.assertIn(('recipients', 'recipient_id'), self.rows(
            '''SELECT "table", "from" FROM pragma_foreign_key_list('campaign_contacts')'''))
        self.assertEqual(self.rows('PRAGMA foreign_key_check'), [])
