"""27.6–7 · V-12: точная связь без доставки и хронология уточнений."""
from copy import deepcopy
import unittest

from test_fact_evidence27 import lots
from test_facts27 import speech


class FactLinks(unittest.TestCase):
    def prepared(self):
        c = lots(self)
        for row in c.state['card']['offers']:
            row.update(shipment='Самовывоз', vat='без НДС')
        return c

    def check_link(self, c, candidate, confirmation, status):
        out = c.result()
        questions = [q for q in out['questions'] if q['item_id'] is None]
        self.assertEqual((out['reason'], [q['status'] for q in questions]),
                         ('unfinished' if status == 'planned' else 'complete',
                          [status] if status else []))
        if status:
            question, = questions
            self.assertEqual(question['event_id'], candidate['event_id'])
            if status == 'resolved':
                self.assertEqual((question['resolved_item_id'], question['resolved_by']),
                                 ('P2', confirmation['event_id']))

    def test_address_scalar_resolution(self):
        for order, status in (('late', None), ('unrelated', 'planned'), ('exact', 'resolved')):
            with self.subTest(order=order):
                c = self.prepared()
                c.state['card']['offers'][1]['shipment'] = None
                expected = deepcopy(c.state['card'])
                source = speech('U3', 'Самовывоз', 32, 2)
                if order != 'late':
                    candidate = c.event('shipment', 'Самовывоз', None, source, 'candidate', item=None)
                    c.submit(candidate)
                    self.assertEqual(c.result()['card'], expected)
                statement = speech('U4', 'Самовывоз', 42, 2) if order == 'unrelated' else source
                confirmation = c.event('shipment', 'Самовывоз', None, statement)
                c.submit(confirmation)
                if order == 'late':
                    candidate = c.event('shipment', 'Самовывоз', None, source, 'candidate', item=None)
                    c.submit(candidate)
                expected['offers'][1]['shipment'] = 'Самовывоз'
                out = c.result()
                self.assertEqual(out['card'], expected)
                fact = out['facts']['offers/P2/shipment']
                self.assertEqual((fact['confirmation'], fact['source']), ('confirmed', statement))
                self.check_link(c, candidate, confirmation, status)

        for field, value, unit, quote in (('price', 14500, '₽/т', '14500 ₽/т'),
                                          ('volume', 30, 'т', '30 т'),
                                          ('vat', 'без НДС', None, 'без НДС')):
            with self.subTest(no_delivery=field):
                c = self.prepared()
                c.state['card']['offers'][1][field] = None
                source = speech('U3', quote, 32, 2)
                c.submit(c.event(field, value, unit, source, 'candidate', item=None))
                c.reject(c.event(field, value, unit, source))

    def test_address_earlier_turn_inference(self):
        early = speech('U3', '14500 ₽/т', 32, 2)
        later = speech('U4', 'Ещё партия по 14500 ₽/т', 42, 2)
        for case, observed, statement, status in (
                ('exact', early, early, 'resolved'),
                ('next', early, speech('U4', 'P2: 14500 ₽/т', 42, 2), 'resolved'),
                ('late', later, early, 'planned'), ('earlier', later, early, 'planned')):
            with self.subTest(case=case):
                c = self.prepared()
                expected = deepcopy(c.state['card'])
                if case != 'late':
                    candidate = c.event('price', 14500, '₽/т', observed, 'candidate', item=None)
                    c.submit(candidate)
                    self.assertEqual(c.result()['card'], expected)
                confirmation = c.price(turn=statement['turn_id'], second=statement['time_ms'] // 1000)
                confirmation.update(source=statement, answer=speech('U5', 'Да', 50))
                c.confirmed(confirmation)
                if case == 'late':
                    candidate = c.event('price', 14500, '₽/т', observed, 'candidate', item=None)
                    c.submit(candidate)
                expected['offers'][1]['price'] = 14500
                self.assertEqual(c.result()['card'], expected)
                self.check_link(c, candidate, confirmation, status)
