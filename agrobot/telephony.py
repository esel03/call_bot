"""Управление одним профилем ARI. dids — подтверждённый оператором список
профиля, а не имена endpoint. Доступен только при online PJSIP и живом WS.
Dial с пустым dialstatus — начало набора; BUSY/NOANSWER — недозвон;
ChannelStateChange Ringing/Up — гудки/ответ; ChannelDestroyed — конец.
Шлюз должен передавать устойчивый event_id либо sequence на линии. Штатный
кадр без такого расширения идёт на сверку, timestamp не заменяет ключ.
"""

import base64
import hashlib
import json
import os
import re
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from threading import Event, Lock, Thread, Timer, current_thread
from time import monotonic
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from .commands import _id, forbidden, utc
from .media import ExternalMediaChannel, MediaControl
from .phones import normalize_phone
from .sip_stand import external_media_params, validate_stand
from .storage import begin_write, handoff


_LIMIT = 1024 * 1024
_IO = (OSError, HTTPException, ValueError)
_DIAL = {'': 'dial_started', 'BUSY': 'busy', 'NOANSWER': 'no_answer', 'ANSWER': 'answered',
         'RINGING': 'ringing', 'CHANUNAVAIL': 'failed', 'CONGESTION': 'failed',
         'PROGRESS': 'progress', 'PROCEEDING': 'progress'}


@dataclass
class _Transfer:
    connection: HTTPConnection | None
    line: str
    target: tuple | None = None


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError('Истёк срок операции ARI')
    return seconds


@contextmanager
def _bounded(conn, deadline):
    # Таймаут recv начинается заново с каждым байтом. Прерываем и чтение
    # через makefile, даже если HTTPConnection уже отделил сокет ответа.
    sock = conn.sock

    def interrupt():
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)

    timer = Timer(_remaining(deadline), interrupt)
    timer.daemon = True
    timer.start()
    try:
        yield
        _remaining(deadline)
    finally:
        timer.cancel()


def _response(conn):
    with conn.getresponse() as response:
        if not 200 <= response.status < 300:
            raise OSError('ARI отказал в запросе')
        if response.status == 204:
            return {}
        raw = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise OSError('Превышен размер ответа ARI')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise OSError('Неверный ответ ARI')
        return data


def _frames(sock, stream):
    # Серверные кадры RFC 6455 без расширений. Ограничение на всё сообщение.
    def read(size):
        data = stream.read(size)
        if len(data) != size:
            raise EOFError
        return data

    message = None
    while True:
        header, size = read(2)
        opcode = header & 15
        final = header & 128
        if header & 112 or size & 128 or opcode == 8:
            return
        if opcode in (9, 10):
            if not final or size > 125:
                return
            data = read(size)
            if opcode == 9:
                mask = os.urandom(4)
                sock.sendall(bytes([138, 128 | size]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
            continue
        if opcode == 1 and message is None:
            message = bytearray()
        elif opcode != 0 or message is None:
            return
        if size >= 126:
            size = int.from_bytes(read(2 if size == 126 else 8), 'big')
        if len(message) + size > _LIMIT:
            return
        message.extend(read(size))
        if final:
            yield message.decode('utf-8')
            message = None


class AriAdapter:
    def __init__(self, config, clock, on_event):
        for field in ('profile_id', 'source', 'app', 'trunk', 'username', 'password'):
            if not _id(config.get(field)):
                raise ValueError(field)
        for field in ('connect_timeout', 'event_timeout', 'stop_timeout'):
            value = config[field]
            if type(value) not in (int, float) or not 0 < value <= 86400:
                raise ValueError(field)
        url = urlsplit(config['base_url'])
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                or url.query or url.fragment):
            raise ValueError('base_url')
        self._url = url
        self._base = url.path.rstrip('/')
        self.profile_id, self.source = config['profile_id'], config['source']
        self._app, self._trunk = config['app'], config['trunk']
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', self._trunk):
            raise ValueError('trunk')
        credentials = (config['username'] + ':' + config['password']).encode()
        self._headers = {'Authorization': 'Basic ' + base64.b64encode(credentials).decode()}
        if (not isinstance(config['dids'], (tuple, list))
                or any(normalize_phone(did) != did for did in config['dids'])):
            raise ValueError('dids')
        self._dids = tuple(dict.fromkeys(config['dids']))
        # Stock Asterisk frames do not contain event_id/sequence. The explicit
        # local profile opts into content-addressed IDs from the authenticated
        # subscription. External webhook inputs still require their own IDs.
        self._native_event_ids = config.get('native_event_ids', False)
        if type(self._native_event_ids) is not bool or self._native_event_ids and url.hostname != '127.0.0.1':
            raise ValueError('native_event_ids requires a local trusted ARI subscription')
        self._stand = None
        if 'stand' in config:
            validate_stand(config['stand'])
            stand = config['stand'].copy()
            if (self._dids or self.route != (stand['app'], stand['extension'])
                    or config['base_url'] != f"http://{stand['ari_bind']}:8088/ari"
                    or not callable(config.get('close_audio'))):
                raise ValueError('Invalid private ARI profile')
            self._stand = stand
        self._connect_seconds = config['connect_timeout']
        self._event_seconds = config['event_timeout']
        self._stop_seconds = config['stop_timeout']
        self._path = os.path.realpath(config['db_path'])
        self._clock, self._on_event = clock, on_event
        self._close_audio = config.get('close_audio')
        if self._close_audio is not None and not callable(self._close_audio):
            raise ValueError('close_audio')
        self._ws = self._reader = None
        self._control = None
        self._closed = False
        self._lock = Lock()
        self._timers = Lock()
        self._deadlines = {}
        self._shutdown = Event()
        self._monitor = None
        self._connections = ThreadPoolExecutor(max_workers=2, thread_name_prefix='ari-connect')
        self._replies = ThreadPoolExecutor(max_workers=4, thread_name_prefix='ari-reply')

    @property
    def route(self):
        return self._app, self._trunk

    def matches(self, path, params):
        return (path == self._path and params['profile_id'] == self.profile_id and params['source'] == self.source)

    def _connection(self, deadline):
        cls = HTTPSConnection if self._url.scheme == 'https' else HTTPConnection
        conn = cls(self._url.hostname, self._url.port, timeout=_remaining(deadline))
        # DNS и перебор адресов не ограничены тайм-аутом одного сокета.
        # В исполнителе только установка соединения, никогда не отправка.
        try:
            future = self._connections.submit(conn.connect)
        except RuntimeError as error:
            raise OSError('Адаптер закрыт') from error
        try:
            future.result(timeout=_remaining(deadline))
        except _IO:
            future.cancel()
            future.add_done_callback(lambda _: conn.close())
            raise
        return conn

    def _request(self, method, path, deadline):
        with closing(self._connection(deadline)) as conn, _bounded(conn, deadline):
            conn.request(method, self._base + path, headers=self._headers)
            return _response(conn)

    def _online(self, deadline):
        endpoint = self._request('GET', '/endpoints/PJSIP/' + self._trunk, deadline)
        return (endpoint.get('technology') == 'PJSIP' and endpoint.get('resource') == self._trunk
                and endpoint.get('state') == 'online')

    def connect(self):
        deadline = monotonic() + self._connect_seconds
        with self._lock:
            try:
                if (not self._closed and (self._dids or self._stand) and self._online(deadline)):
                    if self._ws is None:
                        # The previous reader must finish close_audio before reuse of the profile.
                        if self._reader and self._reader.is_alive():
                            raise OSError('ARI disconnect in progress')
                        self._subscribe(deadline)
                    ready = self._controlled()
                else:
                    ready = False
            except _IO:
                ready = False
            capabilities = ['events', 'external_media'] if self._stand else ['dial', 'hangup', 'status', 'events']
            return dict(ready=ready, profile_id=self.profile_id,
                        capabilities=capabilities if ready else [],
                        reason=None if ready else 'Линия или разрешённые номера недоступны')

    def _controlled(self):
        return not self._closed and self._ws is not None and not self._control.revoked

    def external_media(self, session_id):
        params = external_media_params(self._stand, session_id)
        control = self._control
        if not self._controlled() or self._control is not control:
            raise OSError('No ARI control connection')
        channel = self._request('POST', '/channels/externalMedia?' + urlencode(params),
                                monotonic() + self._connect_seconds)
        if (control.revoked or channel.get('id') != params['channelId']
                or not _id(channel.get('name'))):
            raise OSError('Unconfirmed ExternalMedia channel')
        return ExternalMediaChannel(channel, control)

    def available(self, did):
        return self._controlled() and did in self._dids

    def listCallerIds(self):
        control = self._control
        try:
            if (self._controlled() and self._online(monotonic() + self._connect_seconds)
                    and self._control is control and not control.revoked):
                return list(self._dids)
        except _IO:
            pass
        return []

    @contextmanager
    def outbound(self):
        # Подготовка сети до handoff. Разрешение только на этом стеке и только
        # после commit пары attempt/line в DispatchStore. Не восстанавливать его.
        transfer = None
        if self.listCallerIds():
            conn = None
            try:
                conn = self._connection(monotonic() + self._connect_seconds)
                conn.sock.settimeout(self._event_seconds)
                transfer = _Transfer(conn, uuid4().hex)
            except _IO:
                if conn:
                    conn.close()
        try:
            yield transfer
        finally:
            if transfer and transfer.connection:
                transfer.connection.close()

    def dial(self, to, callerId, attemptId, *, _transfer=None):
        if not _transfer or _transfer.target != (to, callerId, attemptId) or not self.available(callerId):
            raise OSError('Нет допуска к передаче')
        _transfer.target = None
        conn, line = _transfer.connection, _transfer.line
        args = dict(endpoint=f'PJSIP/{to}@{self._trunk}', callerId=callerId, channelId=line, app=self._app)
        try:
            conn.request('POST', self._base + '/channels?' + urlencode(args), headers=self._headers)
            future = self._replies.submit(self._reply, conn, line, monotonic() + self._event_seconds)
        except (OSError, HTTPException, RuntimeError):
            return dict(line_id=line, result='unknown')
        _transfer.connection = None
        return future

    @staticmethod
    def _reply(conn, line, deadline):
        with closing(conn):
            try:
                with _bounded(conn, deadline):
                    if _response(conn).get('id') == line:
                        return dict(line_id=line, result='accepted')
            except _IO:
                pass
        return dict(line_id=line, result='unknown')

    def _binding(self, *, aid=None, line=None):
        if self._closed or not (_id(aid) or _id(line)):
            return None
        with closing(sqlite3.connect(self._path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('''SELECT a.attempt_id,a.line_id,a.status,a.ended_at,b.event_id,
                    coalesce((SELECT p.received_at FROM attempt_events p WHERE p.attempt_id=a.attempt_id
                        AND p.line_id=a.line_id AND p.kind='on_call_event' AND p.outcome='applied'
                        ORDER BY p.rowid DESC LIMIT 1),a.dispatched_at) AS progress_at,
                    r.owner_id,r.campaign_id,r.run_id,b.did,b.phone_e164
                FROM attempts a JOIN attempt_runs r ON r.id=a.run
                JOIN attempt_events e ON e.attempt_id=a.attempt_id AND e.line_id=a.line_id
                JOIN ari_bindings b ON b.event_id=e.event_id AND b.channel_id=a.line_id
                WHERE e.kind='dispatch' AND e.outcome='applied' AND a.status<>'cancelled'
                AND b.app=? AND b.trunk=? AND b.did=json_extract(r.settings,'$.did')
                AND json_extract(r.settings,'$.profile_id')=? AND json_extract(r.settings,'$.source')=?
                AND a.attempt_id=coalesce(?,a.attempt_id) AND a.line_id=coalesce(?,a.line_id) LIMIT 2''',
                (*self.route, self.profile_id, self.source, aid, line)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def _channel_matches(self, row, channel):
        caller = channel.get('caller', {})
        name = channel.get('name')
        return (channel.get('id') == row['line_id'] and isinstance(caller, dict)
                and caller.get('number', row['did']) == row['did']
                and (name is None or isinstance(name, str) and name.startswith('PJSIP/' + self._trunk + '-')))

    def _deadline(self, row):
        return datetime.fromisoformat(row['progress_at']) + timedelta(seconds=self._event_seconds)

    def watch(self, aid):
        row = self._binding(aid=aid)
        if not row or row['ended_at']:
            return
        with self._timers:
            if self._closed:
                return
            self._deadlines.setdefault((aid, row['line_id']), self._deadline(row))
            if not self._monitor:
                self._monitor = Thread(target=self._watch_events, name='ari-deadlines', daemon=True)
                self._monitor.start()

    def _watch_events(self):
        # Общий WS может оставаться активным за счёт других каналов и ping.
        while not self._shutdown.wait(min(0.1, self._event_seconds)):
            now = datetime.fromisoformat(utc(self._clock()))
            with self._timers:
                for key, due in list(self._deadlines.items()):
                    if due is not None and now >= due and not self._closed:
                        self._deadlines[key] = None
                        self._replies.submit(self._check_due, key)

    def _check_due(self, key):
        aid, line = key
        due = None
        try:
            row = self._binding(aid=aid, line=line)
            if row and not row['ended_at']:
                # Перечитать подтверждённый переход, а не время последнего кадра.
                due = self._deadline(row)
                if datetime.fromisoformat(utc(self._clock())) >= due:
                    self._status(aid, row)
                    due = None
        except sqlite3.Error:
            due = datetime.fromisoformat(utc(self._clock())) + timedelta(seconds=self._event_seconds)
        finally:
            with self._timers:
                if self._deadlines.get(key) is None:
                    if due is None:
                        self._deadlines.pop(key, None)
                    else:
                        self._deadlines[key] = due

    def status(self, attemptId):
        return self._status(attemptId, self._binding(aid=attemptId))

    def _status(self, attemptId, row):
        result = dict(attempt_id=attemptId, line_id=None, status='unknown')
        if not row:
            return result
        line = result['line_id'] = row['line_id']
        if row['ended_at']:
            state = 'line_ended' if row['status'] in ('dialing', 'ringing') else row['status']
            return dict(result, status=state, ended_at=row['ended_at'])
        now = datetime.fromisoformat(utc(self._clock()))
        result['timeout'] = now >= self._deadline(row)
        try:
            channel = self._request('GET', '/channels/' + line, monotonic() + self._event_seconds)
            if self._channel_matches(row, channel):
                state = channel.get('state')
                if state in ('Up', 'Ringing'):
                    result['status'] = 'answered' if state == 'Up' else 'ringing'
        except _IO:
            pass
        if result['timeout']:
            after = datetime.fromisoformat(utc(self._clock()))
            with self._timers:
                self._deadlines[attemptId, line] = after + timedelta(seconds=self._event_seconds)
        return result

    reconcile = status

    def _stop_status(self, binding, *, requested=False):
        from .completion import current_dispatch

        with closing(sqlite3.connect(self._path, timeout=self._stop_seconds)) as db, handoff, db:
            db.row_factory = sqlite3.Row
            begin_write(db)
            row = current_dispatch(db, binding['event_id'], binding['attempt_id'])
            if not row or row['line_id'] != binding['line_id']:
                raise OSError('Изменилась привязка линии')
            if not requested and row['stop_status'] is not None:
                return row['stop_status']
            # Не повторять DELETE после таймаута или рестарта. Даже успешный
            # ответ не является подтверждением конца линии.
            db.execute('''UPDATE reservation_progress SET stop_status=:result WHERE run=:run
                          AND reservation_id=:reservation_id AND admission_version=:admission_version''',
                       dict(row, result='requested' if requested else 'unknown'))

    def hangup(self, line_id):
        deadline = monotonic() + self._stop_seconds
        row = self._binding(line=line_id)
        if not row:
            raise OSError('Чужая линия')
        if row['ended_at']:
            return dict(line_id=line_id, result='ended')
        try:
            prior = self._stop_status(row)
            if prior == 'unknown':
                raise OSError('Исход прежнего отбоя неизвестен')
            if prior is None:
                self._request('DELETE', '/channels/' + line_id, deadline)
                self._stop_status(row, requested=True)
        except (*_IO, sqlite3.Error) as error:
            # ChannelDestroyed мог быть зафиксирован до ответа на DELETE.
            ended = self._binding(aid=row['attempt_id'], line=line_id)
            if ended and ended['event_id'] == row['event_id'] and ended['ended_at']:
                return dict(line_id=line_id, result='ended')
            raise OSError('Отбой не подтверждён') from error
        return dict(line_id=line_id, result='requested')

    stop = hangup

    def onCallEvent(self, event):
        if not isinstance(event, dict) or event.get('profile_id') != self.profile_id or event.get('source') != self.source:
            return forbidden()
        if not all(_id(event.get(k)) for k in ('attempt_id', 'line_id')):
            return forbidden()
        row = self._binding(aid=event['attempt_id'], line=event['line_id'])
        if not row or event.get('scope') != self._scope(row):
            return forbidden()
        return self._persist(event, row)

    def _persist(self, event, row):
        if event.get('to', row['phone_e164']) != row['phone_e164'] or event.get('callerId', row['did']) != row['did']:
            return forbidden()
        try:
            json.dumps(event, sort_keys=True, allow_nan=False)
        except (ValueError, TypeError, OverflowError):
            return dict(outcome='reconcile', event_id=None)
        return self._on_event(event)

    @staticmethod
    def _scope(row):
        return {k: row[k] for k in ('owner_id', 'campaign_id', 'run_id')}

    def _frame(self, frame):
        if not isinstance(frame, dict) or frame.get('application') != self._app:
            return
        kind = frame.get('type')
        if kind == 'ApplicationReplaced':
            raise ConnectionError('ARI application replaced')
        channel = frame.get('peer' if kind == 'Dial' else 'channel')
        if not isinstance(channel, dict) or not _id(channel.get('id')):
            return
        if self._stand:
            if kind in ('StasisStart', 'StasisEnd', 'ChannelDestroyed'):
                self._on_event(frame)
            return
        if kind == 'Dial':
            code = frame.get('dialstatus')
            status = _DIAL.get(code) if isinstance(code, str) else None
        elif kind == 'ChannelStateChange':
            state = channel.get('state')
            if not isinstance(state, str):
                status = None
            elif state in ('Down', 'Dialing', 'OffHook', 'Pre-ring', 'Ring', 'Dialing Offhook'):
                status = 'progress'
            else:
                status = {'Ringing': 'ringing', 'Up': 'answered'}.get(state)
        elif kind == 'ChannelDestroyed':
            status = 'line_ended'
        elif self._native_event_ids and kind == 'ChannelCreated':
            status = 'dial_started'
        elif self._native_event_ids and kind == 'StasisStart' and channel.get('state') == 'Up':
            status = 'answered'
        else:
            return
        row = self._binding(line=channel['id'])
        if not row or not self._channel_matches(row, channel):
            return
        event = dict(scope=self._scope(row), profile_id=self.profile_id, source=self.source,
                     attempt_id=row['attempt_id'], line_id=row['line_id'])
        if any(frame[k] != event[k] for k in event if k in frame):
            return
        event.update(status=status or 'unknown', occurred_at=frame.get('timestamp'))
        if status == 'line_ended':
            reason = frame.get('end_reason', frame.get('cause_txt'))
            if _id(reason):
                event['end_reason'] = reason
        if any(frame[k] != event[k] for k in ('status', 'occurred_at') if k in frame):
            event['status'] = 'unknown'
        raw = json.dumps(frame, sort_keys=True, allow_nan=False, separators=(',', ':'))
        event['frame_digest'] = hashlib.sha256(raw.encode()).hexdigest()
        target = f"{row['phone_e164']}@{self._trunk}"
        if 'dialstring' in frame and frame['dialstring'] not in (target, 'PJSIP/' + target):
            event['status'] = 'unknown'
        for key in ('event_id', 'sequence', 'to', 'callerId', 'owner_id', 'campaign_id', 'run_id',
                    'job_id', 'contact_id', 'call_id', 'reservation_id', 'reservation_version',
                    'admission_version', 'claim_version', 'plan_version', 'snapshot_id'):
            if key in frame:
                event[key] = frame[key]
        if self._native_event_ids and 'event_id' not in event and 'sequence' not in event:
            event['event_id'] = 'ari:' + event['frame_digest']
            if row['status'] == 'queued' and event['status'] in ('ringing', 'answered', 'busy', 'no_answer',
                                                                'rejected', 'failed', 'line_ended'):
                # Native ARI may first report a bound channel at StasisStart.
                # Its creationtime is a real observation of the attempt start.
                creation = channel.get('creationtime')
                if isinstance(creation, str):
                    started = dict(event, status='dial_started', occurred_at=creation,
                                   event_id=event['event_id'] + ':creation')
                    started.pop('end_reason', None)
                    self._persist(started, row)
                    row = self._binding(line=channel['id']) or row
            if event['status'] == 'line_ended' and row['status'] in ('dialing', 'ringing'):
                # The final Q.850 cause from this one bound channel is direct
                # telephony evidence. Only explicit standard causes classify a
                # nonconnection; unknown causes leave the original reconcile path.
                outcome = {17: 'busy', 18: 'no_answer', 19: 'no_answer', 21: 'rejected',
                           1: 'failed', 3: 'failed', 27: 'failed', 34: 'failed', 38: 'failed',
                           41: 'failed', 42: 'failed', 47: 'failed'}.get(frame.get('cause'))
                if outcome:
                    terminal = dict(event, status=outcome, event_id=event['event_id'] + ':cause')
                    terminal.pop('end_reason', None)
                    self._persist(terminal, row)
                    row = self._binding(line=channel['id']) or row
        self._persist(event, row)

    def _subscribe(self, deadline):
        key = base64.b64encode(os.urandom(16)).decode()
        headers = dict(self._headers, Upgrade='websocket', Connection='Upgrade')
        headers['Sec-WebSocket-Key'] = key
        headers['Sec-WebSocket-Version'] = '13'
        conn = self._connection(deadline)
        try:
            with _bounded(conn, deadline):
                conn.request('GET', self._base + '/events?' + urlencode({'app': self._app}), headers=headers)
                response = conn.getresponse()
            accept = hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
            if (response.status != 101 or response.getheader('Upgrade', '').lower() != 'websocket'
                    or 'upgrade' not in response.getheader('Connection', '').lower()
                    or response.getheader('Sec-WebSocket-Accept') != base64.b64encode(accept).decode()):
                response.close()
                raise OSError('ARI WebSocket недоступен')
            # Срок конкретной попытки не закрывает общий канал поздних фактов.
            conn.sock.settimeout(None)
        except _IO:
            conn.close()
            raise
        self._control = MediaControl()
        self._ws = conn.sock
        self._reader = Thread(target=self._listen, args=(conn, response, self._control),
                              name='ari-events', daemon=True)
        self._reader.start()

    def _listen(self, conn, response, control):
        sock = conn.sock
        try:
            with closing(conn), response:
                for data in _frames(sock, response.fp):
                    if self._ws is not sock:
                        break
                    try:
                        self._frame(json.loads(data))
                    except (ValueError, TypeError):
                        continue
        except (OSError, EOFError, sqlite3.Error):
            pass
        finally:
            control.revoke()
            with self._lock:
                if self._ws is sock:
                    self._ws = None
            # Не ждать записи в журнал и не синтезировать ChannelDestroyed.
            try:
                from .dispatch import disconnect_voice
                disconnect_voice(self)
                if self._reader is current_thread() and self._close_audio:
                    self._close_audio(self.profile_id)
            finally:
                control.close_remaining()

    def close(self):
        self._shutdown.set()
        with self._lock:
            if self._control:
                self._control.revoke()
            self._closed = True
            ws, self._ws = self._ws, None
            if ws:
                with suppress(OSError):
                    ws.shutdown(socket.SHUT_RDWR)
        if self._reader and self._reader is not current_thread():
            self._reader.join(self._stop_seconds)
        if self._monitor and self._monitor is not current_thread():
            self._monitor.join(self._stop_seconds)
        self._connections.shutdown(wait=False)
        self._replies.shutdown(wait=False)
