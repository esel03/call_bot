"""V-19: a direct final received during VAD covers only prior PCM."""
import asyncio
import threading
import unittest
from unittest.mock import patch

import agrobot.speech as speech
import test_speech_integration as fx
from test_speech_integration import EPOCH, MORE, QUIET, TURN, VOICE, Message, revision, select
from test_speech_review23 import pause


class SpeechInflight(unittest.IsolatedAsyncioTestCase):
    speech = speech
    rig = fx.SpeechTests.rig
    no_output = fx.SpeechTests.no_output

    async def test_continuation_final(self):
        for case in ('quiet', 'final_first', 'during_voice'):
            with self.subTest(case=case):
                async with self.rig() as r:
                    await r.frame(VOICE)
                    await r.send('partial', r.clock.now, turn_id=TURN, revision=1, text='двадцать')
                    self.assertEqual(r.pipe.pop_message(), Message('partial', TURN, 1, 'двадцать'))
                    await pause(r)
                    self.assertFalse(r.model.ready)
                    old = dict(turn_id=TURN, revision=2, text='двадцать')
                    if case == 'final_first':
                        await r.send('final', r.clock.now, **old)
                    voiced = case != 'quiet'
                    pcm = MORE if voiced else QUIET
                    entered, release = threading.Event(), threading.Event()

                    def detect(frame):
                        entered.set()
                        if not release.wait(5):
                            raise TimeoutError('VAD barrier')
                        return frame == MORE

                    with patch.object(fx.Labels, 'detect', staticmethod(detect)):
                        tasks = [asyncio.create_task(r.frame(pcm))]
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                            if case != 'final_first':
                                tasks.append(asyncio.create_task(r.send('final', r.clock.now, **old)))
                                await fx.settle()
                            self.assertEqual(r.model.inputs, [VOICE] + [QUIET] * 20)
                        finally:
                            release.set()
                            await asyncio.gather(*tasks)
                    self.assertEqual(select(r.events, 'vad')[-1]['voiced'], voiced)
                    self.assertEqual(r.model.inputs[-1], pcm)
                    self.assertFalse(select(r.events, 'final'))
                    self.assertIsNone(r.pipe.pop_message())

                    # Only a continuation changes the recognizer's final on flush.
                    r.model.tail = [revision()] if voiced else [revision(number=2, text='двадцать')]
                    r.model.ready = True
                    if voiced:
                        await pause(r)
                    await r.record(r.session.consume(TURN, EPOCH))
                    expected = (3, 'нет, две') if voiced else (2, 'двадцать')
                    finals = select(r.events, 'final')
                    self.assertEqual([(e['revision'], e['text']) for e in finals], [expected])
                    self.assertEqual(select(r.session.trace, 'final'), finals)
                    self.assertEqual(r.pipe.pop_message(), Message('final', TURN, *expected))
                    self.assertIsNone(r.pipe.pop_message())
                    self.assertFalse(select(r.events, 'review'))
                    self.no_output(r)
