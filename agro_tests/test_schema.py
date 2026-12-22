"""R-024–031, M-12–14: валидация из AC-F-02, AC-F-14 и AC-MP-03."""

import unittest
from copy import deepcopy
from itertools import product


FLAGS = ('required_before_call', 'ask_in_call', 'required_for_completion')
ALL = dict.fromkeys(FLAGS, True)


def table(*fields, key='offers'):
    return {'key': key, 'type': 'array<object>', 'fields': list(fields)}


class SchemaTests(unittest.TestCase):
    def setUp(self):
        from agrobot.schema import validate_card, validate_schema
        self.validate = validate_schema
        self.check = validate_card

    def result(self, schema, card, before=(), ask=(), missing=()):
        original = deepcopy((schema, card))
        self.assertIsNone(self.validate(schema))
        out = self.check(schema, card)
        self.assertEqual((schema, card), original)
        self.assertEqual(set(out), {'card', 'before_call', 'ask', 'missing',
                                    'can_call', 'complete'})
        self.assertEqual(out['card'], card)
        self.assertIsNot(out['card'], card)
        for key, expected in [('before_call', before), ('ask', ask), ('missing', missing)]:
            self.assertIsInstance(out[key], list)
            self.assertCountEqual(out[key], expected)
        self.assertIs(out['can_call'], not before)
        self.assertIs(out['complete'], not missing)
        return out['card']

    def test_scalars_preserve_types_and_zones(self):
        schema = {'fields': [
            {'key': 'code', 'type': 'string', 'label': 'Код', **ALL},
            {'key': 'weight', 'type': 'number', 'unit': 'т', **ALL},
            {'key': 'vat', 'type': 'boolean', **ALL},
            {'key': 'grade', 'type': 'enum', 'options': ['A', 'B'], **ALL},
            {'key': 'date', 'type': 'datetime', **ALL},
        ]}
        for date, weight in [('2024-02-29T12:00:00Z', 0), ('2026-01-01T00:00:00+03:00', 1.25)]:
            card = dict(code='001', weight=weight, vat=False, grade='B', date=date)
            checked = self.result(schema, card)
            self.assertIs(checked['vat'], False)
            self.assertIs(type(checked['weight']), type(weight))

    def test_two_typed_positions_and_default_flags(self):
        schema = {'fields': [{'key': 'contact', 'type': 'string'}, table(
            {'key': 'x', 'type': 'number', 'required_for_completion': True},
            {'key': 'paid', 'type': 'boolean', **ALL},
            {'key': 'grade', 'type': 'enum', 'options': ['A', 'B']},
            {'key': 'date', 'type': 'datetime'})]}
        row = dict(item_id='A', x=0, paid=False, grade='A', date='2026-01-01T10:00:00Z')
        card = dict(contact=None, offers=[row, dict(row, item_id='B', x=None, date=None)])
        rows = self.result(schema, card, missing=['offers/B/x'])['offers']
        self.assertIs(rows[0]['paid'], False)
        self.assertIs(type(rows[0]['x']), int)

    def test_schema_errors_identify_field(self):
        price = {'key': 'price', 'type': 'number'}
        cases = [[price, dict(price)], [table(price, dict(price))],
                 [{'key': 'price', 'type': 'unknown'}],
                 [{'key': 'price', 'type': 'array<object>'}]]
        for options in ([], ['A', 'B', 'A'], 'AB'):
            cases.append([{'key': 'price', 'type': 'enum', 'options': options}])
        for flag in FLAGS:
            for bad in (1, 'false'):
                cases.append([{**price, flag: bad}])
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, 'price'):
                self.validate({'fields': fields})

    def test_invalid_scalars_at_both_levels(self):
        invalid = {
            'string': [0, False, []],
            'number': ['12', 'нет', True, False, float('nan'), float('inf'), -float('inf')],
            'boolean': [0, 1, 'false'],
            'enum': ['C', 1],
            'datetime': ['2026-03-01', '2026-03-01T10:00:00', '2025-02-29T12:00:00Z',
                         '2026-01-01T12:00:00+25:00', 123],
        }
        for kind, values in invalid.items():
            field = {'key': 'x', 'type': kind}
            if kind == 'enum':
                field['options'] = ['A', 'B']
            for value, nested in product(values, (True, False)):
                schema = {'fields': [table(field) if nested else field]}
                card = {'offers': [{'item_id': 'P', 'x': value}]} if nested else {'x': value}
                with self.subTest(kind=kind, value=value, nested=nested):
                    self.assertIsNone(self.validate(schema))
                    with self.assertRaises(ValueError):
                        self.check(schema, card)

    def test_independent_flags_for_scalar_and_second_row(self):
        for bits in product((False, True), repeat=3):
            with self.subTest(flags=bits):
                field = {'key': 'x', 'type': 'number', **dict(zip(FLAGS, bits))}
                schema = {'fields': [field, table(dict(field))]}
                rows = [dict(item_id='P1', x=0), dict(item_id='P2', x=None)]
                paths = ['x', 'offers/P2/x']
                self.result(schema, dict(x=None, offers=rows),
                            *(paths if enabled else [] for enabled in bits))
                self.result(schema, dict(x=0, offers=[]))

    def test_agro_block_depends_on_schema_not_campaign_name(self):
        for required, name in [(True, 'Новое название'), (False, 'Агро')]:
            schema = {'fields': [{'key': 'campaign', 'type': 'string'},
                                 {'key': 'enterprise', 'type': 'string',
                                  'required_before_call': required}]}
            for value in ('', ' \t\n ', None, 'Хозяйство'):
                with self.subTest(required=required, value=value):
                    out = self.check(schema, dict(campaign=name, enterprise=value))
                    blocked = required and value != 'Хозяйство'
                    self.assertEqual(out['before_call'], ['enterprise'] if blocked else [])
                    self.assertIs(out['can_call'], not blocked)
                    self.assertIs(out['complete'], True)

    def test_same_name_reorder_retry_and_independent_quote(self):
        price = {'key': 'price', 'type': 'number', 'unit': '₽/т'}
        schema = {'fields': [table({'key': 'crop', 'type': 'string'}, price,
                                   {'key': 'shipping', 'type': 'boolean', 'ask_in_call': True},
                                   {'key': 'vat', 'type': 'boolean', 'required_for_completion': True}),
                             table(dict(price), key='delivery_rates')]}
        first = dict(item_id='P1', crop='Ячмень', price=12000, shipping=False, vat=False)
        second = dict(item_id='P2', crop='Ячмень', price=14000, shipping=None, vat=None)
        card = dict(offers=[first, second], delivery_rates=[dict(item_id='P2', price=700)])
        for _ in range(2):
            checked = self.result(schema, card, ask=['offers/P2/shipping'], missing=['offers/P2/vat'])
            checked['offers'].reverse()
            checked['offers'][0]['price'] = 14500
            self.assertEqual(card['offers'][0]['item_id'], 'P1')
            self.assertEqual(second['price'], 14000)
        checked['offers'][0]['shipping'] = True
        retry = self.result(schema, checked, missing=['offers/P2/vat'])
        self.assertEqual(retry['offers'], [dict(second, price=14500, shipping=True), first])
        self.assertEqual(retry['delivery_rates'], [{'item_id': 'P2', 'price': 700}])
        self.result(schema, retry, missing=['offers/P2/vat'])

    def test_reject_bad_structure_unknown_keys_and_bad_ids_without_mutation(self):
        schema = {'fields': [table({'key': 'x', 'type': 'number'})]}
        good = dict(item_id='P1', x=1)
        bad_rows = [dict(x=2), dict(good, extra=2), dict(good, x=2)]
        bad_rows.extend(dict(item_id=value, x=2) for value in ('', '  ', 1, None))
        cards = [[], {'offers': [], 'extra': 0}, {'offers': good}, {'offers': 'P1'}]
        cards.extend({'offers': [good, row]} for row in [None, [], 'row', *bad_rows])
        for card in cards:
            with self.subTest(card=card):
                original = deepcopy((schema, card))
                with self.assertRaises(ValueError):
                    self.check(schema, card)
                self.assertEqual((schema, card), original)
