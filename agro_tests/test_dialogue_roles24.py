"""24в, R-076: пространственное дополнение и подлежащее в расписании."""
import unittest

import test_dialogue_citations24 as citations


class DialogueRoles(unittest.IsolatedAsyncioTestCase):
    reference = citations.DialogueCitations.reference
    check_reply = citations.DialogueCitations.check_reply

    async def test_place_capitalization(self):
        for place in ('Самаре', 'Самарской области', 'Самарской Области',
                      'Краснодарском крае', 'Республике Татарстан', 'республике Татарстан'):
            await self.reference('Где находится склад?', 'склад',
                                 f'Склад находится в {place}.', True)

        for allowed, complements in (
            (True, ('в двух рядах', 'на берегу Волги', 'в городе Самаре',
                    'в Самарской области', 'в Краснодарском крае')),
            (False, ('в рублях', 'в Рублях', 'в РУБЛЯХ', 'в евро', 'в Евро', 'в ЕВРО')),
        ):
            for complement in complements:
                await self.reference('Как размещены станки?', 'станки',
                                     f'Станки стоят {complement}.', allowed)

    async def test_hours_subject_role(self):
        for noun in ('Склад', 'Завод', 'Аккредитив', 'Промокод', 'Договор'):
            allowed = noun in ('Склад', 'Завод')
            for name in ('', ' «Вега»'):
                for verb in ('работает', 'открыт'):
                    text = f'{noun}{name} {verb} до 16:00.'
                    specific = f'До скольких {noun.lower()}{name} {verb}?'
                    for final in (citations.GENERAL, specific):
                        await self.reference(final, noun.lower(), text, allowed)
