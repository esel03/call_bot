"""25a,c–g: регрессии первой проверки адресного перебивания."""
import asyncio
import unittest
from unittest.mock import patch

import test_local_dialogue as stand
from agrobot import local_dialogue
from agrobot.audio_frames import SLIN16
from agrobot.audio_pipeline import InferencePool
from agrobot.interruption_target import PlaybackKey
from agrobot.media import MediaSession, MediaWebSocket
from test_audio_pipeline import Clock, Wire, pcm, raw, settle
from test_interruption_integration import feed, permit
from test_speech_integration import VOICE, QUIET, revision, select


PRICE = 'нет, 13 000 ₽/т'
OLD = dict(question_id='old', table_key='grain', item_id='B', field='price',
           source='b', text='Ячмень, 12 500 ₽/т, верно?')


def player(r):
    empty = asyncio.Event()
    empty.set()

    async def wait_empty(response_id, epoch):
        await empty.wait()
        return True

    r.wire.wait_empty = wait_empty
    return empty


class Review25(unittest.IsolatedAsyncioTestCase):
    async def test_unconfirmed(self):
        socket = Wire(Clock())
        socket.scope = {}
        media = MediaSession('A', MediaWebSocket(socket), SLIN16,
                             supports_flush=True, passthrough=False)
        try:
            self.assertTrue(media.begin('old', 7))
            self.assertTrue(await media.sendAudio('old', 7, 0, pcm(31)))
            cleared = await media.clearAudio('old', 7)
            self.assertIn('FLUSH_MEDIA', socket.commands)
            self.assertEqual((cleared, media.begin('next', 8)), (False, False), media.diagnostics)
            self.assertTrue(media.diagnostics)
        finally:
            await media.close()

    async def test_vad(self):
        for workers, pending, peers in [(2, 1, 0), (1, 1, 0), (1, 0, 0), (2, 1, 1)]:
            with self.subTest(workers=workers, pending=pending, peers=peers):
                pool = InferencePool(workers, pending)
                with patch.object(stand, 'InferencePool', return_value=pool):
                    async with stand.line(timeout=5000) as (r, _), stand.line('B', timeout=5000) as (b, _):
                        tasks = []
                        try:
                            for who in [r, b][:1 + peers]:
                                who.connect(local_dialogue)
                                who.llm.release.clear()
                                tasks.append(asyncio.create_task(stand.propose(who)))
                                self.assertTrue(await asyncio.to_thread(who.llm.entered.wait, 1))
                            tasks.append(asyncio.create_task(feed(r, VOICE, 0)))
                            await settle()
                            self.assertTrue(any(e.kind == 'rx' for e in r.pipe.stats().trace))
                            self.assertTrue(await asyncio.to_thread(r.llm.signal.wait, .5), r.events)
                            self.assertFalse(r.calls or r.wire.closed)
                            if peers:
                                self.assertFalse(b.llm.signal.is_set())
                        finally:
                            r.llm.release.set()
                            b.llm.release.set()
                            await asyncio.gather(*tasks, return_exceptions=True)

    async def correction(self, r, *, delayed=False, speech=False, **changes):
        empty = player(r)
        if delayed:
            empty.clear()
        r.connect(local_dialogue)
        r.state.update(question=OLD.copy(), clarifications=[], resolved=[])
        r.llm.result = stand.answer(OLD)
        old = await permit(r)
        self.assertEqual((await r.dialog.play(old))['status'], 'synthesized')
        await settle()
        self.assertEqual(r.wire.attempts, [raw(31)])
        if speech:
            r.model.ready = True
            r.model.tail = [revision(text=PRICE)]
            await feed(r, VOICE, 0)
            for _ in range(20):
                await feed(r, QUIET)
            r.final, = select(r.events, 'final')
        else:
            self.assertTrue(r.pipe.interrupt(PlaybackKey('A', 't1', old['response_id'], 7),
                                             speech_started_ms=0))
            r.final = dict(r.final, turn_id='correction', text=PRICE, playback_epoch=8)
        await settle()
        self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])
        self.assertEqual(select(r.dialog.trace, 'interrupted')[0]['question_id'], 'old')
        source = dict(turn_id='correction', text=PRICE, revision=3)
        q = dict(OLD, question_id='check', source=source, text='Ячмень, 13 000 ₽/т, верно?')
        q.update(changes)
        r.state.update(turn_id='correction', revision=3, final_text=PRICE, playback_epoch=8, question=q)
        r.llm.result = stand.answer(q)
        r.tts.frames = [pcm(71)]
        return empty

    async def test_handoff(self):
        async with stand.line() as (r, _):
            await self.correction(r, speech=True)
            result = await stand.propose(r)
            self.assertIn('draft', result, (r.final, result))
            new = (await r.dialog.authorize(result['draft']))['permit']
            self.assertEqual((new['playback_epoch'], new['question_id']), (8, 'check'))
            self.assertEqual((await r.dialog.play(new))['status'], 'synthesized')
            await settle()
            self.assertEqual(r.wire.attempts, [raw(31), raw(71)])

    async def test_address(self):
        for change in [{}, dict(field='amount'), dict(field='amount', source='b'),
                       dict(item_id='W'), dict(source='b'), dict(text=OLD['text']),
                       dict(text='Ячмень, 12 500 или 13 000 ₽/т, верно?')]:
            with self.subTest(change=change):
                async with stand.line() as (r, _):
                    await self.correction(r, **change)
                    result = await stand.propose(r)
                    checked = [e['question_id'] for e in select(r.dialog.trace, 'draft_checked')]
                    self.assertEqual(('draft' in result, checked),
                                     (False, ['old']) if change else (True, ['old', 'check']))
                    self.assertEqual(r.tts.calls, [OLD['text']])

    async def test_flush_retry(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                async with stand.line() as (r, _):
                    empty = await self.correction(r, delayed=True)
                    new = await permit(r)
                    playing = asyncio.create_task(r.dialog.play(new))
                    try:
                        await settle()
                        self.assertEqual(r.tts.calls, [OLD['text']])
                        self.assertIn('gateway', r.pipe.interruptions[0].report()['missing'])
                        if stale:
                            r.state['can_speak'] = False
                    finally:
                        empty.set()
                    first = await playing
                    await settle()
                    retry = await r.dialog.play(new)
                    duplicate = await stand.propose(r)
                    if 'draft' in duplicate:
                        auth = await r.dialog.authorize(duplicate['draft'])
                        if 'permit' in auth:
                            await r.dialog.play(auth['permit'])
                    await r.dialog.play(new)
                    await settle()
                    self.assertEqual(r.wire.attempts, [raw(31)] if stale else [raw(31), raw(71)],
                                     (first, retry, duplicate))
                    self.assertEqual(len(r.tts.calls), 1 if stale else 2)
                    self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])

    async def test_precommit(self):
        for epoch in (8, 7):
            with self.subTest(epoch=epoch):
                async with stand.line(timeout=5000) as (r, _):
                    r.connect(local_dialogue)
                    released = []
                    self.assertTrue(r.pipe.commit('prior', 'sent', 7, release=released.append))
                    self.assertTrue(r.pipe.enqueue('sent', 7, 0, pcm(41)))
                    self.assertTrue(r.pipe.end('sent', 7, 0))
                    await settle()
                    self.assertEqual(released, ['sent'])
                    r.llm.release.clear()
                    task = asyncio.create_task(stand.propose(r))
                    try:
                        self.assertTrue(await asyncio.to_thread(r.llm.entered.wait, 1))
                        rid = select(r.dialog.trace, 'generate')[0]['response_id']
                        self.assertTrue(await r.dialog.cancel(rid, 7))
                        self.assertNotIn('draft', await task)
                        mark, = [e for e in r.pipe.stats().trace if e.kind == 'interrupted']
                        self.assertEqual((mark.response_id, mark.epoch, mark.new_epoch), (rid, 7, 8))
                        self.assertEqual(r.wire.commands, [])
                        self.assertEqual(r.wire.attempts, [raw(41)])
                        self.assertEqual(r.pipe.commit('next', 'different', epoch), epoch == 8)
                    finally:
                        r.llm.release.set()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_receiver(self):
        async with stand.line() as (r, _):
            player(r)
            for epoch in (7, 8):
                self.assertTrue(r.pipe.commit('t', 'r', epoch))
                self.assertTrue(r.pipe.enqueue('r', epoch, 0, pcm(epoch)))
                await settle()
                self.assertTrue(r.pipe.interrupt(PlaybackKey('A', 't', 'r', epoch),
                                                 speech_started_ms=r.clock.now))
                await r.clock.advance(100)
            old, new = r.pipe.interruptions
            self.assertEqual([x.report()['tail_ms'] for x in (old, new)], [None, None])
            # Соглашение интеграции: метки дорожки подаются в pipeline, не в отчёт.
            observe = getattr(r.pipe, 'observe_audible', None)
            self.assertTrue(callable(observe), 'нет адресного входа дорожки получателя')
            observe(new.key, 140)
            observe(old.key, 90)
            observe(old.key, 60)
            for key in [PlaybackKey('B', 't', 'r', 7), PlaybackKey('A', 'x', 'r', 7),
                        PlaybackKey('A', 't', 'x', 7), PlaybackKey('A', 't', 'r', 9)]:
                observe(key, 190)
            self.assertEqual([(x.report()['last_audible_ms'], x.report()['tail_ms'])
                              for x in (old, new)], [(90, 90), (140, 40)])
            self.assertEqual(r.wire.attempts, [raw(7), raw(8)])
