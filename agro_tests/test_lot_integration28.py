"""28.1–7: реальные адресные вопросы и восстановление JSON без внешнего канала."""
from copy import deepcopy
import json
import unittest

from agrobot.facts import restore_facts
from agrobot.readback import correction_body
from agrobot.schema import validate_schema
from test_facts27 import Call, speech
from test_funnel import slot
from test_schema import table


TYPES = dict(product='string', volume='number', price='number', vat='enum',
             quality='string', shipment='string')
VAT = ['включён', 'без НДС']


def call(case, items=('W', 'B'), rates=False):
    c = Call(case, items, rates)
    fields = [dict(key=k, type=v, ask_in_call=True) for k, v in TYPES.items()]
    next(f for f in fields if f['key'] == 'vat')['options'] = VAT.copy()
    c.schema['fields'][0] = table(*fields)
    for row in c.state['card']['offers']:
        row.update(product=None, quality=None)
    return c


def restore(c):
    saved = json.loads(json.dumps(c.state, allow_nan=False))
    c.case.assertEqual(saved, c.state)
    c.state = restore_facts(saved, questions=c.session)


def check(c, item, field, value, unit, turn, yes, second, **play):
    phrase = f'{item}: {value}' + (f' {unit}' if unit else '')
    link = c.play(field, phrase + ', верно?', item, turn=turn, **play)
    return c.event(field, value, unit, speech(turn, phrase, second), item=item,
                   answer=speech(yes, 'Да', second + 1), **link)


def scalar(c, item, field, value):
    src = speech(f'{item}-{field}', value, 2)
    c.submit(c.event(field, value, None, src, item=item))
    fact = c.result()['facts'][f'offers/{item}/{field}']
    c.case.assertEqual((fact['value'], fact['source'], fact['confirmation']), (value, src, 'confirmed'))


class BindingTests(unittest.TestCase):
    def setUp(self):
        try:
            from agrobot.lot_fields import agro_schema, bind_lot
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.lot_fields':
                raise
            self.fail('Нет agrobot.lot_fields: нужны agro_schema и bind_lot')
        self.bind = bind_lot
        self.schema = agro_schema()

    def reserve(self, c, fragment, source, origin=None):
        before = deepcopy(c.state)
        state, item = self.bind(c.state, table_key='offers', source=source,
                                fragment_id=fragment, origin_fragment_id=origin)
        self.assertEqual(c.state, before)
        self.assertEqual(state['facts'], before['facts'])
        c.state = state
        return item

    def test_schema_and_quality_questions(self):
        self.assertIsNone(validate_schema(self.schema))
        offers, = [f for f in self.schema['fields'] if f['key'] == 'offers']
        self.assertEqual(offers['type'], 'array<object>')
        fields = {f['key']: f for f in offers['fields']}
        self.assertEqual({k: fields[k]['type'] for k in TYPES}, TYPES)
        self.assertCountEqual(fields['vat']['options'], VAT)
        for items in ((), ('W', 'B')):
            with self.subTest(items=items):
                c = call(self, items)
                c.schema = self.schema
                out = c.result()
                self.assertEqual(out['card']['offers'], c.state['card']['offers'])
                self.assertCountEqual([q['item_id'] for q in out['questions'] if q['field'] == 'quality'
                                       and q['table_key'] == 'offers' and q['status'] == 'planned'], items)

    def test_bind_reorder_revision_and_ambiguity(self):
        for order in [('feed', 'malt'), ('malt', 'feed')]:
            with self.subTest(order=order):
                c = call(self, ())
                c.schema = self.schema
                src = speech('U1', 'Ячмень фуражный и ячмень пивоваренный')
                ids = {k: self.reserve(c, k, src) for k in order}
                self.assertTrue(all(isinstance(i, str) and i.strip() for i in ids.values()))
                self.assertNotEqual(ids['feed'], ids['malt'])
                self.assertEqual(c.state['facts'], {})
                restore(c)
                c.state['card']['offers'].reverse()
                before = deepcopy(c.state)
                for key in reversed(order):
                    self.assertEqual(self.reserve(c, key, src), ids[key])
                self.assertEqual(c.state, before)
                changed = speech('U1', 'Ячмень', 4, 2)
                self.assertIsNone(self.reserve(c, 'unclear', changed))
                self.assertEqual(c.state['card'], before['card'])
                self.assertEqual(self.reserve(c, 'new-malt', dict(changed, quote='Пивоваренный ячмень'),
                                              'malt'), ids['malt'])
                restore(c)
                for key in order:
                    self.assertEqual(self.reserve(c, key, src), ids[key])
                rows = c.result()['card']['offers']
                self.assertLessEqual(len(rows), 2)
                self.assertTrue(all(r['item_id'] in ids.values() for r in rows))

    def test_reserved_fragment_owns_first_write(self):
        c = call(self, ())
        c.schema = self.schema
        src = speech('U1', '14000 ₽/т')
        first = self.reserve(c, 'feed', speech('U1', '12000 ₽/т'))
        second = self.reserve(c, 'malt', src)
        self.assertNotEqual(first, second)
        restore(c)
        for item in (first, second):
            if not any(r['item_id'] == item for r in c.state['card']['offers']):
                c.state['card']['offers'].append(dict(item_id=item, **dict.fromkeys(TYPES)))
        for item in (first, second):
            link = c.play('price', f'{item}: 14000 ₽/т?', item, turn='U1')
            event = c.event('price', 14000, '₽/т', src, item=item, fragment_id='malt',
                            answer=speech('U2', 'Да', 7), **link)
            if item == first:
                c.reject(event)
            else:
                c.confirmed(event)
        restore(c)
        self.assertEqual(set(c.result()['facts']), {f'offers/{second}/price'})


class LotEvents(unittest.TestCase):
    def correct(self, c, event):
        before = c.result()
        item = event['item_id']
        path = f'offers/{item}/price'
        expected = deepcopy(before['card'])
        next(r for r in expected['offers'] if r['item_id'] == item)['price'] = event['value']
        new = c.confirmed(event)
        old, = new['history']
        original = deepcopy(before['facts'][path])
        self.assertEqual(original.pop('history'), [])
        self.assertEqual(old, original)
        restore(c)
        saved = deepcopy(c.state)
        c.submit(event)
        self.assertEqual(c.state, saved)
        out = c.result()
        self.assertEqual(out['card'], expected)
        self.assertEqual(out['facts'], {**before['facts'], path: new})

    def test_e17_complete_rows_and_correction(self):
        c = call(self)
        expected = []
        for i, (item, product, amount, price, tax, shipping) in enumerate([
                ('W', 'пшеница', 40, 15000, 'включён', 'самовывоз'),
                ('B', 'ячмень', 12, 12500, 'без НДС', 'доставка')]):
            for field, value in [('product', product), ('quality', 'фуражная'), ('shipment', shipping)]:
                scalar(c, item, field, value)
            for n, (field, value, unit) in enumerate([('volume', amount, 'т'), ('price', price, '₽/т'),
                                                       ('vat', tax, None)]):
                turn = f'U{1 + 3*i + n}'
                c.confirmed(check(c, item, field, value, unit, turn, turn+'a', 5 + 15*i + 4*n))
            expected.append(dict(item_id=item, product=product, volume=amount, price=price,
                                 vat=tax, quality='фуражная', shipment=shipping))
        restore(c)
        self.assertEqual(c.result()['card']['offers'], expected)
        self.correct(c, c.price(13000, 'B', turn='U7', yes='U8'))

    def test_no_inferred_base_or_tax(self):
        for unit in (None, '₽', '/кг'):
            with self.subTest(unit=unit):
                c = call(self)
                volume = c.confirmed(check(c, 'B', 'volume', 12, 'т', 'U1', 'U2', 4))
                c.reject(check(c, 'B', 'price', 13, unit, 'U3', 'U4', 9))
                for field, reason in [('price', 'unknown_unit'), ('vat', 'not_asked')]:
                    c.submit(c.event(field, None, None, speech('X'+field, 'Не знаю', 12), 'unknown',
                                     item='B', reason=reason))
                    fact = c.result()['facts']['offers/B/'+field]
                    self.assertEqual((fact['value'], fact['unit'], fact['reason'], fact['confirmation']),
                                     (None, None, reason, 'unknown'))
                    self.assertIsNone(c.result()['card']['offers'][1][field])
                c.confirmed(check(c, 'B', 'price', 13, '₽/кг', 'U5', 'U6', 20))
                c.confirmed(check(c, 'B', 'vat', 'без НДС', None, 'U7', 'U8', 25))
                self.assertEqual(c.result()['facts']['offers/B/volume'], volume)

    def test_e18_ambiguous_then_addressed(self):
        for items in [('P1', 'P2'), ('P2', 'P1')]:
            with self.subTest(items=items):
                c = call(self, items, rates=True)
                events = {}
                for item in items:
                    scalar(c, item, 'product', 'ячмень')
                    scalar(c, item, 'quality', 'фуражный' if item == 'P1' else 'пивоваренный')
                    events[item] = check(c, item, 'price', 12000 if item == 'P1' else 14000,
                                         '₽/т', 'U1', 'U2', 4)
                    c.confirmed(events[item])
                c.confirmed(c.price(700, table_key='delivery_rates', turn='U3', yes='U3a', second=12))
                before = c.result()
                # Прежняя сверка по названию не различает две строки. Не подменять
                # её самостоятельной, уже подтверждённой поправкой по ID.
                stale = c.price(turn='X', yes='Xa', second=30, text='Ячмень, 14500 ₽/т, верно?')
                stale['source'] = speech('X', 'Ячмень 14500 ₽/т', 30)
                candidate = c.event('price', 14500, '₽/т', stale['source'], 'candidate', item=None)
                c.submit(candidate)
                c.reject(dict(stale, base_version=c.state['version']))
                for key in ('card', 'facts'):
                    self.assertEqual(c.result()[key], before[key])
                pending, = [q for q in c.result()['questions'] if q['field'] == 'price'
                            and q['item_id'] is None and q['status'] == 'planned']
                self.assertEqual((pending['kind'], pending['table_key']), ('clarification', 'offers'))
                c.state['card']['offers'].reverse()
                event = c.price()
                c.reject(dict(event, answer=speech('U6', 'Оформляйте заявку', 50)))
                self.correct(c, event)
                saved = deepcopy(c.state)
                c.reject(dict(events['P2'], event_id='late', base_version=saved['version']))
                for item in reversed(items):
                    c.submit(events[item])
                self.assertEqual(c.state, saved)
                resolved, = [q for q in c.result()['questions'] if q['question_id'] == pending['question_id']]
                self.assertEqual((resolved['status'], resolved['resolved_item_id'], resolved['resolved_by']),
                                 ('resolved', 'P2', event['event_id']))

    def test_spoken_address(self):
        c = call(self, ('P1', 'P2'), rates=True)
        for row in c.state['card']['offers']:
            row['product'] = 'ячмень'
        for label, valid in [('Ячмень, ', False), ('P1: ', False), ('P2: ', True)]:
            with self.subTest(label=label):
                result = correction_body('price', 'P2', label+'14000 ₽/т?', label+'14500 ₽/т?',
                                         '14500 ₽/т', card=c.state['card'], table='offers')
                self.assertEqual(result, '14500 ₽/т' if valid else None)

    def test_interruption_scope_and_retry(self):
        for field, value, unit in [('price', 13000, '₽/т'), ('volume', 12, 'т'), ('vat', 'без НДС', None)]:
            for cause in ('candidate', 'reference', 'playback_aborted', 'delivery_unknown',
                          'item_id', 'campaign_id', 'contact_id', 'base_version', 'answer'):
                with self.subTest(field=field, cause=cause):
                    c = call(self)
                    old = {'price': 12500, 'volume': 10, 'vat': 'включён'}[field]
                    fact = c.confirmed(check(c, 'B', field, old, unit, 'U1', 'U2', 4))
                    if cause in ('candidate', 'reference'):
                        src = dict(tool_call_id='KB1') if cause == 'reference' else speech('U3', str(value), 10)
                        c.submit(c.event(field, value, unit, src, cause, item='B'))
                    else:
                        end = cause if cause in ('playback_aborted', 'delivery_unknown') else 'playback_done'
                        e = check(c, 'B', field, value, unit, 'U3', 'U4', 10, end=end)
                        if end == 'playback_done':
                            e[cause] = {'item_id': 'W', 'base_version': 0,
                                        'answer': speech('U4', 'Оформляйте заявку', 12)}.get(cause, 'other')
                        c.reject(e)
                    self.assertEqual(c.result()['facts']['offers/B/'+field], fact)
                    self.assertEqual(c.result()['card']['offers'][1][field], old)
                    new = c.confirmed(check(c, 'B', field, value, unit, 'U7', 'U8', 42))
                    self.assertEqual(new['clarifications'], 0)
                    prior, = new['history']
                    self.assertEqual((prior['value'], prior['source']), (old, fact['source']))

    def test_threshold_with_slot(self):
        for aborted_first in (True, False):
            with self.subTest(aborted_first=aborted_first):
                c = call(self)
                count = 0
                for aborted in (aborted_first, not aborted_first, False):
                    end = 'playback_aborted' if aborted else 'playback_done'
                    link = c.play('vat', 'B: уточните НДС?', 'B', end=end)
                    source = link if aborted else speech(f'V{c.n}', 'Не знаю', 10+c.n)
                    event = c.event('vat', None, None, source, 'unknown', item='B',
                                    reason=end if aborted else 'unknown_answer', **link)
                    c.submit(event)
                    count += int(not aborted)
                    restore(c)
                    c.submit(event)
                    out = c.result(slot=slot())
                    self.assertEqual(out['facts']['offers/B/vat']['clarifications'], count)
                    self.assertIsNone(out['card']['offers'][1]['vat'])
                    expected = (('manager_review', 'mandatory_review', None) if count == 2 else
                                ('callback_evening', 'agreed_slot', dict(next_action='callback_evening',
                                                                        callback_at=slot()['callback_at'])))
                    self.assertEqual((out['next_action'], out['reason'], out['plan']), expected)
