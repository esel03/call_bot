"""27.7: незакрытый адрес при первом расчёте новой попытки."""
import unittest
from copy import deepcopy

from agrobot.question_session import QuestionSession
from test_fact_evidence27 import ambiguous, lots
from test_fact_integration27 import VAT
from test_fact_review27 import failure, planned
from test_fact_transitions27 import enqueue
from test_facts27 import SCOPE, speech


class FactRestore(unittest.TestCase):
    def test_address_restore_before_observation(self):
        for reference in (False, True):
            with self.subTest(reference=reference):
                c = lots(self)
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                c.submit(failure(c, 'T1', 10))
                link = c.play('vat', 'P2: без НДС, верно?', turn='U1')
                c.confirmed(c.event('vat', 'без НДС', None, speech('U1', 'без НДС', 15),
                                    answer=speech('U2', 'Да', 18), **link))
                initial = c.result()
                self.assertEqual((initial['reason'], initial['facts'][VAT]['clarifications']),
                                 ('complete', 1))
                ambiguous(c, 'U3')
                q = planned(c, 'price')
                old = c.price()
                enqueue(c, q)
                scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
                c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
                c.addr.update({k: scope[k] for k in c.addr})
                c.state.update(scope)
                if reference:
                    ref = c.event('price', 10000, '₽/т', dict(tool_call_id='KB1'), 'reference')
                    c.submit(dict(ref, **scope))
                restored = c.result()
                selected = c.session.select(set()).active
                self.assertIsNotNone(selected)
                self.assertEqual(selected.question_id, q['question_id'])
                self.assertEqual(restored['card'], initial['card'])
                self.assertTrue(restored['complete'])
                self.assertEqual(restored['facts'][VAT]['clarifications'], 0)
                pending = [r for r in restored['questions'] if r['status'] == 'planned']
                self.assertEqual([(r['question_id'], r['event_id'], r['source']) for r in pending],
                                 [(q['question_id'], q['event_id'], q['source'])])
                c.reject(dict(old, **scope, base_version=c.state['version']))
                self.assertTrue(c.session.commit_audio(selected, ('restored', 19), set(),
                                                       lambda: True, text='По какой партии цена?'))
                for action in ('playback_started', 'playback_done', 'processed'):
                    c.send(action, dict(question_id=q['question_id'], response_id='restored', generation=19))
                c.confirmed(dict(c.price(turn='U7', yes='U8', second=60), **scope))
                final = c.result()
                expected = deepcopy(initial['card'])
                expected['offers'][1]['price'] = 14500
                self.assertEqual(final['card'], expected)
                self.assertEqual((final['next_action'], final['reason']), ('complete', 'complete'))
                self.assertEqual([(r['question_id'], r['resolved_item_id']) for r in final['questions']
                                  if r['status'] == 'resolved'], [(q['question_id'], 'P2')])
                self.assertEqual((restored['next_action'], restored['reason'], restored['plan'],
                                  pending[0]['attempt_id']), ('manager_review', 'unfinished', None, 'A19'))
