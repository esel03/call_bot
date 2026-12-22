"""Г11. Политика границы, независимая от скорости работы реального декодера."""
from unittest import TestCase
from agrobot.speed_endpoint import Endpoint


class Boundaries(TestCase):
    def test_complete_and_no_pending_voice(self):
        for text in ('Да.', 'Всё верно.', 'Я согласен', 'Подтверждаю.', 'Хорошо!'):
            e=Endpoint()
            self.assertFalse(e.update(text,.9,520))
            self.assertFalse(e.update(text,.9,520))
            self.assertFalse(e.ready(520,289,False))
            self.assertTrue(e.update(text,.85,720))
            self.assertFalse(e.ready(700,300,True))
            self.assertFalse(e.ready(700,230,False))
            self.assertTrue(e.ready(700,275,False))
            self.assertFalse(e.ready(770,300,False))
            e.reset()
            self.assertFalse(e.ready(700,275,False))

    def test_doubt_waits(self):
        for text in ('без', 'Но...', 'Не верно.', 'пятнадцать', '15 200', 'я поправлюсь',
                     'да, но', 'сорок', 'три тонны', 'точнее будет', 'Это правильно?',
                     'кукуруза, ячмень', 'пшеница и рожь', 'да...','[шум]', 'пока без НДС'):
            e=Endpoint()
            e.update(text,True,520)
            self.assertFalse(e.update(text,True,720),text)
            self.assertFalse(e.ready(690,350,False))

    def test_changed_or_low_confidence(self):
        e=Endpoint()
        for v,confidence,t in [('Верно',.85,500),('Верно',.55,600),('Да',.94,750),
                               ('Да',float('nan'),910),('Да',.98,1050)]:
            self.assertFalse(e.update(v,confidence,t))
        self.assertTrue(e.update('Да',True,1200))
        self.assertFalse(e.update('Да, нет',True,1340))
        self.assertFalse(e.ready(1300,300,False))
