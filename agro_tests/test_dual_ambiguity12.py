"""Не выдавать часть распознанного числа за целое значение."""
from unittest import TestCase
from test_dual_dialogue import dialogue,receive,training_map
from agrobot.dual_quotes import quoted_values,split_quantity
from agrobot.dual_final import verify


class Ambiguity(TestCase):
    def setUp(self):
        import test_dual_dialogue as base
        old=base.DialogueTests()
        self.addCleanup(old.doCleanups)
        old.setUp()
        self.mapping,self.cid,self.q=old.map,old.cid,old.q

    def test_adjacent_quantity_is_not_a_suffix(self):
        for amount in ('15. 1200','35. 2 300','43, 210','2 — 600','6… 500'):
            d=dialogue(self.mapping,self.cid)
            text=amount+' рублей за тонну.'
            q=d.final(text)
            self.assertFalse(d.pending)
            self.assertFalse(q['fields'])
            self.assertNotRegex(q['text'],r'\d')
            self.assertFalse(list(quoted_values(d.specs['offers.price'],text,addressed=True)))
            self.assertFalse(verify(d.close()))

    def test_repeat_after_ambiguity(self):
        d=dialogue(self.mapping,self.cid)
        self.assertEqual('split_quantity',d.final('15. 1200 рублей за тонну.')['reason'])
        receive(d)
        q=d.final('15 200 рублей за тонну.')
        self.assertEqual(q['fields'][0]['value'],15200)
        self.assertFalse(split_quantity(d.specs['offers.price'],'Цена 15 200. Объём 400 тонн.'))

    def test_mutually_exclusive_options(self):
        d=dialogue(training_map(self.q,self.cid,1,{}),self.cid)
        q=d.final('Есть в наличии. Нет, уже всё продано.')
        self.assertEqual(q['reason'],'ambiguous_option')
        self.assertFalse(d.changes)
        self.assertFalse(q['fields'])
