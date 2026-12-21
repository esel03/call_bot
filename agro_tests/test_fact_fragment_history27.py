"""27.7 · V-12 / AC-F-14: адрес фрагмента предшествует извлечению и переживает поправку."""
from copy import deepcopy
from itertools import product
import unittest

from test_fact_owner_guards27 import ORDERS, restore
from test_facts27 import Call, SCOPE, speech


class FactFragmentHistory(unittest.TestCase):
    def test_fragment_owner_extraction_mismatch(self):
        variants = ((14500, '₽/кг'), (14500, None), (14000, '₽/т'))
        for (owner, other), inferred, addressed, (value, unit) in product(
                ORDERS, (False, True), (True, False), variants):
            with self.subTest(owner=owner, inferred=inferred, addressed=addressed,
                              value=value, unit=unit):
                c = Call(self, ('P1', 'P2'), rates=True)
                original = speech('U3', '14500 ₽/т', 32, 2)
                if inferred:
                    c.submit(c.event('price', 14500, '₽/т', original, 'candidate', item=None))
                    c.confirmed(c.price(item=owner))
                    link, = [q for q in c.state['questions'] if q['item_id'] is None]
                    self.assertEqual((link['status'], link['resolved_item_id']), ('resolved', owner))
                else:
                    c.confirmed(dict(c.price(item=owner, turn='U3', second=32), source=original))
                ready = c.price(item=other, turn='U6', second=52, yes='U7')
                before = deepcopy(c.state)
                history = deepcopy(c.session.snapshot())
                replay = c.event('price', value, unit, original, 'candidate',
                                 item=other if addressed else None)
                try:
                    c.submit(replay)
                except ValueError:
                    pass
                self.assertEqual(c.session.snapshot(), history)
                after = deepcopy(c.state)
                try:
                    c.confirmed(dict(ready, base_version=c.state['version']))
                except ValueError as exc:
                    self.fail(f'После повторного извлечения U3 отклонено U6 + U7: {exc}')
                self.assertEqual(after['questions'], before['questions'])
                # Без адреса допустима квитанция повтора, но не новый вопрос или барьер.
                if not addressed and replay['event_id'] in after['events']:
                    self.assertEqual(after['events'].pop(replay['event_id']), replay)
                self.assertEqual(after, before)
                path = f'offers/{owner}/price'
                self.assertEqual(c.state['facts'][path], before['facts'][path])
                self.assertEqual(c.state['card']['delivery_rates'], before['card']['delivery_rates'])

    def test_superseded_candidate_owner_loss(self):
        for (owner, other), replaced, mode in product(
                ORDERS, (False, True), ('confirmed', 'candidate', 'inferred')):
            with self.subTest(owner=owner, replaced=replaced, mode=mode):
                c = Call(self, ('P1', 'P2'), rates=True)
                original = speech('U3', '14500 ₽/т', 32, 2)
                first = c.event('price', 14500, '₽/т', original, 'candidate', item=owner)
                c.submit(first)
                if mode == 'inferred':
                    c.submit(c.event('price', 14500, '₽/т', original, 'candidate', item=None))
                correction = speech('U6', '15000 ₽/т', 52, 2)

                def replace():
                    c.submit(c.event('price', 15000, '₽/т', correction, 'candidate', item=owner))

                if replaced:
                    replace()
                before = deepcopy(c.state)
                if mode == 'inferred':
                    c.confirmed(c.price(item=other, turn='U8', second=62, yes='U9'))
                    links = [q for q in c.state['questions'] if q['item_id'] is None]
                    self.assertEqual(links, before['questions'])
                else:
                    if mode == 'confirmed':
                        conflict = dict(c.price(item=other, turn='U3', yes='U9', second=62),
                                        source=original)
                    else:
                        conflict = c.event('price', 14500, '₽/т', original, 'candidate', item=other)
                    history = deepcopy(c.session.snapshot())
                    c.reject(conflict)
                    self.assertEqual(c.session.snapshot(), history)
                    c.confirmed(c.price(item=other, turn='U8', second=65, yes='U10'))
                if not replaced:
                    replace()
                self.assertEqual(c.state['events'][first['event_id']], first)
                independent = deepcopy(c.state['facts'][f'offers/{other}/price'])
                c.reject(dict(c.price(15000, owner, turn='U6', end='playback_aborted'),
                              source=correction))
                c.confirmed(dict(c.price(15000, owner, turn='U6', second=72, yes='U11'),
                                 source=correction))
                self.assertEqual(c.state['facts'][f'offers/{other}/price'], independent)
                self.assertEqual(c.state['card']['delivery_rates'], before['card']['delivery_rates'])

        for case in ('fragment', 'table', 'attempt'):
            with self.subTest(case=case):
                c = Call(self, ('P1', 'P2'), rates=True)
                source = speech('U3', '14500 ₽/т', 32, 2)
                c.submit(c.event('price', 14500, '₽/т', source, 'candidate', item='P1'))
                c.submit(c.event('price', 15000, '₽/т', speech('U6', '15000 ₽/т', 52, 2),
                                 'candidate', item='P1'))
                scope = SCOPE
                if case == 'attempt':
                    old = dict(c.price(turn='U3'), source=source)
                    scope = restore(c)
                    c.reject(dict(old, **scope))
                if case == 'fragment':
                    source = dict(source, time_ms=33000)
                table = 'delivery_rates' if case == 'table' else 'offers'
                c.confirmed(dict(c.price(table_key=table, turn='U3', second=62, yes='U9'),
                                 source=source, **scope))
                self.assertIsNone(c.result()['card']['offers'][0]['price'])
