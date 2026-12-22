"""21e–f: an arriving frame must not overtake a waiting sender."""
import asyncio
import unittest

from agrobot.audio_frames import AudioFormat
from agrobot.media import MediaSession
from test_audio_frames import A, B, PROFILE, SILENCE
from test_media import Wire


class WriterOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_frame_keeps_priority(self):
        for overlap in (False, True):
            with self.subTest(overlap=overlap):
                wire = Wire()
                media = MediaSession('A', wire, AudioFormat(**PROFILE),
                                     supports_flush=True, passthrough=False)
                self.addAsyncCleanup(media.close)
                self.addCleanup(wire.release.set)
                self.assertTrue(media.begin('r', 1))
                wire.release.clear()
                async with asyncio.timeout(3):
                    first = asyncio.create_task(media.sendAudio('r', 1, 0, A[0]))
                    await wire.started.wait()
                    second = asyncio.create_task(media.sendAudio('r', 1, 1, B[0]))
                    await asyncio.sleep(0)  # Let frame 1 enter sendAudio while 0 is held.
                    self.assertFalse(second.done())
                    wire.release.set()
                    if not overlap:
                        await second
                    # In the race, enqueue 2 behind the wakeup of 0 without yielding.
                    third = asyncio.create_task(media.sendAudio('r', 1, 2, SILENCE[0]))
                    results = await asyncio.gather(first, second, third)
                self.assertEqual(results, [True, True, True],
                                 (media.diagnostics, wire.sent[1:] if len(wire.sent) < 3 else ''))
                self.assertEqual(wire.sent, [A[1], B[1], SILENCE[1]])
                self.assertNotIn('gap', str(media.diagnostics).lower())
                await media.close()
