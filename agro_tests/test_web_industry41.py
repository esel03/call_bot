"""Этап 41 · AC-F-18, AC-F-19, VA-08. Смена предметной области на одной базе."""

from pathlib import Path
import tempfile
import unittest

from agrobot.api_campaigns import Editor


class Stage41IndustryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.editor = Editor(Path(folder.name) / 'industries.db')
        self.campaigns = []
        for template in ('agro', 'rental'):
            m = self.editor.create_manager(template, template)
            c = self.editor.create_campaign(m['id'], template, template)
            token = self.editor.preview(c['id'], 1, 1)['token']
            self.campaigns.append(self.editor.publish(c['id'], token, template))
        self.agro, self.rental = self.campaigns
        self.cid = self.rental['id']

    def test_profiles_and_delivery_are_distinct_in_the_same_tree(self):
        tree = self.editor.tree()
        self.assertEqual(len(tree['managers']), 2)
        self.assertNotEqual(self.agro['profile']['voice'], self.rental['profile']['voice'])
        self.assertNotEqual(self.agro['blocks']['dialogue']['script'], self.rental['blocks']['dialogue']['script'])
        for key in ('did', 'line_id', 'days', 'busy_minutes'):
            self.assertNotEqual(self.agro['blocks']['delivery'][key], self.rental['blocks']['delivery'][key])

    def test_new_industry_has_typed_nested_columns(self):
        self.assertIn('offers', self.agro['sample'])
        self.assertNotIn('offers', self.rental['sample'])
        fields = {f['key']: f for f in self.rental['published_fields']}
        self.assertEqual(fields['delivery_needed']['type'], 'boolean')
        self.assertEqual({f['key']: f['type'] for f in fields['items']['fields']},
                         {'model': 'string', 'days': 'number', 'pickup': 'datetime'})

    def test_missing_duration_after_two_clarifications_stays_unknown(self):
        card = {'delivery_needed': True, 'items': [dict(item_id='first', model='Пила')]}
        result = self.editor.preview_card(self.cid, card, failures=2)
        self.assertIsNone(result['card']['items'][0]['days'])
        self.assertEqual(result['next_action'], 'manager_review')
        self.assertEqual(result['stage'], 'Уточнить срок')
        self.assertTrue(result['urgent'])
        self.assertIsNone(result['plan'])

    def test_known_availability_and_complete_days_use_the_new_rule(self):
        card = dict(delivery_needed=False, available=True, items=[
            dict(item_id='one', model='Пила', days=3, pickup='2027-01-03T11:00:00+03:00')])
        result = self.editor.preview_card(self.cid, card)
        self.assertEqual((result['stage'], result['next_action']), ('Готово к выдаче', 'complete'))
        self.assertTrue(result['complete'])
        self.assertIs(result['card']['delivery_needed'], False)

    def test_catalogue_search_does_not_cross_industries(self):
        self.editor.save_knowledge(self.cid, 1, [dict(id='catalog', format='md', commercial=False,
                                                     content='## Техника\n\nТорцовочные пилы')])
        self.assertEqual(self.editor.search(self.cid, 'торцовочные')['rows'][0]['document_id'], 'catalog')
        self.assertFalse(self.editor.search(self.agro['id'], 'торцовочные')['rows'])
        self.assertEqual(self.editor.campaign(self.agro['id'])['knowledge_version'], 1)

    def test_new_publication_preserves_previous_industry(self):
        previous = self.editor.campaign(self.agro['id'])
        blocks = self.rental['blocks']
        blocks['funnel']['stages'].append('Возврат')
        blocks['dialogue']['goal'] = 'Назначить время возврата'
        self.editor.edit_campaign(self.cid, 1, 'Прокат', blocks)
        token = self.editor.preview(self.cid, 2, 1)['token']
        self.editor.publish(self.cid, token, 'return')
        self.assertEqual(self.editor.campaign(self.agro['id']), previous)
        self.assertNotIn('Возврат', previous['blocks']['funnel']['stages'])

    def test_schema_refuses_a_foreign_or_mistyped_card(self):
        with self.assertRaises(ValueError):
            self.editor.preview_card(self.cid, self.agro['sample'])
        with self.assertRaises(ValueError):
            self.editor.preview_card(self.cid, {'items': [dict(item_id='one', days=True)]})
