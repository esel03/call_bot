"""25f, 25d: смена основания сверки и поздняя привязка начала речи."""
import asyncio
import unittest

import test_local_dialogue as stand
from agrobot import local_dialogue
from agrobot.interruption_target import PlaybackKey
from test_audio_pipeline import pcm, raw, settle
from test_interruption_integration import permit
from test_interruption_review25 import OLD, PRICE, player
from test_speech_integration import VOICE, select


class Race25(unittest.IsolatedAsyncioTestCase):
    async def test_correction_interruption(self):
        self.hit = stand.lookup()
        source = dict(turn_id='correction', revision=3, text=PRICE)
        good = dict(OLD, question_id='check', source=source, text='Ячмень, 13 000 ₽/т, верно?')
        changes = [{}, dict(item_id='W'), dict(field='amount'), dict(table_key='other'),
                   dict(source=dict(source, revision=2)), dict(text=OLD['text'])]
        for phase in ('abort', 'llm', 'draft', 'permit'):
            for delayed in (False, True):
                for change in changes:
                    with self.subTest(phase=phase, delayed=delayed, change=change):
                        async with stand.line(timeout=5000) as (r, _):
                            await self.correction(r, phase, delayed, good, change)

    async def correction(self, r, phase, delayed, good, change):
        empty = player(r)
        r.connect(local_dialogue)
        r.state.update(question=OLD.copy(), clarifications=[], resolved=[])
        r.llm.result = stand.answer(OLD)
        old = await permit(r)
        rid = old['response_id']
        self.assertEqual((await r.dialog.play(old))['status'], 'synthesized')
        await settle()
        frames = [raw(31)]
        if phase != 'abort':
            await r.clock.advance(20)
            frames.append(raw(32))
            self.assertEqual(select(r.dialog.trace, 'sent')[0]['response_id'], rid)
        self.assertEqual(r.wire.attempts, frames)
        r.final = dict(r.final, turn_id='correction', text=PRICE, playback_epoch=8)
        q = good | change
        r.state.update(turn_id='correction', final_text=PRICE, playback_epoch=8, question=q,
                       references=[self.hit.copy()])
        r.llm.result = stand.answer(q)
        r.tts.frames = [pcm(71)]
        if delayed:
            empty.clear()
        if phase == 'llm':
            r.llm.entered.clear()
            r.llm.release.clear()
        task = asyncio.create_task(stand.propose(r))
        try:
            if phase == 'llm':
                self.assertTrue(await asyncio.to_thread(r.llm.entered.wait, 1))
                self.assertTrue(await r.dialog.cancel(rid, 7))
                r.llm.release.set()
            if phase == 'abort' and delayed:
                await settle()
                self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])
                self.assertFalse(task.done())
                empty.set()
            proposal = await task
            if phase == 'draft':
                self.assertIn('draft', proposal)
                self.assertTrue(await r.dialog.cancel(rid, 7))
            auth = await r.dialog.authorize(proposal['draft']) if 'draft' in proposal else {}
            if phase == 'permit':
                self.assertIn('permit', auth)
                self.assertTrue(await r.dialog.cancel(rid, 7))
            if not change:
                self.assertIn('permit', auth, proposal)
            if 'permit' in auth:
                task = asyncio.create_task(r.dialog.play(auth['permit']))
                await settle()
                if not empty.is_set():
                    self.assertEqual(r.tts.calls, [OLD['text']])
                empty.set()
                played = await task
        finally:
            empty.set()
            r.llm.release.set()
            await asyncio.gather(task, return_exceptions=True)
        await r.clock.advance(20)
        self.assertEqual([e['question_id'] for e in select(r.dialog.trace, 'interrupted')], ['old'])
        self.assertEqual(r.pipe.minimum_epoch, 8)
        if change:
            checked = [e['question_id'] for e in select(r.dialog.trace, 'draft_checked')]
            late = phase in ('draft', 'permit')
            self.assertEqual((len(r.llm.calls), checked, 'draft' in proposal, 'permit' in auth,
                              len(r.tts.calls), len(r.wire.attempts)),
                             (1 if phase == 'abort' else 2, ['old', 'check'] if late else ['old'],
                              late, phase == 'permit', 1, len(frames)))
            self.assertEqual(r.wire.attempts, frames)
            if phase != 'abort':
                conflict = await stand.propose(r, text='нет, 14 000 ₽/т')
                self.assertEqual(conflict.get('reason'), 'conflicting_final')
            r.state['question'] = good.copy()
            r.llm.result = stand.answer(good)
            retry = await stand.propose(r)
            self.assertIn('draft', retry)
            self.assertEqual(r.llm.calls[-1]['references'], [])
            auth = await r.dialog.authorize(retry['draft'])
            self.assertIn('permit', auth)
            played = await r.dialog.play(auth['permit'])
        self.assertEqual(played['status'], 'synthesized')
        self.assertFalse(await r.dialog.cancel(rid, 7))
        self.assertEqual((await stand.propose(r)).get('reason'), 'duplicate_final')
        self.assertNotEqual((await r.dialog.play(auth['permit']))['status'], 'synthesized')
        await r.clock.advance(20)
        self.assertEqual(r.tts.calls, [OLD['text'], good['text']])
        self.assertEqual(r.wire.attempts, frames + [raw(71)])
        self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])
        if phase == 'abort':
            self.assertEqual(r.llm.calls[-1]['references'], [])

    async def test_receiver_before_capture(self):
        for first in ('receiver', 'vad'):
            for at, tail in ((90, None), (100, 0), (110, 10)):
                with self.subTest(first=first, at=at):
                    async with stand.line() as (r, _):
                        player(r)
                        key = PlaybackKey('A', 't', 'r', 7)
                        self.assertTrue(r.pipe.commit('t', 'r', 7))
                        self.assertTrue(r.pipe.enqueue('r', 7, 0, pcm(31)))
                        await r.clock.advance(100)
                        r.wire.input.put_nowait(VOICE)
                        await settle()
                        frame = r.pipe.pop_rx()
                        self.assertEqual(frame.received_ms, 100)
                        self.assertIn(key, frame.targets)
                        self.assertTrue(await r.pipe.cancel('r', 7))
                        await r.clock.advance(20)
                        trace, = r.pipe.interruptions
                        self.assertIsNone(trace.report()['speech_started_ms'])
                        if first == 'receiver':
                            r.pipe.observe_audible(key, at)
                        self.assertEqual(r.pipe.speech_started(frame), 8)
                        if first == 'vad':
                            r.pipe.observe_audible(key, at)
                        report = trace.report()
                        self.assertEqual((report['speech_started_ms'], report['last_audible_ms'],
                                          report['tail_ms']), (100, None if tail is None else at, tail))
                        self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])
