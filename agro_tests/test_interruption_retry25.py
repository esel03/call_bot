"""25a,c,e: продолжение распознавания, точная эпоха и полный финал VТ3."""
import asyncio
import unittest
from unittest.mock import patch

import test_local_dialogue as stand
from agrobot import local_dialogue
from agrobot.audio_pipeline import InferencePool
from agrobot.interruption_target import PlaybackKey
from test_audio_pipeline import pcm, raw, settle
from test_interruption_integration import feed, permit
from test_interruption_review25 import player
from test_speech_integration import VOICE, QUIET, revision, select


class Retry25(unittest.IsolatedAsyncioTestCase):
    async def test_stt_after_stop(self):
        for name in ('llm', 'tts'):
            with self.subTest(worker=name), patch.object(stand, 'InferencePool',
                                                       return_value=InferencePool(1, 0)):
                async with stand.line(timeout=5000) as (r, _):
                    player(r)
                    worker = getattr(r, name)
                    worker.release.clear()

                    def hold(value, stop):
                        worker.signal = stop
                        worker.entered.set()
                        if not worker.release.wait(3):
                            raise TimeoutError('worker barrier')
                        worker.stopped.set()

                    worker.run = hold
                    r.connect(local_dialogue)
                    job = stand.propose(r) if name == 'llm' else r.dialog.play(await permit(r))
                    task = asyncio.create_task(job)
                    r.model.ready = True
                    r.model.tail = [revision(text='нет, две')]
                    incoming = None
                    try:
                        self.assertTrue(await asyncio.to_thread(worker.entered.wait, 1))
                        incoming = asyncio.create_task(feed(r, VOICE, 0))
                        self.assertTrue(await asyncio.to_thread(worker.signal.wait, 1))
                        await settle()
                        self.assertFalse(worker.stopped.is_set())
                    finally:
                        worker.release.set()
                        await task
                        if incoming is not None:
                            await incoming
                    self.assertTrue(await asyncio.to_thread(worker.stopped.wait, 1))
                    for _ in range(20):
                        await feed(r, QUIET)
                    finals = [(e['turn_id'], e['text'], e['playback_epoch'])
                              for e in select(r.events, 'final')]
                    self.assertEqual((r.model.inputs.count(VOICE), finals),
                                     (1, [('correction', 'нет, две', 8)]), r.events)
                    self.assertNotIn('stt_failure', [e.get('reason') for e in r.events])
                    self.assertFalse(r.calls or r.wire.closed or r.wire.attempts)

    async def test_future_epoch(self):
        for epoch in (7, 9):
            with self.subTest(rejected=epoch):
                async with stand.line() as (r, _):
                    player(r)
                    self.assertTrue(r.pipe.commit('t', 'old', 7))
                    self.assertTrue(r.pipe.enqueue('old', 7, 0, pcm(31)))
                    await settle()
                    self.assertTrue(r.pipe.interrupt(PlaybackKey('A', 't', 'old', 7),
                                                     speech_started_ms=r.clock.now))
                    await r.clock.advance(100)
                    self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])
                    self.assertNotIn('gateway', r.pipe.interruptions[0].report()['missing'])
                    rejected = r.pipe.commit('next', 'wrong', epoch)
                    wrong_frame = r.pipe.enqueue('wrong', epoch, 0, pcm(91))
                    current = r.pipe.commit('next', 'fresh', 8)
                    frame = r.pipe.enqueue('fresh', 8, 0, pcm(81))
                    await settle()
                    self.assertEqual((rejected, wrong_frame, current, frame),
                                     (False, False, True, True))
                    self.assertEqual(r.wire.attempts, [raw(31), raw(81)])

    async def test_full_correction(self):
        for text, valid in [('нет, две', True), ('двадцать… нет, две или три', False),
                            ('двадцать… нет, две', True)]:
            with self.subTest(final=text):
                async with stand.line() as (r, _):
                    player(r)
                    r.connect(local_dialogue)
                    old = dict(question_id='old', table_key='grain', item_id='B', field='amount',
                               source='b', text='Ячмень, 12 т, верно?')
                    r.state.update(question=old, resolved=[], clarifications=[],
                                   facts={'B': {'amount': 12, 'source': 'b'}})
                    r.llm.result = stand.answer(old)
                    await r.dialog.play(await permit(r))
                    await settle()
                    r.model.ready = True
                    r.model.tail = [revision(text=text)]
                    await feed(r, VOICE, 0)
                    for _ in range(20):
                        await feed(r, QUIET)
                    r.final, = select(r.events, 'final')
                    self.assertEqual(r.final['text'], text)
                    interrupted, = select(r.dialog.trace, 'interrupted')
                    self.assertEqual(interrupted['question_id'], 'old')
                    source = dict(turn_id='correction', revision=3, text=text)
                    fresh = dict(old, question_id='check', source=source,
                                 text='Ячмень, две тонны, верно?')
                    r.state.update(question=fresh, turn_id='correction', revision=3,
                                   final_text=text, playback_epoch=8)
                    r.llm.result = stand.answer(fresh)
                    r.tts.frames = [pcm(71)]
                    result = await stand.propose(r)
                    self.assertEqual('draft' in result, valid, result)
                    if valid:
                        self.assertEqual(r.llm.calls[-1]['question']['source'], source)
                        self.assertEqual(r.llm.calls[-1]['final']['text'], text)
                        auth = await r.dialog.authorize(result['draft'])
                        self.assertIn('permit', auth)
                        self.assertEqual(auth['permit']['question_id'], 'check')
                        self.assertEqual((await r.dialog.play(auth['permit']))['status'], 'synthesized')
                        await settle()
                    self.assertEqual(r.tts.calls, [old['text']] + ([fresh['text']] if valid else []))
                    self.assertEqual(r.wire.attempts, [raw(31)] + ([raw(71)] if valid else []))
                    self.assertEqual(r.state['facts'], {'B': {'amount': 12, 'source': 'b'}})
