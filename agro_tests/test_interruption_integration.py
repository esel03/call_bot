"""25a–g: полный локальный тракт, барьеры вместо замеров настенного времени.

Соглашения наблюдения: pipe.interruptions содержит InterruptionTrace;
interrupted в stats.trace адресован старому epoch и содержит new_epoch.
У плеера с обратной связью wait_empty(response_id, epoch) отдельно от send_text.
"""
import asyncio
import threading
import unittest
from copy import deepcopy

from agrobot import local_dialogue
from agrobot.audio_frames import SLIN16
from agrobot.audio_pipeline import AudioPipeline, InferencePool
from agrobot.media import MediaSession
from test_audio_pipeline import Clock, Wire, pcm, raw, settle
from test_local_dialogue import line, propose, answer
from test_speech_integration import VOICE, MORE, NOISE, QUIET, revision, select


async def permit(r):
    proposed = await propose(r)
    authorized = await r.dialog.authorize(proposed['draft'])
    return authorized['permit']


async def feed(r, data, delay=20):
    r.wire.input.put_nowait(data)
    await r.clock.advance(delay)
    return await r.record(r.session.consume('correction', 7))


class Player(Wire):
    def __init__(self, clock, fault):
        super().__init__(clock)
        self.fault = fault
        self.checked = []
        self.empty = asyncio.Event()

    async def send_text(self, text):
        await super().send_text(text)
        if self.fault == 'send':
            raise TimeoutError('unknown delivery')

    async def wait_empty(self, response_id, epoch):
        self.checked.append((response_id, epoch))
        await self.empty.wait()
        if self.fault == 'player':
            raise TimeoutError('unknown player state')
        return True


class Interruptions(unittest.IsolatedAsyncioTestCase):
    def key(self, *args):
        try:
            from agrobot.interruption_target import PlaybackKey
        except ModuleNotFoundError as error:
            self.fail(str(error))
        return PlaybackKey(*args)

    def transition(self, r, rid, turn='t1'):
        marks = [m for m in r.pipe.stats().trace if m.kind == 'interrupted']
        self.assertEqual(len(marks), 1)
        m = marks[0]
        self.assertEqual((m.session_id, m.turn_id, m.response_id, m.epoch, m.new_epoch),
                         ('A', turn, rid, 7, 8))
        self.assertNotIn('playback_done', [e.kind for e in r.pipe.stats().trace])
        self.assertFalse(r.wire.closed)
        self.assertEqual(r.calls, [])

    async def test_vad_before_stt_and_actual_worker_exit(self):
        async with line(timeout=5000) as (r, _):
            waiting, stt, release = (threading.Event() for _ in range(3))
            original = r.model.feed

            def delayed(data):
                stt.set()
                if not release.wait(3):
                    raise TimeoutError('STT barrier')
                return original(data)

            def stream(text, stop):
                r.tts.signal = stop
                yield pcm(41)
                yield pcm(42)
                waiting.set()
                if not r.tts.release.wait(3):
                    raise TimeoutError('TTS barrier')
                yield pcm(43)

            r.model.feed = delayed
            r.tts.synthesize = stream
            r.tts.release.clear()
            r.wire.flush.clear()
            r.connect(local_dialogue)
            old = await permit(r)
            rid = old['response_id']
            playing = asyncio.create_task(r.dialog.play(old))
            tasks = [playing]
            try:
                self.assertTrue(await asyncio.to_thread(waiting.wait, 1))
                await settle()
                self.assertEqual(r.wire.attempts, [raw(41)])
                self.assertEqual(r.pipe.stats().tx.queued_frames, 1)
                r.wire.input.put_nowait(VOICE)
                await settle()  # captured at 0, not at consume or detection
                await r.clock.advance(12)
                tasks.append(asyncio.create_task(r.session.consume('correction', 7)))
                self.assertTrue(await asyncio.to_thread(stt.wait, 1))
                await settle()
                self.assertEqual((r.pipe.stats().tx.queued_frames, r.tts.signal.is_set(),
                                  r.wire.commands), (0, True, ['FLUSH_MEDIA']))
                self.assertFalse(r.pipe.enqueue(rid, 7, 2, pcm(43)))
                self.transition(r, rid)
                trace, = r.pipe.interruptions
                report = trace.report()
                self.assertEqual(report['speech_started_ms'], 0)
                self.assertEqual(report['elapsed_ms']['tx'], 12)
                self.assertIn('tts', report['missing'])
                self.assertIn('gateway', report['missing'])
                self.assertNotIn('llm', report['elapsed_ms'])
                for data in (MORE, QUIET):
                    r.wire.input.put_nowait(data)
                    await r.clock.advance(20)
                self.assertEqual(r.pipe.stats().rx.queued_frames, 2)
                self.assertEqual([m.sequence for m in r.pipe.stats().trace if m.kind == 'rx'], [0, 1, 2])
                release.set()
                await asyncio.wait_for(tasks[-1], 1)
                for _ in range(2):
                    await r.session.consume('correction', 7)
                self.assertEqual(r.model.inputs, [VOICE, MORE, QUIET])
                r.wire.flush.set()
                await r.clock.advance(449)
                self.assertIn('tts', trace.report()['missing'])
                r.tts.release.set()
                await asyncio.wait_for(playing, 1)
                async with asyncio.timeout(1):
                    while 'tts' in trace.report()['missing']:
                        await asyncio.sleep(.001)
                self.assertEqual(trace.report()['elapsed_ms']['tts'], 501)
                self.assertIn('tts', trace.report()['violations'])
                self.assertIn('gateway', trace.report()['missing'])  # send is not empty
                self.assertEqual(r.wire.attempts, [raw(41)])
                self.transition(r, rid)
            finally:
                release.set()
                r.tts.release.set()
                r.wire.flush.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_two_sessions_and_late_events(self):
        async with line() as (a, _), line('B') as (b, _):
            await b.arm(False)
            b.state['price'] = 15000
            snapshot = deepcopy(b.state)
            for i, r in enumerate((a, b)):
                self.assertTrue(r.pipe.commit('same', 'r', 7))
                for seq in range(2):
                    self.assertTrue(r.pipe.enqueue('r', 7, seq, pcm(10 * i + seq)))
            await settle()
            key = self.key('A', 'same', 'r', 7)
            for values in [('B', 'same', 'r', 7), ('A', 'new', 'r', 7), ('A', 'same', 'x', 7),
                           ('A', 'same', 'r', 6), ('A', 'same', 'r', 8)]:
                with self.subTest(address=values):
                    self.assertIs(a.pipe.interrupt(self.key(*values), speech_started_ms=0), False)
                    self.assertEqual(a.pipe.stats().tx.queued_frames, 1)
                    self.assertFalse(a.wire.commands)
            self.assertIs(b.pipe.interrupt(key, speech_started_ms=100), False)
            self.assertIs(a.pipe.interrupt(key, speech_started_ms=0), True)
            self.assertEqual(a.pipe.stats().tx.queued_frames, 0)
            self.assertFalse(a.pipe.interrupt(key, speech_started_ms=0))
            await settle()
            self.assertFalse(a.pipe.commit('same', 'r', 7))
            self.assertTrue(a.pipe.commit('same', 'r', 8))
            self.assertTrue(a.pipe.enqueue('r', 8, 0, pcm(81)))
            self.assertFalse(a.pipe.commit('same', 'r', 7))
            self.assertFalse(a.pipe.enqueue('r', 7, 1, pcm(99)))
            self.assertFalse(a.pipe.end('r', 7, 0))
            self.assertFalse(await a.pipe.cancel('r', 7))
            self.assertFalse(a.pipe.interrupt(key, speech_started_ms=0))
            self.assertTrue(a.pipe.enqueue('r', 8, 1, pcm(82)))
            self.assertTrue(a.pipe.end('r', 8, 1))
            await settle()
            for r in (a, b):
                await r.clock.advance(20)
                await r.clock.advance(20)
            self.assertEqual(a.wire.attempts, [raw(0), raw(81), raw(82)])
            self.assertEqual(b.wire.attempts, [raw(10), raw(11)])
            self.assertEqual((a.wire.commands, b.wire.commands), (['FLUSH_MEDIA'], []))
            self.assertEqual(b.pipe.stats().synthesis.epoch, 7)
            self.assertEqual(b.state, snapshot)
            self.transition(a, 'r', 'same')
            await b.send('tick', 8100)
            self.assertFalse(b.calls)
            await b.send('tick', 8110)
            self.assertEqual(b.calls, [('lB', 8110)])

    async def test_inflight_then_flush_then_player(self):
        self.assertTrue(hasattr(AudioPipeline, 'interrupt'), 'нет AudioPipeline.interrupt')
        for support, passthrough, fault in [(True, False, None), (True, False, 'send'),
                                            (True, False, 'player'), (False, False, None),
                                            (True, True, None), (False, True, None)]:
            with self.subTest(support=support, passthrough=passthrough, fault=fault):
                clock = Clock()
                w = Player(clock, fault)
                m = MediaSession('A', w, SLIN16, supports_flush=support, passthrough=passthrough)
                pool = InferencePool(1, 1)
                p = AudioPipeline(m, pool, clock_ms=lambda: clock.now, sleep_ms=clock.sleep)
                await p.start()
                try:
                    w.send.clear()
                    self.assertTrue(p.commit('t', 'r', 7))
                    self.assertTrue(p.enqueue('r', 7, 0, pcm(1)))
                    await settle()
                    self.assertEqual(w.attempts, [raw(1)])
                    self.assertTrue(p.interrupt(self.key('A', 't', 'r', 7), speech_started_ms=0))
                    await settle()
                    self.assertFalse(w.commands)
                    self.assertFalse(p.commit('new', 'r', 8))
                    w.send.set()
                    await settle()
                    allowed = support and not passthrough
                    self.assertEqual(w.commands, ['FLUSH_MEDIA'] if allowed else [])
                    self.assertFalse(p.commit('new', 'r', 8))
                    trace, = p.interruptions
                    self.assertIn('gateway', trace.report()['missing'])
                    self.assertEqual(w.checked, [('r', 7)] if allowed and fault != 'send' else [])
                    await clock.advance(500)
                    w.empty.set()
                    await settle()
                    if allowed and fault is None:
                        self.assertEqual(trace.report()['elapsed_ms']['gateway'], 500)
                        self.assertIsNone(trace.report()['tail_ms'])
                        self.assertTrue(p.commit('new', 'r', 8))
                        self.assertFalse(await p.cancel('r', 7))
                        self.assertTrue(p.enqueue('r', 8, 0, pcm(2)))
                        await settle()
                        self.assertEqual(w.sent, [(0, raw(1)), (500, raw(2))])
                    else:
                        self.assertFalse(p.commit('new', 'r', 8))
                        self.assertIn('gateway', trace.report()['missing'])
                        self.assertTrue(m.diagnostics or p.stats().errors)
                        self.assertEqual(w.attempts, [raw(1)])
                finally:
                    w.send.set()
                    w.empty.set()
                    await p.close()
                    await pool.close()

    async def test_cancel_and_speech_once(self):
        for order in ('speech', 'cancel', 'concurrent'):
            with self.subTest(first=order):
                async with line() as (r, _):
                    r.connect(local_dialogue)
                    old = await permit(r)
                    await r.dialog.play(old)
                    await settle()
                    rid = old['response_id']
                    cancel = r.dialog.cancel(rid, 7)
                    speech = feed(r, VOICE, 0)
                    if order == 'concurrent':
                        await asyncio.gather(speech, cancel)
                    elif order == 'speech':
                        await speech
                        self.assertFalse(await cancel)
                    else:
                        self.assertTrue(await cancel)
                        await speech
                    await settle()
                    self.assertFalse(await r.dialog.cancel(rid, 7))
                    self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])
                    self.transition(r, rid)
                    self.assertTrue(r.pipe.commit('fresh', 'next', 8))
                    self.assertTrue(r.pipe.enqueue('next', 8, 0, pcm(55)))
                    await feed(r, MORE)
                    await settle()
                    self.assertEqual(r.wire.attempts, [raw(31), raw(55)])
                    self.assertEqual(r.wire.commands, ['FLUSH_MEDIA'])

    async def test_speech_during_generation(self):
        async with line(timeout=5000) as (r, _):
            r.connect(local_dialogue)
            r.llm.release.clear()
            task = asyncio.create_task(propose(r))
            try:
                self.assertTrue(await asyncio.to_thread(r.llm.entered.wait, 1))
                await feed(r, NOISE, 0)
                self.assertFalse(r.llm.signal.is_set())
                await feed(r, VOICE)
                self.assertTrue(r.llm.signal.is_set())
                self.assertTrue(await asyncio.to_thread(r.llm.stopped.wait, 1))
                self.assertFalse((await task).get('draft'))
                self.assertFalse(r.wire.commands or r.wire.attempts or r.calls)
                self.assertEqual(r.model.inputs, [VOICE])
            finally:
                r.llm.release.set()
                await asyncio.gather(task, return_exceptions=True)

    async def test_precommit_generation_cancel(self):
        async with line() as (r, _):
            r.connect(local_dialogue)
            r.llm.release.clear()
            self.assertTrue(r.pipe.commit('other', 'owner', 7))
            task = asyncio.create_task(propose(r))
            try:
                self.assertTrue(await asyncio.to_thread(r.llm.entered.wait, 1))
                rid = next(e['response_id'] for e in r.dialog.trace if e['kind'] == 'generate')
                self.assertFalse(await r.dialog.cancel(rid, 8))
                self.assertFalse(r.llm.signal.is_set())
                self.assertTrue(await r.dialog.cancel(rid, 7))
                self.assertTrue(r.llm.signal.is_set())
                self.assertFalse(await r.dialog.cancel(rid, 7))
                self.assertFalse((await task).get('draft'))
                self.assertTrue(r.llm.stopped.is_set())
                self.assertTrue(r.pipe.enqueue('owner', 7, 0, pcm(66)))
                await settle()
                self.assertEqual(r.wire.attempts, [raw(66)])
                self.assertEqual(r.wire.commands, [])
                self.assertTrue(await r.pipe.cancel('owner', 7))
                r.llm.release.set()
                r.state.update(turn_id='new', playback_epoch=8)
                r.final.update(turn_id='new', playback_epoch=8)
                self.assertEqual((await permit(r))['playback_epoch'], 8)
            finally:
                r.llm.release.set()
                await asyncio.gather(task, return_exceptions=True)

    async def test_noise_pause_and_addressed_correction(self):
        for field, initial, partial, final, fresh in [
                ('amount', '12 т', 'двадцать', 'нет, две', 'две тонны'),
                ('price', '12 500 ₽/т', 'двенадцать', 'нет, 13 000 ₽/т', '13 000 ₽/т')]:
            with self.subTest(field=field):
                async with line() as (r, _), line('B') as (other, _):
                    r.connect(local_dialogue)
                    for who in (r, other):
                        who.state['facts'] = {'W': dict(price=15000, amount=40, source='w'),
                                              'B': dict(price=12500, amount=12, source='b')}
                    before = deepcopy(r.state['facts'])
                    old_q = dict(question_id='old', table_key='grain', item_id='B', field=field,
                                 source='b', text=f'Ячмень, {initial}, верно?')
                    r.state.update(question=old_q, clarifications=[], resolved=[])
                    r.llm.result = answer(old_q)
                    r.tts.frames = [pcm(31), pcm(32), pcm(33)]
                    old = await permit(r)
                    await r.dialog.play(old)
                    await settle()
                    await feed(r, NOISE, 0)
                    self.assertFalse(r.wire.commands)
                    self.assertFalse(select(r.events, 'speech_started'))
                    self.assertEqual(r.pipe.stats().tx.queued_frames, 2)
                    r.model.pending = [revision('partial', 1, partial)]
                    await feed(r, VOICE, 0)
                    for _ in range(22):
                        await feed(r, QUIET)
                    self.assertFalse(select(r.events, 'final'))
                    self.assertEqual(len(r.llm.calls), 1)
                    await feed(r, MORE)
                    r.model.ready = True
                    r.model.tail = [revision(text=final)]
                    for _ in range(20):
                        await feed(r, QUIET)
                    event, = select(r.events, 'final')
                    self.assertEqual((event['turn_id'], event['text']), ('correction', final))
                    self.assertEqual(len(r.wire.attempts), 1, 'старые кадры после речи')
                    self.assertEqual(r.wire.attempts, [raw(31)])
                    self.transition(r, old['response_id'])
                    interrupted, = select(r.dialog.trace, 'interrupted')
                    self.assertEqual((interrupted['question_id'], interrupted['response_id']),
                                     ('old', old['response_id']))
                    source = dict(turn_id=event['turn_id'], revision=event['revision'], text=final)
                    question = dict(old_q, question_id='check', source=source,
                                    text=f'Ячмень, {fresh}, верно?')
                    r.final = dict(event, playback_epoch=8)
                    r.state.update(turn_id=event['turn_id'], revision=event['revision'],
                                   final_text=final, playback_epoch=8, question=question)
                    r.llm.result = answer(question)
                    r.tts.frames = [pcm(71), pcm(72)]
                    self.assertFalse((await r.dialog.play(old)).get('response_id'))
                    new = await permit(r)
                    self.assertEqual(r.llm.calls[-1]['question'], question)
                    self.assertEqual(r.llm.calls[-1]['final']['text'], final)
                    self.assertEqual(new['question_id'], 'check')
                    self.assertEqual((await r.dialog.play(new))['status'], 'synthesized')
                    await settle()
                    await r.clock.advance(20)
                    self.assertEqual(r.tts.calls, [old_q['text'], question['text']])
                    self.assertEqual(r.wire.attempts, [raw(31), raw(71), raw(72)])
                    self.assertEqual(r.state['facts'], before)
                    self.assertEqual(other.state['facts'], before)
                    self.assertFalse(other.wire.attempts or other.wire.commands)
                    self.assertNotIn(partial, str(r.llm.calls))
                    self.assertFalse({'question_asked', 'question_failed', 'fact_written'} &
                                     {e['kind'] for e in r.dialog.trace})
