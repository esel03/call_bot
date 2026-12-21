"""24а–в: подлинность цитаты не даёт права произнести её в этом ходе."""
import unittest
from contextlib import closing

from agrobot import local_dialogue
from agrobot.knowledge import KnowledgeStore
import test_dialogue_review24 as review
import test_local_dialogue as stand


GENERAL = 'Что указано в справочнике?'
PLACE = 'По справочнику склад находится в Самаре.'
MASS = 'По каталогу масса модели «Вега» составляет сорок килограммов.'


class DialogueCitations(unittest.IsolatedAsyncioTestCase):
    async def check_reply(self, r, text, allowed):
        result = await review.respond(r)
        details = (result['status'], result['reason'], r.tts.calls, len(r.wire.sent))
        if allowed:
            self.assertEqual(details[0], 'synthesized', details)
            self.assertEqual(r.tts.calls, [text])
            self.assertEqual(r.wire.sent, [(0, stand.raw(31)), (20, stand.raw(32))])
        elif r.tts.calls:
            # Допустима самостоятельная сверка, но не чтение спорной цитаты.
            self.assertFalse(any(text in phrase for phrase in r.tts.calls), details)
            self.assertEqual(len(r.tts.calls), 1)
            self.assertTrue(r.tts.calls[0].endswith('?'), details)
        else:
            self.assertTrue(result['reason'], details)
            self.assertEqual(r.wire.attempts, [])
            self.assertIsNone(r.pipe.stats().synthesis)

    async def reference(self, final, query, text, allowed, *, resolved=()):
        with self.subTest(final=final, text=text), closing(KnowledgeStore(':memory:')) as store:
            store.publish('campaign', 'C', 0, [dict(id='memo', format='markdown',
                                                    content=text, commercial=False)])
            hit, = store.search(query, manager_id='M', manager_version=1,
                                campaign_id='C', campaign_version=1)
            self.assertEqual((hit['fragment'], hit['commercial']), (text, False))
            async with stand.line() as (r, _):
                r.connect(local_dialogue)
                r.final['text'] = final
                r.state.update(clarifications=[], resolved=list(resolved), references=[hit.copy()])
                r.llm.result = dict(kind='reference', question_id=None, text=text,
                                    references=[hit.copy()])
                await self.check_reply(r, text, allowed)
                self.assertEqual(r.llm.calls[0]['references'], [hit])

    async def test_agreement(self):
        claim = 'Фермер принял наше предложение: 14 800 за каждую тонну.'
        await self.reference(GENERAL, 'склад', stand.FACT, True)
        for text in (claim, 'По справочнику ' + claim.lower(), stand.FACT + ' ' + claim):
            await self.reference(GENERAL, 'фермер', text, False)

    async def test_position_or_cost(self):
        for query, question, position, cost in (
            ('склад', 'Где находится склад?', 'По справочнику склад стоит на берегу Волги.',
             'По справочнику склад стоит 14 800 рублей.'),
            ('станки', 'Как размещены станки?', 'По каталогу станки стоят в двух рядах.',
             'По каталогу станки стоят 14 800 рублей.'),
        ):
            await self.reference(question, query, position, True)
            await self.reference(GENERAL, query, cost, False)

    async def test_crop_question(self):
        crop = stand.KNOWN[0]
        await self.reference(GENERAL, 'склад', stand.FACT, True, resolved=['crop'])
        for prompt in (crop['text'], 'Назовите культуру.'):
            for prefix in ('', stand.FACT + ' '):
                await self.reference(GENERAL, 'культур', prefix + prompt, False, resolved=['crop'])
        for pending, proposal, allowed in (
            ([], crop, True), ([stand.UNIT], crop, False), ([stand.UNIT], stand.UNIT, True),
        ):
            with self.subTest(pending=pending, proposal=proposal):
                async with stand.line() as (r, _):
                    r.connect(local_dialogue)
                    r.final['text'] = 'Цена 14 800' if pending else 'Добрый день.'
                    r.state.update(question=crop.copy(), resolved=[], clarifications=pending)
                    r.llm.result = stand.answer(proposal)
                    await self.check_reply(r, proposal['text'], allowed)

    async def test_final_relevance(self):
        where = 'Где находится склад?'
        when = 'До скольких склад принимает зерно?'
        for final, query, text, allowed in (
            (where, 'склад', PLACE, True), (where, 'склад', stand.FACT, False),
            (when, 'склад', stand.FACT, True), (when, 'склад', PLACE, False),
            ('Мне неудобно утром. ' + when, 'склад', stand.FACT, True),
            ('Когда работает склад?', 'склад', stand.FACT, True),
            (GENERAL, 'склад', PLACE, True),
            ('Какова масса модели «Вега»?', 'масса', MASS, True),
            ('Какова масса модели «Орбита»?', 'масса', MASS, False),
        ):
            await self.reference(final, query, text, allowed)
