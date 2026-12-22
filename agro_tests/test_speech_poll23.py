"""V-19/V-24: an accepted final must not need another PCM frame."""
import unittest

import agrobot.speech as speech
import test_speech_integration as fx
from test_speech_integration import EPOCH, QUIET, TURN, VOICE, Message, revision, select


class SpeechPoll(unittest.IsolatedAsyncioTestCase):
    speech = speech
    rig = fx.SpeechTests.rig
    addressed = fx.SpeechTests.addressed
    no_output = fx.SpeechTests.no_output

    async def test_late_ready_without_pcm(self):
        for source in ('direct', 'feed'):
            for frames, partial in ((20, False), (21, True)):
                with self.subTest(source=source, frames=frames, partial=partial):
                    async with self.rig(name='poll') as r:
                        await r.frame(VOICE)
                        if partial:
                            await r.send('partial', r.clock.now, turn_id=TURN, revision=2, text='двадцать')
                            self.assertEqual(r.pipe.pop_message(), Message('partial', TURN, 2, 'двадцать'))
                        data = dict(turn_id=TURN, revision=5, text='нет, две')
                        for _ in range(frames - 1):
                            await r.frame(QUIET)
                        if source == 'feed':
                            r.model.pending = [revision(number=5)]
                        await r.frame(QUIET)
                        if source == 'direct':
                            await r.send('final', r.clock.now, **data)
                        self.assertFalse(r.model.ready)
                        await r.record(r.session.consume(TURN, EPOCH))
                        self.assertFalse(select(r.events, 'final'))
                        self.assertFalse(select(r.session.trace, 'final'))
                        self.assertIsNone(r.pipe.pop_message())
                        self.no_output(r)

                        await r.clock.advance(15)
                        r.model.ready = True
                        published = await r.record(r.session.consume(TURN, EPOCH))
                        final, = select(published, 'final')
                        self.addressed(r, final, r.clock.now)
                        self.assertEqual(final['playback_epoch'], EPOCH)
                        self.assertEqual({key: final[key] for key in data}, data)
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 5, 'нет, две'))
                        self.assertIsNone(r.pipe.pop_message())
                        await r.record(r.session.consume(TURN, EPOCH))
                        await r.send('final', r.clock.now + 1, **data)
                        self.assertEqual(r.model.inputs, [VOICE] + [QUIET] * frames)
                        self.assertEqual(select(r.events, 'final'), [final])
                        self.assertEqual(select(r.session.trace, 'final'), [final])
                        self.assertFalse(select(r.events, 'review'))
                        self.assertIsNone(r.pipe.pop_message())
                        self.no_output(r)
