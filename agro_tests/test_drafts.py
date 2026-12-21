"""Черновики R-015–020, M-01/03/04: часть AC-F-01, AC-MP-01/05."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path


PROFILE = {
    'identity': {'name': 'Мира', 'organization': 'Пример', 'position': 'Менеджер'},
    'role': 'Консультант', 'voice': 'voice-test', 'language': 'ru',
    'knowledge_base': 'Общие условия', 'skills': ['price', 'stock'],
    'dids': ['+12025550101', '+12025550102'], 'timezone': 'Europe/Moscow',
    'limit': 2,
}


def blocks(second=False):
    if second:
        dialogue = dict(role='Логист', goal='Проверить остаток', script='Сколько осталось?',
                        branches={'есть': 'объём', 'нет': 'срок'},
                        objections={'позже': 'Когда уточнить?'}, knowledge_base='Склад Б')
    else:
        dialogue = dict(role='Закупщик', goal='Уточнить цену', script='Какая цена?\nЗа тонну?',
                        branches={'да': 'цена', 'нет': 'единица'},
                        objections={'позже': 'Прислать прайс?'}, knowledge_base='Прайс А')
    key = 'stock' if second else 'price'
    return {
        'dialogue': dialogue,
        'schema': {'fields': [{'key': key, 'type': 'number'}]},
        'funnel': {'stages': ['start', key]},
        'actions': {'tools': [{'skill': key}]},
        'delivery': {'did': '+12025550102' if second else '+12025550101',
                     'weight': 3 if second else 1, 'limit': 1 if second else 2},
    }


class DraftTests(unittest.TestCase):
    def setUp(self):
        from agrobot.drafts import DraftStore
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'drafts.db')
        self.store = DraftStore(self.path)
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        self.store.close()
        self.store = type(self.store)(self.path)

    def check_manager(self, result):
        self.assertIsInstance(result, dict)
        self.assertEqual(result['owner_id'], 'A')
        self.assertEqual(result['manager_id'], 'M1')
        self.assertEqual(result['version'], 1)
        self.assertEqual(result['profile'], PROFILE)

    def check_campaign(self, result, cid):
        self.assertIsInstance(result, dict)
        self.assertEqual(result['owner_id'], 'A')
        self.assertEqual(result['campaign_id'], cid)
        self.assertEqual(result['manager_id'], 'M1')
        self.assertEqual(result['version'], 1)
        self.assertEqual(result['manager_version'], 1)
        self.assertEqual(result['inherited'], PROFILE)
        self.assertEqual(result['blocks'], blocks(cid == 'C2'))

    def seed(self):
        self.check_manager(self.store.create_manager('A', 'M1', deepcopy(PROFILE)))
        self.check_campaign(self.store.create_campaign('A', 'C1', 'M1', blocks()), 'C1')

    def check_original(self):
        self.check_manager(self.store.get_manager('A', 'M1'))
        self.check_campaign(self.store.get_campaign('A', 'C1'), 'C1')

    def test_two_campaigns_survive_reopen(self):
        self.seed()
        self.check_campaign(self.store.create_campaign('A', 'C2', 'M1', blocks(True)), 'C2')
        self.reopen()
        self.check_original()
        self.check_campaign(self.store.get_campaign('A', 'C2'), 'C2')
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('wal',))

    def test_nested_data_is_not_shared(self):
        self.seed()
        source = blocks(True)
        created = self.store.create_campaign('A', 'C2', 'M1', source)
        source['actions']['tools'].clear()
        created['inherited']['identity']['name'] = 'Подмена'
        created['blocks']['delivery']['weight'] = 99
        self.store.get_manager('A', 'M1')['profile']['skills'].append('write')
        first = self.store.get_campaign('A', 'C1')
        first['inherited']['dids'].clear()
        first['blocks']['dialogue']['branches'].clear()
        self.check_original()
        self.check_campaign(self.store.get_campaign('A', 'C2'), 'C2')

    def test_duplicate_ids_never_replace_data(self):
        self.seed()
        with self.assertRaises(ValueError):
            self.store.create_manager('A', 'M1', dict(deepcopy(PROFILE), voice='other'))
        with self.assertRaises(ValueError):
            self.store.create_campaign('A', 'C1', 'M1', blocks(True))
        self.reopen()
        self.check_original()

    def test_foreign_and_missing_objects(self):
        self.seed()
        for owner, mid in [('B', 'M1'), ('A', 'missing')]:
            with self.subTest(owner=owner, manager=mid):
                with self.assertRaises(KeyError):
                    self.store.get_manager(owner, mid)
                with self.assertRaises(KeyError):
                    self.store.create_campaign(owner, 'C2', mid, blocks(True))
                with self.assertRaises(KeyError):
                    self.store.get_campaign(owner, 'C2')
        with self.assertRaises(KeyError):
            self.store.get_campaign('B', 'C1')
        self.check_original()

    def reject(self, candidate):
        with self.assertRaises(ValueError):
            self.store.create_campaign('A', 'C2', 'M1', candidate)
        with self.assertRaises(KeyError):
            self.store.get_campaign('A', 'C2')
        self.check_original()

    def test_missing_blocks_and_dialogue_fields(self):
        self.seed()
        for section in (None, 'dialogue'):
            for key in (blocks() if section is None else blocks()['dialogue']):
                with self.subTest(section=section, missing=key):
                    candidate = blocks(True)
                    del (candidate if section is None else candidate[section])[key]
                    self.reject(candidate)

    def test_invalid_schema_cannot_reserve_id(self):
        self.seed()
        candidate = blocks(True)
        candidate['schema']['fields'].append({'key': 'stock', 'type': 'string'})
        self.reject(candidate)
        self.reopen()
        self.check_campaign(self.store.create_campaign('A', 'C2', 'M1', blocks(True)), 'C2')
        self.check_original()

    def test_no_identity_override_or_privilege_escalation(self):
        self.seed()
        for section, key, value in [
            ('dialogue', 'identity', dict(PROFILE['identity'], name='Другой')),
            ('dialogue', 'voice', 'other'),
            ('delivery', 'did', '+12025550103'),
            ('actions', 'tools', [{'skill': 'stock'}, {'skill': 'write'}]),
        ]:
            with self.subTest(key=key):
                candidate = blocks(True)
                candidate[section][key] = value
                self.reject(candidate)
