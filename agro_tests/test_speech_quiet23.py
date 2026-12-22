"""V-19/V-24: direct final competing with the 400 ms quiet boundary."""
import asyncio
import threading
import unittest
from unittest.mock import patch

import agrobot.speech as speech
import test_speech_integration as fx
from test_speech_integration import EPOCH, MORE, QUIET, TURN, VOICE, Message, select


class SpeechQuiet(unittest.IsolatedAsyncioTestCase):
    speech = speech
    rig = fx.SpeechTests.rig
    no_output = fx.SpeechTests.no_output

    async def concurrent_frame(self, r, stage, pcm, data):
        target = fx.Labels if stage == 'detect' else r.model
        original = getattr(target, stage)
        entered, release = threading.Event(), threading.Event()
        sending = asyncio.Event()

        def blocked(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError(stage)
            return original(*args)

        async def submit():
            # The waiter resumes only once send has yielded or returned.
            sending.set()
            await r.send('final', r.clock.now, **data)

        with patch.object(target, stage, blocked):
            tasks = [asyncio.create_task(r.frame(pcm))]
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2), stage)
                tasks.append(asyncio.create_task(submit()))
                await asyncio.wait_for(sending.wait(), 2)
                self.assertFalse(select(r.session.trace, 'final'))
                self.assertIsNone(r.pipe.pop_message())
            finally:
                release.set()
                await asyncio.gather(*tasks)

    async def test_inflight_quiet_final(self):
        for case in ('before', 'absent', 'foreign', 'invalidated', 'voice', 'detect', 'feed', 'finish'):
            with self.subTest(case=case):
                async with self.rig() as r:
                    data = dict(r.addr, turn_id=TURN, playback_epoch=EPOCH, revision=2, text='нет, две')
                    await r.frame(VOICE)
                    if case == 'invalidated':
                        await r.send('final', r.clock.now, **data)
                        await r.frame(MORE)
                    for _ in range(19):
                        await r.frame(QUIET)
                    r.model.ready = True
                    self.assertFalse(r.model.tail)
                    if case == 'before':
                        await r.send('final', r.clock.now, **data)
                    self.assertFalse(select(r.session.trace, 'final'))
                    self.assertIsNone(r.pipe.pop_message())
                    pcm = MORE if case == 'voice' else QUIET
                    if case in ('before', 'absent'):
                        await r.frame(pcm)
                    else:
                        if case == 'foreign':
                            data['playback_epoch'] = EPOCH + 1
                        stage = case if case in ('feed', 'finish') else 'detect'
                        await self.concurrent_frame(r, stage, pcm, data)

                    self.assertEqual(r.model.inputs[-20:], [QUIET] * 19 + [pcm])
                    missing = case in ('absent', 'foreign', 'invalidated')
                    publish = not missing and case != 'voice'
                    fields = (*r.addr, 'turn_id', 'playback_epoch', 'revision', 'text')
                    expected = [data] if publish else []
                    reasons = ['missing_final'] if missing else []

                    def outcome(events):
                        return ([{k: e[k] for k in fields} for e in select(events, 'final')],
                                [e['reason'] for e in select(events, 'review')])

                    message = Message('final', TURN, 2, 'нет, две') if publish else None
                    self.no_output(r)
                    self.assertEqual((outcome(r.events), outcome(r.session.trace),
                                      r.pipe.pop_message(), r.pipe.pop_message()),
                                     ((expected, reasons), (expected, reasons), message, None))
