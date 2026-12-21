"""Subscriber FastAPI application and Studio integration. One owner per Studio."""
import asyncio
from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import time

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from agrobot.api_campaigns import Conflict, version
from agrobot.api_studio import _publish_state
from agrobot.phone_api import Conversation, command, narrow
from agrobot.phone_dialogue import PhoneDialogue
from agrobot.phone_stream import Duplex
from agrobot.phones import normalize_phone

ROUTE = '/api/campaigns/{cid}/browser-phone'
SOCKET = '/handsets/control'
LIMIT = 3
RING_SECONDS = 40
END = {
    'completed': 'Разговор завершён.', 'cancelled': 'Вызов отменён.',
    'rejected': 'Вызов отклонён.', 'timeout': 'Время ожидания истекло.',
    'disconnected': 'Связь прервана.', 'failed': 'Не удалось продолжить разговор.',
}


class BrowserVoice(Conversation):
    """Reuse the actual published dialogue, barge-in, speech and consent controls."""
    def _run(self):
        greeting = narrow(self.session.greeting())
        with socket.socket(socket.AF_UNIX) as sock:
            self.sock = sock
            if self.stop.is_set():
                return 'stopped'
            self.session._current()
            sock.settimeout(16)
            sock.connect(SOCKET)
            sock.sendall(b'B'+bytes.fromhex(self.id))
            if sock.recv(1) != b'K':
                return 'failed'
            self.session._current()
            return Duplex(self, narrow, False).exchange(sock, greeting)


@dataclass
class Line:
    socket: WebSocket
    number: str
    current: object = None
    sending: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, state, **attrs):
        async with self.sending:
            await asyncio.wait_for(self.socket.send_json(dict(state=state, number=self.number, **attrs)), 2)


class Call:
    def __init__(self, line, voice, contact):
        self.line, self.voice, self.contact = line, voice, contact
        self.status = 'ringing'
        self.answer = asyncio.Event()
        self.stopped = asyncio.Event()
        self.frames = asyncio.Queue(maxsize=12)
        self.reset_sent = self.reset_ack = 0
        self.ready = False
        self.job = None

    def snapshot(self):
        return dict(call_id=self.voice.id, contact_id=self.contact, phone=self.line.number,
                    status=self.status, turns=self.voice.turns, active=not self.stopped.is_set(),
                    last_origin=self.voice.session.last_origin,
                    **({'dual_pending': True} if self.voice.session.dual_pending or
                       self.stopped.is_set() and self.voice.session.individual is not None else {}),
                    **({'dual_report': self.voice.session.dual_report} if self.voice.session.dual_report else {}))

    def stop(self, status):
        if not self.stopped.is_set():
            self.status = status
            self.stopped.set()
            self.voice.close()

    def control(self, action):
        if self.stopped.is_set():
            return
        if self.status == 'ringing' and action == 'answer':
            self.status = 'connected'
            self.answer.set()
        elif self.status == 'ringing' and action == 'reject':
            self.stop('rejected')
        elif self.status == 'connected' and action == 'hangup':
            self.stop('completed')

    async def send_audio(self, writer):
        # Pace the input. A stalled or muted microphone produces silence, never a burst.
        tick = time.monotonic()
        while True:
            frame = self.frames.get_nowait() if not self.frames.empty() else bytes(320)
            writer.write(b'\x10\x01\x40'+frame)
            await asyncio.wait_for(writer.drain(), 2)
            tick = max(tick+.020, time.monotonic()+.015)
            await asyncio.sleep(tick-time.monotonic())

    async def receive_audio(self, reader):
        pcm = bytearray()
        while True:
            header = await reader.readexactly(3)
            size = int.from_bytes(header[1:], 'big')
            if header[0] == 0:
                return
            if header[0] != 16 or size > 4096 or size % 2:
                raise ValueError('Некорректный звук АТС')
            pcm.extend(await reader.readexactly(size))
            while len(pcm) >= 320:
                async with self.line.sending:
                    session = self.voice.session
                    if session._flush_id != self.reset_sent:
                        self.reset_sent = session._flush_id
                        await asyncio.wait_for(self.line.socket.send_json(dict(state='reset_audio',
                            call_id=self.voice.id,reset_id=self.reset_sent)), 2)
                    # After a reset, do not replay tail frames in flight on the PBX leg.
                    block = bytes(pcm[:320])
                    if self.reset_sent and session._guard_token is None and session.speed.enabled and session._guard_turn:
                        block = bytes(320)
                    await asyncio.wait_for(self.line.socket.send_bytes(block), 2)
                    proof = self.voice.session._playback
                    if proof is not None:
                        for marker in proof.observe(block):
                            await asyncio.wait_for(self.line.socket.send_json(dict(
                                state='playback', call_id=self.voice.id, marker=marker)), 2)
                del pcm[:320]

    async def media(self):
        reader, writer = await asyncio.open_unix_connection(SOCKET)
        tasks = []
        try:
            writer.write(b'P'+bytes.fromhex(self.voice.id))
            await writer.drain()
            if await asyncio.wait_for(reader.readexactly(1), 22) != b'K':
                return
            self.ready = True
            tasks = [asyncio.create_task(self.send_audio(writer)), asyncio.create_task(self.receive_audio(reader))]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.ready = False
            for task in tasks:
                task.cancel()
            writer.close()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self):
        tasks = []
        worker = None
        try:
            manager = 'Agrobot'
            await self.line.send('ringing', call_id=self.voice.id, manager=manager)
            cancel = asyncio.create_task(self.stopped.wait())
            answer = asyncio.create_task(self.answer.wait())
            tasks.extend([cancel, answer])
            await asyncio.wait(tasks, timeout=RING_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            if self.stopped.is_set():
                return
            if not self.answer.is_set():
                self.stop('timeout')
                return
            await self.line.send('connected', call_id=self.voice.id, manager=manager)
            worker = asyncio.create_task(asyncio.to_thread(self.voice.call))
            media = asyncio.create_task(self.media())
            tasks.append(media)
            done, _ = await asyncio.wait([cancel, worker, media], timeout=310,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                self.stop('timeout')
            elif not self.stopped.is_set():
                if worker not in done:
                    await asyncio.wait([worker], timeout=.5)
                self.stop(self.voice.status if self.voice.status in END else 'failed')
        except (OSError, RuntimeError, WebSocketDisconnect):
            self.stop('disconnected')
        finally:
            self.stop('failed')
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if worker is None:
                with suppress(Exception):
                    await asyncio.to_thread(self.voice.session.close)
            else:
                await worker
            if self.line.current is self:
                try:
                    await self.line.send('ended', call_id=self.voice.id, reason=END[self.status])
                    self.line.current = None
                    await self.line.send('ready')
                except (OSError, RuntimeError, WebSocketDisconnect):
                    self.line.current = None


def install(app, service, studio):
    # All mutations of registrations and calls run on the ASGI event loop.
    phones = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    lines = {}
    calls = OrderedDict()
    recent = OrderedDict()
    dialing = asyncio.Lock()
    attempts = deque()
    assets = Path(__file__).parent / 'handset'

    @phones.get('/')
    async def index():
        return FileResponse(assets / 'index.html')

    @phones.get('/{name}')
    async def asset(name: str):
        from fastapi import HTTPException, Response
        if name in ('geist-latin-wght-normal.woff2', 'geist-cyrillic-wght-normal.woff2',
                'geist-mono-latin-wght-normal.woff2', 'geist-mono-cyrillic-wght-normal.woff2'):
            from agrobot.ui_fonts import FONTS
            return Response(FONTS[name], media_type='font/woff2')
        if name not in ('phone.css', 'phone.js', 'audio.js'):
            raise HTTPException(404)
        return FileResponse(assets / name)

    def imported(number):
        with service.db() as db:
            return db.execute('''SELECT 1 FROM campaign_contacts c JOIN recipients r USING(recipient_id)
                JOIN web_campaigns w ON w.owner_id=r.owner_id AND w.campaign_id=c.campaign_id
                WHERE r.owner_id=? AND r.phone_e164=?
                AND EXISTS (SELECT 1 FROM import_previews p JOIN import_events e USING(import_id)
                    JOIN json_each(e.receipt,'$.contact_ids') ids
                    WHERE p.owner_id=r.owner_id AND p.campaign_id=c.campaign_id
                    AND e.kind='import_applied' AND ids.value=c.contact_id) LIMIT 1''', (service.owner, number)).fetchone()

    @phones.websocket('/ws')
    async def subscribe(ws: WebSocket):
        if ws.headers.getlist('origin') != ['http://127.0.0.1:8765']:
            await ws.close(code=1008)
            return
        await ws.accept()
        line = None
        try:
            now = time.monotonic()
            while attempts and attempts[0] < now-60:
                attempts.popleft()
            if len(attempts) >= 60 or len(lines) >= 40:
                raise ValueError('Много подключений. Попробуйте через минуту.')
            attempts.append(now)
            opening = await asyncio.wait_for(ws.receive(), 12)
            if not opening.get('text'):
                raise ValueError('Введите номер телефона.')
            msg = json.loads(opening['text'])
            if type(msg) != dict or set(msg) != {'op', 'number'} or msg['op'] != 'register':
                raise ValueError('Введите номер телефона.')
            number = normalize_phone(msg['number'])
            if not await asyncio.to_thread(imported, number):
                raise ValueError('Номер не найден. Проверьте номер и импорт CSV.')
            if len(lines) >= 40:
                raise ValueError('Все трубки заняты.')
            if number in lines:
                raise ValueError('Этот номер уже подключён на другой трубке.')
            lines[number] = line = Line(ws, number)
            await line.send('ready')
            while True:
                event = await ws.receive()
                if event['type'] == 'websocket.disconnect':
                    break
                call = line.current
                if event.get('bytes') is not None:
                    data = event['bytes']
                    if len(data) != 320:
                        break
                    if call and call.ready and not call.stopped.is_set():
                        if call.frames.full():
                            call.frames.get_nowait()
                        call.frames.put_nowait(data)
                else:
                    message = json.loads(event['text'])
                    if (call and type(message) == dict and message.get('call_id') == call.voice.id):
                        if message.get('op') == 'player_empty':
                            ident=message.get('reset_id')
                            if type(ident) is int and ident==call.reset_sent and ident>call.reset_ack:
                                call.reset_ack=ident
                                call.voice.session.speed.note('player_empty')
                        elif message.get('op') == 'played':
                            proof = call.voice.session._playback
                            if proof is not None and call.ready and not call.stopped.is_set():
                                proof.ack(message.get('marker'))
                        else:
                            call.control(message.get('op'))
        except (ValueError, KeyError, TimeoutError, RecursionError) as exc:
            with suppress(OSError, RuntimeError, WebSocketDisconnect):
                reason = str(exc) if type(exc) == ValueError else 'Проверьте подключение и номер.'
                await ws.send_json(dict(state='error', reason=reason))
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            if line and lines.get(line.number) is line:
                del lines[line.number]
                if line.current:
                    line.current.stop('disconnected')
            with suppress(OSError, RuntimeError, WebSocketDisconnect):
                await ws.close()

    app.mount('/phone-test', phones)

    def load(cid):
        c = service.campaign(cid)
        ver = c['published_version']
        reason, sources, stock = '', [], False
        if not ver:
            reason = 'Сначала опубликуйте кампанию.'
        else:
            try:
                view = _publish_state(service, cid, ver)
                if not view['blocks']['dialogue'].get('collect'):
                    stock = service.stock is not None and view['template'] == 'rental'
                    src = c['published_source_id']
                    if src and not stock:
                        with suppress(Conflict, ValueError, PermissionError):
                            studio.prices._catalog(service, cid, ver, src)
                            sources.append(dict(id=src, name=src))
            except (Conflict, ValueError, PermissionError):
                reason = 'Проверьте публикацию и права кампании.'
        if not Path(SOCKET).is_socket():
            reason = 'Модуль браузерной телефонии недоступен.'
        return dict(config_version=ver, manager_version=c['published_manager_version'],
                    sources=sources, stock=stock, reason=reason,
                    contacts=service.queue(cid)['contacts'])

    def snapshot(cid, data):
        contacts = []
        for v in data['contacts']:
            line = lines.get(v['phone'])
            status = ('blocked' if v['blocked'] else 'offline' if not line else
                      'busy' if line.current else 'ready')
            contacts.append(dict(phone=v['phone'], contact_id=v['contact_id'], status=status))
        history = [c.snapshot() for c in reversed(calls.values()) if c.voice.cid == cid]
        return dict(data, contacts=contacts, calls=history, limit=LIMIT)

    @app.get(ROUTE)
    async def info(cid: str):
        return snapshot(cid, await asyncio.to_thread(load, cid))

    def prepare(cid, body, count):
        voices = []
        try:
            for _ in range(count):
                dialogue = PhoneDialogue(studio, service, cid, body['config_version'],
                                         source_id=body.get('source_id'), check_stock=body.get('check_stock', False),
                                         manager_version=body['manager_version'],
                                         dual_example=body.get('dual_example'), channel='browser')
                voices.append(BrowserVoice(cid, dialogue))
            return voices
        except Exception:
            for voice in voices:
                voice.session.close()
            raise

    @app.post(ROUTE)
    async def start(cid: str, body: dict):
        cmd = command(body)
        ids = body.get('contact_ids')
        if (set(body)-{'command_id', 'confirm', 'config_version', 'manager_version', 'contact_ids',
                       'source_id', 'check_stock', 'dual_example'}
                or 'dual_example' in body and body['dual_example'] not in ('repeat', 'vat', 'empty')
                or type(ids) != list or not 1 <= len(ids) <= LIMIT or any(type(i) != int for i in ids)
                or len(set(ids)) != len(ids) or type(body.get('config_version')) != int
                or type(body.get('manager_version')) != int or type(body.get('check_stock', False)) != bool
                or 'source_id' in body and type(body['source_id']) != str):
            raise ValueError('Проверьте параметры звонка и выбранные контакты.')
        async with dialing:
            data = await asyncio.to_thread(load, cid)
            if cmd in recent:
                if recent[cmd] != (cid, body):
                    raise Conflict('Эта команда уже использована.')
                return snapshot(cid, data)
            if data['reason']:
                raise Conflict(data['reason'])
            version(data['config_version'], body['config_version'])
            version(data['manager_version'], body['manager_version'])
            if (body.get('check_stock') and not data['stock'] or
                    'source_id' in body and body['source_id'] not in [s['id'] for s in data['sources']]):
                raise Conflict('Источник не разрешён для этого звонка.')
            if sum(c.job is not None and not c.job.done() for c in calls.values()) + len(ids) > LIMIT:
                raise Conflict('Не хватает свободных линий. Дождитесь окончания разговора.')
            ready = {v['contact_id']: lines[v['phone']] for v in snapshot(cid, data)['contacts']
                     if v['status'] == 'ready'}
            if any(i not in ready for i in ids) or len({ready[i].number for i in ids}) != len(ids):
                raise Conflict('Контакт недоступен, занят или звонок запрещён. Обновите список.')
            voices = await asyncio.to_thread(prepare, cid, body, len(ids))
            try:
                current = await asyncio.to_thread(load, cid)
                active = {v['contact_id']: lines[v['phone']] for v in snapshot(cid, current)['contacts']
                          if v['status'] == 'ready'}
                if (current['reason'] or current['config_version'] != data['config_version']
                        or current['manager_version'] != data['manager_version']
                        or any(active.get(i) is not ready[i] for i in ids)):
                    raise Conflict('Изменилась публикация или подключение. Повторите проверку.')
            except BaseException:
                for voice in voices:
                    await asyncio.to_thread(voice.session.close)
                raise
            for i, voice in zip(ids, voices):
                call = Call(ready[i], voice, i)
                calls[voice.id] = ready[i].current = call
                call.job = asyncio.create_task(call.run())
            recent[cmd] = cid, body
            if len(recent) > 1024:
                recent.popitem(last=False)
            for key, old in list(calls.items()):
                if len(calls) <= 48:
                    break
                if old.job.done():
                    del calls[key]
            return snapshot(cid, current)

    @app.post(ROUTE+'/stop')
    async def stop(cid: str, body: dict):
        data = await asyncio.to_thread(load, cid)
        if set(body) != {'call_id'} or type(body['call_id']) != str:
            raise ValueError('Укажите один звонок.')
        call = calls.get(body['call_id'])
        if not call or call.voice.cid != cid:
            raise Conflict('Проверьте активный звонок.')
        call.stop('cancelled')
        return snapshot(cid, data)
