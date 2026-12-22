"""27.7 · V-12 / AC-F-14: регистр единицы не меняет владельца U3."""
from copy import deepcopy
from itertools import product
import unittest

from test_facts27 import Call, speech


class FactUnitOwner(unittest.TestCase):
    def test_observation_unit_equivalence(self):
        orders = [('P2', 'P1'), ('P1', 'P2')]
        for (owner, other), kind in product(orders, ('confirmed', 'candidate', 'unassigned', 'kg')):
            with self.subTest(owner=owner, kind=kind):
                c = Call(self, ('P1', 'P2'), rates=True)
                source = speech('U3', '14500 ₽/т', 32, 2)
                c.confirmed(dict(c.price(item=owner, turn='U3', second=32), source=source))
                before = c.result()
                path = f'offers/{owner}/price'
                if kind == 'kg':
                    # Другая база и различимый фрагмент той же редакции.
                    kg = c.price(item=other, turn='U3', second=33, yes='U7', unit='₽/кг',
                                 text=f'{other}: 14500 ₽/кг, верно?')
                    c.confirmed(dict(kg, source=speech('U3', '14500 ₽/кг', 33, 2)))
                    self.assertEqual(c.result()['facts'][path], before['facts'][path])
                    continue

                if kind == 'confirmed':
                    replay = dict(c.price(item=other, turn='U3', second=32, yes='U6', unit='₽/Т'),
                                  source=source, answer=speech('U6', 'Да', 49))
                else:
                    if kind == 'candidate':
                        ready = c.price(item=other, turn='U6', second=52, yes='U7')
                    replay = c.event('price', 14500, '₽/Т', source, 'candidate',
                                     item=None if kind == 'unassigned' else other)
                saved = deepcopy(c.state)
                history = deepcopy(c.session.snapshot())
                try:
                    c.submit(replay)
                except ValueError:
                    self.assertEqual(c.state, saved)
                self.assertEqual(c.session.snapshot(), history)
                unchanged = c.state == saved
                after = c.result()
                if kind != 'candidate':
                    ready = c.price(item=other, turn='U6', second=52, yes='U7')
                ready['base_version'] = c.state['version']
                try:
                    c.confirmed(ready)
                except ValueError as exc:
                    self.fail(f'После повтора U3 отклонена независимая сверка U6 + U7: {exc}')
                if kind != 'unassigned':
                    self.assertTrue(unchanged, f'Повтор U3 изменил состояние: {after["card"]}')
                self.assertEqual(after, before)
                self.assertEqual(c.result()['facts'][path], before['facts'][path])
                self.assertEqual(c.result()['card']['delivery_rates'], before['card']['delivery_rates'])
