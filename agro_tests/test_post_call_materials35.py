"""M-35. Typed Post-Call fields and the database boundary, without creating attempts."""

from copy import deepcopy
import unittest

from agrobot.evidence import install
from agrobot.post_call_materials import bind_post_call, current_result, project_fields
from agrobot.storage import connect


class PostCallMaterials(unittest.TestCase):
    def test_false_zero_and_missing_have_distinct_meanings(self):
        schema = dict(fields=[dict(key='available', type='boolean'), dict(key='days', type='number'),
                              dict(key='description', type='string', required_for_completion=True)])
        record = dict(available=False, days=0)
        fields = project_fields(schema, record, {})['fields']
        self.assertIs(fields['available']['value'], False)
        self.assertIs(type(fields['days']['value']), int)
        self.assertEqual(fields['days']['value'], 0)
        self.assertEqual(fields['description'], dict(status='missing', value=None, unit=None, source=None))
        self.assertNotIn('description', record)

    def test_sibling_tables_share_an_item_name_without_combining_values(self):
        column = dict(key='amount', type='number')
        schema = dict(fields=[dict(key=k, type='array<object>', fields=[column])
                              for k in ('orders', 'tariffs', 'additional')])
        record = dict(orders=[dict(item_id='B', amount=8)], tariffs=[dict(item_id='B', amount=5)])
        facts = {'orders/B/amount': dict(value=8, confirmation='previous', unit='шт.'),
                 'tariffs/B/amount': dict(value=5, confirmation='previous', unit='руб.')}
        before = deepcopy((record, facts))
        tables = project_fields(schema, record, facts)['tables']
        self.assertEqual(tables['additional'], [])
        self.assertEqual(tables['orders'][0]['fields']['amount']['unit'], 'шт.')
        self.assertEqual(tables['tariffs'][0]['fields']['amount']['unit'], 'руб.')
        self.assertEqual([tables[k][0]['fields']['amount']['value'] for k in ('orders', 'tariffs')], [8, 5])
        self.assertEqual(before, (record, facts))

    def test_an_edit_or_empty_address_does_not_confirm_a_field(self):
        schema = dict(fields=[dict(key='price', type='number', unit='руб.')])
        for source in (None, '', [], {}, 'вручную', {'source_id': 'вручную'}, {'quote': '100'}):
            fact = dict(value=100, confirmation='confirmed', unit='руб.', source=source)
            cell = project_fields(schema, dict(price=100), dict(price=fact))['fields']['price']
            self.assertEqual(cell, dict(value=100, unit='руб.', status='unverified', source=None))

    def test_an_old_fact_cannot_supply_a_new_unit_or_a_value_of_another_type(self):
        schema = dict(fields=[dict(key='mass', type='number', unit='кг'), dict(key='stock', type='boolean')])
        facts = dict(mass=dict(value=1, confirmation='previous', unit='т'),
                     stock=dict(value=0, confirmation='previous', version=9))
        fields = project_fields(schema, dict(mass=1, stock=False), facts)['fields']
        self.assertEqual(fields['mass']['status'], 'unverified')
        self.assertEqual(fields['mass']['unit'], 'кг')
        self.assertIs(fields['stock']['value'], False)
        self.assertNotIn('version', fields['stock'])
        with self.assertRaises(ValueError):
            project_fields(schema, dict(mass=True), facts)

    def test_withdrawal_and_unanswered_question_keep_their_own_reasons(self):
        schema = dict(fields=[dict(key=k, type='string') for k in ('grade', 'shipment')])
        facts = dict(grade=dict(value=None, confirmation='withdrawn', reason='исправлено'),
                     shipment=dict(value=None, confirmation='unknown', reason='нет ответа', clarifications=2))
        fields = project_fields(schema, dict(grade=None, shipment=None), facts)['fields']
        self.assertEqual(fields['grade']['status'], 'withdrawn')
        self.assertEqual(fields['grade']['reason'], 'исправлено')
        self.assertEqual(fields['shipment']['status'], 'unknown')
        self.assertEqual(fields['shipment']['clarifications'], 2)
        self.assertIsNone(fields['shipment']['source'])

    def test_no_result_outside_a_finalizer_or_without_an_authorized_attempt(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        install(db)
        actor = dict(owner_id='owner', campaign_id='rent')
        with self.assertRaisesRegex(ValueError, 'транзакции'):
            bind_post_call(db, actor, {}, {}, {})
        db.execute('BEGIN IMMEDIATE')
        with self.assertRaises(PermissionError):
            bind_post_call(db, actor, {}, {}, {})
        with self.assertRaises(PermissionError):
            current_result(db, actor, 'absent')
        self.assertTrue(db.in_transaction)
        self.assertEqual(db.execute('SELECT count(*) FROM evidence_results').fetchone()[0], 0)
        self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)
        db.rollback()
