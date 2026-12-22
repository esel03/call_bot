"""27.7 · V-12 / AC-F-14: неточное извлечение до точной сверки фрагмента."""
from copy import deepcopy
from itertools import product
import unittest

from test_fact_evidence27 import lots
from test_fact_transitions27 import enqueue, pending
from test_facts27 import speech


class FactEarlyExtraction(unittest.TestCase):
    def test_address_extraction_before_confirmation(self):
        variants = ((14500, None), (14500, '₽/кг'), (14000, '₽/т'))
        for item, (value, unit), exact in product(('P2', 'P1'), variants, (False, True)):
            with self.subTest(item=item, value=value, unit=unit, exact=exact):
                c = lots(self)
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                expected = deepcopy(c.state['card'])
                source = speech('U3', '14500 ₽/т', 32, 2)
                candidate = c.event('price', value, unit, source, 'candidate', item=None)
                c.submit(candidate)
                question, = pending(c)
                key = question['question_id']
                self.assertEqual(question['event_id'], candidate['event_id'])
                self.assertEqual(c.result()['card'], expected)

                # Даже точная ссылка на U3 не исправляет неверно произнесённую базу.
                bad = c.price(item=item, turn='U3', second=32, yes='U4',
                              text=f'{item}: 14500 ₽/кг, верно?')
                c.reject(dict(bad, source=source))
                self.assertEqual(pending(c), [question])
                event = (dict(c.price(item=item, turn='U3', second=32), source=source)
                         if exact else c.price(item=item, turn='U6', second=52, yes='U7'))
                enqueue(c, question)
                c.confirmed(event)
                target, = [r for r in expected['offers'] if r['item_id'] == item]
                target['price'] = 14500
                out = c.result()
                self.assertEqual(out['card'], expected)
                self.assertEqual(c.state['events'][candidate['event_id']], candidate)
                links = [q for q in out['questions'] if q['item_id'] is None]
                self.assertEqual([q['question_id'] for q in links], [key])
                link = links[0]
                resolved = {q['question_id'] for q in links if q['status'] == 'resolved'}
                selected = c.session.select(resolved)
                next_id = selected.active.question_id if selected else None
                if not exact:
                    self.assertEqual(pending(c), [question])
                    self.assertEqual((next_id, out['next_action'], out['reason']),
                                     (key, 'manager_review', 'unfinished'))
                    continue

                c.submit(c.event('price', 14500, '₽/т', source, 'candidate', item=None))
                self.assertEqual(c.result(), out)
                self.assertEqual((link['status'], link.get('resolved_item_id'),
                                  link.get('resolved_by'), next_id, out['next_action'], out['reason']),
                                 ('resolved', item, event['event_id'], None, 'complete', 'complete'))
                self.assertEqual(pending(c), [])
