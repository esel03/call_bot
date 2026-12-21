"""27.7 · V-12: извлечение между доставкой сверки и записью согласия."""
import unittest
from copy import deepcopy

from test_fact_evidence27 import lots
from test_fact_transitions27 import pending
from test_facts27 import speech


class FactInterleaving(unittest.TestCase):
    def test_address_observation_between_delivery_and_confirmation(self):
        source = speech('U3', '14500 ₽/т', 32, 2)
        for case in ('fragment', 'playback_aborted', 'delivery_unknown', 'same'):
            with self.subTest(case=case):
                c = lots(self)
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                before = c.result()
                end = case if case in ('playback_aborted', 'delivery_unknown') else 'playback_done'
                confirmation = dict(c.price(turn='U3', second=32, end=end), source=source)
                observed = (speech('U3', 'Ещё партия по 14500 ₽/т', 33, 2)
                            if case == 'fragment' else source)
                c.submit(c.event('price', 14500, '₽/т', observed, 'candidate', item=None))
                question, = pending(c)
                waiting = c.result()
                self.assertEqual(waiting['card'], before['card'])
                self.assertEqual(waiting['facts'], before['facts'])
                confirmation['base_version'] = c.state['version']
                if end != 'playback_done':
                    c.reject(confirmation)
                    self.assertEqual(c.result(), waiting)
                    confirmation = dict(c.price(turn='U3', second=32, yes='U6'), source=source)
                c.confirmed(confirmation)
                out = c.result()
                expected = deepcopy(before['card'])
                expected['offers'][1]['price'] = 14500
                self.assertEqual(out['card'], expected)
                if case == 'fragment':
                    self.assertEqual((out['reason'], pending(c)), ('unfinished', [question]))
                    continue
                self.assertEqual((out['reason'], len(pending(c))), ('complete', 0))
                resolved, = [q for q in out['questions'] if q['question_id'] == question['question_id']]
                self.assertEqual((resolved['status'], resolved['resolved_item_id'], resolved['resolved_by']),
                                 ('resolved', 'P2', confirmation['event_id']))
