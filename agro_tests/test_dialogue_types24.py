"""24в: типы аргументов справочного утверждения (R-076, V-08)."""
import unittest
from contextlib import closing

from agrobot import local_dialogue
from agrobot.knowledge import KnowledgeStore
import test_dialogue_citations24 as citations
import test_local_dialogue as stand


WHERE = 'Где находится склад?'


class DialogueTypes(unittest.IsolatedAsyncioTestCase):
    reference = citations.DialogueCitations.reference
    check_reply = citations.DialogueCitations.check_reply

    async def test_bare_name(self):
        for final in (WHERE, citations.GENERAL):
            for place in ('Самаре', 'Ростове-на-Дону', 'Нижнем Новгороде', 'Крыму'):
                await self.reference(final, 'склад', f'Склад находится в {place}.', True)
            for verb, state in (('находится', 'залоге банка'),
                                ('находится', 'стадии ликвидации'),
                                ('расположен', 'залоге банка'),
                                ('размещён', 'стадии ликвидации')):
                text = f'Склад {verb} в {state}.'
                for claim in (text, text.upper(), f'Склад {verb} в {state.title()}.'):
                    await self.reference(final, 'склад', claim, False)

    async def test_measure_object(self):
        for attribute, value in (('Масса', 'сорок килограммов'), ('Длина', 'два метра')):
            for noun in ('модели «Вега»', 'груза', 'изделия', 'оборудования',
                         'чего', 'кого', 'чьего', 'какого', 'которого', 'неизвестно',
                         'модели', 'договора'):
                allowed = noun in ('модели «Вега»', 'груза', 'изделия', 'оборудования')
                await self.reference(citations.GENERAL, attribute.lower(),
                                     f'{attribute} {noun} составляет {value}', allowed)
            final = f'Какова {attribute.lower()} модели «Вега»?'
            for model in ('Вега', 'Орбита'):
                await self.reference(final, 'модели',
                                     f'{attribute} модели «{model}» составляет {value}',
                                     model == 'Вега')

    async def test_geographic_complement(self):
        for allowed, places in (
            (True, ('Самарской области', 'Краснодарском крае', 'Республике Татарстан',
                    'городе Самаре')),
            (False, ('области Высокого Риска', 'Высокого Риска области')),
        ):
            for place in places:
                text = f'Склад находится в {place}.'
                for claim in (text, text.upper()):
                    await self.reference(WHERE, 'склад', claim, allowed)

    async def test_location_subject(self):
        for noun in ('Станок', 'Груз', 'Дорого', 'Дёшево'):
            await self.reference(citations.GENERAL, 'складе', f'{noun} стоит на складе.',
                                 noun in ('Станок', 'Груз'))

    async def test_nominal_assertion(self):
        for final, query, text, allowed in (
            ('Где вход?', 'вход', 'Вход со двора.', True),
            ('Где согласие?', 'согласие', 'Согласие от поставщика.', False),
        ):
            with self.subTest(text=text), closing(KnowledgeStore(':memory:')) as store:
                store.publish('campaign', 'C', 0, [dict(id='memo', format='markdown',
                                                        content=text, commercial=False)])
                hit, = store.search(query, manager_id='M', manager_version=1,
                                    campaign_id='C', campaign_version=1)
                self.assertEqual((hit['fragment'], hit['commercial'], hit['version']),
                                 (text, False, 1))
                async with stand.line() as (r, _):
                    r.connect(local_dialogue)
                    r.final['text'] = final
                    basis = dict(purpose='neutral_fact', final=r.final.copy(), reference=hit.copy())
                    r.state.update(clarifications=[], resolved=[], references=[hit.copy()],
                                   reference_basis=basis)
                    r.llm.result = dict(kind='reference', question_id=None, text=text,
                                        references=[hit.copy()])
                    await self.check_reply(r, text, allowed)
