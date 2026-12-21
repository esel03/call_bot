"""28.2–6. Чистый снимок: локальные ID, типы и неизменность доказательств."""
from copy import deepcopy
import unittest


FIELDS = ('product', 'volume', 'price', 'vat', 'quality', 'shipment')
BAD = (None, '', '  ', True, 1, [])


def known(value, source='TR18:U1+U2', **units):
    return dict(value=value, status='confirmed', source=source, **units)


def price(value=14500, source='TR18:U4+U5'):
    return known(value, source, currency='₽', unit='т')


def unknown(**units):
    return dict(value=None, status='unknown', source=None, reason='не уточнили', **units)


def snapshot():
    def lot(item, amount, grade):
        fields = [known('ячмень'), known(12, unit='т'), price(amount, 'TR18:U1+U2'),
                  known('без НДС'), known(grade), known('доставка')]
        return dict(item_id=item, **{k: dict(v, history=[]) for k, v in zip(FIELDS, fields)})
    return dict(offers=[lot('P1', 12000, 'фуражный'), lot('P2', 14000, 'пивоваренный')],
                delivery_rates=[dict(item_id='P2', price=dict(price(700, 'TR18:U3'), history=[]))])


class LotFieldsTests(unittest.TestCase):
    def setUp(self):
        try:
            from agrobot.lot_fields import validate_lots, correct_lot_field
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.lot_fields':
                raise
            self.fail('Нет agrobot.lot_fields: нужны validate_lots и correct_lot_field')
        self.validate = validate_lots
        self.correct = correct_lot_field

    def reject(self, tables, replacement, **changes):
        args = dict(table_key='offers', item_id='P2', field='price', replacement=replacement)
        args.update(changes)
        before = deepcopy((tables, args))
        with self.assertRaises(ValueError):
            self.correct(tables, **args)
        self.assertEqual((tables, args), before)

    def invalid(self, tables):
        before = deepcopy(tables)
        with self.assertRaises(ValueError):
            self.validate(tables)
        self.assertEqual(tables, before)
        self.reject(tables, price())

    def change(self, tables, field, replacement):
        before = deepcopy((tables, replacement))
        self.assertIsNone(self.validate(tables))
        expected = deepcopy(tables)
        row, = [r for r in expected['offers'] if r['item_id'] == 'P2']
        old = row[field]
        history = old.pop('history')
        if old != replacement:
            history.append(old)
        row[field] = dict(deepcopy(replacement), history=history)
        result = self.correct(tables, table_key='offers', item_id='P2', field=field,
                              replacement=replacement)
        self.assertIsNone(self.validate(result))
        self.assertEqual((tables, replacement), before)
        self.assertEqual(result, expected)
        return result

    def test_tables_and_addresses(self):
        self.assertIsNone(self.validate({'offers': []}))
        for bad in (None, [], {'': []}, {'offers': ()}, {'offers': [None]}):
            with self.subTest(bad=bad):
                self.invalid(bad)
        for key in ('item_id', *FIELDS):
            with self.subTest(missing=key):
                tables = snapshot()
                del tables['offers'][0][key]
                self.invalid(tables)
        for value in (*BAD, 'P2'):
            with self.subTest(duplicate_or_invalid=value):
                tables = snapshot()
                tables['offers'][0]['item_id'] = value
                self.invalid(tables)
        for key, values in [('table_key', ('Offers', 'offers ', 'missing')),
                            ('item_id', ('ячмень', '1', 'p2', ' P2')),
                            ('field', ('item_id', 'Price', 'price ', 'cost'))]:
            for value in (*values, *BAD):
                with self.subTest(key=key, value=value):
                    self.reject(snapshot(), price(), **{key: value})
        self.change(snapshot(), 'price', price())

    def test_field_validation(self):
        cases = [('price', x) for x in (None, [], {}, dict(price(), history=[]),
                 dict(price(), status='candidate'), dict(unknown(), value=0),
                 dict(unknown(), source='U1'), known('ячмень'))]
        for bad in (None, {}, [None], [dict(price(), history=[])]):
            with self.subTest(history=bad):
                tables = snapshot()
                tables['offers'][0]['price']['history'] = bad
                self.invalid(tables)
        for field in FIELDS:
            good = snapshot()['offers'][0][field]
            good.pop('history')
            for state in (good, unknown()):
                cases.extend((field, {k: v for k, v in state.items() if k != key}) for key in state)
            for bad in BAD:
                cases.extend([(field, dict(good, source=bad)), (field, dict(unknown(), reason=bad))])
                for key in ('unit', 'currency'):
                    if key in good:
                        cases.extend([(field, dict(good, **{key: bad})), (field, unknown(**{key: bad}))])
            values = BAD
            if field in ('volume', 'price'):
                values = (True, False, '40', [], None, float('nan'), float('inf'), -float('inf'))
            if field == 'vat':
                values += ('включен', 'неизвестно', '20%')
            cases.extend((field, dict(good, value=v)) for v in values)
        for field, state in cases:
            for place in ('current', 'history', 'replacement'):
                with self.subTest(field=field, state=state, place=place):
                    tables = snapshot()
                    row = tables['offers'][0]
                    if place == 'replacement':
                        self.reject(tables, deepcopy(state), field=field)
                        continue
                    if place == 'history':
                        row[field]['history'].append(deepcopy(state))
                    else:
                        if isinstance(state, dict) and 'history' in state:
                            continue  # history разрешена именно в текущем поле
                        row[field] = dict(state, history=[]) if isinstance(state, dict) else deepcopy(state)
                    self.invalid(tables)

    def test_units_unknown_and_recovery(self):
        for field in FIELDS:
            with self.subTest(field=field):
                tables = snapshot()
                original = deepcopy(tables['offers'][1][field])
                original.pop('history')
                for state in [unknown(), original]:
                    tables = self.change(tables, field, state)
        for field, states in [('price', [price(0), unknown(currency='₽'), unknown(unit='т'),
                                         unknown(currency='₽', unit='кг'), dict(price(0.25), unit='кг')]),
                              ('volume', [known(0, unit='т'), unknown(unit='кг'), known(0.25, unit='кг')]),
                              ('vat', [known('включён'), unknown(), known('без НДС')])]:
            with self.subTest(field=field):
                tables = snapshot()
                for state in states:
                    tables = self.change(tables, field, state)

    def test_exact_address_replay_and_copy(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                tables = snapshot()
                if reverse:
                    tables['offers'].reverse()
                edits = [('quality', known('продовольственный')), ('shipment', known('самовывоз'))]
                for field, state in (edits[::-1] if reverse else edits):
                    tables = self.change(tables, field, state)
                evidence = dict(statement=dict(turn_id='U4', revision=1, time_ms=42000,
                                               quote='P2: 14500 ₽/т'),
                                answer=dict(turn_id='U5', revision=1, time_ms=45000, quote='Да'))
                replacement = price(source=evidence)
                first = self.change(tables, 'price', replacement)
                replay = self.change(first, 'price', replacement)
                newer = self.change(replay, 'price', price(14500, 'TR18:U7+U8'))
                before = deepcopy((tables, first, replay, replacement))
                history = next(r for r in newer['offers'] if r['item_id'] == 'P2')['price']['history']
                self.assertEqual(history, [price(14000, 'TR18:U1+U2'), replacement])
                history[-1]['source']['answer']['quote'] = 'Нет'
                newer['delivery_rates'][0]['price']['value'] = 1
                self.assertEqual((tables, first, replay, replacement), before)
