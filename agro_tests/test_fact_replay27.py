"""27.7 и 27.3: повтор извлечения после подтверждения или после сверки."""
import unittest
from copy import deepcopy

from test_fact_evidence27 import ambiguous, lots
from test_fact_transitions27 import pending
from test_facts27 import Call, speech


class FactReplay(unittest.TestCase):
    def test_address_late_observation(self):
        source = speech('U3', '14500 ₽/т', 32, 2)
        for case, observation in (
            ('early', source),
            ('fragment', speech('U3', 'Ещё партия по 14500 ₽/т', 33, 2)),
            ('turn', speech('U4', '14500 ₽/т', 42, 2)),
            ('late', source),
        ):
            with self.subTest(case=case):
                c = lots(self)
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                expected = deepcopy(c.state['card'])
                expected['offers'][1]['price'] = 14500
                if case == 'early':
                    ambiguous(c, 'U3')
                    ambiguous(c, 'U3')
                    first, = pending(c)
                confirmation = dict(c.price(turn='U3', second=32), source=source)
                c.confirmed(confirmation)
                before = c.result()
                self.assertEqual(before['card'], expected)
                self.assertEqual((before['reason'], pending(c)), ('complete', []))
                if case == 'early':
                    resolved, = [q for q in before['questions'] if q['status'] == 'resolved']
                    self.assertEqual(resolved['question_id'], first['question_id'])
                    continue
                event = c.event('price', 14500, '₽/т', observation, 'candidate', item=None)
                self.assertNotEqual(event['event_id'], confirmation['event_id'])
                c.submit(event)
                out = c.result()
                self.assertEqual(out['card'], expected)
                self.assertEqual(out['facts'], before['facts'])
                if case == 'late':
                    self.assertEqual((out['reason'], len(pending(c))), ('complete', 0))
                    self.assertEqual(out['questions'], before['questions'])
                else:
                    self.assertEqual(out['reason'], 'unfinished')
                    question, = pending(c)
                    self.assertEqual(question['source']['turn_id'], observation['turn_id'])
                    self.assertEqual(question['source']['text'], observation['quote'])

    def test_addressed_candidate_replay_barrier(self):
        for case in ('direct', 'revision', 'playback_aborted', 'delivery_unknown', 'replay'):
            with self.subTest(case=case):
                c = Call(self)
                source = speech('U7', 'P2: 13000 ₽/т', 50, 2)
                candidate = c.event('price', 13000, '₽/т', source, 'candidate')
                c.submit(candidate)
                end = case if case in ('playback_aborted', 'delivery_unknown') else 'playback_done'
                confirmation = c.price(13000, turn='U7', yes='U8', second=50, end=end)
                if case != 'direct':
                    observed = dict(source, revision=3) if case == 'revision' else source
                    repeat = c.event('price', 13000, '₽/т', observed, 'candidate')
                    self.assertNotEqual(repeat['event_id'], candidate['event_id'])
                    c.submit(repeat)
                    confirmation['base_version'] = c.state['version']
                self.assertIsNone(c.result()['card']['offers'][0]['price'])
                if case in ('revision', 'playback_aborted', 'delivery_unknown'):
                    c.reject(confirmation)
                    if case == 'revision':
                        c.reject(dict(confirmation, source=observed))
                    confirmation = dict(c.price(13000, turn='U7', yes='U9', second=50),
                                        source=observed)
                try:
                    c.confirmed(confirmation)
                except ValueError as exc:
                    self.fail(f'Сверка P2 после processed должна подтвердить 13000 ₽/т: {exc}')
