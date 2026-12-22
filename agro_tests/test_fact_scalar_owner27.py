"""27.7 · V-12: регистр значения не меняет принадлежность речевого фрагмента."""
from copy import deepcopy
from itertools import product
import unittest

from agrobot.question_session import QuestionSession
from test_facts27 import Call, SCOPE, speech


class FactScalarOwner(unittest.TestCase):
    def test_observation_scalar_equivalence(self):
        orders = [('P2', 'P1'), ('P1', 'P2')]
        cases = ('direct', 'resolved', 'early', 'late', 'fragment', 'attempt')
        for (first, other), case in product(orders, cases):
            with self.subTest(first=first, case=case):
                c = Call(self, ('P1', 'P2'))
                source = speech('U3', 'Самовывоз', 32, 2)
                if case in ('early', 'resolved'):
                    value = 'самовывоз' if case == 'early' else 'Самовывоз'
                    origin = c.event('shipment', value, None, source, 'candidate', item=None)
                    c.submit(origin)
                initial = c.event('shipment', 'Самовывоз', None, source, item=first)
                c.submit(initial)
                before = deepcopy(c.state)
                out = c.result()
                path = f'offers/{first}/shipment'
                self.assertEqual(out['facts'][path]['source'], source)
                self.assertEqual(out['facts'][path]['confirmation'], 'confirmed')
                self.assertEqual(before['events'][initial['event_id']], initial)
                if case in ('early', 'resolved'):
                    self.assertEqual(before['events'][origin['event_id']], origin)
                    links = [q for q in out['questions'] if q['item_id'] is None]
                    self.assertEqual([(q['event_id'], q['status'], q.get('resolved_item_id'),
                                       q.get('resolved_by')) for q in links],
                                     [(origin['event_id'], 'resolved', first, initial['event_id'])])
                    if case == 'early':
                        continue
                if case == 'late':
                    late = c.event('shipment', 'самовывоз', None, source, 'candidate', item=None)
                    c.submit(late)
                    self.assertEqual(c.result()['questions'], out['questions'])
                    self.assertEqual(c.result(), out)
                    continue

                scope = SCOPE
                if case == 'attempt':
                    scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
                    c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
                    c.addr.update({k: scope[k] for k in c.addr})
                    c.state.update(scope)
                statement = dict(source, time_ms=33000) if case == 'fragment' else source
                event = dict(c.event('shipment', 'самовывоз', None, statement, item=other), **scope)
                self.assertNotEqual(initial['event_id'], event['event_id'])
                self.assertEqual(event['base_version'], c.state['version'])
                if case in ('direct', 'resolved'):
                    history = deepcopy(c.session.snapshot())
                    try:
                        c.submit(event)
                    except ValueError:
                        pass
                    self.assertEqual(c.state['card'], before['card'])
                    self.assertEqual(c.state, before)
                    self.assertEqual(c.result(), out)
                    self.assertEqual(c.session.snapshot(), history)
                    continue

                c.submit(event)
                after = c.result()
                self.assertEqual(c.state['events'][event['event_id']], event)
                self.assertEqual(after['facts'][path], out['facts'][path])
                fact = after['facts'][f'offers/{other}/shipment']
                self.assertEqual((fact['confirmation'], fact['source']), ('confirmed', statement))
                self.assertEqual({r['item_id']: r['shipment'].casefold() for r in after['card']['offers']},
                                 {first: 'самовывоз', other: 'самовывоз'})
