"""27.7 · V-12 / AC-F-14: повтор фрагмента сохраняет первую позицию."""
from copy import deepcopy
from itertools import product
import unittest

from agrobot.question_session import QuestionSession
from test_facts27 import Call, SCOPE, speech


class FactOwnership(unittest.TestCase):
    def test_confirmed_fragment_reassignment(self):
        orders = [('P2', 'P1'), ('P1', 'P2')]
        for field, (first, other), pending in product(('shipment', 'price'), orders, (False, True)):
            cases = ['conflict', 'next_turn', 'fragment', 'attempt']
            if field == 'price':
                cases.append('playback_aborted')
                if other == 'P2':
                    cases.append('table')
                if pending:
                    cases.append('resolved_origin')
            for case in cases:
                with self.subTest(field=field, first=first, pending=pending, case=case):
                    c = Call(self, ('P1', 'P2'), rates=True)
                    price = field == 'price'
                    value, unit, quote = ((14500, '₽/т', '14500 ₽/т') if price else
                                          ('Самовывоз', None, 'Самовывоз'))
                    source = speech('U3', quote, 32, 2)
                    if pending:
                        origin = c.event(field, value, unit, source, 'candidate', item=None)
                        c.submit(origin)
                    if price:
                        initial = c.price(item=first, turn='U4' if case == 'resolved_origin' else 'U3',
                                          second=42 if case == 'resolved_origin' else 32)
                        if case != 'resolved_origin':
                            initial['source'] = source
                        c.confirmed(initial)
                    else:
                        initial = c.event(field, value, unit, source, item=first)
                        c.submit(initial)
                    saved = deepcopy(c.state)
                    c.submit(initial)
                    self.assertEqual(c.state, saved)
                    out = c.result()
                    path = f'offers/{first}/{field}'
                    self.assertEqual(out['facts'][path]['confirmation'], 'confirmed')
                    links = [q for q in out['questions'] if q['item_id'] is None]
                    if pending:
                        link, = links
                        self.assertEqual((link['event_id'], link['status'], link['resolved_item_id'],
                                          link['resolved_by']),
                                         (origin['event_id'], 'resolved', first, initial['event_id']))
                    else:
                        self.assertEqual(links, [])

                    scope = SCOPE
                    if case == 'attempt':
                        if price:
                            old = dict(c.price(item=other, turn='U3', second=32, yes='U6'), source=source)
                        scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
                        c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
                        c.addr.update({k: scope[k] for k in c.addr})
                        c.state.update(scope)
                        if price:
                            c.reject(dict(old, **scope))
                    statement = source
                    if case == 'next_turn':
                        statement = speech('U6', quote, 52, 2)
                    elif case == 'fragment':
                        statement = speech('U3', quote, 33, 2)
                    table = 'delivery_rates' if case == 'table' else 'offers'
                    if price:
                        end = 'playback_aborted' if case == 'playback_aborted' else 'playback_done'
                        event = c.price(item=other, table_key=table, turn=statement['turn_id'], end=end)
                        event.update(source=statement, answer=speech('U7', 'Да', 55), **scope)
                    else:
                        event = dict(c.event(field, value, unit, statement, item=other), **scope)
                    self.assertNotEqual(initial['event_id'], event['event_id'])
                    self.assertEqual(event['base_version'], c.state['version'])
                    if case in ('conflict', 'resolved_origin', 'playback_aborted'):
                        history = deepcopy(c.session.snapshot())
                        c.reject(event)
                        self.assertEqual(c.session.snapshot(), history)
                        self.assertEqual(c.result(), out)
                        continue
                    if price:
                        c.confirmed(event)
                    else:
                        c.submit(event)
                    after = c.result()
                    self.assertEqual(after['facts'][path], out['facts'][path])
                    expected = deepcopy(out['card'])
                    row, = [r for r in expected[table] if r['item_id'] == other]
                    row[field] = value
                    self.assertEqual(after['card'], expected)
                    fact = after['facts'][f'{table}/{other}/{field}']
                    self.assertEqual(fact['confirmation'], 'confirmed')
                    self.assertEqual(fact['source']['statement'] if price else fact['source'], statement)
