"""Structural properties of the actual decoder menu; inference is measured on the GPU."""

import unittest
from agrobot.understanding import Target, choice_form, request_for


class SelectionScope(unittest.TestCase):
    def setUp(self):
        self.items = {
            'amount': Target('Объём', {'field': {'объём': 'amount'}}),
            'date': Target('Срок', {'field': {'дату': 'date'}}),
        }

    def choices(self, text):
        data, schema = choice_form(request_for(text, '', self.items))
        self.assertIn('0', schema['properties']['selection']['enum'])
        return {tuple(item['target'] for item in group) for group in data['candidates'].values()}

    def test_explicit_veto_excludes_only_its_own_clause(self):
        self.assertEqual(self.choices('Сообщите объём, дату не сообщайте.'), {('amount',)})
        self.assertEqual(self.choices('Не уточняйте объём, скажите дату.'), {('date',)})

    def test_incomplete_quote_is_not_a_license_to_guess(self):
        targets = {'booking': Target('Срок брони', {
            'what': {'Лампа': 'A'}, 'days': {'пять': 5, 'девять': 9}}, 'propose')}
        data, schema = choice_form(request_for('Лампа на пять или девять дней.', '', targets))
        self.assertEqual(schema['properties']['selection']['enum'], ['0'])
        self.assertNotIn('A', data['targets'])

    def test_positive_list_preserves_joint_and_individual_choices(self):
        self.assertEqual(self.choices('Уточните объём, скажите дату.'),
                         {('amount',), ('date',), ('amount', 'date')})

    def test_competing_values_do_not_erase_a_distinct_correction(self):
        targets = {'period': Target('Срок', {'value': {'четыре': 4, 'семь': 7}})}
        data, schema = choice_form(request_for('Не четыре, а семь рабочих дней.', '', targets))
        self.assertEqual({group[0]['quote'] for group in data['candidates'].values()}, {'четыре', 'семь'})
        self.assertEqual(len(schema['properties']['selection']['enum']), 3)
