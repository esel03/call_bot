"""28.1, 28.5, 28.7: общая реплика и потерянный адрес партии."""
from copy import deepcopy
import unittest

from agrobot.lot_fields import agro_schema
from test_facts27 import speech
from test_lot_integration28 import call, restore
from test_lot_review28 import reserve
from test_schema import table


class LotGuards(unittest.TestCase):
    def unchanged(self, c, event):
        before = deepcopy(c.state)
        result = c.result()
        for attempt in range(2):
            if attempt:
                restore(c)
            try:
                c.submit(event)
            except ValueError:
                pass
            with self.subTest(replay=bool(attempt)):
                changed = sorted(k for k in before.keys() | c.state.keys()
                                 if k not in before or k not in c.state or before[k] != c.state[k])
                self.assertFalse(changed, f"Изменены {changed}: версия {before['version']} → "
                                 f"{c.state['version']}, факты {list(c.state['facts'])}, "
                                 f"кандидаты {c.state.get('candidates')}")
                self.assertEqual(c.result(), result)
        # Независимый контроль на исходном снимке, даже если отказ нарушен.
        if c.state != before:
            c.state = before

    def test_shared_turn_quote_ambiguity(self):
        qualities = {'feed': 'фуражный', 'malt': 'пивоваренный'}
        src = speech('U1', 'Ячмень фуражный и ячмень пивоваренный')
        for order in [('feed', 'malt'), ('malt', 'feed')]:
            for target, other in (order, order[::-1]):
                with self.subTest(order=order, target=target):
                    c = call(self, ())
                    ids = {key: reserve(c, src, key) for key in order}
                    self.assertNotEqual(ids[target], ids[other])
                    c.state['card']['offers'].reverse()
                    restore(c)
                    wrong = qualities[other]
                    self.unchanged(c, c.event('quality', wrong, None, dict(src, quote=wrong),
                                              item=ids[target], fragment_id=target))
                    for second, key in enumerate(order, 7):
                        mention = speech('U1', 'Ячмень ' + qualities[key], second, 2)
                        self.assertEqual(reserve(c, mention, key, key), ids[key])
                    for second, key in enumerate(order, 7):
                        product = speech('U1', 'Ячмень', second, 2)
                        c.submit(c.event('product', 'Ячмень', None, product,
                                         item=ids[key], fragment_id=key))
                        part = speech('U1', qualities[key], second, 2)
                        c.submit(c.event('quality', qualities[key], None, part,
                                         item=ids[key], fragment_id=key))
                        fact = c.result()['facts'][f'offers/{ids[key]}/quality']
                        self.assertEqual((fact['value'], fact['source'], fact['history']),
                                         (qualities[key], part, []))
                    restore(c)
                    self.assertEqual({row['item_id']: row['product'] for row in c.result()['card']['offers']},
                                     {item: 'Ячмень' for item in ids.values()})

    def test_scalar_schema_bypass(self):
        for kind in ('confirmed', 'candidate', 'unknown'):
            for field in ('quality', 'delivery_rates'):
                with self.subTest(kind=kind, field=field):
                    c = call(self, ())
                    c.schema = agro_schema()
                    if field == 'delivery_rates':
                        # Объявленная, но ещё не заполненная таблица — не скаляр.
                        c.schema['fields'].append(table(dict(key='price', type='number'), key=field))
                    c.state['schema'] = deepcopy(c.schema)
                    unknown = kind == 'unknown'
                    src = speech('U1', 'Не знаю' if unknown else 'фуражный')
                    item = reserve(c, src, 'feed')
                    extra = {'reason': 'not_provided'} if unknown else {}
                    event = c.event(field, None if unknown else src['quote'], None, src, kind,
                                    item=None, table_key=None, **extra)
                    self.unchanged(c, event)
                    valid = dict(event, field='quality', table_key='offers', item_id=item,
                                 fragment_id='feed')
                    c.submit(valid)
                    path = f'offers/{item}/quality'
                    out = c.result()
                    if kind == 'candidate':
                        self.assertNotIn(path, out['facts'])
                        candidate = c.state['candidates'][c.state['attempt_id']][path]
                        self.assertEqual(candidate['event_id'], valid['event_id'])
                    else:
                        fact = out['facts'][path]
                        self.assertEqual((fact['confirmation'], fact['value'], fact['source'],
                                          fact['reason']), (kind, valid['value'], src, extra.get('reason')))

        with self.subTest(control='company and delivery_rates'):
            c = call(self, (), rates=True)
            c.schema['fields'].append(dict(key='company', type='string'))
            c.state['schema'] = deepcopy(c.schema)
            c.submit(c.event('company', 'Юг', None, speech('U1', 'Юг'), item=None, table_key=None))
            c.confirmed(c.price(700, table_key='delivery_rates'))
            self.assertEqual(c.result()['card']['company'], 'Юг')
