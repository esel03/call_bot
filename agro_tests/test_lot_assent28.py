"""R-031, AC-F-14: общее U2 подтверждает разные фрагменты U1."""
import unittest
from copy import deepcopy

from agrobot.lot_fields import bind_lot
from test_facts27 import speech
import test_lot_integration28 as lots


class LotAssent(unittest.TestCase):
    def test_fragment_time(self):
        for order in (('feed', 'malt'), ('malt', 'feed')):
            for mode in ('same_time', 'other_turn', 'other_answer_time', 'split_time'):
                with self.subTest(order=order, mode=mode):
                    c = lots.call(self, (), rates=True)
                    sources = {
                        'feed': speech('U1', '12000 ₽/т', 4),
                        'malt': speech('X' if mode == 'other_turn' else 'U1',
                                       '14000 ₽/т',
                                       4 if mode == 'same_time' else 5),
                    }
                    items = {}
                    for label, src in sources.items():
                        c.state, items[label] = bind_lot(c.state, table_key='offers',
                                                         source=src, fragment_id=label)
                    self.assertNotIn(None, items.values())
                    self.assertNotEqual(items['feed'], items['malt'])
                    p2 = items['malt']
                    c.state['card']['delivery_rates'][0]['item_id'] = p2
                    events = []
                    for index, label in enumerate(order):
                        item = items[label]
                        src = sources[label]
                        price = 12000 if label == 'feed' else 14000
                        link = c.play('price', f'{item}: {price} ₽/т, верно?', item,
                                      turn=src['turn_id'])
                        second = 9 if index and mode == 'other_answer_time' else 8
                        event = c.event('price', price, '₽/т', src, item=item,
                                        fragment_id=label, answer=speech('U2', 'Да', second), **link)
                        if index and mode.startswith('other_'):
                            c.reject(event)
                            event = dict(event, answer=speech('U2b', 'Да', 10))
                        try:
                            c.confirmed(event)
                        except ValueError as exc:
                            self.fail(f'{item}: ожидалась цена {price} по {src} + {event["answer"]}: {exc}')
                        events.append(event)
                        c.state['card']['offers'].reverse()
                        lots.restore(c)

                    c.confirmed(c.price(700, item=p2, table_key='delivery_rates',
                                        turn='U3', yes='U3a', second=12))
                    lots.LotEvents.correct(self, c, c.price(item=p2))
                    saved = deepcopy(c.state)
                    for event in reversed(events):
                        c.submit(event)
                    self.assertEqual(c.state, saved)
