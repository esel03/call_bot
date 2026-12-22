"""27.7 · V-12 / AC-F-14: адресная сверка не объединяет разные фрагменты U3."""
import unittest
from copy import deepcopy

from test_fact_evidence27 import lots
from test_fact_transitions27 import pending
from test_facts27 import speech


class FactFragments(unittest.TestCase):
    def test_address_distinct_fragment_before_delivery(self):
        for case, before_delivery in (('same', True), ('same', False), ('next_turn', True),
                                      ('distinct', False), ('distinct', True)):
            with self.subTest(case=case, before_delivery=before_delivery):
                c = lots(self)
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                expected = deepcopy(c.state['card'])
                observed = (speech('U3', 'Ещё партия по 14500 ₽/т', 33, 2)
                            if case == 'distinct' else speech('U3', '14500 ₽/т', 32, 2))
                candidate = c.event('price', 14500, '₽/т', observed, 'candidate', item=None)
                if before_delivery:
                    c.submit(candidate)
                confirmation = (c.price(turn='U4', second=42) if case == 'next_turn' else
                                dict(c.price(turn='U3', second=32), source=speech('U3', '14500 ₽/т', 32, 2)))
                if not before_delivery:
                    c.submit(candidate)
                question, = pending(c)
                self.assertEqual(c.result()['card'], expected)
                confirmation['base_version'] = c.state['version']
                c.confirmed(confirmation)
                out = c.result()
                expected['offers'][1]['price'] = 14500
                self.assertEqual(out['card'], expected)
                current, = [q for q in out['questions'] if q['question_id'] == question['question_id']]
                if case == 'distinct':
                    self.assertEqual((out['reason'], current['status']), ('unfinished', 'planned'))
                    self.assertEqual(pending(c), [question])
                else:
                    self.assertEqual((out['reason'], pending(c)), ('complete', []))
                    self.assertEqual((current['status'], current['resolved_item_id'], current['resolved_by']),
                                     ('resolved', 'P2', confirmation['event_id']))
