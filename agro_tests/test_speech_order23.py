"""V-19/V-24: a late STT hypothesis cannot supersede a direct final."""
import unittest

import agrobot.speech as speech
import test_speech_integration as fx
import test_speech_quiet23 as quiet
from test_speech_integration import EPOCH, MORE, QUIET, TURN, VOICE, Message, select


class SpeechOrder(unittest.IsolatedAsyncioTestCase):
    speech = speech
    rig = fx.SpeechTests.rig
    no_output = fx.SpeechTests.no_output
    concurrent_frame = quiet.SpeechQuiet.concurrent_frame
    maxDiff = None

    async def test_inflight_revision_order(self):
        for case in ('before', 'voice', 'detect', 'feed', 'finish'):
            with self.subTest(case=case):
                async with self.rig() as r:
                    await r.frame(VOICE)
                    for _ in range(19):
                        await r.frame(QUIET)
                    r.model.ready = True
                    data = dict(r.addr, turn_id=TURN, playback_epoch=EPOCH,
                                revision=2, text='нет, две')
                    late = fx.revision('partial', 3, 'двадцать')
                    if case == 'finish':
                        r.model.tail = [late]
                    else:
                        r.model.pending = [late]

                    if case == 'before':
                        await r.send('final', r.clock.now, **data)
                        self.assertFalse(select(r.session.trace, 'final'))
                        self.assertIsNone(r.pipe.pop_message())
                        await r.frame(QUIET)
                    elif case == 'voice':
                        await self.concurrent_frame(r, 'detect', MORE, data)
                    else:
                        await self.concurrent_frame(r, case, QUIET, data)

                    # Continued speech invalidates the old final; only then
                    # is the new hypothesis applicable to the open turn.
                    if case == 'voice':
                        kind, expected = 'partial', dict(data, revision=3, text='двадцать')
                    else:
                        kind, expected = 'final', data

                    def outcome(events):
                        return ([(k, {key: e[key] for key in data})
                                 for k in ('partial', 'final') for e in select(events, k)],
                                [e['reason'] for e in select(events, 'review')])

                    result = ([(kind, expected)], [])
                    message = Message(kind, TURN, expected['revision'], expected['text'])
                    self.no_output(r)
                    self.assertEqual((outcome(r.events), outcome(r.session.trace),
                                      r.pipe.pop_message(), r.pipe.pop_message()),
                                     (result, result, message, None))
