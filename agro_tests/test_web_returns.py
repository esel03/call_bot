"""BR-2. Действия через сервисы веб-редактора с отдельной дисковой SQLite."""

import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from agrobot.api_campaigns import Conflict
from agrobot.api_reports import Reports
from agrobot.api_studio_rental import _literal


class WebReturnsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'control.db'
        self.service = Reports(self.path)
        self.first = self.service.create_manager('Первый', 'rental')['id']
        self.second = self.service.create_manager('Второй', 'rental')['id']

    def campaign(self, manager, name):
        cid = self.service.create_campaign(manager, name, 'rental')['id']
        token = self.service.preview(cid, 1, 1)['token']
        self.service.publish(cid, token, uuid4().hex)
        return cid

    def launch(self, cid, phone):
        plan = self.service.preview_import(cid, 'csv', 'Номер\n' + phone, {'phone':'Номер'})
        contacts = self.service.commit_import(cid, plan['import_id'])['contact_ids']
        receipt = self.service.command(cid, dict(kind='start', version=0,
                                             command_id=uuid4().hex, contact_ids=contacts))
        return self.service.queue(cid, receipt['run_id'])

    def test_manager_retry_returns_original_receipt_after_reopening_and_edit(self):
        command = str(uuid4())
        initial = self.service.create_manager('Группа', 'rental', command_id=command)
        updated = dict(initial['profile'], style='Официальный')
        self.service.edit_manager(initial['id'], initial['version'], updated)
        reopened = Reports(self.path)
        self.assertEqual(reopened.create_manager('Группа', 'rental', command_id=command), initial)
        self.assertEqual(reopened.manager(initial['id'])['profile']['style'], 'Официальный')
        with self.assertRaises(Conflict):
            reopened.create_manager('Другая группа', 'rental', command_id=command)
        another = reopened.create_manager('Группа', 'rental', command_id=uuid4().hex)
        self.assertNotEqual(initial['id'], another['id'])
        self.assertEqual(len(reopened.tree()['managers']), 4)

    def test_campaign_key_is_scoped_to_payload_parent_and_operation(self):
        command = uuid4().hex
        initial = self.service.create_campaign(self.first, 'Мастерская', 'rental', command_id=command)
        reopened = Reports(self.path)
        self.assertEqual(reopened.create_campaign(self.first, 'Мастерская', 'rental', command_id=command), initial)
        for mid, title in ((self.first,'Другая'), (self.second,'Мастерская')):
            with self.assertRaises(Conflict):
                reopened.create_campaign(mid, title, 'rental', command_id=command)
        with self.assertRaises(Conflict):
            reopened.create_manager('Мастерская', 'rental', command_id=command)
        with self.assertRaises(PermissionError):
            Reports(self.path, 'other').create_campaign(self.first, 'Мастерская', 'rental', command_id=command)
        self.assertEqual([len(m['campaigns']) for m in reopened.tree()['managers']], [1, 0])
        intentional = reopened.create_campaign(self.first, 'Мастерская', 'rental', command_id=uuid4().hex)
        self.assertNotEqual(initial['id'], intentional['id'])

    def test_rejected_request_does_not_consume_creation_command(self):
        command = uuid4().hex
        with self.assertRaises(ValueError):
            self.service.create_campaign(self.first, ' ', 'rental', command_id=command)
        with self.assertRaises(ValueError):
            self.service.create_campaign(self.first, 'Техника', 'rental', command_id=' ')
        result = self.service.create_campaign(self.first, 'Техника', 'rental', command_id=command)
        with self.service.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM campaign_drafts').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM web_starts').fetchone()[0], 1)
        self.assertEqual(self.service.campaign(result['id']), result)

    def test_reassigned_history_cannot_pause_either_manager_or_their_other_campaigns(self):
        moved = self.campaign(self.first, 'Передача')
        sibling = self.campaign(self.first, 'Соседняя')
        old = self.launch(moved, '+12025550180')
        other = self.launch(sibling, '+12025550181')
        self.assertTrue(old['manager_pause_allowed'])
        preview = self.service.preview(moved, 1, 1, manager_id=self.second)
        self.service.publish(moved, preview['token'], uuid4().hex)
        historical = self.service.queue(moved, old['run_id'])
        self.assertEqual(historical['manager_id'], self.first)
        self.assertEqual(historical['current_manager_id'], self.second)
        self.assertFalse(historical['manager_pause_allowed'])
        for action in ('pause', 'resume'):
            for scope in ({}, {'manager_id':self.first}, {'manager_id':self.second}):
                with self.assertRaisesRegex(Conflict, 'manager_id'):
                    self.service.command(moved, dict(scope, command_id=uuid4().hex, level='manager',
                                     kind=action, version=historical['version'], run_id=old['run_id']))
        after = self.service.queue(sibling)
        self.assertEqual((after['pauses'], after['version'], after['run_id']),
                         ([], other['version'], other['run_id']))
        self.assertEqual(after['jobs'][0]['state'], 'waiting')
        self.assertFalse(self.service.history(moved)['rows'] or self.service.history(sibling)['rows'])
        with self.service.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM scope_pauses').fetchone()[0], 0)

    def test_confirmed_manager_matches_publication_and_the_run_at_commit(self):
        cid = self.campaign(self.first, 'Инструменты')
        run = self.launch(cid, '+12025550182')
        action = dict(kind='pause', level='manager', command_id=uuid4().hex,
                      version=run['version'], run_id=run['run_id'])
        with self.assertRaisesRegex(Conflict, 'manager_id'):
            self.service.command(cid, dict(action, manager_id=self.second))
        pause = dict(action, manager_id=self.first)
        receipt = self.service.command(cid, pause)
        self.assertEqual(self.service.command(cid, pause), receipt)
        self.assertEqual(self.service.queue(cid)['pauses'], ['manager'])
        self.service.command(cid, dict(pause, kind='resume', command_id=uuid4().hex, version=receipt['version']))
        self.assertEqual(self.service.queue(cid)['pauses'], [])

    def test_screen_snapshot_is_frozen_before_both_downloads_and_separate_from_a_new_filter(self):
        cid = self.campaign(self.first, 'Выборка')
        first = self.service.results(cid, [('snapshot','true'), ('q','группа')])
        second = self.service.results(cid, [('snapshot','true'), ('q','склад')])
        self.assertNotEqual(first['snapshot_version'], second['snapshot_version'])
        with self.service.db() as db:
            events = [r[0] for r in db.execute('SELECT kind FROM evidence_export_events ORDER BY sequence')]
        self.assertEqual(events, ['screen_viewed', 'screen_viewed'])
        args = [('snapshot_version', first['snapshot_version'])]
        reopened = Reports(self.path)
        data = json.loads(reopened.export(cid, args)[0])
        self.assertEqual(data['snapshot_version'], first['snapshot_version'])
        self.assertEqual(data['filters']['filters'], {'q':'группа'})
        self.assertEqual(data['cards'], first['rows'])
        archive, mime, filename = reopened.export(cid, args + [('format','csv')])
        self.assertTrue(archive.startswith(b'PK') and b'contacts.csv' in archive)
        self.assertEqual((mime, filename), ('application/zip','results.zip'))
        self.assertEqual(json.loads(reopened.export(cid, args)[0]), data)
        with self.service.db() as db:
            versions = [r[0] for r in db.execute(
                "SELECT snapshot_version FROM evidence_export_events WHERE kind='export_repeated'")]
        self.assertEqual(versions, [first['snapshot_version']] * 3)

    def test_bound_snapshot_never_falls_back_to_new_filters_or_another_scope(self):
        cid = self.campaign(self.first, 'Прокат')
        other = self.campaign(self.second, 'Обслуживание')
        selection = [('snapshot','true')]
        frozen = self.service.results(cid, selection)
        args = [('snapshot_version', frozen['snapshot_version'])]
        with self.assertRaises(PermissionError):
            self.service.export(other, args)
        with self.assertRaises(PermissionError):
            Reports(self.path, 'other').export(cid, args)
        with self.assertRaises(ValueError):
            self.service.export(cid, args + [('q','Другая')])
        for query in (selection * 2, [('snapshot','0')], selection + [('q','ю' * 513)]):
            with self.assertRaises(ValueError):
                self.service.results(cid, query)
        self.assertEqual(self.service.results(cid, []), dict(total=0, rows=[]))

    def test_duration_only_binds_to_an_unambiguous_name_or_an_open_question(self):
        # A domain parser receives literal text and two names, not an external stock answer.
        tools = [dict(item_id='one', model='дрель'), dict(item_id='two', model='перфоратор')]
        self.assertEqual(_literal('Дрель на три дня.', tools, 'two'), ('one', 3))
        self.assertEqual(_literal('На 12 суток.', tools, 'two'), ('two', 12))
        self.assertEqual(_literal('Пока не знаю.', tools, 'two'), ('two', None))
        self.assertEqual(_literal('Ещё не решил.', tools, 'two'), ('two', None))
        for text in ('Дрель или перфоратор на три дня.', 'Не на три дня.', 'Отменяю.',
                     'Пила на два дня.', 'Дрель на 0 дней.', 'Может быть, на три дня?'):
            self.assertEqual(_literal(text, tools, 'two'), (None, None))
        self.assertEqual(_literal('Пока не знаю.', tools, None), (None, None))
