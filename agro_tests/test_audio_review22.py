"""Stage 22: ownership, cancellation and diagnostics on a virtual wire."""
import asyncio
import unittest
from contextlib import asynccontextmanager

from agrobot.audio_frames import SLIN16
from agrobot.audio_pipeline import AudioPipeline, InferencePool
from agrobot.media import MediaSession
from test_audio_pipeline import Clock, Wire, pcm, raw, settle


@asynccontextmanager
async def rig(*, start=True):
    clock = Clock()
    wire = Wire(clock)
    media = MediaSession('A', wire, SLIN16, supports_flush=True, passthrough=False)
    pool = InferencePool(max_workers=1, max_pending=1)
    p = AudioPipeline(media, pool, clock_ms=lambda: clock.now, sleep_ms=clock.sleep,
                      stall_ms=100)
    try:
        if start:
            await p.start()
            await settle()
        yield p, media, wire, clock
    finally:
        wire.send.set()
        wire.flush.set()
        await p.close()
        await media.close()
        await pool.close()


class AudioReview(unittest.IsolatedAsyncioTestCase):
    async def test_media_ownership(self):
        for path in ('direct_first', 'rx', 'tx'):
            with self.subTest(path=path):
                async with rig(start=path != 'direct_first') as (p, media, w, clock):
                    if path == 'direct_first':
                        w.input.put_nowait(raw(1))
                        self.assertEqual(await media.receiveAudio(), pcm(1))
                        self.assertTrue(media.begin('r', 0))
                        self.assertTrue(await media.sendAudio('r', 0, 0, pcm(2)))
                        with self.assertRaises(RuntimeError):
                            await p.start()
                        await p.close()
                        self.assertTrue(await media.sendAudio('r', 0, 1, pcm(3)))
                        self.assertEqual(w.attempts, [raw(2), raw(3)])
                    elif path == 'rx':
                        # Read inline before the awakened pipeline reader resumes.
                        w.input.put_nowait(raw(4))
                        try:
                            stolen = await media.receiveAudio()
                        except (RuntimeError, PermissionError):
                            stolen = None
                        await settle()
                        self.assertIsNone(stolen, 'direct reader took the pipeline frame')
                        self.assertEqual(p.pop_rx().pcm, raw(4))
                        self.assertEqual(w.peak, 1)
                    else:
                        self.assertTrue(p.commit('t', 'r', 0))
                        self.assertTrue(p.enqueue('r', 0, 0, pcm(5)))
                        self.assertTrue(p.enqueue('r', 0, 1, pcm(6)))
                        await settle()
                        try:
                            bypass = await media.sendAudio('r', 0, 1, pcm(7))
                        except (RuntimeError, PermissionError):
                            bypass = False
                        self.assertFalse(bypass, 'direct send bypassed the 20 ms deadline')
                        self.assertEqual(w.attempts, [raw(5)])
                        await clock.advance(20)
                        self.assertEqual(w.sent, [(0, raw(5)), (20, raw(6))])

    async def test_cancel_cleanup(self):
        for cause in ('ok', 'caller', 'send_error', 'rx_disconnect', 'close'):
            with self.subTest(cause=cause):
                async with rig() as (p, _, w, clock):
                    w.flush.clear()
                    if cause == 'send_error':
                        w.send.clear()
                    self.assertTrue(p.commit('t', 'r', 0))
                    for n in range(2):
                        self.assertTrue(p.enqueue('r', 0, n, pcm(n)))
                    await settle()
                    self.assertEqual(w.attempts, [raw(0)])
                    task = asyncio.create_task(p.cancel('r', 0))
                    await settle()
                    self.assertFalse(task.done())
                    self.assertEqual(p.stats().tx.queued_frames, 0)
                    self.assertEqual(w.commands, [] if cause == 'send_error' else ['FLUSH_MEDIA'])
                    if cause == 'send_error':
                        w.fail_send = True
                        w.send.set()
                    elif cause == 'rx_disconnect':
                        w.input.put_nowait(None)
                    elif cause == 'close':
                        await p.close()
                    elif cause == 'caller':
                        task.cancel()
                    else:
                        w.flush.set()
                    result, = await asyncio.gather(task, return_exceptions=True)
                    if cause == 'caller':
                        self.assertIsInstance(result, asyncio.CancelledError)
                        w.flush.set()
                        await settle()
                    elif cause == 'ok':
                        self.assertIs(result, True)
                        self.assertTrue(p.commit('next', 'r', 1))
                    else:
                        self.assertFalse(p.commit('next', 'r', 1))
                        self.assertIs(result, False)
                        self.assertTrue(p.stats().needs_review)
                        self.assertTrue(p.stats().errors)
                    self.assertFalse(p.enqueue('r', 0, 2, pcm(2)))
                    await clock.advance(20)
                    self.assertEqual(w.attempts, [raw(0)])

    async def test_control_revision(self):
        for boundary, late in ((52, 51), (52, 52), (53, 52)):
            with self.subTest(boundary=boundary, late=late):
                async with rig() as (p, _, w, clock):
                    self.assertTrue(p.offer('partial', 't', 51, 'draft'))
                    self.assertTrue(p.offer('control', 't', boundary, 'cancel'))
                    m = p.pop_message()
                    self.assertEqual((m.kind, m.turn_id, m.revision), ('control', 't', boundary))
                    self.assertIsNone(p.pop_message())
                    self.assertTrue(p.offer('partial', 'other', late, 'independent'))
                    accepted = p.offer('partial', 't', late, 'obsolete')
                    self.assertEqual(p.pop_message().payload, 'independent')
                    self.assertEqual((accepted, p.pop_message(), p.stats().rejected_messages),
                                     (False, None, 1))

    async def test_tx_stall_history(self):
        for path in ('inflight', 'queued'):
            for delay in (99, 100, 101):
                with self.subTest(path=path, delay=delay):
                    async with rig() as (p, _, w, clock):
                        self.assertTrue(p.commit('t', 'r', 0))
                        if path == 'inflight':
                            w.send.clear()
                        self.assertTrue(p.enqueue('r', 0, 0, pcm(1)))
                        if path == 'queued':
                            self.assertTrue(p.enqueue('r', 0, 1, pcm(2)))
                        await settle()
                        self.assertEqual(w.attempts, [raw(1)])
                        # No stats poll until both queue and transport have recovered.
                        await clock.advance(delay)
                        w.send.set()
                        await settle()
                        expected = ([(delay, raw(1))] if path == 'inflight'
                                    else [(0, raw(1)), (delay, raw(2))])
                        self.assertEqual(w.sent, expected)
                        stats = p.stats()
                        self.assertEqual((stats.tx.queued_frames, stats.tx.stalled), (0, False))
                        self.assertEqual(stats.needs_review, delay >= 100)
