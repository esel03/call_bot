"""23 · AC-F-08, VA-02, VТ3. Real queues; labelled PCM and a synthetic line."""
import asyncio
import threading
import unittest
from contextlib import asynccontextmanager

from agrobot.audio_frames import SLIN16
from agrobot.audio_pipeline import AudioPipeline, InferencePool, Message
from agrobot.media import MediaSession
from test_audio_pipeline import Clock, Wire, raw, settle
from test_speech import QUIET, Stream, Recording, EXPECTED

VOICE = raw(1200)
MORE = raw(-1800)
NOISE = raw(3)
TURN = 't1'
EPOCH = 7


def revision(kind='final', number=3, text='нет, две'):
    return dict(kind=kind, revision=number, text=text)


def select(events, kind):
    return [e for e in events if e['kind'].removeprefix('asr_') == kind]


class Labels:
    def detect(self, pcm):
        return pcm in (VOICE, MORE)


class Rig:
    def __init__(self, speech, pool, name, model, threshold, broken, limits):
        self.clock = Clock()
        self.wire = Wire(self.clock)
        media = MediaSession(name, self.wire, SLIN16, supports_flush=True, passthrough=False)
        now = lambda: self.clock.now
        self.pipe = AudioPipeline(media, pool, clock_ms=now, sleep_ms=self.clock.sleep, **limits)
        self.calls = []
        self.events = []
        self.addr = dict(attempt_id='a' + name, session_id=name, line_id='l' + name)
        self.model = model if model is not None else Stream()

        def hangup(line_id):
            self.calls.append((line_id, now()))
            if broken:
                raise OSError('unknown delivery')
            return dict(line_id=line_id, result='requested')

        self.session = speech.SpeechSession(self.pipe, pool, Labels(), speech.GigaAMAdapter(self.model),
                                            **self.addr, hangup=hangup, clock_ms=now, threshold_ms=threshold)

    async def record(self, action):
        events = list(await action)
        self.events.extend(events)
        return events

    async def send(self, kind, now, **data):
        self.clock.now = now
        return await self.record(self.session.event(kind, now, **data))

    async def frame(self, pcm, turn=TURN):
        self.wire.input.put_nowait(pcm)
        await self.clock.advance(20)
        return await self.record(self.session.consume(turn, EPOCH))

    async def finish(self):
        return await self.record(self.session.finish(self.clock.now))

    async def arm(self, machine):
        await self.send('answered', 0)
        await self.send('question_delivered', 100)
        if machine:
            for t in (800, 900):
                await self.send('machine_confirmed', t, segment_start_ms=500)
            return 500
        return 100


class PipelineControl(unittest.IsolatedAsyncioTestCase):
    async def test_wire_and_queue(self):
        # Positive pre-DEV control: transport, frame size, revision and pool.
        clock, pool = Clock(), InferencePool(1, 1)
        wire = Wire(clock)
        media = MediaSession('A', wire, SLIN16, supports_flush=True, passthrough=False)
        pipe = AudioPipeline(media, pool, clock_ms=lambda: clock.now, sleep_ms=clock.sleep)
        try:
            await pipe.start()
            wire.input.put_nowait(VOICE)
            await settle()
            self.assertTrue(await pool.run(Labels().detect, pipe.pop_rx().pcm))
            self.assertTrue(pipe.offer('partial', TURN, 1, 'двадцать'))
            self.assertTrue(pipe.offer('final', TURN, 3, 'нет, две'))
            self.assertEqual(pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
            self.assertIsNone(pipe.pop_message())
        finally:
            await pipe.close()
            await pool.close()


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import agrobot.speech as speech
        self.speech = speech

    @asynccontextmanager
    async def rig(self, name='A', model=None, threshold=8000, broken=False, **limits):
        pool = InferencePool(1, 2)
        try:
            r = Rig(self.speech, pool, name, model, threshold, broken, limits)
            try:
                await r.pipe.start()
                yield r
            finally:
                await r.pipe.close()
        finally:
            await pool.close()

    def addressed(self, r, event, at):
        self.assertEqual({key: event[key] for key in r.addr}, r.addr)
        self.assertEqual(event.get('at_ms', event.get('now_ms')), at)

    def no_output(self, r):
        self.assertIsNone(r.pipe.stats().synthesis)
        self.assertEqual(r.wire.attempts, [])
        self.assertEqual(r.calls, [])
        for kind in ('response_commit', 'generate', 'action', 'audio_frame'):
            self.assertFalse(select(r.events, kind))

    def review(self, events):
        reviews = select(events, 'review')
        self.assertTrue(reviews, events)
        self.assertTrue(reviews[0].get('reason'))
        return reviews[0]['reason']

    async def test_deadlines(self):
        for machine, reason in ((False, 'hangup_silence'), (True, 'hangup_machine')):
            for threshold in (7000, 8000, 10000):
                with self.subTest(machine=machine, threshold=threshold):
                    async with self.rig(threshold=threshold) as r:
                        end = await r.arm(machine) + threshold
                        for now in (end - 10, end):
                            await r.send('tick', now)
                            self.assertEqual(r.calls, [])
                        result = await r.send('tick', end + 10)
                        requests = [e for e in result if e.get('reason') == reason or e['kind'] == reason]
                        self.assertTrue(requests, result)
                        self.addressed(r, requests[0], end + 10)
                        self.assertFalse(select(result, 'ended'))
                        await r.send('tick', end + 20)
                        await r.send('ended', end + 30)
                        await r.send('tick', end + 40)
                        self.assertEqual(r.calls, [('lA', end + 10)])

    async def test_pcm_wait(self):
        for machine in (False, True):
            for live in (False, True):
                with self.subTest(machine=machine, live=live):
                    async with self.rig() as r:
                        start = await r.arm(machine)
                        await r.frame(QUIET)
                        if live:
                            self.assertTrue(select(await r.frame(VOICE), 'speech_started'))
                            await r.send('human_speech', r.clock.now)
                        for offset in (7990, 8000, 8010):
                            await r.send('tick', start + offset)
                            expected = [] if live or offset <= 8000 else [('lA', start + offset)]
                            self.assertEqual(r.calls, expected)

    async def test_exclusions(self):
        for kind in ('answered', 'delivery_unknown', 'machine_uncertain', 'own_speech',
                     'api_wait', 'intra_phrase_pause', 'human_speech'):
            with self.subTest(kind=kind):
                async with self.rig() as r:
                    if kind != 'answered':
                        await r.arm(kind == 'machine_uncertain')
                    result = await r.send(kind, 1000)
                    if kind in ('delivery_unknown', 'machine_uncertain'):
                        self.review(result)
                    await r.send('tick', 12000)
                    self.assertEqual(r.calls, [])
                    await r.send('question_delivered', 13000)
                    await r.send('tick', 21001)
                    self.assertEqual(r.calls, [('lA', 21001)])

    async def test_race(self):
        for stop in ('human_speech', 'ended'):
            for first in ('tick', stop):
                for machine in (False, True):
                    with self.subTest(stop=stop, first=first, machine=machine):
                        async with self.rig() as r:
                            now = await r.arm(machine) + 8010
                            second = stop if first == 'tick' else 'tick'
                            await asyncio.wait_for(asyncio.gather(r.send(first, now), r.send(second, now)), 2)
                            await r.send('tick', now + 100)
                            self.assertEqual(r.calls, [])

    async def test_once_on_unknown(self):
        for broken in (True, False):
            with self.subTest(broken=broken):
                async with self.rig(broken=broken) as r:
                    await r.arm(True)
                    await asyncio.wait_for(asyncio.gather(r.send('tick', 8510), r.send('tick', 8510)), 2)
                    self.assertEqual(r.calls, [('lA', 8510)])
                    if broken:
                        self.review(r.events)
                    self.assertFalse(select(r.events, 'ended'))
                    await r.send('human_speech', 8520)
                    await r.send('question_delivered', 8600)
                    await r.send('tick', 18000)
                    self.assertEqual(len(r.calls), 1)

    async def test_pause_and_correction(self):
        for gap, initial, answer in ((QUIET, 'двадцать', 'нет, две'), (NOISE, 'мягкая', 'твёрдая пшеница')):
            with self.subTest(initial=initial):
                async with self.rig() as r:
                    start, = select(await r.frame(VOICE), 'speech_started')
                    self.addressed(r, start, 20)
                    self.assertEqual((start['turn_id'], start['playback_epoch']), (TURN, EPOCH))
                    r.model.pending = [revision('partial', 1, initial)]
                    await r.frame(VOICE)
                    for _ in range(22):
                        await r.frame(gap)
                    self.assertFalse(select(r.events, 'final'))
                    self.assertEqual(r.pipe.pop_message(), Message('partial', TURN, 1, initial))
                    r.model.pending = [revision('partial', 2, answer)]
                    await r.frame(MORE)
                    self.assertEqual(r.pipe.pop_message(), Message('partial', TURN, 2, answer))
                    self.assertFalse(select(r.events, 'final'))
                    self.no_output(r)
                    r.model.ready = True
                    r.model.tail = [revision(text=answer)]
                    for _ in range(19):
                        await r.frame(QUIET)
                    self.assertFalse(select(r.events, 'final'))
                    self.assertIsNone(r.pipe.pop_message())
                    await r.frame(QUIET)
                    final, = select(r.events, 'final')
                    self.assertEqual((final['turn_id'], final['revision'], final['text']), (TURN, 3, answer))
                    self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, answer))
                    self.assertIsNone(r.pipe.pop_message())
                    self.assertEqual(r.model.inputs, [VOICE, VOICE] + [gap] * 22 + [MORE] + [QUIET] * 20)
                    self.assertNotIn(threading.get_ident(), r.model.threads)
                    self.no_output(r)

    async def test_revisions(self):
        async with self.rig() as r:
            await r.frame(VOICE)
            for n, text in ((2, 'две'), (1, 'двадцать')):
                await r.send('partial', 30, turn_id=TURN, revision=n, text=text)
            self.assertEqual(r.pipe.pop_message(), Message('partial', TURN, 2, 'две'))
            self.assertIsNone(r.pipe.pop_message())
            self.no_output(r)
            for _ in range(21):
                await r.frame(QUIET)
            self.assertFalse(select(r.events, 'final'))
            self.assertIsNone(r.pipe.pop_message())
            r.model.ready = True  # Пауза уже есть, теперь распознаватель готов выдать финал.
            data = dict(turn_id=TURN, revision=3, text='нет, две')
            await r.send('final', 500, **data)
            self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, data['text']))
            rejected = r.pipe.stats().rejected_messages
            await r.send('final', 510, **data)
            await r.send('partial', 520, turn_id=TURN, revision=4, text='двадцать')
            self.assertFalse(select(r.events, 'review'))
            self.review(await r.send('final', 530, turn_id=TURN, revision=3, text='двадцать'))
            self.assertEqual(len(select(r.events, 'final')), 1)
            self.assertEqual(r.pipe.stats().rejected_messages, rejected)
            self.assertIsNone(r.pipe.pop_message())
            self.no_output(r)

    async def test_final_only(self):
        async with self.rig(model=Recording()) as r:
            await r.frame(VOICE)
            await r.frame(MORE)
            self.assertFalse(select(r.events, 'partial'))
            self.assertFalse(select(r.events, 'final'))
            self.assertIsNone(r.pipe.pop_message())
            self.no_output(r)
            await r.finish()
            self.assertEqual(r.model.inputs, [VOICE + MORE])
            self.assertEqual([e['text'] for e in select(r.events, 'final')], [EXPECTED])
            self.assertEqual(r.pipe.pop_message().payload, EXPECTED)
            self.no_output(r)

    async def test_ready_before_pause(self):
        async with self.rig() as r:
            r.model.ready = True
            r.model.tail = [revision()]
            await r.frame(VOICE)
            for _ in range(12):
                await r.frame(QUIET)
            await r.frame(MORE)
            for _ in range(19):
                await r.frame(QUIET)
            self.assertFalse(select(r.events, 'final'))
            self.assertIsNone(r.pipe.pop_message())
            await r.frame(QUIET)
            self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
            self.assertEqual(r.model.finishes, 1)

    async def test_tail_and_loss(self):
        reasons = {}
        for case in ('tail', 'no_speech', 'missing', 'loss', 'full'):
            with self.subTest(case=case):
                model = Stream([] if case in ('missing', 'no_speech') else [revision()])
                async with self.rig(model=model, max_frames=1, max_messages=1) as r:
                    await r.frame(QUIET if case == 'no_speech' else VOICE)
                    if case == 'full':
                        self.assertTrue(r.pipe.offer('control', 'other', 1, 'keep'))
                    if case != 'no_speech':
                        r.wire.input.put_nowait(MORE)
                        if case == 'loss':
                            r.wire.input.put_nowait(VOICE)
                        await settle()
                    self.assertEqual(r.pipe.stats().rx.dropped_frames, int(case == 'loss'))
                    await r.finish()
                    await r.finish()
                    if case == 'full':
                        self.assertEqual(r.pipe.pop_message(), Message('control', 'other', 1, 'keep'))
                    if case == 'tail':
                        self.assertEqual((model.inputs, model.finishes), ([VOICE, MORE], 1))
                        self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'нет, две'))
                        self.assertEqual(len(select(r.events, 'final')), 1)
                    else:
                        self.assertFalse(select(r.events, 'final'))
                        if case == 'no_speech':
                            self.assertFalse(select(r.events, 'review'))
                            self.assertTrue(any('no_speech' in (e['kind'], e.get('reason')) for e in r.events))
                        else:
                            reasons[case] = self.review(r.events)
                    self.assertIsNone(r.pipe.pop_message())
                    self.no_output(r)
        if 'loss' in reasons and 'missing' in reasons:
            self.assertNotEqual(reasons['loss'], reasons['missing'])

    async def test_ended_tail_address(self):
        async with self.rig() as r:
            await r.frame(VOICE)
            await r.send('ended', 40)
            await r.send('final', 50, turn_id='other', revision=3, text='чужой')
            self.assertIsNone(r.pipe.pop_message())
            await r.send('final', 60, turn_id=TURN, revision=3, text='две')
            self.assertEqual(r.pipe.pop_message(), Message('final', TURN, 3, 'две'))
            await r.send('question_delivered', 70)
            await r.send('tick', 9000)
            self.no_output(r)

    async def test_two_sessions(self):
        for field in ('attempt_id', 'session_id', 'line_id'):
            with self.subTest(field=field):
                async with self.rig('A') as a, self.rig('B') as b:
                    for r in (a, b):
                        await r.frame(VOICE)
                        await r.send('partial', 30, turn_id=TURN, revision=1, text=r.addr['session_id'])
                        await r.send('question_delivered', 50)
                    foreign = {field: b.addr[field]}
                    await a.send('partial', 60, turn_id=TURN, revision=5, text='чужой', **foreign)
                    await a.send('ended', 70, **foreign)
                    for r in (a, b):
                        self.assertEqual(r.pipe.pop_message(), Message('partial', TURN, 1, r.addr['session_id']))
                        self.assertIsNone(r.pipe.pop_message())
                    await b.send('ended', 80)
                    await a.send('tick', 8100)
                    await b.send('tick', 8100)
                    self.assertEqual(a.calls, [('lA', 8100)])
                    self.assertEqual(b.calls, [])
                    async with self.rig('C') as c:
                        await c.arm(True)
                        await b.send('question_delivered', 8200)
                        await b.send('tick', 17000)
                        await c.send('tick', 8510)
                        self.assertEqual(c.calls, [('lC', 8510)])
                        self.assertEqual(b.calls, [])
