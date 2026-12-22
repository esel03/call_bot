"""Stage 23: concurrent PCM, ASR boundaries and transport shutdown."""
import asyncio
import threading
import unittest
from unittest.mock import patch

import agrobot.speech as speech
import test_speech_integration as fx
from test_speech_integration import EPOCH, MORE, QUIET, TURN, VOICE, Message, revision, select, settle


async def pause(r):
    for _ in range(20):
        await r.frame(QUIET)


class SpeechReview(unittest.IsolatedAsyncioTestCase):
    rig = fx.SpeechTests.rig
    no_output = fx.SpeechTests.no_output
    speech = speech

    async def test_vad_tick(self):
        for case in ('voice_first', 'quiet', 'machine', 'ended', 'inflight'):
            with self.subTest(case=case):
                async with self.rig() as r:
                    start = await r.arm(case == 'machine')
                    now = start + 8010
                    r.clock.now = now - 20
                    entered, release = threading.Event(), threading.Event()

                    def detect(pcm):
                        entered.set()
                        if not release.wait(5):
                            raise TimeoutError('VAD barrier')
                        return pcm == VOICE

                    with patch.object(fx.Labels, 'detect', staticmethod(detect)):
                        frame = asyncio.create_task(r.frame(QUIET if case == 'quiet' else VOICE))
                        tasks = [frame]
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                            if case == 'voice_first':
                                release.set()
                                await frame
                            tasks.append(asyncio.create_task(r.send('tick', now)))
                            if case == 'ended':
                                tasks.append(asyncio.create_task(r.send('ended', now)))
                            await settle()
                        finally:
                            release.set()
                            await asyncio.gather(*tasks)
                    self.assertEqual([e['voiced'] for e in select(r.events, 'vad')], [case != 'quiet'])
                    await r.send('tick', now + 10)
                    reason = {'quiet': 'hangup_silence', 'machine': 'hangup_machine'}.get(case)
                    self.assertEqual(r.calls, [('lA', now)] if reason else [])
                    self.assertEqual([e['reason'] for e in select(r.events, 'hangup_request')],
                                     [reason] if reason else [])

    async def test_pending_ready(self):
        for source in ('feed', 'direct', 'disconnect'):
            with self.subTest(source=source):
                async with self.rig() as r:
                    if source != 'direct':
                        r.model.pending = [revision()]
                    await r.frame(VOICE)
                    if source == 'disconnect':
                        await r.finish()
                    else:
                        await pause(r)
                        if source == 'direct':
                            await r.send('final', r.clock.now, turn_id=TURN, revision=3, text='нет, две')
                        self.assertIsNone(r.pipe.pop_message(), 'ready=False')
                        self.assertFalse(select(r.events, 'final'))
                        r.model.ready = True
                        await r.frame(QUIET)
                    self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                    self.assertEqual(len(select(r.events, 'final')), 1)
                    self.no_output(r)

    async def test_pending_conflict(self):
        for first, second in ((2, 2), (2, 3), (3, 2)):
            with self.subTest(first=first, second=second):
                async with self.rig() as r:
                    await r.frame(VOICE)
                    for n in (first, second):
                        await r.send('final', r.clock.now + 1, turn_id=TURN, revision=n,
                                     text='двадцать' if n == 2 else 'две')
                    self.assertIsNone(r.pipe.pop_message())
                    reviews = select(r.events, 'review')
                    self.assertEqual([(e['turn_id'], e['reason']) for e in reviews],
                                     [] if first == second else [(TURN, 'final_conflict')])
                    if first == second:
                        r.model.ready = True
                        await pause(r)
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 2, 'двадцать'))
                        self.assertIsNone(r.pipe.pop_message())
                    self.no_output(r)

    async def test_transport_tail(self):
        for transport in ('media', 'pipeline'):
            for close_first in (True, False):
                with self.subTest(transport=transport, close_first=close_first):
                    # Retain the public media handle constructed by Rig.
                    media = fx.MediaSession
                    instances = []

                    def create(*args, **kwargs):
                        instances.append(media(*args, **kwargs))
                        return instances[-1]

                    with patch.object(fx, 'MediaSession', create):
                        async with self.rig(model=fx.Stream([revision()])) as r:
                            close = instances[0].close if transport == 'media' else r.pipe.close
                            await r.frame(VOICE)
                            r.wire.input.put_nowait(MORE)
                            await settle()
                            if close_first:
                                await close()
                            await r.finish()
                            if not close_first:
                                await close()
                            await r.finish()
                            self.assertEqual((r.model.inputs, r.model.finishes), ([VOICE, MORE], 1))
                            self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'),
                                             select(r.events, 'review'))
                            self.assertIsNone(r.pipe.pop_message())
                            self.assertEqual(len(select(r.session.trace, 'final')), 1)
                            self.assertFalse(r.pipe.offer('control', 'new', 1, 'late'))
                            self.no_output(r)

    async def test_failed_turn(self):
        for reason in ('vad_failure', 'stt_failure', 'queue_rejected'):
            with self.subTest(reason=reason):
                async with self.rig(max_messages=1) as r:
                    if reason == 'queue_rejected':
                        self.assertTrue(r.pipe.offer('control', 'other', 1, 'keep'))
                        r.model.pending = [revision('partial', 1, 'двадцать')]
                        await r.frame(VOICE)
                        self.assertEqual(r.pipe.pop_message(), Message('control', 'other', 1, 'keep'))
                    else:
                        target = (fx.Labels, 'detect') if reason == 'vad_failure' else (r.model, 'feed')
                        with patch.object(*target, side_effect=OSError('temporary')):
                            await r.frame(VOICE)
                    self.assertEqual([(e['turn_id'], e['reason']) for e in select(r.events, 'review')],
                                     [(TURN, reason)])
                    self.assertIsNone(r.pipe.pop_message())
                    if select(r.session.trace, 'input_closed'):
                        self.no_output(r)
                        continue
                    r.model.tail = [revision()]
                    events = await r.frame(MORE, 't2')
                    self.assertEqual([e['turn_id'] for e in select(events, 'speech_started')], ['t2'])
                    self.assertEqual(r.model.inputs[-1:], [MORE])
                    await r.finish()
                    self.assertEqual(r.pipe.pop_message(), Message('final', 't2', 3, 'нет, две'))
                    self.assertIsNone(r.pipe.pop_message())
                    self.no_output(r)

    async def test_empty_flush(self):
        for result in ('final', 'empty', 'partial'):
            with self.subTest(result=result):
                async with self.rig() as r:
                    r.model.ready = True
                    r.model.tail = {'final': [revision()], 'empty': [],
                                    'partial': [revision('partial', 1, 'двадцать')]}[result]
                    await r.frame(VOICE)
                    await pause(r)
                    self.assertEqual(r.model.finishes, 1)
                    if result == 'final':
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                        continue
                    self.assertFalse(select(r.events, 'final'))
                    if select(r.events, 'review'):
                        self.assertTrue(select(r.events, 'review')[0].get('reason'))
                    else:
                        r.model.ready = False
                        r.model.tail = [revision()]
                        await r.frame(MORE)
                        self.assertEqual(r.model.inputs.count(MORE), 1, select(r.events, 'review'))
                        await r.finish()
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                    self.no_output(r)
