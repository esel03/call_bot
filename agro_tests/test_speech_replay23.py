"""Stage 23: invalidated ASR revisions and simultaneous RX/inference loss."""
import unittest
from unittest.mock import patch

import agrobot.speech as speech
import test_speech_integration as fx
from test_speech_integration import EPOCH, MORE, QUIET, TURN, VOICE, Message, revision, select
from test_speech_review23 import pause


async def deliver_old(r, source):
    if source == 'feed':
        r.model.pending = [revision(number=1, text='двадцать')]
        await r.frame(QUIET)
    else:
        await r.send('final', r.clock.now, turn_id=TURN, revision=1, text='двадцать')


class SpeechReplay(unittest.IsolatedAsyncioTestCase):
    speech = speech
    rig = fx.SpeechTests.rig
    no_output = fx.SpeechTests.no_output

    async def test_invalidated_final_replay(self):
        for source in ('direct', 'feed'):
            for timing in ('no_replay', 'before_pause', 'after_pause', 'disconnect'):
                with self.subTest(source=source, timing=timing):
                    async with self.rig(model=fx.Stream([revision(number=2)])) as r:
                        await r.frame(VOICE)
                        await deliver_old(r, source)
                        await r.frame(MORE)
                        if timing == 'after_pause':
                            await pause(r)
                            r.model.ready = True
                        if timing != 'no_replay':
                            await deliver_old(r, source)
                        if timing == 'disconnect':
                            await r.finish()
                        else:
                            r.model.ready = True
                            if timing != 'after_pause':
                                await pause(r)
                            await r.record(r.session.consume(TURN, EPOCH))
                        await r.finish()
                        for events in (r.events, r.session.trace):
                            self.assertEqual([(e['turn_id'], e['playback_epoch'], e['revision'], e['text'])
                                              for e in select(events, 'final')], [(TURN, EPOCH, 2, 'нет, две')])
                            self.assertFalse(select(events, 'review'))
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 2, 'нет, две'))
                        self.assertIsNone(r.pipe.pop_message())
                        self.no_output(r)

    async def test_loss_masked_by_failure(self):
        for stage, reason in (('consume', 'vad_failure'), ('consume', 'stt_failure'),
                              ('tail', 'vad_failure'), ('tail', 'stt_failure'),
                              ('closed_turn', 'unaddressed_tail')):
            for loss in (False, True):
                with self.subTest(stage=stage, reason=reason, loss=loss):
                    async with self.rig(max_frames=1) as r:
                        if stage == 'closed_turn':
                            r.model.tail = [revision()]
                            r.model.ready = True
                            await r.frame(VOICE)
                            await pause(r)
                            self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                        elif stage == 'tail':
                            await r.record(r.session.consume(TURN, EPOCH))
                        previous = select(r.events, 'final')
                        r.wire.input.put_nowait(VOICE)
                        if loss:
                            r.wire.input.put_nowait(MORE)
                        await r.clock.advance(20)
                        rx = r.pipe.stats().rx
                        self.assertEqual((rx.queued_frames, rx.dropped_frames), (1, int(loss)))
                        target = (fx.Labels, 'detect') if reason == 'vad_failure' else (r.model, 'feed')
                        with patch.object(*target, side_effect=RuntimeError('synthetic failure')) as fail:
                            if stage == 'consume':
                                await r.record(r.session.consume(TURN, EPOCH))
                            await r.finish()
                            await r.finish()
                            self.assertEqual(fail.call_count, int(stage != 'closed_turn'))
                        self.no_output(r)
                        self.assertIsNone(r.pipe.pop_message())
                        for events in (r.events, r.session.trace):
                            self.assertEqual(select(events, 'final'), previous)
                            self.assertFalse(select(events, 'no_speech'))
                            reviews = select(events, 'review')
                            self.assertEqual([e['reason'] for e in reviews if e['reason'] != 'input_loss'], [reason])
                            self.assertEqual([e.get('loss_range') for e in reviews if e['reason'] == 'input_loss'],
                                             [rx.last_loss_range] if loss else [])
