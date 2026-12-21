"""One event-loop owner per media WebSocket; ARI events travel separately."""

import asyncio
from collections import deque
from threading import Lock

from .audio_frames import FRAME_BYTES, SLIN16, AudioFrameError, decode_frame, encode_frame, validate_format


class MediaControl:
    """One ARI subscription. Registration and revocation share a short lock."""

    def __init__(self):
        self._lock = Lock()
        self._sessions = {}
        self.revoked = False

    def register(self, channel, session):
        with self._lock:
            if self.revoked or channel.claimed:
                raise ConnectionError('Expired or consumed ExternalMedia grant')
            channel.claimed = True
            self._sessions[session] = asyncio.get_running_loop()

    def discard(self, session):
        with self._lock:
            self._sessions.pop(session, None)

    def revoke(self):
        with self._lock:
            self.revoked = True

    def close_remaining(self):
        # A bind may have completed just before loss, before the caller tracked it.
        with self._lock:
            sessions, self._sessions = self._sessions, {}
        for session, loop in sessions.items():
            try:
                loop.call_soon_threadsafe(session._schedule_close)
            except RuntimeError:
                session.diagnostics.append('media loop closed before ARI cleanup')


class ExternalMediaChannel(dict):
    """Keep the ARI response mapping and its local, single-use grant together."""

    def __init__(self, response, control):
        super().__init__(response)
        self.identity = response['id'], response['name']
        self.control = control
        self.claimed = False


class MediaWebSocket:
    """FastAPI/Starlette WebSocket accepted with subprotocol media."""

    def __init__(self, websocket, *, wait_empty=None):
        if websocket.scope.get('agrobot.media'):
            raise ValueError('WebSocket already bound')
        websocket.scope['agrobot.media'] = True
        self._ws = websocket
        self._wait_empty = wait_empty

    async def wait_empty(self, response_id, epoch):
        # A channel-bound player probe, not a second reader on the socket.
        if self._wait_empty is None:
            return False
        return await self._wait_empty(response_id, epoch)

    async def recv(self):
        message = await self._ws.receive()
        if message['type'] != 'websocket.receive':
            raise ConnectionError('Media WebSocket disconnected')
        return message['bytes'] if message.get('bytes') is not None else message['text']

    async def send_bytes(self, data):
        await self._ws.send_bytes(data)

    async def send_text(self, text):
        await self._ws.send_text(text)

    async def close(self):
        await self._ws.close()


def _start(text):
    fields = {}
    for token in text.split()[1:]:
        key, sep, value = token.partition(':')
        if not sep or not value or key in fields:
            raise AudioFrameError('Malformed MEDIA_START')
        fields[key] = value
    if (fields.get('optimal_frame_size') != str(FRAME_BYTES)
            or fields.get('format', 'slin16') != 'slin16'
            or fields.get('ptime', str(SLIN16.frame_ms)) != str(SLIN16.frame_ms)):
        raise AudioFrameError('Incompatible MEDIA_START format or frame size')
    return fields


async def bind_media(websocket, session_id, channel, *, supports_flush, wait_empty=None, on_control=None,
                     reframe_input=False):
    """Match the accepted socket to the ARI ExternalMedia response before output."""
    wire = MediaWebSocket(websocket, wait_empty=wait_empty)
    try:
        async with asyncio.timeout(5):
            message = await wire.recv()
        if not isinstance(message, str) or message.split()[:1] != ['MEDIA_START']:
            raise AudioFrameError('Expected MEDIA_START')
        start = _start(message)
        if (not isinstance(channel, ExternalMediaChannel) or not start.get('connection_id')
                or channel.identity != (channel.get('id'), channel.get('name'))
                or channel.identity != ('media-' + session_id, start.get('channel'))
                or start.get('channel_id', channel['id']) != channel['id']
                or supports_flush and (start.get('passthrough', 'false') != 'false'
                                       or start.get('unbuffered', 'false') != 'false')):
            raise ValueError('Wrong ExternalMedia channel')
        session = MediaSession(session_id, wire, SLIN16, supports_flush=supports_flush,
                               passthrough=False)
        session._started = True
        session._on_control = on_control
        session._reframe_input = reframe_input
        session._control = channel.control
        channel.control.register(channel, session)
        return session
    except (Exception, asyncio.CancelledError):
        await wire.close()
        raise


def _valid_key(response_id, epoch):
    return (type(response_id) is str and bool(response_id.strip())
            and type(epoch) is int and epoch >= 0)


class MediaSession:
    def __init__(self, session_id, transport, fmt, *, supports_flush, passthrough):
        validate_format(fmt)
        if type(session_id) is not str or not session_id.strip():
            raise ValueError('Missing media session ID')
        if type(supports_flush) is not bool or type(passthrough) is not bool:
            raise ValueError('Invalid flush capabilities')
        if getattr(transport, '_media_owner', None) is not None:
            raise ValueError('Media transport already bound')
        transport._media_owner = session_id
        self._session_id = session_id
        self._wire = transport
        self._control = None
        self._fmt = fmt
        self._supports_flush = supports_flush
        self._passthrough = passthrough
        self._writer = asyncio.Condition()
        self._waiting = deque()
        self._sending = False
        self._closed = self._blocked = self._started = self._clearing = False
        self._active = None
        self._sent_key = None
        self._next_epoch = None
        self._receive_clock = None
        self._owner = None
        self._close_pipeline = None
        self._reading = False
        self._on_control = None
        self._reframe_input = False
        self._rx_pending = bytearray()
        self.received_ms = None
        self.diagnostics = []

    @property
    def session_id(self):
        return self._session_id

    def _connected(self):
        return not self._closed and (self._control is None or not self._control.revoked)

    def _available(self):
        return self._connected() and not self._blocked

    @property
    def playback_epoch(self):
        return self._next_epoch

    def advance_epoch(self, epoch, *, owner):
        # Admission changes independently of a writer already holding a lease.
        if owner is None or owner is not self._owner or type(epoch) is not int or epoch < 0:
            raise ValueError('Invalid playback epoch or owner')
        self._next_epoch = max(self._next_epoch or 0, epoch)

    def begin(self, response_id, epoch, *, owner=None) -> bool:
        if (owner is not self._owner or not self._available() or self._clearing or self._active is not None
                or not _valid_key(response_id, epoch)
                or (self._next_epoch is not None and epoch != self._next_epoch)
                or (response_id, epoch) == self._sent_key):
            return False
        self._sent_key = None
        self._active = (response_id, epoch)
        self._next_epoch = epoch
        self._sequence = 0
        return True

    def claim_pipeline(self, clock_ms, close_pipeline):
        if (self._owner is not None or not self._available() or self._reading
                or self._active is not None or self._clearing or self._sending or self._waiting):
            raise RuntimeError('Media session busy or unavailable')
        if not callable(clock_ms):
            raise ValueError('Expected a monotonic millisecond clock')
        if not callable(close_pipeline):
            raise ValueError('Expected a pipeline close callback')
        self._receive_clock = clock_ms
        self._close_pipeline = close_pipeline
        self._owner = object()
        return self._owner

    async def receiveAudio(self, *, owner=None) -> tuple[int, ...]:
        if owner is not self._owner or self._reading:
            raise RuntimeError('Media reader already claimed')
        self._reading = True
        try:
            return await self._receive()
        finally:
            self._reading = False

    async def _receive(self):
        while self._connected():
            if self._reframe_input and len(self._rx_pending) >= FRAME_BYTES:
                payload = bytes(self._rx_pending[:FRAME_BYTES])
                del self._rx_pending[:FRAME_BYTES]
                return decode_frame(payload, self._fmt)
            try:
                message = await self._wire.recv()
            except Exception:
                self._blocked = True
                self.diagnostics.append('input disconnected')
                raise
            if not self._connected():
                break
            if not isinstance(message, str):
                if self._receive_clock is not None:
                    self.received_ms = self._receive_clock()
                if self._reframe_input:
                    # Native chan_websocket can emit the short tail of a source
                    # frame (e.g. a WAV file) as well as a nominal SLIN16 frame.
                    # Never create samples: retain the even PCM remainder and
                    # form exact internal 20 ms frames only as bytes arrive.
                    if type(message) is not bytes or not 0 < len(message) <= 64 * FRAME_BYTES or len(message) % 2:
                        raise AudioFrameError('Invalid native PCM message')
                    self._rx_pending.extend(message)
                    continue
                return decode_frame(message, self._fmt)
            if message.split()[:1] == ['MEDIA_START']:
                try:
                    if self._started:
                        raise AudioFrameError('Repeated MEDIA_START')
                    _start(message)
                except AudioFrameError:
                    self._blocked = True
                    await self.close()
                    raise
                self._started = True
            elif self._on_control is not None:
                self._on_control(message)
        raise ConnectionError('Media session closed')

    def _allowed(self, response_id, epoch):
        return (self._available() and _valid_key(response_id, epoch)
                and self._active == (response_id, epoch))

    def finish_output(self, response_id, epoch, *, owner):
        """Release the writer, not a playback confirmation."""
        if owner is not self._owner or self._sending or not self._allowed(response_id, epoch):
            return False
        self._sent_key, self._active = self._active, None
        return True

    async def sendAudio(self, response_id, epoch, sequence, pcm, *, owner=None, allowed=None, write=None) -> bool:
        if (owner is not self._owner or type(sequence) is not int or sequence < 0
                or not self._allowed(response_id, epoch) or (allowed is not None and not allowed())):
            return False
        async with self._writer:
            # A newly runnable sender can acquire the condition before a notified one.
            ticket = object()
            self._waiting.append(ticket)
            try:
                while self._sending or self._waiting[0] is not ticket:
                    if not self._allowed(response_id, epoch):
                        return False
                    await self._writer.wait()
            finally:
                self._waiting.remove(ticket)
                # Cancellation, a duplicate or invalid PCM can skip send_bytes.
                if self._waiting and not self._sending:
                    self._writer.notify_all()
            if not self._allowed(response_id, epoch) or (allowed is not None and not allowed()):
                return False
            if sequence < self._sequence:
                self.diagnostics.append(f'output duplicate {sequence}')
                return False
            gap = sequence > self._sequence
            if gap:
                self.diagnostics.append(f'output gap expected {self._sequence} got {sequence}')
            else:
                payload = encode_frame(pcm, self._fmt)
                self._sending = True
        if gap:
            await self._interrupt(response_id, epoch, flush=self._sequence > 0)
            return False
        try:
            if write is None:
                await self._wire.send_bytes(payload)
            elif not await write(self._wire.send_bytes, payload):
                return False
            self._sequence += 1
            return True
        except (Exception, asyncio.CancelledError):
            self._blocked = True
            self.diagnostics.append(f'output unknown at {sequence}')
            raise
        finally:
            async with self._writer:
                self._sending = False
                self._writer.notify_all()

    async def clearAudio(self, response_id, epoch, *, owner=None) -> bool:
        task = self.start_clear(response_id, epoch, owner=owner)
        return await task if task else False

    def start_clear(self, response_id, epoch, *, owner, on_empty=None):
        if (owner is not self._owner or not self._available() or not _valid_key(response_id, epoch)
                or (response_id, epoch) not in (self._active, self._sent_key)):
            return None
        return self._interrupt(response_id, epoch, flush=True, on_empty=on_empty)

    def _interrupt(self, response_id, epoch, *, flush, on_empty=None):
        # Wake queued frames immediately; only the in-flight write may finish.
        self._active = self._sent_key = None
        self._next_epoch = max(self._next_epoch, epoch + 1)
        self._clearing = flush
        return asyncio.create_task(self._flush(response_id, epoch, flush, on_empty))

    async def _flush(self, response_id, epoch, flush, on_empty):
        if not flush:
            return True
        try:
            async with asyncio.timeout(5):
                async with self._writer:
                    self._writer.notify_all()
                    while self._sending and not self._closed:
                        await self._writer.wait()
                    if self._passthrough or not self._supports_flush:
                        self._blocked = True
                        self.diagnostics.append('flush passthrough' if self._passthrough else 'flush unsupported')
                        return False
                if not self._available():
                    self.diagnostics.append('flush aborted: channel unavailable')
                    return False
                await self._wire.send_text('FLUSH_MEDIA')
                if not self._available():
                    return False
                wait_empty = getattr(self._wire, 'wait_empty', None)
                if wait_empty is None:
                    # Legacy synchronous local sinks have no separate player.
                    # Do not record a gateway measurement for these sinks.
                    self.diagnostics.append('player empty not measured')
                elif await wait_empty(response_id, epoch) is not True:
                    self._blocked = True
                    self.diagnostics.append('player state unknown')
                    return False
                elif self._available() and on_empty is not None:
                    on_empty()
        except asyncio.CancelledError:
            self._blocked = True
            self.diagnostics.append('flush cancelled, outcome unknown')
            raise
        except Exception as error:
            self._blocked = True
            self.diagnostics.append(f'flush unknown: {type(error).__name__}')
            return False
        finally:
            self._clearing = False
        return self._available()

    def _schedule_close(self):
        if not self._closed:
            self._cleanup = asyncio.create_task(self.close())

    async def close(self, *, owner=None):
        # External callers join the owner's cleanup; only its finalizer closes the wire.
        if self._close_pipeline is not None and owner is not self._owner:
            await self._close_pipeline()
            return
        if not self._closed:
            self._closed = True
            self._active = None
            if self._control is not None:
                self._control.discard(self)
            async with self._writer:
                self._writer.notify_all()
            try:
                await self._wire.close()
            finally:
                self._close_pipeline = None
