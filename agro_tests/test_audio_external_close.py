"""22.5: transport close need not wake a pending receive."""
import asyncio
import unittest
from contextlib import AsyncExitStack

from agrobot.audio_frames import SLIN16
from agrobot.audio_pipeline import AudioPipeline, InferencePool
from agrobot.media import MediaSession
from test_audio_pipeline import Clock, Wire, pcm, raw, settle


class QuietWire(Wire):
    async def close(self):
        self.closed = True


class ExternalClose(unittest.IsolatedAsyncioTestCase):
    async def test_external_media_close(self):
        for first in ('pipeline', 'media'):
            with self.subTest(first=first):
                async with AsyncExitStack() as cleanup:
                    clock = Clock()
                    pool = InferencePool(max_workers=1, max_pending=1)
                    cleanup.push_async_callback(pool.close)
                    sessions = []
                    for name, value in (('A', 1), ('B', 2)):
                        wire = QuietWire(clock)
                        media = MediaSession(name, wire, SLIN16, supports_flush=True,
                                             passthrough=False)
                        pipe = AudioPipeline(media, pool, clock_ms=lambda: clock.now,
                                             sleep_ms=clock.sleep)
                        cleanup.push_async_callback(pipe.close)
                        sessions.append((pipe, media, wire))
                        await pipe.start()
                        wire.input.put_nowait(raw(value))
                        self.assertTrue(pipe.offer('background', 't', 1, name))
                        self.assertTrue(pipe.commit('t', 'r', 0))
                        for seq in (0, 1):
                            self.assertTrue(pipe.enqueue('r', 0, seq, pcm(value + seq)))
                    await settle()
                    for pipe, _, wire in sessions:
                        self.assertTrue(wire.input.empty())
                        self.assertEqual(wire.readers, 1)
                        self.assertEqual(pipe.stats().rx.queued_frames, 1)
                        self.assertEqual(pipe.stats().tx.queued_frames, 1)

                    (a, media_a, wa), (b, _, wb) = sessions
                    closer = a if first == 'pipeline' else media_a
                    await asyncio.wait_for(closer.close(), 2)
                    await settle()
                    self.assertTrue(wa.closed)
                    state = dict(readers=wa.readers, rx=a.stats().rx.queued_frames,
                                 tx=a.stats().tx.queued_frames, message=a.pop_message(),
                                 accepted=a.offer('background', 'next', 1, 'late'))

                    wb.input.put_nowait(raw(4))
                    await clock.advance(20)
                    self.assertFalse(wb.closed)
                    self.assertEqual(wb.readers, 1)
                    self.assertEqual(b.pop_message().payload, 'B')
                    self.assertEqual([b.pop_rx().pcm for _ in range(2)], [raw(2), raw(4)])
                    self.assertEqual(wb.sent, [(0, raw(2)), (20, raw(3))])
                    self.assertEqual(wa.sent, [(0, raw(1))])
                    self.assertEqual(state, dict(readers=0, rx=0, tx=0, message=None,
                                                 accepted=False))
