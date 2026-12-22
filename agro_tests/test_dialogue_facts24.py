"""24в: проверка роли слов в подлинной цитате и запроса во всём финале."""
import unittest

import test_dialogue_citations24 as citations
import test_local_dialogue as stand


GENERAL = citations.GENERAL
MASS_QUERY = 'Какова масса модели «Вега»?'
WHERE = 'Где находится склад?'
WHEN = 'До скольких склад принимает зерно?'


class DialogueFacts(unittest.IsolatedAsyncioTestCase):
    # Только фикстуры: отдельные KnowledgeStore, линия и subTest на каждую пару.
    reference = citations.DialogueCitations.reference
    check_reply = citations.DialogueCitations.check_reply

    async def test_acceptance_object(self):
        for item in ('зерно', 'цену', 'оферту', 'договор', 'нечто'):
            text = f'Завод принимает {item} до 16:00.'
            await self.reference(GENERAL, 'завод', text, item == 'зерно')

    async def test_place_role(self):
        for place in ('Самаре', 'Ростове-на-Дону', 'Крыму', 'Нижнем Новгороде'):
            text = f'По справочнику склад находится в {place}.'
            await self.reference(WHERE, 'склад', text, True)
        await self.reference(WHERE, 'склад', 'Склад находится в Крыму.', True)
        for complement in ('двух рядах', 'рублях', 'валюте'):
            await self.reference('Как размещены станки?', 'станки',
                                 f'Станки стоят в {complement}.', complement == 'двух рядах')

    async def test_interrogative_subject(self):
        for predicate, query, noun, pronoun in (
            ('находится в Самаре', 'самаре', 'Склад', 'Кто'),
            ('находится на складе', 'складе', 'Зерно', 'Что'),
            ('работает до 16:00', 'работает', 'Склад', 'Кто'),
        ):
            for subject in (noun, pronoun):
                for start in (subject, 'По справочнику ' + subject.lower()):
                    await self.reference(GENERAL, query, f'{start} {predicate}',
                                         subject == noun, resolved=['crop'])

    async def test_final_clauses(self):
        for request, query, correct, wrong in (
            (WHERE, 'склад', citations.PLACE, [stand.FACT]),
            (WHEN, 'склад', stand.FACT, [citations.PLACE]),
            (MASS_QUERY, 'модели', citations.MASS,
             ['Масса модели «Орбита» составляет сорок килограммов.',
              'Длина модели «Вега» составляет сорок метров.']),
        ):
            for final in (f'{request} {GENERAL}', f'{GENERAL} {request}'):
                await self.reference(final, query, correct, True)
                for text in wrong:
                    await self.reference(final, query, text, False)
        for final in (f'{WHERE} {WHEN}', f'{WHEN} {WHERE}'):
            for text in (citations.PLACE, stand.FACT):
                await self.reference(final, 'склад', text, False)
        for final in (GENERAL, 'Мне неудобно утром. ' + WHERE, 'Мне неудобно утром.'):
            await self.reference(final, 'склад', citations.PLACE, final != 'Мне неудобно утром.')

    async def test_measure_value(self):
        for value in ('сорок', '40', 'сколько', 'несколько', 'неизвестно'):
            text = f'Масса модели «Вега» составляет {value} килограммов.'
            await self.reference(MASS_QUERY, 'масса', text, value in ('сорок', '40'))
