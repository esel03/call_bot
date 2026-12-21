"""Этап 37 · AC-F-01, AC-F-17, AC-MP-01. Проверки редактора и публикации на настоящем файле SQLite."""

from pathlib import Path
import tempfile
import unittest

from agrobot.api_campaigns import Conflict, Editor


class EditorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'editor.db'
        self.editor = Editor(self.path)
        self.mid = self.editor.create_manager('Прокат', 'rental')['id']
        self.c = self.editor.create_campaign(self.mid, 'Станки', 'rental')
        self.cid = self.c['id']

    def test_isolation_and_reopen(self):
        other = Editor(self.path, owner_id='another')
        self.assertEqual(other.tree()['managers'], [])
        with self.assertRaises(PermissionError):
            other.campaign(self.cid)
        with self.assertRaises(PermissionError):
            other.manager(self.mid)
        self.assertEqual(Editor(self.path).campaign(self.cid), self.c)
        self.assertEqual(self.editor.tree()['managers'][0]['campaigns'][0]['name'], 'Станки')

    def test_revision_invalidates_preview(self):
        token = self.editor.preview(self.cid, 1, 1)['token']
        self.c['blocks']['dialogue']['goal'] = 'Уточнить сроки'
        saved = self.editor.edit_campaign(self.cid, 1, 'Инструменты', self.c['blocks'])
        self.assertEqual(saved['version'], 2)
        with self.assertRaises(Conflict):
            self.editor.edit_campaign(self.cid, 1, 'Другое название', self.c['blocks'])
        with self.assertRaises(Conflict):
            self.editor.publish(self.cid, token, 'after-edit')
        self.assertEqual(self.editor.campaign(self.cid)['published_version'], 0)

    def test_published_rules_stay_separate_from_draft(self):
        token = self.editor.preview(self.cid, 1, 1)['token']
        self.editor.publish(self.cid, token, 'commit')
        repeat = self.editor.publish(self.cid, token, 'commit')
        self.assertEqual(repeat['published_version'], 1)
        self.assertIn('items.days', repeat['dependencies'])
        card = {'items': [{'item_id': 'a', 'model': 'Дрель', 'days': 2},
                          {'item_id': 'b', 'model': 'Пила'}], 'available': True, 'delivery_needed': False}
        self.c['blocks']['funnel']['rules'][1]['stage'] = 'Новая заявка'
        self.editor.edit_campaign(self.cid, 1, 'Станки', self.c['blocks'])
        result = self.editor.preview_card(self.cid, card)
        self.assertEqual(result['stage'], 'Уточнить срок')
        self.assertEqual(result['next_action'], 'manager_review')
        self.assertEqual(result['card']['items'][1]['days'], None)
        self.assertEqual(result['card']['items'][0]['days'], 2)
        self.assertIn('items/b/days', result['missing'])

    def test_manager_update_affects_all_published_campaigns(self):
        second = self.editor.create_campaign(self.mid, 'Другие инструменты', 'rental')['id']
        for cid in (self.cid, second):
            self.editor.publish(cid, self.editor.preview(cid, 1, 1)['token'], cid)
        profile = self.c['profile']
        profile['voice'] = 'Спокойный'
        self.editor.edit_manager(self.mid, 1, profile)
        preview = self.editor.preview(self.cid, 1, 2)
        self.assertEqual(set(preview['affected']), {self.cid, second})
        self.assertEqual(preview['effective'][second]['profile']['voice'], 'Спокойный')

    def test_knowledge_changes_and_commercial_scope(self):
        token = self.editor.preview(self.cid, 1, 1)['token']
        docs = [dict(id='rates', format='csv', commercial=True, content='Модель,Срок\nПила,сутки')]
        self.editor.save_knowledge(self.cid, 1, docs)
        self.assertEqual(self.editor.knowledge(self.cid), dict(version=2, documents=docs))
        self.assertFalse(self.editor.search(self.cid, 'пила')['rows'])
        self.assertFalse(self.editor.search(self.cid, 'пила', True, 'other')['rows'])
        found = self.editor.search(self.cid, 'пила', True, 'rates')['rows']
        self.assertEqual(found[0]['csv_fields']['Срок'], 'сутки')
        with self.assertRaises(Conflict):
            self.editor.publish(self.cid, token, 'before-knowledge')
        with self.assertRaises(Conflict):
            self.editor.save_knowledge(self.cid, 1, [])

    def test_removed_column_with_a_reference_never_replaces_valid_draft(self):
        blocks = self.c['blocks']
        fields = blocks['schema']['fields'][-1]['fields']
        fields[:] = [f for f in fields if f['key'] != 'days']
        with self.assertRaisesRegex(ValueError, 'items.days'):
            self.editor.edit_campaign(self.cid, 1, 'Станки', blocks)
        read = self.editor.campaign(self.cid)
        self.assertIn('days', read['sample']['items'][0])
        self.assertEqual(read['version'], 1)

    def test_explicit_field_mapping_is_required_and_restored_after_reopen(self):
        self.editor.publish(self.cid, self.editor.preview(self.cid, 1, 1)['token'], 'initial')
        blocks = self.c['blocks']
        blocks['schema']['fields'][0]['key'] = 'needs_shipping'
        self.editor.edit_campaign(self.cid, 1, 'Станки', blocks)
        reopened = Editor(self.path)
        self.assertEqual(reopened.campaign(self.cid)['published_fields'][0]['key'], 'delivery_needed')
        with self.assertRaisesRegex(ValueError, 'field_mapping'):
            reopened.preview(self.cid, 2, 1)
        approved = reopened.preview(self.cid, 2, 1, {'delivery_needed': 'needs_shipping'})
        updated = reopened.publish(self.cid, approved['token'], 'after-rename')
        self.assertEqual(updated['published_fields'][0]['key'], 'needs_shipping')

    def test_foreign_preview_token_and_unapproved_profile_rights_are_denied(self):
        second = self.editor.create_campaign(self.mid, 'Аппараты', 'rental')
        token = self.editor.preview(self.cid, 1, 1)['token']
        with self.assertRaises(Conflict):
            self.editor.publish(second['id'], token, 'wrong-target')
        profile = self.c['profile']
        profile['skills'].append('other')
        with self.assertRaisesRegex(ValueError, 'skills'):
            self.editor.edit_manager(self.mid, 1, profile)
        self.assertEqual(self.editor.manager(self.mid)['version'], 1)

    def test_manager_knowledge_is_versioned_shared_and_never_commercial(self):
        second = self.editor.create_campaign(self.mid, 'Аренда', 'rental')['id']
        profile = self.c['profile']
        profile['knowledge_base'] = 'График выдачи доступен на стойке регистрации.'
        self.editor.edit_manager(self.mid, 1, profile)
        first = self.editor.search(self.cid, 'график')['rows']
        self.assertEqual(len(first), 1)
        self.assertEqual((first[0]['scope'], first[0]['version']), ('manager', 2))
        self.assertEqual(self.editor.search(second, 'график')['rows'], first)
        self.assertEqual(self.editor.search(second, 'график', True, 'manager-profile')['rows'], [])
        profile['knowledge_base'] = ''
        self.editor.edit_manager(self.mid, 2, profile)
        self.assertFalse(self.editor.search(self.cid, 'график')['rows'])
