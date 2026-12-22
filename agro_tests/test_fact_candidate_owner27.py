"""27.7 · V-12 / AC-F-14: чужой кандидат не отменяет обработанную сверку."""
from copy import deepcopy
from itertools import product
import unittest

from agrobot.question_session import QuestionSession
from test_facts27 import Call, SCOPE, speech


class FactCandidateOwner(unittest.TestCase):
    def test_conflicting_candidate_barrier(self):
        orders = [('P2', 'P1'), ('P1', 'P2')]
        for (owner, other), case in product(orders, ('direct', 'resolved', 'fragment', 'attempt', 'table')):
            with self.subTest(owner=owner, case=case):
                c = Call(self, ('P1', 'P2'), rates=True)
                original = speech('U3', '14500 ₽/т', 32, 2)
                if case == 'resolved':
                    c.submit(c.event('price', 14500, '₽/т', original, 'candidate', item=None))
                    initial = c.price(item=owner, turn='U4', second=42)
                else:
                    initial = dict(c.price(item=owner, turn='U3', second=32), source=original)
                c.confirmed(initial)
                before = c.result()
                if case == 'resolved':
                    link, = [q for q in before['questions'] if q['item_id'] is None]
                    self.assertEqual((link['status'], link['resolved_item_id']), ('resolved', owner))

                scope = SCOPE
                if case == 'attempt':
                    scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
                    c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
                    c.addr.update({k: scope[k] for k in c.addr})
                    c.state.update(scope)
                table = 'delivery_rates' if case == 'table' else 'offers'
                target = 'P2' if case == 'table' else other
                source = speech('U3', '14500 ₽/т', 33, 2) if case == 'fragment' else original
                if case in ('direct', 'resolved'):
                    # U6 уже processed; U7 ещё не внесено в историю фактов.
                    ready = c.price(item=other, turn='U6', second=52, yes='U7')
                    state = deepcopy(c.state)
                    history = deepcopy(c.session.snapshot())
                    candidate = c.event('price', 14500, '₽/т', original, 'candidate', item=other)
                    try:
                        c.submit(candidate)
                    except ValueError:
                        pass
                    unchanged = c.state == state
                    self.assertEqual(c.session.snapshot(), history)
                    self.assertEqual(c.result(), before)
                    ready['base_version'] = c.state['version']
                    try:
                        c.confirmed(ready)
                    except ValueError as exc:
                        self.fail(f'Состояние после U3 неизменно: {unchanged}; отказ U6 + U7: {exc}')
                    self.assertTrue(unchanged, 'Конфликтный U3 изменил состояние')
                else:
                    candidate = dict(c.event('price', 14500, '₽/т', source, 'candidate',
                                             item=target, table_key=table), **scope)
                    c.submit(candidate)
                    self.assertEqual(c.state['version'], candidate['base_version'] + 1)
                    self.assertEqual(c.result()['card'], before['card'])
                    ready = c.price(item=target, table_key=table, turn='U3', second=33, yes='U7')
                    c.confirmed(dict(ready, source=source, **scope))
                path = f'offers/{owner}/price'
                self.assertEqual(c.result()['facts'][path], before['facts'][path])
                expected = deepcopy(before['card'])
                row, = [r for r in expected[table] if r['item_id'] == target]
                row['price'] = 14500
                self.assertEqual(c.result()['card'], expected)
