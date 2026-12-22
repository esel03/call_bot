"""R-008: обновление именно базы первого этапа, не текущей схемы."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class StorageTests(unittest.TestCase):
    def test_upgrade_twice_preserves_identity_and_constraints(self):
        from agrobot.registry import PhoneRegistry
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = str(Path(tmp) / 'legacy.db')
            with closing(sqlite3.connect(path)) as db:
                db.executescript('''
                    CREATE TABLE recipients(recipient_id INTEGER PRIMARY KEY,
                        owner_id TEXT NOT NULL, phone_e164 TEXT NOT NULL,
                        banned INTEGER NOT NULL DEFAULT 0, hold_until TEXT,
                        claim_version INTEGER NOT NULL DEFAULT 0,
                        spent INTEGER NOT NULL DEFAULT 0, history TEXT NOT NULL DEFAULT '',
                        UNIQUE(owner_id, phone_e164));
                    CREATE TABLE campaign_contacts(contact_id INTEGER PRIMARY KEY,
                        campaign_id TEXT NOT NULL, recipient_id INTEGER NOT NULL
                        REFERENCES recipients(recipient_id), non_target INTEGER NOT NULL DEFAULT 0,
                        UNIQUE(campaign_id, recipient_id));
                    INSERT INTO recipients VALUES(71,'A','+442079460123',1,'2030-01-01T00:00:00Z',9,4,'old');
                    INSERT INTO campaign_contacts VALUES(42,'C1',71,1),(87,'C2',71,0);
                ''')
            from agrobot.storage import migrate
            versions = []
            for _ in range(2):
                migrate(path)
                with closing(sqlite3.connect(path)) as db:
                    versions.append(db.execute('PRAGMA user_version').fetchone()[0])
                    self.assertGreater(versions[-1], 0)
                    self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('wal',))
                    self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
                    self.assertEqual(db.execute('SELECT banned,hold_until,claim_version,spent,history FROM recipients').fetchall(),
                                     [(1, '2030-01-01T00:00:00Z', 9, 4, 'old')])
                    self.assertEqual(db.execute('SELECT contact_id,non_target FROM campaign_contacts ORDER BY contact_id').fetchall(), [(42, 1), (87, 0)])
                    db.execute('PRAGMA foreign_keys=ON')
                    for sql in ("INSERT INTO campaign_contacts(campaign_id,recipient_id) VALUES('C1',71)",
                                "INSERT INTO campaign_contacts(campaign_id,recipient_id) VALUES('C1',999)",
                                "INSERT INTO recipients(owner_id,phone_e164) VALUES('A','+442079460123')"):
                        with self.assertRaises(sqlite3.IntegrityError):
                            db.execute(sql)
                with closing(PhoneRegistry(path)) as reg:
                    for campaign, cid in [('C1', 42), ('C2', 87)]:
                        self.assertEqual(reg.attach('A', campaign, '+44 20 7946 0123'), (71, cid, False))
            self.assertEqual(versions[0], versions[1])
