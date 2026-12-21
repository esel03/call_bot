"""Cross-template publication, rollback and isolation against a real SQLite database."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from agrobot.api_campaigns import Editor, Conflict
from agrobot.publication import current_view
from agrobot.collection import begin
from datetime import datetime, timezone


class UniversalEditor(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'editor.db'
        self.editor = Editor(self.path)
        self.mid = self.editor.create_manager('Анна', 'blank')['id']
        self.c = self.editor.create_campaign(self.mid, 'Проверка', 'blank')
        self.cid = self.c['id']

    def publish(self, version):
        token = self.editor.preview(self.cid, version, 1)['token']
        return self.editor.publish(self.cid, token, 'pub-' + str(version))

    def test_blank_does_not_inherit_the_previous_industry(self):
        self.assertEqual(self.c['blocks']['schema']['fields'], [])
        self.assertEqual(self.c['blocks']['actions']['tools'], [])
        self.assertEqual(self.c['profile']['skills'], [])
        self.assertEqual(self.c['blocks']['funnel']['stages'], ['Новая'])
        self.assertTrue(self.c['blocks']['dialogue']['collect'])

    def test_unrelated_domain_can_publish_a_table(self):
        blocks = self.c['blocks']
        blocks['schema']['fields'] = [
            dict(key='trips', label='Маршруты', type='array<object>', fields=[
                dict(key='station', label='Остановка', type='string', ask_in_call=True),
                dict(key='duration', type='number', unit='мин', unit_aliases=['минут'],
                     confirmation='spoken', readback='До {station} {value} {unit}, верно?')])]
        blocks['funnel'] = dict(stages=['Открыт', 'Сверить'],
                                rules=[dict(rule_id='time', when=dict(field='trips.duration', op='any_null'),
                                            stage='Сверить')])
        self.editor.edit_campaign(self.cid, 1, 'Маршруты', blocks)
        self.publish(2)
        d = self.editor.preview_card(self.cid, {'trips':[dict(item_id='row', station='Вокзал')]})
        self.assertEqual(d['stage'], 'Сверить')
        with self.assertRaises(PermissionError):
            Editor(self.path, owner_id='unrelated').campaign(self.cid)

    def test_restore_copies_old_source_and_requires_a_new_publication(self):
        blocks = self.c['blocks']
        blocks['schema']['fields'] = [dict(key='hours', type='number', ask_in_call=True)]
        self.editor.edit_campaign(self.cid, 1, 'График', blocks)
        docs = [dict(id='text', format='md', commercial=False, content='Утро')]
        self.editor.save_knowledge(self.cid, 1, docs)
        self.publish(2)
        with self.editor.db() as db:
            pinned = current_view(db, 'local', self.cid)
        old = begin(pinned, datetime.now(timezone.utc))
        blocks['funnel']['stages'] = ['Вечер']
        self.editor.edit_campaign(self.cid, 2, 'График', blocks)
        self.editor.save_knowledge(self.cid, 2, [dict(docs[0], content='Вечер')])
        self.publish(3)
        with self.assertRaises(Conflict):
            self.editor.restore_draft(self.cid, 2, 3, 1)
        restored = self.editor.restore_draft(self.cid, 3, 3, 1)
        self.assertEqual(restored['blocks'], pinned['blocks'])
        self.assertEqual(self.editor.knowledge(self.cid)['documents'], docs)
        with self.editor.db() as db:
            self.assertEqual(current_view(db, 'local', self.cid)['blocks']['funnel']['stages'], ['Вечер'])
        self.assertEqual(self.publish(4)['published_version'], 3)
        self.assertEqual(old['config_version'], 1)
        self.assertEqual(old['stage'], 'Новая')

    def test_unknown_readback_reference_cannot_replace_the_live_version(self):
        self.publish(1)
        blocks = self.c['blocks']
        blocks['schema']['fields'] = [dict(key='n', type='number', ask_in_call=True,
                                              readback='{wrong} {value}, верно?')]
        with self.assertRaises(ValueError):
            self.editor.edit_campaign(self.cid, 1, 'Название', blocks)
        self.assertEqual(self.editor.campaign(self.cid)['published_version'], 1)

    def test_draft_only_migration_requires_the_right_schema(self):
        with self.assertRaises(ValueError):
            self.editor.restore_draft(self.cid, 1, 1, 'agro-migration')
        c = self.editor.create_campaign(self.mid, 'Исходная', 'rental')
        with self.assertRaises(ValueError):
            self.editor.restore_draft(c['id'], 1, 1, 'agro-migration')
