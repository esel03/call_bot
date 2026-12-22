"""21c–i: wire observations only, no live PBX or audio hardware."""
import asyncio
import unittest
from datetime import datetime, timezone

from test_audio_frames import A, B, PROFILE


class Wire:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.flushing = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()
        self.timeout = False
        self.closed = 0

    async def recv(self):
        return await self.incoming.get()

    async def send_bytes(self, data):
        assert type(data) is bytes
        self.started.set()
        await self.release.wait()
        self.sent.append(data)

    async def send_text(self, text):
        self.sent.append(text)
        self.flushing.set()
        await self.resume.wait()
        if self.timeout:
            raise TimeoutError('unknown flush outcome')

    async def close(self):
        self.closed += 1


class MediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from agrobot.media import MediaSession
        from agrobot.audio_frames import AudioFormat
        self.session = MediaSession
        self.format = AudioFormat

    def open_media(self, name='A', supports=True, passthrough=False):
        ws = Wire()
        media = self.session(name, ws, self.format(**PROFILE), supports_flush=supports,
                             passthrough=passthrough)
        self.addAsyncCleanup(media.close)
        self.addCleanup(ws.release.set)
        self.addCleanup(ws.resume.set)
        return media, ws

    async def test_duplex(self):
        a, wa = self.open_media()
        b, wb = self.open_media('B')
        self.assertTrue(a.begin('r', 1))
        self.assertTrue(b.begin('r', 1))
        wa.release.clear()
        async with asyncio.timeout(3):
            sending = asyncio.create_task(a.sendAudio('r', 1, 0, A[0]))
            await wa.started.wait()
            wa.incoming.put_nowait('MEDIA_START connection_id:x channel:WebSocket/x optimal_frame_size:640')
            wa.incoming.put_nowait(B[1])
            wb.incoming.put_nowait(A[1])
            self.assertEqual(await asyncio.gather(a.receiveAudio(), b.receiveAudio()), [B[0], A[0]])
            self.assertTrue(await b.sendAudio('r', 1, 0, B[0]))
            self.assertFalse(sending.done())
            self.assertEqual(wa.sent, [])
            wa.release.set()
            self.assertTrue(await sending)
            self.assertEqual(wa.sent, [A[1]])
            self.assertEqual(wb.sent, [B[1]])

    async def test_bad_frames(self):
        for direction, data in [('in', A[1][:-1]), ('in', A[1] + b'x'),
                                ('out', A[0][:-1]), ('out', A[0] + (0,)),
                                ('out', (32768,) + A[0][1:])]:
            with self.subTest(direction=direction, length=len(data)):
                m, w = self.open_media()
                self.assertTrue(m.begin('r', 1))
                async with asyncio.timeout(2):
                    if direction == 'in':
                        w.incoming.put_nowait(data)
                        with self.assertRaisesRegex(ValueError, r'\S'):
                            await m.receiveAudio()
                    else:
                        try:
                            result = await m.sendAudio('r', 1, 0, data)
                        except ValueError as exc:
                            self.assertTrue(str(exc))
                        else:
                            self.assertIs(result, False)
                    self.assertEqual(w.sent, [])
                    await m.close()

    async def test_negotiation(self):
        for key, value in dict(codec='L16', sample_rate=8000, channels=2, sample_width_bits=8,
                               byte_order='big', frame_ms=10).items():
            with self.subTest(field=key):
                w = Wire()
                with self.assertRaisesRegex(ValueError, r'\S'):
                    self.session('A', w, self.format(**{**PROFILE, key: value}),
                                 supports_flush=True, passthrough=False)
                self.assertEqual(w.sent, [])

    async def test_sequence(self):
        for mode in ('duplicate', 'gap', 'first_gap'):
            with self.subTest(mode=mode):
                m, w = self.open_media()
                self.assertFalse(await m.sendAudio('r', 1, 0, B[0]))
                self.assertTrue(m.begin('r', 1))
                self.assertFalse(await m.sendAudio('other', 1, 0, B[0]))
                self.assertFalse(await m.sendAudio('r', 2, 0, B[0]))
                expected = []
                if mode != 'first_gap':
                    for i, frame in enumerate((A, B)):
                        self.assertTrue(await m.sendAudio('r', 1, i, frame[0]))
                        expected.append(frame[1])
                n = len(expected)
                bad = n - 1 if mode == 'duplicate' else n + 1
                self.assertIs(await m.sendAudio('r', 1, bad, A[0]), False)
                self.assertIs(await m.sendAudio('r', 1, n, B[0]), mode == 'duplicate')
                if mode == 'duplicate':
                    expected.append(B[1])
                self.assertEqual([x for x in w.sent if isinstance(x, bytes)], expected)
                if mode != 'duplicate':
                    reason = str(m.diagnostics)
                    self.assertRegex(reason, r'(?i)gap|разрыв|пропуск')
                    self.assertIn(str(n), reason)
                    self.assertIn(str(bad), reason)
                await m.close()

    async def test_clear_and_stale(self):
        for started in (False, True):
            with self.subTest(started=started):
                m, w = self.open_media()
                self.assertTrue(m.begin('r', 1))
                if started:
                    self.assertTrue(await m.sendAudio('r', 1, 0, A[0]))
                self.assertFalse(await m.clearAudio('other', 1))
                self.assertTrue(await m.clearAudio('r', 1))
                self.assertFalse(m.begin('r', 1))
                self.assertTrue(m.begin('r', 2))
                self.assertTrue(await m.sendAudio('r', 2, 0, B[0]))
                self.assertFalse(m.begin('r', 1))
                self.assertFalse(await m.clearAudio('r', 1))
                self.assertFalse(await m.sendAudio('r', 1, 1, A[0]))
                self.assertTrue(await m.sendAudio('r', 2, 1, B[0]))
                self.assertEqual(w.sent, ([A[1]] if started else []) + ['FLUSH_MEDIA', B[1], B[1]])
                await m.close()

    async def test_clear_inflight(self):
        m, w = self.open_media()
        other, neighbor = self.open_media('B')
        self.assertTrue(m.begin('r', 1))
        self.assertTrue(other.begin('r', 1))
        w.release.clear()
        w.resume.clear()
        async with asyncio.timeout(3):
            first = asyncio.create_task(m.sendAudio('r', 1, 0, A[0]))
            await w.started.wait()
            queued = asyncio.create_task(m.sendAudio('r', 1, 1, B[0]))
            await asyncio.sleep(0)
            clear = asyncio.create_task(m.clearAudio('r', 1))
            await asyncio.sleep(0)
            self.assertFalse(m.begin('r', 1))
            self.assertFalse(w.flushing.is_set())
            w.release.set()
            await w.flushing.wait()
            w.incoming.put_nowait(A[1])
            self.assertEqual(await m.receiveAudio(), A[0])
            self.assertTrue(await other.sendAudio('r', 1, 0, A[0]))
            allowed = m.begin('r', 2)
            fresh = asyncio.create_task(m.sendAudio('r', 2, 0, B[0])) if allowed else None
            await asyncio.sleep(0)
            self.assertEqual(w.sent, [A[1], 'FLUSH_MEDIA'])
            w.resume.set()
            self.assertTrue(await clear)
            await first
            self.assertFalse(await queued)
            if not allowed:
                self.assertTrue(m.begin('r', 2))
            if fresh is None or not await fresh:
                self.assertTrue(await m.sendAudio('r', 2, 0, B[0]))
            self.assertEqual(w.sent, [A[1], 'FLUSH_MEDIA', B[1]])
            self.assertEqual(neighbor.sent, [A[1]])

    async def test_flush_uncertain(self):
        for support, passthrough, timeout in ((False, False, False), (True, True, False),
                                              (False, True, False), (True, False, True)):
            with self.subTest(support=support, passthrough=passthrough, timeout=timeout):
                m, w = self.open_media('A', support, passthrough)
                w.timeout = timeout
                self.assertTrue(m.begin('r', 1))
                self.assertTrue(await m.sendAudio('r', 1, 0, A[0]))
                self.assertIs(await m.clearAudio('r', 1), False)
                self.assertFalse(await m.sendAudio('r', 1, 1, A[0]))
                self.assertFalse(m.begin('r', 2))
                self.assertFalse(await m.sendAudio('r', 2, 0, B[0]))
                self.assertEqual(w.sent, [A[1]] + (['FLUSH_MEDIA'] if timeout else []))
                self.assertTrue(m.diagnostics)
                self.assertRegex(str(m.diagnostics), r'(?i)flush|сброс|очист|passthrough')
                await m.close()
                fresh, wire = self.open_media('fresh')
                self.assertTrue(fresh.begin('r', 2))
                self.assertTrue(await fresh.sendAudio('r', 2, 0, B[0]))
                self.assertTrue(await fresh.clearAudio('r', 2))
                self.assertEqual(wire.sent, [B[1], 'FLUSH_MEDIA'])
                await fresh.close()

    async def test_ari_loss(self):
        from agrobot.telephony import AriAdapter
        from ari_loopback import PBX
        from test_dispatch import DID

        m, w = self.open_media()
        self.assertTrue(m.begin('r', 1))
        pbx = PBX()
        self.addCleanup(pbx.close)
        loop = asyncio.get_running_loop()
        lost = asyncio.Queue()

        def close_audio(profile):
            if profile == 'qa':
                asyncio.run_coroutine_threadsafe(m.close(), loop).result(timeout=2)
            loop.call_soon_threadsafe(lost.put_nowait, profile)

        config = dict(profile_id='qa', source='adapter', base_url=pbx.url, app='qa', trunk='trunk',
                      username='qa', password='synthetic', dids=[DID], close_audio=close_audio,
                      connect_timeout=2, event_timeout=2, stop_timeout=1, db_path=':memory:')
        line = AriAdapter(config, lambda: datetime(2026, 1, 1, tzinfo=timezone.utc), lambda event: None)
        self.addAsyncCleanup(asyncio.to_thread, line.close)
        self.assertTrue((await asyncio.to_thread(line.connect))['ready'])
        self.assertTrue(await asyncio.to_thread(pbx.connected.wait, 2))
        pbx.disconnect()
        self.assertEqual(await asyncio.wait_for(lost.get(), 3), 'qa')
        self.assertEqual(w.closed, 1)
        await m.close()
        self.assertEqual(w.closed, 1)
        self.assertFalse(m.begin('r', 2))
        self.assertFalse(await m.sendAudio('r', 1, 0, A[0]))
        self.assertFalse(await m.clearAudio('r', 1))
        self.assertEqual(w.sent, [])
        self.assertEqual(pbx.requests('POST'), [])
