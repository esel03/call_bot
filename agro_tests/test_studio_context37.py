"""Предложение партии и справочный вопрос в локальной голосовой проверке."""

import unittest

from agrobot.offer_context import _offer_focus, _offer_question_valid


class StudioOfferContextTests(unittest.TestCase):
    def test_quantity_in_words_and_digits_is_already_named(self):
        for phrase in ('Предлагаю пшеницу. Объём двенадцать тонн.',
                       'Продаём ячмень, 8,5 т.', 'Предлагаем 300 кг кукурузы.'):
            with self.subTest(phrase=phrase):
                self.assertEqual(_offer_focus(phrase, []), 'quality')

    def test_correction_selects_another_missing_detail(self):
        history = [dict(user='Предлагаю пшеницу. Объём 12 тонн.', assistant='Какого качества зерно?')]
        self.assertEqual(_offer_focus('Поправка. Объем 15 тонн.', history), 'shipment')
        self.assertFalse(_offer_question_valid('Какого качества зерно?', 'shipment', history))
        self.assertTrue(_offer_question_valid('Как планируете отгрузить партию?', 'shipment', history))

    def test_no_carry_from_assistant_or_other_topic(self):
        correction = 'Уточняю. Объём восемнадцать тонн.'
        self.assertIsNone(_offer_focus(correction, []))
        for phrase in ('Сколько стоит пшеница?', 'Предлагаю пшеницу и сою.',
                       'Предлагаю зерно.', 'Не продаю пшеницу.', 'Отменяю запрос.'):
            with self.subTest(phrase=phrase):
                self.assertIsNone(_offer_focus(correction, [dict(user=phrase, assistant='А сорт пшеницы?')]))

    def test_price_queries_and_multiple_lots_stay_separate(self):
        for phrase in ('Сколько стоит пшеница и ячмень?', 'Цена на зерно',
                       'Предлагаю 30 тонн пшеницы, какая цена?', 'Предлагаю 30 т сои и 5 т ржи.'):
            with self.subTest(phrase=phrase):
                self.assertIsNone(_offer_focus(phrase, []))

    def test_supplied_quality_is_not_requested_again(self):
        self.assertEqual(_offer_focus('Продаю ячмень. Сорт известен, двадцать тонн.', []), 'shipment')
        self.assertFalse(_offer_question_valid('Какой объём и класс зерна?', 'quality', []))
        self.assertFalse(_offer_question_valid('Как называется эта неизвестная культура?', 'quality', []))

    def test_a_different_crop_is_not_a_correction_to_previous_lot(self):
        history = [dict(user='Продаю партию пшеницы, 4 т.', assistant='Какой сорт?')]
        self.assertIsNone(_offer_focus('Поправка, 10 тонн ржи.', history))
        self.assertEqual(_offer_focus('Предлагаю 10 тонн ржи.', history), 'quality')
