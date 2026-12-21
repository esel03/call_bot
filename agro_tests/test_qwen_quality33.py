"""33.1 OWNER-QUALITY: вход интерпретации и допустимые варианты до генерации.

Выбор самой Qwen и проверку её ответа выполняет отдельный прогон на GPU.
"""

import unittest
from copy import deepcopy

from agrobot.understanding import Target, request_for, response_schema, validate


def choices(schema, field):
    """Значения закрытого поля JSON Schema без зависимости от порядка ветвей."""
    result = set()
    if isinstance(schema, dict):
        prop = schema.get('properties', {}).get(field, {})
        result.update(prop.get('enum', ()))
        if 'const' in prop:
            result.add(prop['const'])
        for child in schema.values():
            result.update(choices(child, field))
    elif isinstance(schema, list):
        for child in schema:
            result.update(choices(child, field))
    return result


class QwenContract(unittest.TestCase):
    def test_final_keeps_withdrawal(self):
        targets = {'bins': Target('Наличие тары', {'size': {'большие': 'L', 'малые': 'S'}})}
        context = 'Раньше обсуждали малые ящики.'
        direct = 'Есть ли большие ящики?'
        for case, text in [('direct', direct), ('withdrawn', direct + ' Снимаю вопрос.'),
                           ('quoted', 'На табличке написано «' + direct + '»'),
                           ('again', direct)]:
            with self.subTest(case=case):
                request = request_for(text, context, targets)
                self.assertEqual(request['task'], 'interpret')
                self.assertEqual(request['text'], text)
                self.assertEqual(request['context'], context)
                self.assertTrue({'expected', 'answer', 'items', 'kind'}.isdisjoint(request))
                # Одинаковые слова каталога не являются готовым решением о намерении.
                schema = response_schema(request)
                self.assertEqual(choices(schema, 'kind'), {'read', 'clarify'})
                self.assertEqual(choices(schema, 'size'), {'большие'})
                with self.assertRaises(ValueError):
                    validate(request, text, targets)

    def test_replacement_has_separate_evidence(self):
        targets = {'paper': Target('Наличие бумаги', {'finish': {'Сатин': 'S', 'Лён': 'L'}})}
        active = 'Проверьте наличие бумаги Лён.'
        for previous in ('', 'Запрос про бумагу Сатин отменяю. '):
            with self.subTest(previous=previous):
                text = previous + active
                schema = response_schema(request_for(text, '', targets))
                self.assertIn('read', choices(schema, 'kind'))
                self.assertIn('Лён', choices(schema, 'finish'))
                # Свободная цитата допускает отдельный фрагмент. Если выбор закрыт,
                # validate отвергнет каждую цитату, где одновременно есть оба сорта.
                quotes = choices(schema, 'quote')
                self.assertTrue(
                    not quotes or any(q in text and 'Лён' in q and 'Сатин' not in q for q in quotes),
                    f'Нельзя процитировать действующую просьбу без отозванного сорта: {quotes}',
                )

    def test_private_values_stay_local(self):
        text = 'Проверьте режим Берилл.'
        aliases = {'Берилл': 'local_rule_51', 'Слюда': 'local_rule_72'}
        targets = {'mode': Target('Доступность режима', {'code': aliases})}
        first = request_for(text, '', targets)
        saved = deepcopy(first)
        grammar = response_schema(first)
        self.assertCountEqual(first['targets']['mode']['fields']['code'], ['Берилл', 'Слюда'])
        # Смена внутренних значений при прежних словах не даёт модели подсказку.
        aliases.update({'Берилл': 0, 'Слюда': False})
        second = request_for(text, '', targets)
        self.assertEqual(second, saved)
        self.assertEqual(response_schema(second), grammar)
        self.assertIs(type(aliases['Берилл']), int)
        self.assertIs(aliases['Слюда'], False)
        del aliases['Берилл']
        current = request_for(text, '', targets)
        self.assertEqual(choices(response_schema(current), 'kind'), {'clarify'})
        self.assertEqual(first, saved)
        self.assertEqual(response_schema(first), grammar)
        self.assertEqual(choices(grammar, 'code'), {'Берилл'})

    def test_two_positions(self):
        for field in ('grade', 'class_id'):
            for reverse in (False, True):
                with self.subTest(field=field, reverse=reverse):
                    targets = {
                        'east': Target('Остаток восточного склада', {
                            'store': {'Восток': 'E'}, field: {'первый': 1}}),
                        'west': Target('Остаток западного склада', {
                            'store': {'Запад': 'W'}, 'grade': {'второй': 2}}),
                    }
                    parts = ['Восток, первый сорт', 'Запад, второй сорт']
                    if reverse:
                        parts.reverse()
                    text = 'Сравните остатки: ' + ' и '.join(parts) + '.'
                    request = request_for(text, '', targets)
                    self.assertEqual(request['text'], text)
                    self.assertEqual(request['targets'], {
                        'east': {'kind': 'read', 'label': 'Остаток восточного склада',
                                 'fields': {'store': ['Восток'], field: ['первый']}},
                        'west': {'kind': 'read', 'label': 'Остаток западного склада',
                                 'fields': {'store': ['Запад'], 'grade': ['второй']}},
                    })
                    schema = response_schema(request)
                    self.assertEqual(choices(schema, 'target'), {'east', 'west'})
                    self.assertEqual(choices(schema, 'kind'), {'read', 'clarify'})
                    self.assertEqual(choices(schema, field),
                                     {'первый', 'второй'} if field == 'grade' else {'первый'})
                    if field != 'grade':
                        self.assertEqual(choices(schema, 'grade'), {'второй'})

    def test_literal_scope(self):
        targets = {
            'stock': Target('Наличие кассеты', {'series': {'Т-6': 'short'}}),
            'hold': Target('Предложить резерв кассеты', {
                'series': {'Т-60': 'long'}, 'term': {'сутки': 1}}, 'propose'),
        }
        context = 'Обсуждались Т-6 и Т-60 на сутки.'
        for turn, (text, kinds, keys) in enumerate([
            ('Есть ли Т-6?', {'read'}, {'stock'}),
            ('Отложите Т-60 на сутки.', {'propose'}, {'hold'}),
            ('Отложите Т-60.', set(), set()),
            ('Есть ли Т-6.2?', set(), set()),
            ('Есть ли Т-6_А?', set(), set()),
            ('Есть ли Т-6-А?', set(), set()),
            ('Есть ли Т-6?', {'read'}, {'stock'}),
        ], 1):
            with self.subTest(turn=turn, text=text):
                schema = response_schema(request_for(text, context, targets))
                self.assertEqual(choices(schema, 'kind'), kinds | {'clarify'})
                self.assertEqual(choices(schema, 'target'), keys)

    def test_invalid_scope(self):
        text = 'Уточните остаток меди.'
        stock = Target('Остаток', {'metal': {'меди': 'Cu'}})
        target = Target('Расфасовка', {'unit': {'лист': 1}})
        targets = {'stock': stock, 'pack': target}
        control = request_for(text, '', targets)
        for case, utterance, other in [
            ('empty', '', target), ('list', [text], target),
            ('action', text, Target(target.label, target.slots, 'execute')),
            ('empty_fields', text, Target(target.label, {})),
            ('list_instead_of_catalog', text, Target(target.label, {'unit': ['лист']})),
            ('empty_literal', text, Target(target.label, {'unit': {'': 1}})),
            ('empty_value', text, Target(target.label, {'unit': {'лист': ''}})),
            ('list_value', text, Target(target.label, {'unit': {'лист': [1]}})),
            ('missing_value', text, Target(target.label, {'unit': {'лист': None}})),
        ]:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    request_for(utterance, '', {'stock': stock, 'pack': other})
                self.assertEqual(request_for(text, '', targets), control)
