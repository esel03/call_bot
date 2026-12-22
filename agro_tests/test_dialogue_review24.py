"""Stage 24: owner lifetime, reference semantics and streaming cleanup."""
import asyncio
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from agrobot import local_dialogue
from agrobot.knowledge import KnowledgeStore
import test_local_dialogue as stand


async def respond(r):
    result = await stand.propose(r)
    if result.get('draft'):
        result = await r.dialog.authorize(result['draft'])
    if result.get('permit'):
        result = await r.dialog.play(result['permit'])
    await stand.settle()
    await r.clock.advance(20)
    return result


class Voice(stand.Backend):
    def __init__(self, case):
        super().__init__('voice')
        self.case = case
        self.closed = threading.Event()
        self.cleanup = []

    def synthesize(self, text, cancel_event):
        self.run(text, cancel_event)
        try:
            yield self.frames[0]
            if self.case == 'inflight':
                cancel_event.wait(2)
            yield () if self.case == 'invalid_pcm' else self.frames[1]
        finally:
            self.cleanup.append(threading.get_ident())
            self.closed.set()


class DialogueReview(unittest.IsolatedAsyncioTestCase):
    async def test_owner_once(self):
        async with stand.line() as (r, pool):
            r.connect(local_dialogue)
            owner = r.dialog
            self.assertEqual((await respond(r))['status'], 'synthesized')
            self.assertEqual(r.wire.sent, [(0, stand.raw(31)), (20, stand.raw(32))])
            try:
                r.connect(local_dialogue)
            except ValueError:
                self.assertIs(r.dialog, owner)
            replay = await respond(r)
            self.assertEqual((len(r.llm.calls), len(r.tts.calls), len(r.wire.attempts)),
                             (1, 1, 2), replay)
            self.assertTrue(replay['reason'])

    async def test_reference_meaning(self):
        claim = 'Поставщик подтвердил цену 14 800 за тонну.'
        for text, query in [(stand.FACT, 'склад'), (claim, 'цену')]:
            with self.subTest(text=text), tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
                with closing(KnowledgeStore(str(Path(tmp) / 'kb.db'))) as store:
                    store.publish('campaign', 'C', 0, [dict(id='memo', format='markdown',
                                                          content=text, commercial=False)])
                    hit, = store.search(query, manager_id='M', manager_version=1,
                                        campaign_id='C', campaign_version=1)
                self.assertEqual(hit['fragment'], text)
                async with stand.line() as (r, pool):
                    r.connect(local_dialogue)
                    r.final['text'] = 'Что указано в справочнике?'
                    r.state.update(clarifications=[], resolved=[], references=[hit.copy()])
                    r.llm.result = dict(kind='reference', question_id=None, text=text,
                                        references=[hit.copy()])
                    result = await respond(r)
                    self.assertEqual(r.llm.calls[0]['references'], [hit])
                    if text == stand.FACT:
                        self.assertEqual(r.tts.calls, [text])
                        self.assertEqual(len(r.wire.sent), 2)
                    else:
                        self.assertNotIn(claim, r.tts.calls, result)
                        if not r.tts.calls:
                            self.assertTrue(result['reason'])
                            self.assertEqual(r.wire.attempts, [])
                            self.assertIsNone(r.pipe.stats().synthesis)
                        else:
                            self.assertTrue(r.tts.calls[0].endswith('?'))

    async def test_tts_finalization(self):
        for case in ('normal', 'cancelled', 'invalid_pcm', 'tts_timeout', 'inflight'):
            with self.subTest(case=case):
                timeout = 250 if case in ('tts_timeout', 'inflight') else 1500
                async with stand.line(timeout=timeout) as (r, pool):
                    r.tts = Voice(case)
                    r.connect(local_dialogue)
                    async with stand.blocked(pool) as (_, first):
                        workers = {first[1], await pool.run(threading.get_ident)}
                    draft = (await stand.propose(r))['draft']
                    permit = (await r.dialog.authorize(draft))['permit']
                    waiting, resume = asyncio.Event(), asyncio.Event()
                    wait_space = r.pipe.wait_space

                    async def delayed_space(*key):
                        if r.pipe.stats().synthesis.first_ready_ms is not None:
                            waiting.set()
                            await resume.wait()
                        return await wait_space(*key)

                    if case in ('cancelled', 'tts_timeout'):
                        r.pipe.wait_space = delayed_space
                    task = asyncio.create_task(r.dialog.play(permit))
                    if case == 'cancelled':
                        try:
                            await asyncio.wait_for(waiting.wait(), 1)
                            self.assertTrue(await r.dialog.cancel(permit['response_id'], 7))
                        finally:
                            resume.set()
                    result = await task
                    if case == 'normal':
                        self.assertEqual(result['status'], 'synthesized')
                    else:
                        self.assertEqual(result['reason'], 'tts_timeout' if case == 'inflight' else case)
                        self.assertTrue(r.tts.signal.is_set())
                        if case == 'tts_timeout':
                            self.assertTrue(waiting.is_set())
                        await r.clock.advance(40)
                        self.assertNotIn(stand.raw(32), r.wire.attempts)
                    self.assertTrue(await asyncio.to_thread(r.tts.closed.wait, 1))
                    self.assertEqual(len(r.tts.cleanup), 1)
                    self.assertIn(r.tts.cleanup[0], workers,
                                  f'backend finally: loop={threading.get_ident()}')
