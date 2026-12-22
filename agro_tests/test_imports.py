"""Этап 10. AC-F-03/07, AC-MP-03/07 и NТ9 без набора.

Словарь примеров: row_number с заголовком = 1, errors строки — поле → текст,
счётчики целые, квитанция содержит contact_ids, выборка — список результатов.
Точки наблюдения SQLite: campaign_contacts.enterprise/timezone, import_events
(kind, import_id, receipt JSON), active_plans(contact_id, run_id, job_id, spent).
"""
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

from test_commands import Fixture


A = dict(owner_id='A', campaign_id='C1')
B = dict(owner_id='A', campaign_id='C2')
OTHER = dict(owner_id='B', campaign_id='C1')
PHONE = '+1' + '2025550123'
SECOND = '+1' + '2025550124'
RAW = '+1 (202) 555-0123'
HEADER = 'Зона,Номер,Фирма\n'
MAP = dict(phone='Номер', enterprise='Фирма', timezone='Зона')


def schema(required=True):
    return {'fields': [dict(key='enterprise', type='string', required_before_call=required)]}


def open_store(path, clock):
    from agrobot.imports import ImportStore
    return closing(ImportStore(path, clock))


class ImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'import.db')
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)

    def store(self):
        return open_store(self.path, lambda: self.now)

    def sql(self, query, *args):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(query, args).fetchall()

    def counts(self, result, accepted, duplicates, errors):
        for field, expected in zip(('accepted', 'duplicates', 'errors'),
                                   (accepted, duplicates, errors)):
            self.assertIs(type(result[field]), int)
            self.assertEqual(result[field], expected, field)

    def preview(self, actor=A, name='Поле', phone=PHONE):
        with self.store() as s:
            return s.preview_import(actor, 'csv', HEADER + f'UTC,{phone},{name}',
                                    MAP.copy(), schema())['import_id']

    def commit(self, key, actor=A):
        with self.store() as s:
            return s.commit_import(actor, key)

    def add(self, actor=A, name='Поле', phone=PHONE):
        receipt = self.commit(self.preview(actor, name, phone), actor)
        self.counts(receipt, 1, 0, 0)
        cid, = receipt['contact_ids']
        return cid

    def select(self, actor, run, cid):
        with self.store() as s:
            result, = s.select_contacts(actor, run, [cid])
        self.assertEqual(result['contact_id'], cid)
        return result

    def race(self, fn, size=2):
        gate = Barrier(size, timeout=8)

        def worker(i):
            with self.store() as s:
                gate.wait()
                return fn(s, i)

        with ThreadPoolExecutor(size) as pool:
            return list(pool.map(worker, range(size)))

    def test_csv_preview_normalizes_and_commit_replays_after_restart(self):
        text = (HEADER + f'Europe/Moscow,{RAW},"  Сад, ""Юг""  "\n'
                f'Europe/Moscow,{PHONE},"Сад, ""Юг"""\n'
                'UTC,+999123456789,Ошибка\n'
                f'Mars/Station,+1 202 555 0125,Ошибка\nUTC,{SECOND},Луг')
        with self.store() as s:
            p = s.preview_import(A, 'csv', text, MAP.copy(), schema())
        self.counts(p, 2, 1, 2)
        rows = p['rows']
        self.assertEqual([r['row_number'] for r in rows], [2, 3, 4, 5, 6])
        self.assertEqual([r['status'] for r in rows],
                         ['accepted', 'duplicate', 'error', 'error', 'accepted'])
        self.assertEqual([r['phone'] for r in rows[:2]], [PHONE, PHONE])
        self.assertEqual((rows[0]['enterprise'], rows[0]['timezone']),
                         ('Сад, "Юг"', 'Europe/Moscow'))
        for row, field in zip(rows[2:4], ('phone', 'timezone')):
            self.assertEqual(set(row['errors']), {field})
            self.assertTrue(row['errors'][field])
        key = p['import_id']
        self.assertTrue(key)
        rows[0]['enterprise'] = 'Подмена'
        self.empty()
        receipt = self.commit(key)
        self.counts(receipt, 2, 1, 2)
        self.now += timedelta(hours=1)
        self.assertEqual(self.commit(key), receipt)
        cards = self.sql('''SELECT contact_id, phone_e164, enterprise, timezone, spent
                            FROM campaign_contacts JOIN recipients USING(recipient_id)
                            ORDER BY phone_e164''')
        self.assertEqual([row[1:] for row in cards], [(PHONE, 'Сад, "Юг"', 'Europe/Moscow', 0),
                                                     (SECOND, 'Луг', 'UTC', 0)])
        self.assertCountEqual(receipt['contact_ids'], [row[0] for row in cards])
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
        self.assertEqual(self.sql('SELECT kind, import_id FROM import_events'), [('import_applied', key)])
        self.assertEqual(json.loads(self.sql('SELECT receipt FROM import_events')[0][0]), receipt)

    def empty(self):
        for table in ('recipients', 'campaign_contacts', 'active_plans', 'import_events'):
            self.assertEqual(self.sql(f'SELECT * FROM {table}'), [], table)

    def test_bad_mapping_and_abandoned_preview(self):
        self.preview()  # закрыть без подтверждения
        with self.store() as s:
            for mapping in (dict(MAP, phone='Нет'), dict(MAP, enterprise='Номер'),
                            {'timezone': 'Зона', 'enterprise': 'Фирма'}):
                with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                    s.preview_import(A, 'csv', HEADER + f'UTC,{PHONE},Сад', mapping, schema())
        self.empty()

    def test_paste_missing_empty_whitespace_and_optional_enterprise(self):
        text = ('Номер\tЗона\tФирма\n' + f'{RAW}\tUTC\n{SECOND}\tUTC\t\n'
                '+1 202 555 0125\tUTC\t  \u00a0  \n+1 202 555 0126\tUTC\t  Бор  ')
        for actor, required, expected in [(dict(A, campaign_id='renamed'), True, (1, 0, 3)),
                                          (B, False, (4, 0, 0))]:
            with self.store() as s:
                p = s.preview_import(actor, 'paste', text, MAP.copy(), schema(required))
            self.counts(p, *expected)
            if required:
                self.assertEqual([r['errors'] for r in p['rows'][:3]],
                                 [{'enterprise': 'Укажите предприятие'}] * 3)
            self.assertEqual(p['rows'][3]['enterprise'], 'Бор')
            receipt = self.commit(p['import_id'], actor)
            self.counts(receipt, *expected)
            self.assertEqual(self.sql('SELECT count(*) FROM campaign_contacts WHERE campaign_id=?',
                                      actor['campaign_id']), [(expected[0],)])
            self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
            if not required:
                cid, = self.sql('SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND '
                                'recipient_id IN (SELECT recipient_id FROM recipients WHERE phone_e164=?)',
                                'C2', PHONE)[0]
                self.assertEqual(self.select(actor, 'optional', cid)['status'], 'selected')

    def test_old_contact_held_until_verified_correction(self):
        from agrobot.registry import PhoneRegistry
        with closing(PhoneRegistry(self.path)) as reg:
            _, cid, _ = reg.attach('A', 'C1', RAW)
        self.counts(self.commit(self.preview(name='   ')), 0, 0, 1)
        self.assertEqual(self.select(A, 'first', cid)['status'], 'held')
        self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
        self.assertEqual(self.sql('SELECT spent, holder FROM recipients'), [(0, None)])
        key = self.preview()
        self.assertEqual(self.select(A, 'still', cid)['status'], 'held')
        self.commit(key)
        self.assertEqual(self.sql('SELECT contact_id, enterprise FROM campaign_contacts'), [(cid, 'Поле')])
        self.assertEqual(self.select(A, 'fixed', cid)['status'], 'selected')

    def test_stale_preview_conflict_is_reported_not_overwritten(self):
        stale = self.preview(name='Чужие реквизиты')
        cid = self.add()
        receipt = self.commit(stale)
        self.counts(receipt, 0, 0, 1)
        self.assertEqual(receipt['contact_ids'], [])
        self.assertEqual(self.sql('SELECT contact_id, enterprise FROM campaign_contacts'), [(cid, 'Поле')])
        self.assertEqual(self.commit(stale), receipt)

    def test_scope_before_and_after_commit_and_plan_privacy(self):
        key = self.preview()
        for actor in (B, OTHER):
            with self.assertRaises(PermissionError):
                self.commit(key, actor)
        self.empty()
        cid, = self.commit(key)['contact_ids']
        job = self.select(A, 'private', cid)['job_id']
        for actor in (B, OTHER):
            with self.assertRaises(PermissionError):
                self.commit(key, actor)
            with self.store() as s, self.assertRaises(PermissionError) as err:
                s.select_contacts(actor, 'probe', [cid])
            self.assertNotIn(str(job), str(err.exception))
            self.assertNotIn('private', str(err.exception))
        self.assertEqual(self.sql('SELECT job_id FROM active_plans'), [(job,)])

    def test_event_failure_rolls_back_and_concurrent_retry_is_once(self):
        key = self.preview()
        self.sql("""CREATE TRIGGER fail_event BEFORE INSERT ON import_events BEGIN
                    SELECT RAISE(ABORT, 'qa event failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa event failure'):
            self.commit(key)
        self.empty()
        self.sql('DROP TRIGGER fail_event')
        first, second = self.race(lambda s, _: s.commit_import(A, key))
        self.assertEqual(first, second)
        self.counts(first, 1, 0, 0)
        self.assertEqual(self.sql('SELECT import_id FROM import_events'), [(key,)])
        self.assertEqual(self.sql('SELECT contact_id FROM campaign_contacts'), [(first['contact_ids'][0],)])

    def test_parallel_import_and_reimport_after_local_and_global_refusal(self):
        from agrobot.registry import PhoneRegistry
        actors = [A, B, OTHER]
        keys = [self.preview(actor, name, phone) for actor, name, phone in
                zip(actors, ['Поле', 'Лес', 'Сад'], [RAW, PHONE, RAW])]
        results = self.race(lambda s, i: s.commit_import(actors[i], keys[i]), 3)
        ids = [r['contact_ids'][0] for r in results]
        self.assertEqual(len(set(ids)), 3)
        self.assertCountEqual(self.sql('SELECT owner_id, phone_e164 FROM recipients'), [('A', PHONE), ('B', PHONE)])
        cards = self.sql('''SELECT owner_id, campaign_id, contact_id, enterprise FROM campaign_contacts
                            JOIN recipients USING(recipient_id) ORDER BY owner_id, campaign_id''')
        self.assertEqual(cards, [('A', 'C1', ids[0], 'Поле'), ('A', 'C2', ids[1], 'Лес'),
                                 ('B', 'C1', ids[2], 'Сад')])
        self.sql('UPDATE campaign_contacts SET non_target=1 WHERE contact_id=?', ids[0])
        for banned, expected in [(0, [False, True, True]), (1, [False, False, True])]:
            self.sql("UPDATE recipients SET banned=? WHERE owner_id='A'", banned)
            for actor, card in zip(actors, cards):
                self.commit(self.preview(actor, card[3]), actor)
            with closing(PhoneRegistry(self.path, lambda: self.now)) as reg:
                self.assertEqual([reg.admission(a, cid)['allowed'] for a, cid in zip(actors, ids)], expected)
            self.assertEqual(self.sql('SELECT contact_id FROM campaign_contacts WHERE non_target=1'), [(ids[0],)])
            self.assertEqual(self.sql('SELECT count(*) FROM campaign_contacts'), [(3,)])

    def test_parallel_selection_and_reimport_keep_original_plan(self):
        cid = self.add()
        runs = ['run-1', 'run-2']
        results = self.race(lambda s, i: s.select_contacts(A, runs[i], [cid])[0])
        statuses = [r['status'] for r in results]
        self.assertCountEqual(statuses, ['selected', 'already_active'])
        i = statuses.index('selected')
        job = results[i]['job_id']
        self.assertTrue(job)
        self.assertEqual(self.sql('SELECT contact_id, run_id, job_id, spent FROM active_plans'),
                         [(cid, runs[i], job, 0)])
        self.sql('UPDATE active_plans SET spent=2')
        self.now += timedelta(minutes=5)
        self.commit(self.preview(phone=RAW))
        for hit in (results[1-i], self.select(A, 'third', cid)):
            self.assertEqual((hit['status'], hit['message'], hit['run_id'], hit['job_id']),
                             ('already_active', 'Уже в работе', runs[i], job))
        self.assertEqual(self.sql('SELECT contact_id, run_id, job_id, spent FROM active_plans'),
                         [(cid, runs[i], job, 2)])
        neighbor = self.add(B)
        self.assertEqual(self.select(B, 'neighbor', neighbor)['status'], 'selected')
        self.assertEqual(self.sql('SELECT spent, holder FROM recipients'), [(0, None)])


class RegistryImportTests(Fixture):
    def test_real_claim_history_and_hold_survive_verified_import(self):
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            history = reg.history(self.a, self.x)
            self.assertEqual(len(history), 1)
        until = (self.now + timedelta(days=1)).isoformat()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE recipients SET hold_until=?, spent=3, history='касание' WHERE owner_id='A'", (until,))
        with open_store(self.path, self.clock) as s:
            p = s.preview_import(self.a, 'csv', HEADER + 'UTC,+44 20 7946 0123,Сад', MAP.copy(), schema())
            s.commit_import(self.a, p['import_id'])
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.history(self.a, self.x), history)
            self.assertEqual(reg.history(self.b, self.y), [])
            self.assertFalse(reg.admission(self.b, self.y)['allowed'])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("""SELECT holder, claim_version, hold_until, spent, history
                                           FROM recipients WHERE owner_id='A'""").fetchall(),
                             [(self.x, 1, until, 3, 'касание')])
            self.assertEqual(db.execute('SELECT enterprise FROM campaign_contacts WHERE contact_id=?',
                                        (self.x,)).fetchall(), [('Сад',)])
