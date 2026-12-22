"""Stage 21: revoke buffered output and pending ARI media grants."""
import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from unittest.mock import patch

from agrobot.audio_frames import SLIN16
from agrobot.media import MediaSession, bind_media
from agrobot.telephony import AriAdapter
from ari_loopback import Handler, PBX
from test_media import A, B, Wire
from test_sip_stand import PRIVATE


class StandHandler(Handler):
    def do_GET(self):
        if self.path == '/ari/endpoints/PJSIP/1001':
            return self.reply(dict(technology='PJSIP', resource='1001', state='online'))
        super().do_GET()


class Socket(Wire):
    def __init__(self):
        super().__init__()
        self.scope = {}
        self.waiting = asyncio.Event()

    async def receive(self):
        self.waiting.set()
        return {'type': 'websocket.receive', 'text': await self.recv()}

    def start(self):
        self.incoming.put_nowait('MEDIA_START connection_id:x channel:WebSocket/x optimal_frame_size:640')


@asynccontextmanager
async def stand():
    pbx = PBX()
    pbx.RequestHandlerClass = StandHandler
    pbx.channels['externalMedia'] = dict(id='media-A', name='WebSocket/x')
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()
    sessions = []

    async def revoke(profile):
        for session in sessions:
            await session.close()
        events.put_nowait(profile)

    def close_audio(profile):
        asyncio.run_coroutine_threadsafe(revoke(profile), loop).result(timeout=2)

    def local_http(host, port, timeout):
        return HTTPConnection('127.0.0.1', pbx.server_port, timeout=timeout)

    config = dict(profile_id='qa', source='adapter', base_url='http://127.0.0.1:8088/ari',
                  app='agrobot', trunk='1001', username='qa', password='synthetic', dids=[],
                  stand=PRIVATE.copy(), close_audio=close_audio, connect_timeout=2,
                  event_timeout=2, stop_timeout=1, db_path=':memory:')
    try:
        with patch('agrobot.telephony.HTTPConnection', local_http):
            line = AriAdapter(config, lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
                              lambda event: loop.call_soon_threadsafe(events.put_nowait, event))
            try:
                if not (await asyncio.to_thread(line.connect))['ready']:
                    raise RuntimeError('loopback not ready')
                channel = await asyncio.to_thread(line.external_media, 'A')
                yield pbx, line, channel, sessions, events
            finally:
                await asyncio.to_thread(line.close)
                for session in sessions:
                    await session.close()
    finally:
        pbx.close()


class RevocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_gap_flush(self):
        for mode in ('supported', 'timeout', 'unsupported', 'passthrough'):
            with self.subTest(mode=mode):
                wire = Wire()
                wire.timeout = mode == 'timeout'
                media = MediaSession('A', wire, SLIN16, supports_flush=mode != 'unsupported',
                                     passthrough=mode == 'passthrough')
                self.addAsyncCleanup(media.close)
                self.assertTrue(media.begin('r', 1))
                for seq in (0, 1):
                    self.assertTrue(await media.sendAudio('r', 1, seq, A[0]))
                self.assertFalse(await media.sendAudio('r', 1, 3, A[0]))
                await media.clearAudio('r', 1)  # may already have flushed on the gap
                self.assertFalse(await media.sendAudio('r', 1, 2, A[0]))
                grant = media.begin('r', 2)
                sent = await media.sendAudio('r', 2, 0, B[0])
                expected = [A[1], A[1]]
                if mode in ('supported', 'timeout'):
                    expected.append('FLUSH_MEDIA')
                ok = mode == 'supported'
                if ok:
                    expected.append(B[1])
                trace = ['flush' if x == 'FLUSH_MEDIA' else 'A' if x == A[1] else 'B' for x in wire.sent]
                self.assertEqual((grant, sent, wire.sent == expected), (ok, ok, True), trace)
                self.assertEqual(wire.sent, expected)

    async def test_pending_media_revocation(self):
        for order in ('bound', 'pending', 'reconnected'):
            with self.subTest(order=order):
                async with stand() as (pbx, line, channel, sessions, events):
                    ws = Socket()
                    task = asyncio.create_task(bind_media(ws, 'A', channel, supports_flush=True))
                    await asyncio.wait_for(ws.waiting.wait(), 2)
                    if order == 'bound':
                        ws.start()
                        sessions.append(await task)
                        self.assertTrue(sessions[0].begin('r', 1))
                    pbx.disconnect()
                    self.assertEqual(await asyncio.wait_for(events.get(), 2), 'qa')
                    if order == 'reconnected':
                        async with asyncio.timeout(2):
                            while not (await asyncio.to_thread(line.connect))['ready']:
                                await asyncio.sleep(0.01)
                    if order != 'bound':
                        ws.start()
                        try:
                            session = await task
                        except (OSError, ValueError, RuntimeError):
                            session = None
                        if session is not None:
                            sessions.append(session)
                            session.begin('r', 1)
                    sent = bool(sessions) and await sessions[0].sendAudio('r', 1, 0, A[0])
                    self.assertEqual((ws.closed, sent, len(ws.sent)), (1, False, 0))
                    if order != 'bound':
                        self.assertIsNone(session)

    async def test_application_replaced(self):
        async with stand() as (pbx, line, channel, sessions, events):
            ws = Socket()
            ws.start()
            media = await bind_media(ws, 'A', channel, supports_flush=True)
            sessions.append(media)
            self.assertTrue(media.begin('r', 1))
            pbx.emit(dict(type='ApplicationReplaced', application='other'))
            marker = dict(type='StasisStart', application='agrobot', channel={'id': 'control'})
            pbx.emit(marker)
            self.assertEqual(await asyncio.wait_for(events.get(), 2), marker)
            self.assertTrue(await media.sendAudio('r', 1, 0, A[0]))
            pbx.emit(dict(type='ApplicationReplaced', application='agrobot'))
            try:
                revoked = await asyncio.wait_for(events.get(), 2)
            except TimeoutError:
                revoked = None
            sent = await media.sendAudio('r', 1, 1, B[0])
            self.assertEqual((revoked, ws.closed, sent), ('qa', 1, False))
            self.assertEqual(ws.sent, [A[1]])
            with self.assertRaises(OSError):
                await asyncio.to_thread(line.external_media, 'A')
