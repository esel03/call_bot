"""24в: действующая справка не ограничена расписаниями."""
import unittest
from contextlib import closing

from agrobot import local_dialogue
from agrobot.knowledge import KnowledgeStore
import test_dialogue_review24 as review
import test_local_dialogue as stand


class DialogueTopics(unittest.IsolatedAsyncioTestCase):
    async def test_reference_topics(self):
        cases = (
            ('Когда работает склад?', 'склад', stand.FACT),
            ('Где находится склад?', 'склад', 'По справочнику склад находится в Самаре.'),
            ('Какова масса модели «Вега»?', 'масса',
             'По каталогу масса модели «Вега» составляет сорок килограммов.'),
        )
        for question, query, text in cases:
            with self.subTest(question=question), closing(KnowledgeStore(':memory:')) as store:
                store.publish('campaign', 'C', 0, [dict(id='memo', format='markdown',
                                                       content=text, commercial=False)])
                hit, = store.search(query, manager_id='M', manager_version=1,
                                    campaign_id='C', campaign_version=1)
                self.assertEqual(hit['fragment'], text)
                async with stand.line() as (r, _):
                    r.connect(local_dialogue)
                    r.final['text'] = question
                    r.state.update(clarifications=[], resolved=[], references=[hit.copy()])
                    r.llm.result = dict(kind='reference', question_id=None, text=text,
                                        references=[hit.copy()])
                    result = await review.respond(r)
                    self.assertEqual(r.llm.calls[0]['references'], [hit])
                    self.assertEqual((result['status'], r.tts.calls, r.wire.sent),
                                     ('synthesized', [text], [(0, stand.raw(31)),
                                                              (20, stand.raw(32))]), result)
