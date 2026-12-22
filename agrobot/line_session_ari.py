"""Private, explicitly approved ARI attachment to one existing answered line.

Application setup (not a public endpoint):
* Use an independent authenticated work profile on loopback /ari. A trusted
  administrator must verify websocket_client connection 'agrobot-work-media'
  points ONLY to ws://127.0.0.1:9001/media, subprotocol media, bidirectional
  SLIN16, 20 ms frames, no passthrough. No stand credentials or routes.
* One application/event loop owns the work profile, listener and bridges.
  Mount Starlette WebSocketRoute('/media', endpoint.receive) on the dedicated
  private WS listener, without proxy headers, redirects or public ingress.
  Real channel-specific playback and FLUSH_MEDIA observations are mandatory.
* Persist actual answered through LineEvents first. Call endpoint.prepare on
  a dedicated registry connection. It returns an inert short-lived offer.
  The application must independently authorize THIS identity and policy and
  provide its revocable MediaApproval via permission(identity). Never echo an
  offer as approval. Keep cancellation and actual ARI events flowing.
* Await endpoint.run on the same connection. It owns only the two temporary
  resources and the socket. On CleanupRequired retain the indicated identities
  for operator reconciliation, never repeat a channel creation automatically.
"""
import asyncio
from concurrent.futures import Future
from contextlib import closing, suppress
from copy import deepcopy
from dataclasses import dataclass
import json
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

from . import dispatch
from .line_session import (_Access, _basis, _check, _clock, _models, _private_socket, _recognizers,
                           LineDenied, run_answered)
from .line_session_policy import LineApproval, LineIdentity, LinePolicy, VoiceReview, channel_id
from .media import ExternalMediaChannel
from .storage import handoff
from .telephony import AriAdapter, _bounded, _LIMIT, _response


_CONNECTION = 'agrobot-work-media'
_URL = 'ws://127.0.0.1:9001/media'
_active = set()
_uncertain = {}


@dataclass(frozen=True, slots=True)
class MediaOffer:
    identity: LineIdentity
    policy: LinePolicy
    profile_id: str
    ari_app: str
    expires_monotonic_ms: int


@dataclass(frozen=True, slots=True)
class MediaApproval:
    voice: LineApproval
    profile_id: str
    ari_app: str
    connection: str
    media_url: str
    private_listener_verified: bool
    exclusive_control: bool
    create_and_release: bool

    def checked(self, offer):
        _check(type(self.voice) is LineApproval and self.voice.permits(offer.identity, offer.policy, _clock())
               and self.profile_id == offer.profile_id and self.ari_app == offer.ari_app
               and self.connection == _CONNECTION and self.media_url == _URL
               and self.private_listener_verified is True and self.exclusive_control is True
               and self.create_and_release is True)
        return self.voice


class CleanupRequired(RuntimeError):
    """No success claim or retry after unknown ARI outcome."""
    def __init__(self, identity):
        self.identity = identity
        super().__init__('temporary media resources require reconciliation')


def _read(line, path):
    """Distinguish a real 404 from loss of control. Never log ARI bodies."""
    deadline = monotonic() + min(2, line._event_seconds)
    with closing(line._connection(deadline)) as conn, _bounded(conn, deadline):
        conn.request('GET', line._base + path, headers=line._headers)
        with conn.getresponse() as response:
            if response.status == 404:
                return None
            _check(response.status == 200)
            raw = response.read(_LIMIT + 1)
            _check(len(raw) <= _LIMIT)
            data = json.loads(raw)
            _check(type(data) is (list if path == '/bridges' else dict))
            return data


async def _settle(task):
    """Never abandon a submitted ARI mutation behind an asyncio cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class _Temporary:
    def __init__(self, access):
        self.access = access
        self.line = access.line
        self.control = self.line._control
        self.who = access.identity
        self.bridge = '/bridges/' + self.who.bridge_id
        self.media = '/channels/' + self.who.media_id
        self.name = 'agrobot-' + self.who.session_id
        self.bridge_requested = self.media_requested = False
        self.bridge_ack = self.media_ack = False
        self.media_name = None
        self._loop = asyncio.get_running_loop()
        self._owner = asyncio.current_task()

    def guard(self):
        _check(not self._owner.cancelling() and self.line._control is self.control and not self.control.revoked)
        self.access.live(require_bridge=False)

    def verify_line(self):
        row = self.line._binding(aid=self.who.attempt_id)
        _check(row and row['event_id'] == self.who.dispatch_id and not row['ended_at']
               and row['status'] == 'answered' and row['line_id'] == self.who.line_id)
        remote = _read(self.line, '/channels/' + self.who.line_id)
        _check(remote and self.line._channel_matches(row, remote) and remote.get('state') == 'Up')
        # Never move a channel out of a bridge owned by another flow. Only
        # membership is inspected, no other call's details leave this thread.
        bridges = _read(self.line, '/bridges')
        _check(type(bridges) is list and all(type(b) is dict and type(b.get('channels')) is list
                                             and self.who.line_id not in b['channels']
                                             and self.who.media_id not in b['channels'] for b in bridges))

    def preflight(self):
        self.verify_line()
        _check(_read(self.line, self.bridge) is None and _read(self.line, self.media) is None)

    def _post(self, path, **params):
        # A connection may finish *after* revocation. Check live DB state and
        # the caller's cancellation on the owning loop immediately before send.
        gate = Future()

        def recheck():
            try:
                self.guard()
            except Exception:
                gate.set_result(False)
            else:
                gate.set_result(True)

        deadline = monotonic() + min(5, self.line._event_seconds)
        with closing(self.line._connection(deadline)) as conn, _bounded(conn, deadline):
            self._loop.call_soon_threadsafe(recheck)
            _check(gate.result(timeout=max(0, deadline - monotonic()))
                   and self.control is self.line._control and not self.control.revoked
                   and monotonic() < deadline)
            if path == self.bridge:
                self.bridge_requested = True
            elif path == '/channels/externalMedia':
                self.media_requested = True
            conn.request('POST', self.line._base + path + '?' + urlencode(params),
                         headers=self.line._headers)
            return _response(conn)

    def create_bridge(self):
        b = self._post(self.bridge, type='mixing,proxy_media', name=self.name)
        _check(self.owns_bridge(b) and not b['channels'])
        self.bridge_ack = True

    def owns_bridge(self, b):
        return (type(b) is dict and b.get('id') == self.who.bridge_id and b.get('name') == self.name
                and type(b.get('channels')) is list
                and set(b['channels']) <= {self.who.media_id, self.who.line_id})

    def create_media(self):
        remote = self._post('/channels/externalMedia', app=self.line.route[0],
                            external_host=_CONNECTION, transport='websocket', encapsulation='none',
                            direction='both', format='slin16', channelId=self.who.media_id)
        name = remote.get('name')
        _check(remote.get('id') == self.who.media_id and type(name) is str
               and name.casefold().startswith('websocket/'))
        self.media_name, self.media_ack = name, True
        return ExternalMediaChannel(remote, self.control)

    def verify_pair(self):
        self.verify_line()
        bridge = _read(self.line, self.bridge)
        _check(self.owns_bridge(bridge) and not bridge['channels'])
        media = _read(self.line, self.media)
        _check(media and media.get('id') == self.who.media_id and media.get('name') == self.media_name
               and media.get('state') == 'Up')

    def join(self):
        self._post(self.bridge + '/addChannel', channel=self.who.line_id + ',' + self.who.media_id)

    def release(self):
        # A revoked speech grant must not prevent release of *our own* resources.
        # Never delete the human channel. Release in reverse order even if
        # the first operation failed. Unknown identity or request => review.
        clean = True
        if self.media_requested:
            try:
                current = _read(self.line, self.media)
                if current is not None:
                    _check(self.media_ack and current.get('id') == self.who.media_id
                           and current.get('name') == self.media_name)
                    self.line._request('DELETE', self.media, monotonic() + min(2, self.line._stop_seconds))
                    _check(_read(self.line, self.media) is None)
                elif not self.media_ack:
                    clean = False
            except Exception:
                clean = False
        if self.bridge_requested:
            try:
                b = _read(self.line, self.bridge)
                if b is not None:
                    _check(self.owns_bridge(b))
                    self.line._request('DELETE', self.bridge, monotonic() + min(2, self.line._stop_seconds))
                    _check(_read(self.line, self.bridge) is None)
                elif not self.bridge_ack:
                    clean = False
            except Exception:
                clean = False
        if not clean:
            raise CleanupRequired(self.who)

    async def perform(self, fn):
        self.guard()
        result = await _settle(asyncio.create_task(asyncio.to_thread(fn)))
        self.guard()
        return result


@dataclass
class _Waiting:
    socket: asyncio.Future
    finished: asyncio.Event
    task: asyncio.Task


class MediaEndpoint:
    """Single private application listener. Serialize only the initial WS match."""

    def __init__(self):
        self._offers = {}
        self._opening = asyncio.Lock()
        self._waiting = None

    def prepare(self, db, actor, scope, *, line, policy):
        """No ARI mutation, media connection or model activity here."""
        now = _clock()
        self._offers = {k: v for k, v in self._offers.items() if v[0].expires_monotonic_ms > now}
        _check(len(self._offers) < 64)
        session_id = uuid4().hex
        bridge_id = 'agrobot-' + uuid4().hex
        _, _, _, who, _ = _basis(db, actor, scope, line, session_id, bridge_id, policy)
        ari_app = channel_id(line.route[0])
        _check(ari_app != 'agrobot' and line._base == '/ari' and line._url.scheme in ('http', 'https'))
        offer = MediaOffer(who, policy, line.profile_id, ari_app, now + 60000)
        self._offers[session_id] = (offer, db, line, line._control, deepcopy(actor), deepcopy(scope))
        return offer

    def discard(self, offer):
        key = offer.identity.session_id
        if self._offers.get(key, (None,))[0] is offer:
            del self._offers[key]

    async def verify_released(self, offer, *, line):
        """Only after explicit reconciliation. No ARI changes or old approval reuse."""
        _check(type(offer) is MediaOffer and type(line) is AriAdapter and line._stand is None
               and line._url.hostname == '127.0.0.1' and line._base == '/ari' and line._controlled())
        who = offer.identity
        key = line._path, who.dispatch_id
        with handoff:
            _check(_uncertain.get(key) == (offer, line._url, line.route) and key not in _active
                   and line.profile_id == offer.profile_id and line.route[0] == offer.ari_app)
        for path in ('/channels/' + who.media_id, '/bridges/' + who.bridge_id):
            if await asyncio.to_thread(_read, line, path) is not None:
                raise CleanupRequired(who)
        with handoff:
            _check(_uncertain.get(key) == (offer, line._url, line.route))
            del _uncertain[key]

    async def receive(self, websocket):
        """Private ASGI route. No user-supplied call ID and no second reader."""
        s = websocket.scope
        pending = self._waiting
        if (pending is None or pending.socket.done() or pending.finished.is_set()
                or not _private_socket(s)):
            await websocket.close(code=1008)
            return
        self._waiting = None
        try:
            await websocket.accept(subprotocol='media')
            if pending.socket.done() or pending.finished.is_set():
                await websocket.close(code=1008)
                return
            pending.socket.set_result(websocket)
            await pending.finished.wait()
        finally:
            if not pending.finished.is_set():
                pending.task.cancel()

    async def run(self, offer, *, rights, permission, pool=None, stt=None, llm=None, tts=None,
                  open_flow=None, dual=None, wiki_runtime=None):
        """Consume the exact locally prepared offer once, never auto-retry."""
        _check(type(offer) is MediaOffer and type(rights) is dispatch.LiveRights and callable(permission))
        who = offer.identity
        entry = self._offers.get(who.session_id)
        _check(entry and entry[0] is offer and _clock() < offer.expires_monotonic_ms)
        _, db, line, control, actor, scope = self._offers.pop(who.session_id)
        key = dispatch._database(db), who.dispatch_id
        with handoff:
            _check(key not in _active and key not in _uncertain and key not in dispatch._voices
                   and line._control is control)
            _active.add(key)
        try:
            return await self._run(offer, db, line, control, actor, scope, rights, permission,
                                   pool, stt, llm, tts, open_flow, dual, wiki_runtime)
        except CleanupRequired:
            with handoff:
                _uncertain[key] = offer, line._url, line.route
            raise
        except (LineDenied, VoiceReview, asyncio.CancelledError):
            raise
        except Exception as error:
            raise LineDenied('private_voice_admission:' + type(error).__name__) from None
        finally:
            with handoff:
                _active.discard(key)

    async def _run(self, offer, db, line, control, actor, scope, rights, permission,
                   pool, stt, llm, tts, open_flow, dual, wiki_runtime):
        who, policy = offer.identity, offer.policy

        def approve(identity):
            _check(identity == who and line._control is control)
            grant = permission(identity)
            _check(type(grant) is MediaApproval)
            return grant.checked(offer)

        if wiki_runtime is None:
            _models(policy, pool, stt, llm, tts)
            _check(not stt.ready and not stt._audio and stt._stream_state == 'idle'
                   and stt._backend not in _recognizers)
        else:
            _check(callable(wiki_runtime))
        data, params, snapshot, current, plan = _basis(
            db, actor, scope, line, who.session_id, who.bridge_id, policy)
        _check(current == who)
        access = _Access(db, line, None, data, params, snapshot, who, policy, rights, approve)
        temp = _Temporary(access)
        temp.guard()
        if wiki_runtime is None:
            from .line_session_voice import LineFlow
            _check(plan.get('unified_controller') is not True)
            flow = open_flow(who, deepcopy(snapshot), deepcopy(plan))
            _check(type(flow) is LineFlow)
            flow.validate(who)
        waiting = _Waiting(asyncio.get_running_loop().create_future(), asyncio.Event(), asyncio.current_task())

        def existing(identity, view, checked):
            _check(identity == who and view == snapshot and checked == plan)
            return flow

        try:
            async with self._opening:
                _check(_clock() < offer.expires_monotonic_ms)
                await temp.perform(temp.preflight)
                await temp.perform(temp.create_bridge)
                self._waiting = waiting
                try:
                    channel = await temp.perform(temp.create_media)
                    access.channel = channel
                    async with asyncio.timeout(5):
                        ws = await asyncio.shield(waiting.socket)
                finally:
                    self._waiting = None
                await temp.perform(temp.verify_pair)
                await temp.perform(temp.join)
            if wiki_runtime is not None:
                await access.verify()
                return await wiki_runtime(access, ws)
            return await run_answered(db, actor, scope, line=line, channel=channel, websocket=ws,
                                      bridge_id=who.bridge_id, session_id=who.session_id,
                                      rights=rights, policy=policy, pool=pool, stt=stt, llm=llm,
                                      tts=tts, approval=approve, open_flow=existing, dual=dual)
        except (LineDenied, VoiceReview, asyncio.CancelledError):
            raise
        except Exception as error:
            raise LineDenied('media_session:' + type(error).__name__) from None
        finally:
            if not waiting.socket.done():
                waiting.socket.cancel()
            try:
                await _settle(asyncio.create_task(asyncio.to_thread(temp.release)))
            finally:
                waiting.finished.set()
                if not waiting.socket.cancelled():
                    ws = waiting.socket.result()
                    if ws.application_state.name == 'CONNECTED':
                        with suppress(Exception):
                            await ws.close()
