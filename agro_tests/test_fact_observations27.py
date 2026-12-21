"""27.2, 27.7: смена статуса и повтор наблюдения одного свидетельства."""
import unittest
from copy import deepcopy

from test_facts27 import Call, speech
from test_fact_evidence27 import ambiguous, lots
from test_fact_transitions27 import pending


class FactObservations(unittest.TestCase):
    def test_candidate_unknown_same_evidence(self):
        for turn in ('U2', 'U1'):
            with self.subTest(unknown_turn=turn):
                c = Call(self)
                original = deepcopy(c.state['card'])
                c.submit(c.event('price', 12500, None, speech('U1', '12500'), 'candidate'))
                self.assertEqual(c.result()['card'], original)
                source = speech(turn, '12500', 4 if turn == 'U1' else 6)
                event = c.event('price', None, None, source, 'unknown', reason='unknown_unit')
                try:
                    c.submit(event)
                except ValueError as exc:
                    self.fail(f'{turn}: ожидалось unknown/null с причиной unknown_unit: {exc}')
                out = c.result()
                self.assertEqual(out['card'], original)
                fact = out['facts']['offers/P2/price']
                self.assertEqual((fact['confirmation'], fact['value'], fact['unit'],
                                  fact['reason'], fact['source'], fact['clarifications']),
                                 ('unknown', None, None, 'unknown_unit', source, 0))
                c.submit(event)
                self.assertEqual(c.result(), out)
                c.confirmed(c.price(12500))

    def test_address_duplicate_observation(self):
        for observation in ('other_turn', 'other_fragment', 'duplicate'):
            with self.subTest(observation=observation):
                c = lots(self)
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                expected = deepcopy(c.state['card'])
                source = ambiguous(c, 'U3')
                first, = pending(c)
                other = {'other_turn': speech('U4', '14500 ₽/т', 42, 2),
                         'other_fragment': speech('U3', 'Ещё партия по 14500 ₽/т', 33, 2),
                         'duplicate': source}[observation]
                event = c.event('price', 14500, '₽/т', other, 'candidate', item=None)
                self.assertNotEqual(event['event_id'], first['event_id'])
                c.submit(event)
                plans = pending(c)
                self.assertEqual(c.result()['card'], expected)
                self.assertEqual(c.result()['reason'], 'unfinished')
                confirmation = dict(c.price(turn='U3'), source=source)
                c.confirmed(confirmation)
                expected['offers'][1]['price'] = 14500
                out = c.result()
                self.assertEqual(out['card'], expected)
                resolved = [q['question_id'] for q in out['questions']
                            if q['status'] == 'resolved' and q.get('resolved_by') == confirmation['event_id']]
                remaining = [q['question_id'] for q in pending(c)]
                if observation == 'duplicate':
                    self.assertEqual((len(plans), resolved, remaining, out['reason']),
                                     (1, [first['question_id']], [], 'complete'))
                else:
                    self.assertEqual(len(plans), 2)
                    self.assertEqual(resolved, [first['question_id']])
                    self.assertEqual(remaining, [q['question_id'] for q in plans if q['source']['turn_id'] == other['turn_id']
                                                 and q['source']['text'] == other['quote']])
                    self.assertEqual(out['reason'], 'unfinished')
