"""Stage 23: loss, buffered speech, stream ownership and confirmed end."""
import unittest
from types import SimpleNamespace

import agrobot.speech as speech
import test_speech_integration as fx
from test_audio_pipeline import pcm, settle
from test_speech_integration import EPOCH, MORE, QUIET, TURN, VOICE, Message, revision, select
from test_speech_review23 import pause


class Accumulator(fx.Stream):
    def __init__(self):
        super().__init__()
        self.words = []

    def feed(self, frame):
        if frame in (VOICE, MORE):
            self.words.append('двадцать' if frame == VOICE else 'две')
        return super().feed(frame)

    def finish(self):
        text = ' '.join(self.words)
        self.words.clear()
        return [revision(text=text)] if text else []


def confirmed_session(*args, hangup, **kwargs):
    def confirm(line):
        return dict(hangup(line), result='ended')
    return speech.SpeechSession(*args, hangup=confirm, **kwargs)


class SpeechEdges(unittest.IsolatedAsyncioTestCase):
    speech = speech
    rig = fx.SpeechTests.rig

    async def test_loss_silence(self):
        for machine, loss in ((False, False), (True, True), (False, True)):
            with self.subTest(machine=machine, loss=loss):
                async with self.rig(max_frames=1) as r:
                    deadline = await r.arm(machine) + 8000
                    r.wire.input.put_nowait(QUIET)
                    if loss:
                        r.wire.input.put_nowait(VOICE)
                    await r.clock.advance(20)
                    await r.record(r.session.consume(TURN, EPOCH))
                    rx = r.pipe.stats().rx
                    self.assertEqual((rx.queued_frames, rx.dropped_frames), (0, int(loss)))
                    for delta in (0, 10, 20):
                        await r.send('tick', deadline + delta)
                    requests = [e['reason'] for e in select(r.events, 'hangup_request')]
                    if loss and not machine:
                        self.assertEqual((requests, r.calls), ([], []))
                        await r.finish()
                        self.assertIn(('input_loss', rx.last_loss_range),
                                      [(e['reason'], e.get('loss_range')) for e in select(r.events, 'review')])
                        self.assertFalse(select(r.events, 'no_speech'))
                    else:
                        self.assertEqual(requests, ['hangup_machine' if machine else 'hangup_silence'])
                        self.assertEqual(r.calls, [('lA', deadline + 10)])

    async def test_queued_continuation(self):
        for source in ('pending', 'direct', 'feed'):
            with self.subTest(source=source):
                async with self.rig() as r:
                    await r.frame(VOICE)
                    for _ in range(19):
                        await r.frame(QUIET)
                    if source == 'feed':
                        r.model.pending = [revision(number=1, text='двадцать')]
                        r.wire.input.put_nowait(QUIET)
                    else:
                        await r.frame(QUIET)
                    if source == 'pending':
                        await r.send('final', r.clock.now, turn_id=TURN, revision=1, text='двадцать')
                    r.wire.input.put_nowait(MORE)
                    await r.clock.advance(20)
                    self.assertEqual(r.pipe.stats().rx.queued_frames, 2 if source == 'feed' else 1)
                    r.model.ready = True
                    if source == 'direct':
                        await r.send('final', r.clock.now, turn_id=TURN, revision=1, text='двадцать')
                    if source == 'feed':
                        await r.record(r.session.consume(TURN, EPOCH))
                    await r.record(r.session.consume(TURN, EPOCH))
                    self.assertFalse(select(r.events, 'final'))
                    self.assertIsNone(r.pipe.pop_message())
                    self.assertEqual(r.model.inputs, [VOICE] + [QUIET] * 20 + [MORE])
                    r.model.tail = [revision()]
                    await pause(r)
                    self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                    self.assertIsNone(r.pipe.pop_message())
                    self.assertEqual([e['text'] for e in select(r.session.trace, 'final')], ['нет, две'])
                    self.assertFalse(select(r.events, 'review'))

    async def test_stream_turn_isolation(self):
        for first in ('finished', 'queue_rejected', 'direct'):
            with self.subTest(first=first):
                async with self.rig(model=Accumulator(), max_messages=1) as r:
                    if first == 'queue_rejected':
                        self.assertTrue(r.pipe.offer('control', 'other', 1, 'keep'))
                        r.model.pending = [revision('partial', 1, 'двадцать')]
                    await r.frame(VOICE)
                    if first == 'queue_rejected':
                        self.assertEqual(r.pipe.pop_message(), Message('control', 'other', 1, 'keep'))
                        self.assertEqual([e['reason'] for e in select(r.events, 'review')], [first])
                    else:
                        r.model.ready = first == 'finished'
                        await pause(r)
                        if first == 'direct':
                            r.model.ready = True
                            await r.send('final', r.clock.now, turn_id=TURN, revision=3, text='двадцать')
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'двадцать'))
                    r.model.ready = False
                    start = len(r.events)
                    await r.frame(MORE, 't2')
                    stopped = bool(select(r.session.trace, 'input_closed'))
                    await r.finish()
                    events = r.events[start:]
                    message = r.pipe.pop_message()
                    if first != 'finished' and message is None and not select(events, 'final'):
                        self.assertTrue(select(events, 'review') or stopped)
                    else:
                        self.assertEqual(message, Message('final', 't2', 3, 'две'))
                        self.assertEqual([(e['turn_id'], e['text']) for e in select(events, 'final')], [('t2', 'две')])
                    self.assertIsNone(r.pipe.pop_message())

    async def test_ended_output(self):
        for cause in ('transport', 'event', 'receipt'):
            for active in (False, True):
                with self.subTest(cause=cause, active=active):
                    self.speech = SimpleNamespace(SpeechSession=confirmed_session, GigaAMAdapter=speech.GigaAMAdapter)
                    async with self.rig(model=fx.Stream([revision()])) as r:
                        await r.frame(VOICE)
                        if cause == 'receipt':
                            await r.send('question_delivered', 100)
                            await r.send('tick', 8100)
                        else:
                            r.wire.input.put_nowait(MORE)
                            await settle()
                        if active:
                            self.assertTrue(r.pipe.commit(TURN, 'old', 0))
                            self.assertTrue(r.pipe.enqueue('old', 0, 0, pcm(1)))
                            self.assertTrue(r.pipe.enqueue('old', 0, 1, pcm(2)))
                            await settle()
                            self.assertEqual(len(r.wire.attempts), 1)
                        if cause == 'transport':
                            await r.pipe.close()
                        if cause == 'receipt':
                            await r.send('tick', 8101)
                            self.assertEqual(r.calls, [('lA', 8101)])
                            self.assertEqual(len(select(r.events, 'ended')), 1)
                        else:
                            await r.send('ended', r.clock.now)
                        before = len(r.wire.attempts)
                        offered = r.pipe.offer('control', 'late', 1, 'new')
                        accepted = (r.pipe.enqueue('old', 0, 2, pcm(3)) if active
                                    else r.pipe.commit('late', 'new', 1))
                        await r.clock.advance(60)
                        self.assertEqual((offered, accepted, len(r.wire.attempts) - before), (False, False, 0))
                        await r.finish()
                        self.assertEqual(r.model.inputs, [VOICE] if cause == 'receipt' else [VOICE, MORE])
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                        self.assertIsNone(r.pipe.pop_message())
