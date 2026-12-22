"""Этап 28: регрессии адреса и доказательств зарезервированной партии."""
import unittest

from agrobot.lot_fields import bind_lot, lot_snapshot
from test_facts27 import speech
from test_lot_integration28 import call, restore


def reserve(c, src, label='malt', origin=None):
    c.state, item = bind_lot(c.state, table_key='offers', source=src,
                             fragment_id=label, origin_fragment_id=origin)
    c.case.assertIsNotNone(item)
    return item


def price(c, item, src, value, label):
    link = c.play('price', f'{item}: {value} ₽/т, верно?', item, turn='U1')
    return c.event('price', value, '₽/т', src, item=item, fragment_id=label,
                   answer=speech('U2', 'Да', 8), **link)


class LotReview(unittest.TestCase):
    def test_fragment_field_evidence(self):
        for order in [('price', 'product', 'quality'), ('product', 'quality', 'price')]:
            with self.subTest(order=order):
                c = call(self, ())
                src = speech('U1', 'Ячмень пивоваренный 14000 ₽/т')
                item = reserve(c, src)
                restore(c)
                c.reject(c.event('quality', 'фуражный', None, dict(src, quote='фуражный'),
                                 item=item, fragment_id='malt'))
                quotes = dict(price='14000 ₽/т', product='Ячмень', quality='пивоваренный')
                for field in order:
                    part = dict(src, quote=quotes[field])
                    try:
                        if field == 'price':
                            event = price(c, item, part, 14000, 'malt')
                            c.reject(dict(event, value=14500))
                            c.confirmed(event)
                        else:
                            c.submit(c.event(field, quotes[field], None, part, item=item,
                                             fragment_id='malt'))
                    except ValueError as exc:
                        self.fail(f'Собственная цитата {field} отклонена: {exc}')
                    restore(c)
                row, = lot_snapshot(c.state)['offers']
                self.assertEqual(row['item_id'], item)
                for field, quote in quotes.items():
                    source = row[field]['source']
                    self.assertEqual(source['statement'] if field == 'price' else source,
                                     dict(src, quote=quote))
                    self.assertEqual(row[field]['value'], 14000 if field == 'price' else quote)

    def test_stale_unaddressed(self):
        for late in (True, False):
            with self.subTest(late=late):
                c = call(self, ())
                other = speech('U0', '12000 ₽/т', 2)
                reserve(c, other, 'feed')
                old = speech('U1', '14000 ₽/т')
                new = speech('U1', '14500 ₽/т', 5, 2)
                item = reserve(c, old)
                peer = c.event('price', 12000, '₽/т', other, 'candidate', item=None)
                c.submit(peer)

                def planned():
                    return {q['event_id'] for q in c.state['questions']
                            if q['item_id'] is None and q['status'] == 'planned'}

                self.assertEqual(planned(), {peer['event_id']})
                if not late:
                    early = c.event('price', 14000, '₽/т', old, 'candidate', item=None)
                    c.submit(early)
                    self.assertEqual(planned(), {peer['event_id'], early['event_id']})
                self.assertEqual(reserve(c, new, 'updated', 'malt'), item)
                if late:
                    c.reject(c.event('price', 14000, '₽/т', old, 'candidate', item=None))
                c.confirmed(price(c, item, new, 14500, 'updated'))
                restore(c)
                self.assertEqual(planned(), {peer['event_id']})

    def test_field_address_validation(self):
        for kind in ('confirmed', 'unknown'):
            with self.subTest(kind=kind):
                c = call(self, (), rates=True)
                known = kind == 'confirmed'
                src = speech('U1', 'Ячмень' if known else 'Не знаю')
                item = reserve(c, src)
                extra = {} if known else {'reason': 'not_provided'}
                event = c.event('prcie', src['quote'] if known else None, None, src, kind,
                                item=item, fragment_id='malt', **extra)
                c.reject(event)
                c.submit(dict(event, field='product' if known else 'price'))
                fact = c.result()['facts'][f'offers/{item}/' + ('product' if known else 'price')]
                self.assertEqual((fact['confirmation'], fact['value']), (kind, event['value']))
                c.confirmed(c.price(700, table_key='delivery_rates'))
