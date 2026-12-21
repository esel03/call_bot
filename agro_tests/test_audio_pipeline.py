"""Stage 22. Real MediaSession on a gated synthetic SLIN16 wire; no audio device."""
import asyncio
import os
import struct
import threading
import unittest
from contextlib import asynccontextmanager, nullcontext

from agrobot.audio_frames import SLIN16
from agrobot.media import MediaSession


def pcm(n):
    return (n,) * 320


def raw(n):
    return struct.pack('<h', n) * 320


async def settle():
    # Let runnable readers, writers and their wakeups run without advancing time.
    for _ in range(12):
        await asyncio.sleep(0)


class Clock:
    now = 0

    def __init__(self):
        self.tick = asyncio.Event()

    async def sleep(self, delay):
        deadline = self.now + delay
        await asyncio.sleep(0)
        while self.now < deadline:
            await self.tick.wait()

    async def advance(self, ms):
        self.now += ms
        self.tick.set()
        self.tick = asyncio.Event()
        await settle()


class Wire:
    def __init__(self, clock):
        self.clock = clock
        self.input = asyncio.Queue()
        self.sent, self.commands, self.attempts = [], [], []
        self.send, self.flush = asyncio.Event(), asyncio.Event()
        self.send.set()
        self.flush.set()
        self.readers = self.peak = 0
        self.fail_send = self.closed = False

    async def recv(self):
        self.readers += 1
        self.peak = max(self.peak, self.readers)
        try:
            data = await self.input.get()
            if data is None:
                raise ConnectionError('lost input')
            return data
        finally:
            self.readers -= 1

    async def send_bytes(self, data):
        self.attempts.append(data)
        await self.send.wait()
        if self.fail_send:
            raise ConnectionError('unknown delivery')
        self.sent.append((self.clock.now, data))

    async def send_text(self, text):
        self.commands.append(text)
        await self.flush.wait()

    async def close(self):
        self.closed = True
        self.input.put_nowait(None)


@asynccontextmanager
async def blocked(pool):
    loop = asyncio.get_running_loop()
    entered = loop.create_future()
    release = threading.Event()

    def work():
        loop.call_soon_threadsafe(entered.set_result, (os.getpid(), threading.get_ident()))
        if not release.wait(5):
            raise TimeoutError('worker waited for event loop')
        return 42

    task = asyncio.create_task(pool.run(work))
    try:
        async with asyncio.timeout(2):
            identity = await entered
        yield task, identity
    finally:
        release.set()
        if not task.cancelled():
            await task


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from agrobot.audio_pipeline import AudioPipeline, InferencePool
        self.pipeline, self.pool = AudioPipeline, InferencePool

    @asynccontextmanager
    async def rig(self, count=1, **limits):
        clock, pool = Clock(), self.pool(max_workers=1, max_pending=1)
        pairs = []
        try:
            for name in 'AB'[:count]:
                wire = Wire(clock)
                media = MediaSession(name, wire, SLIN16, supports_flush=True, passthrough=False)
                pipe = self.pipeline(media, pool, clock_ms=lambda: clock.now,
                                     sleep_ms=clock.sleep, **limits)
                pairs.append((pipe, wire))
                await pipe.start()
            await settle()
            yield clock, pool, pairs
        finally:
            for pipe, wire in pairs:
                wire.send.set()
                wire.flush.set()
                await asyncio.wait_for(pipe.close(), 2)
            await asyncio.wait_for(pool.close(), 2)

    async def test_duplex(self):
        for count in (1, 2):
            for slow in ('Dialogue', 'TTS', 'background', 'send'):
                with self.subTest(count=count, slow=slow):
                    async with self.rig(count) as (clock, pool, pairs):
                        a, wire = pairs[0]
                        await a.start()
                        if slow == 'send':
                            wire.send.clear()
                        if slow == 'TTS':
                            self.assertTrue(a.commit('t', 'r', 0))
                        if slow == 'background':
                            self.assertTrue(a.offer('background', 'prev', 1, 'check'))
                            self.assertEqual(a.pop_message().payload, 'check')
                        async with blocked(pool) if slow != 'send' else nullcontext() as worker:
                            if worker:
                                job, (pid, tid) = worker
                                self.assertEqual(pid, os.getpid())
                                self.assertNotEqual(tid, threading.get_ident())
                            for i, (p, w) in enumerate(pairs):
                                if not i and slow in ('Dialogue', 'TTS'):
                                    continue
                                self.assertTrue(p.commit('t', 'r', 0))
                                self.assertTrue(p.enqueue('r', 0, 0, pcm(30 + i)))
                            await settle()
                            self.assertEqual(wire.attempts, [raw(30)] if slow in ('background', 'send') else [])
                            for n in range(3):
                                for i, (p, w) in enumerate(pairs):
                                    w.input.put_nowait(raw(10 * i + n))
                                await settle()
                                await clock.advance(20)
                            for i, (p, w) in enumerate(pairs):
                                self.assertEqual(w.peak, 1)
                                self.assertEqual(w.sent, [] if slow != 'background' and not i
                                                 else [(0, raw(30 + i))])
                                for n in range(3):
                                    f = p.pop_rx()
                                    self.assertEqual((f.sequence, f.pcm, f.duration_ms),
                                                     (n, raw(10 * i + n), 20))
                                s = p.stats()
                                self.assertEqual(s.max_read_delay_ms, 0)
                                self.assertEqual([(e.session_id, e.sequence, e.received_ms, e.read_ms)
                                                  for e in s.trace if e.kind == 'rx'],
                                                 [('AB'[i], n, n * 20, n * 20) for n in range(3)])
                            if worker:
                                self.assertFalse(job.done())
                        wire.send.set()
                        if slow == 'Dialogue':
                            self.assertTrue(a.commit('t', 'r', 0))
                        if slow in ('Dialogue', 'TTS'):
                            self.assertTrue(a.enqueue('r', 0, 0, pcm(30)))
                        await settle()
                        self.assertEqual(wire.sent, [(0 if slow == 'background' else 60, raw(30))])

    async def test_rx_damage(self):
        async with self.rig(2, max_frames=2, max_audio_ms=60) as (clock, _, pairs):
            (a, w), (b, v) = pairs
            for n in range(5):
                w.input.put_nowait(raw(n))
            v.input.put_nowait(raw(-1))
            await clock.advance(0)
            s = a.stats().rx
            self.assertEqual((s.peak_frames, s.peak_ms, s.queued_frames, s.dropped_frames,
                              s.last_loss_range), (2, 40, 2, 3, (2, 4)))
            self.assertTrue(a.stats().needs_review)
            self.assertFalse(b.stats().needs_review)
            self.assertEqual(b.pop_rx().pcm, raw(-1))
            self.assertEqual(a.pop_rx().pcm, raw(0))
            w.input.put_nowait(raw(5))
            await settle()
            self.assertEqual([a.pop_rx().sequence for _ in range(2)], [1, 5])
            self.assertIsNone(a.pop_rx())
            self.assertTrue(a.stats().needs_review)

    async def test_priority(self):
        for kind in ('final', 'control'):
            with self.subTest(kind=kind):
                async with self.rig(max_messages=2) as (_, _, pairs):
                    p, _ = pairs[0]
                    self.assertTrue(p.offer('background', 'b', 0, 'work'))
                    for n in range(1, 51):
                        self.assertTrue(p.offer('partial', 't', n, str(n)))
                    self.assertFalse(p.offer('partial', 't', 49, 'stale'))
                    self.assertEqual(p.pop_message().payload, '50')
                    self.assertTrue(p.offer('partial', 't', 51, 'draft'))
                    self.assertTrue(p.offer(kind, 't', 52, 'urgent'))
                    m = p.pop_message()
                    self.assertEqual((m.kind, m.turn_id, m.revision, m.payload),
                                     (kind, 't', 52, 'urgent'))
                    if kind == 'final':
                        self.assertFalse(p.offer('partial', 't', 53, 'late'))
                    self.assertEqual(p.pop_message().payload, 'work')
                    self.assertIsNone(p.pop_message())
                    for turn in ('a', 'b'):
                        self.assertTrue(p.offer('final', turn, 1, turn))
                    rejected = p.stats().rejected_messages
                    self.assertFalse(p.offer('background', 'c', 1, 'extra'))
                    self.assertEqual(p.stats().rejected_messages, rejected + 1)
                    self.assertCountEqual([p.pop_message().payload for _ in range(2)], ['a', 'b'])
                    self.assertTrue(p.offer('background', 'c', 2, 'retry'))

    async def test_pool_cancel(self):
        async with self.rig() as (_, pool, _):
            calls = []
            async with blocked(pool) as (job, _):
                pending = asyncio.create_task(pool.run(calls.append, 'queued'))
                await settle()
                self.assertFalse(pending.done())
                for phase in ('full', 'cancelled'):
                    if phase == 'cancelled':
                        job.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(job, 1)
                    with self.assertRaises((RuntimeError, asyncio.QueueFull)):
                        await asyncio.wait_for(pool.run(calls.append, phase), 1)
                    self.assertEqual(calls, [])
            await asyncio.wait_for(pending, 2)
            self.assertEqual(calls, ['queued'])
            with self.assertRaises(ZeroDivisionError):
                await pool.run(int.__floordiv__, 1, 0)
            self.assertEqual(await pool.run(abs, -7), 7)

    def no_done(self, p):
        self.assertNotIn('playback_done', [e.kind for e in p.stats().trace])

    async def test_pacing(self):
        for second in (20, 85):
            with self.subTest(second=second):
                async with self.rig() as (clock, _, pairs):
                    p, w = pairs[0]
                    self.assertFalse(p.enqueue('r', 0, 0, pcm(-1)))
                    self.assertTrue(p.commit('t', 'r', 0))
                    self.assertFalse(p.enqueue('other', 0, 0, pcm(-2)))
                    self.assertFalse(p.enqueue('r', 1, 0, pcm(-3)))
                    self.assertTrue(p.enqueue('r', 0, 0, pcm(1)))
                    self.assertFalse(p.enqueue('r', 0, 0, pcm(9)))
                    for n in (1, 2):
                        self.assertTrue(p.enqueue('r', 0, n, pcm(n + 1)))
                    self.assertTrue(p.end('r', 0, 2))
                    self.assertFalse(p.enqueue('r', 0, 3, pcm(4)))
                    await settle()
                    self.assertEqual(w.sent, [(0, raw(1))])
                    await clock.advance(19)
                    self.assertEqual(len(w.sent), 1)
                    await clock.advance(second - 19)
                    self.assertEqual(w.sent, [(0, raw(1)), (second, raw(2))])
                    await clock.advance(19)
                    self.assertEqual(len(w.sent), 2)
                    await clock.advance(1)
                    self.assertEqual(w.sent, [(0, raw(1)), (second, raw(2)), (second + 20, raw(3))])
                    self.no_done(p)

    async def test_broken_tx(self):
        for cause in ('gap', 'overflow', 'missing_tail'):
            with self.subTest(cause=cause):
                async with self.rig(max_frames=1 if cause == 'overflow' else 3) as (clock, _, pairs):
                    p, w = pairs[0]
                    self.assertTrue(p.commit('t', 'r', 0))
                    self.assertTrue(p.enqueue('r', 0, 0, pcm(1)))
                    if cause == 'missing_tail':
                        self.assertFalse(p.end('r', 0, 1))
                    else:
                        self.assertFalse(p.enqueue('r', 0, 2 if cause == 'gap' else 1, pcm(2)))
                    self.assertFalse(p.enqueue('r', 0, 1, pcm(3)))
                    self.assertFalse(p.end('r', 0, 0))
                    await clock.advance(100)
                    self.assertEqual(w.attempts, [])
                    self.assertEqual(p.stats().tx.queued_frames, 0)
                    if cause == 'overflow':
                        self.assertEqual(p.stats().tx.last_loss_range, (1, 1))
                    self.no_done(p)
                    self.assertTrue(p.commit('t', 'new', 1))
                    self.assertTrue(p.enqueue('new', 1, 0, pcm(4)))
                    await settle()
                    self.assertEqual(w.sent, [(100, raw(4))])

    async def test_addressed_cancel(self):
        for inflight in (False, True):
            with self.subTest(inflight=inflight):
                async with self.rig(2, max_messages=1) as (clock, _, pairs):
                    (a, w), (b, v) = pairs
                    w.flush.clear()
                    for i, (p, wire) in enumerate(pairs):
                        self.assertTrue(p.commit('t', 'AB'[i], 0))
                        for n in range(2):
                            self.assertTrue(p.enqueue('AB'[i], 0, n, pcm(10 * i + n)))
                    self.assertTrue(a.offer('final', 't', 1, 'busy'))
                    if inflight:
                        w.send.clear()
                        await settle()
                        self.assertEqual(w.attempts, [raw(0)])
                    # Enter cancel inline until clearAudio blocks, before the next TX tick.
                    async def observe():
                        await settle()
                        try:
                            self.assertEqual(a.stats().tx.queued_frames, 0)
                            self.assertFalse(a.enqueue('A', 0, 2, pcm(2)))
                            self.assertFalse(a.end('A', 0, 1))
                            self.assertFalse(b.enqueue('A', 0, 2, pcm(2)))
                            w.send.set()
                            await settle()
                            self.assertEqual(w.commands, ['FLUSH_MEDIA'])
                            for p, wire in pairs:
                                wire.input.put_nowait(raw(8))
                            await clock.advance(20)
                            for p, wire in pairs:
                                self.assertEqual(p.pop_rx().pcm, raw(8))
                            self.assertEqual(v.sent, [(0, raw(10)), (20, raw(11))])
                        finally:
                            w.send.set()
                            w.flush.set()
                    probe = asyncio.create_task(observe())
                    try:
                        async with asyncio.timeout(2):
                            await a.cancel('A', 0)
                    finally:
                        await probe
                    self.assertFalse(a.commit('t', 'A', 0))
                    self.assertTrue(a.commit('t', 'A', 1))
                    await a.cancel('A', 0)
                    self.assertFalse(a.enqueue('A', 0, 0, pcm(-1)))
                    self.assertFalse(a.end('A', 0, 0))
                    self.assertTrue(a.enqueue('A', 1, 0, pcm(9)))
                    await settle()
                    self.assertEqual(w.attempts, ([raw(0)] if inflight else []) + [raw(9)])
                    self.assertEqual(w.commands, ['FLUSH_MEDIA'])
                    self.assertEqual(v.commands, [])
                    self.no_done(a)

    async def test_disconnect(self):
        for cause in ('send', 'recv', 'close'):
            with self.subTest(cause=cause):
                before = asyncio.all_tasks()
                async with self.rig(2) as (clock, _, pairs):
                    (p, w), (b, v) = pairs
                    w.fail_send = cause == 'send'
                    self.assertTrue(p.commit('t', 'r', 0))
                    for n in range(2):
                        self.assertTrue(p.enqueue('r', 0, n, pcm(n)))
                    await settle()
                    if cause == 'recv':
                        w.input.put_nowait(None)
                    elif cause == 'close':
                        await p.close()
                    await settle()
                    await clock.advance(40)
                    self.assertEqual(w.attempts, [raw(0)])
                    self.assertFalse(p.commit('t', 'r', 1))
                    if cause != 'close':
                        self.assertTrue(p.stats().errors)
                    self.no_done(p)
                    await p.close()
                    self.assertTrue(w.closed)
                    self.assertEqual(w.readers, 0)
                    self.assertTrue(b.commit('t', 'r', 0))
                    self.assertTrue(b.enqueue('r', 0, 0, pcm(7)))
                    await settle()
                    self.assertEqual(v.sent, [(40, raw(7))])
                self.assertFalse(asyncio.all_tasks() - before)

    async def test_synthesis_timeline(self):
        for mode, ready in (('whole_phrase', 60), ('streaming', 10)):
            for slow in (False, True):
                with self.subTest(mode=mode, slow=slow):
                    async with self.rig() as (clock, pool, pairs):
                        p, w = pairs[0]
                        async with blocked(pool) if slow else nullcontext() as background:
                            self.assertTrue(p.commit('t', 'r', 0, mode=mode))
                            await clock.advance(ready)
                            self.assertTrue(p.enqueue('r', 0, 0, pcm(1)))
                            await settle()
                            self.assertEqual(w.sent, [(ready, raw(1))])
                            await clock.advance(60 - ready)
                            self.assertTrue(p.enqueue('r', 0, 1, pcm(2)))
                            self.assertTrue(p.end('r', 0, 1))
                            await clock.advance(20)
                            self.assertEqual([d for _, d in w.sent], [raw(1), raw(2)])
                            t = p.stats().synthesis
                            self.assertEqual((t.session_id, t.turn_id, t.response_id, t.epoch, t.mode),
                                             ('A', 't', 'r', 0, mode))
                            self.assertEqual((t.started_ms, t.first_ready_ms, t.finished_ms,
                                              t.first_sent_ms), (0, ready, 60, ready))
                            if slow:
                                self.assertFalse(background[0].done())
                            self.no_done(p)
