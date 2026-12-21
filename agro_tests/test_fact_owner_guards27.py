"""27.7 · V-12 / AC-F-14: принадлежность при косвенной сверке и единицах строки."""
from copy import deepcopy
from itertools import product
import unittest

from agrobot.question_session import QuestionSession
from test_facts27 import Call, SCOPE, speech


ORDERS = (('P2', 'P1'), ('P1', 'P2'))


def restore(c):
    scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
    c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
    c.addr.update({k: scope[k] for k in c.addr})
    c.state.update(scope)
    return scope


class FactOwnerGuards(unittest.TestCase):
    def test_inferred_owner_conflict(self):
        source = speech('U3', '14500 ₽/т', 32, 2)
        for (owner, other), addressed_first in product(ORDERS, (True, False)):
            with self.subTest(owner=owner, addressed_first=addressed_first):
                c = Call(self, ('P1', 'P2'), rates=True)
                for item in ((owner, None) if addressed_first else (None, owner)):
                    c.submit(c.event('price', 14500, '₽/т', source, 'candidate', item=item))
                planned, = deepcopy(c.state['questions'])
                self.assertEqual((planned['status'], planned['item_id']), ('planned', None))
                before = c.result()['card']
                c.reject(c.price(item=other, end='playback_aborted'))
                independent = c.confirmed(c.price(item=other))
                links = [q for q in c.state['questions'] if q['item_id'] is None]
                expected = deepcopy(before)
                next(r for r in expected['offers'] if r['item_id'] == other)['price'] = 14500
                self.assertEqual(c.result()['card'], expected)
                exact = dict(c.price(item=owner, turn='U3', yes='U7', second=52), source=source)
                try:
                    c.confirmed(exact)
                except ValueError as exc:
                    self.fail(f'U3 после U4: {links}; точная сверка {owner} отклонена: {exc}')
                self.assertEqual([(q['event_id'], q['status'], q.get('resolved_item_id'),
                                   q.get('resolved_by')) for q in links],
                                 [(planned['event_id'], 'planned', None, None)])
                link, = [q for q in c.state['questions'] if q['item_id'] is None]
                self.assertEqual((link['event_id'], link['status'], link['resolved_item_id'],
                                  link['resolved_by']),
                                 (planned['event_id'], 'resolved', owner, exact['event_id']))
                self.assertEqual(c.result()['facts'][f'offers/{other}/price'], independent)
                self.assertEqual(c.result()['card']['delivery_rates'], before['delivery_rates'])

        for case in ('table', 'attempt'):
            with self.subTest(case=case):
                c = Call(self, ('P1', 'P2'), rates=True)
                c.submit(c.event('price', 14500, '₽/т', source, 'candidate', item='P1'))
                old = dict(c.price(item='P1', turn='U3'), source=source)
                if case == 'attempt':
                    scope = restore(c)
                    c.reject(dict(old, **scope))
                    table = 'offers'
                else:
                    scope = SCOPE
                    table = 'delivery_rates'
                c.submit(dict(c.event('price', 14500, '₽/т', source, 'candidate', item=None,
                                      table_key=table), **scope))
                c.confirmed(dict(c.price(table_key=table, yes='U7'), **scope))
                link, = [q for q in c.state['questions'] if q['item_id'] is None]
                self.assertEqual((link['resolved_item_id'], link['table_key'], link['attempt_id']),
                                 ('P2', table, scope['attempt_id']))
                self.assertIsNone(c.result()['card']['offers'][0]['price'])

    def test_scalar_unit_owner_bypass(self):
        cases = ('confirmed', 'candidate', 'unassigned', 'first', 'fragment', 'attempt')
        for (owner, other), case in product(ORDERS, cases):
            with self.subTest(owner=owner, case=case):
                c = Call(self, ('P1', 'P2'), rates=True)
                source = speech('U3', 'Самовывоз', 32, 2)
                if case != 'first':
                    c.submit(c.event('shipment', 'Самовывоз', None, source, item=owner))
                scope = restore(c) if case == 'attempt' else SCOPE
                before = c.result()
                if case not in ('fragment', 'attempt'):
                    item = None if case == 'unassigned' else other
                    kind = 'candidate' if case in ('candidate', 'unassigned') else 'confirmed'
                    bad = c.event('shipment', 'Самовывоз', 'т', source, kind, item=item)
                    history = deepcopy(c.session.snapshot())
                    saved = deepcopy(c.state)
                    try:
                        c.submit(bad)
                    except ValueError:
                        pass
                    self.assertEqual(c.state['card'], saved['card'])
                    self.assertEqual(c.state['questions'], saved['questions'])
                    self.assertEqual(c.state, saved)
                    self.assertEqual(c.session.snapshot(), history)
                    self.assertEqual(c.result(), before)
                fresh = source if case in ('first', 'attempt') else dict(source, time_ms=33000)
                valid = dict(c.event('shipment', 'Самовывоз', None, fresh, item=other), **scope)
                c.submit(valid)
                out = c.result()
                fact = out['facts'][f'offers/{other}/shipment']
                self.assertEqual((fact['confirmation'], fact['source'], fact['unit']),
                                 ('confirmed', fresh, None))
                expected = deepcopy(before['card'])
                next(r for r in expected['offers'] if r['item_id'] == other)['shipment'] = 'Самовывоз'
                self.assertEqual(out['card'], expected)
                if case != 'first':
                    path = f'offers/{owner}/shipment'
                    self.assertEqual(out['facts'][path], before['facts'][path])
