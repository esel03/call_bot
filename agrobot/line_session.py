"""Attach to a genuinely answered, already bridged call. No dial or bridge creation.

Only the application which owns the ARI subscription may call run_answered.
It retains the ARI connection, bridge, DB connection and inference pool. It must
route real line events to LineEvents independently of the media WebSocket.
A media drain is never evidence of a hangup, a delivery or a successful call.
"""
import asyncio
from copy import deepcopy
from dataclasses import dataclass
import json
from time import monotonic, monotonic_ns
from typing import Callable
from weakref import WeakSet

from . import completion as finish, dispatch, operation_input, publication
from .line_session_policy import LineApproval, LineIdentity, LinePolicy
from .media import ExternalMediaChannel, bind_media
from .storage import handoff
from .telephony import AriAdapter


_recognizers = WeakSet()


def __getattr__(name):
    # Historical direct imports continue to work, while the shared admission
    # and media transport used by Wiki never imports the former turn runtime.
    if name in ('LineFlow', 'conversation'):
        from . import line_session_voice
        return getattr(line_session_voice, name)
    if name == 'VoiceCompletion':
        from .voice_completion import VoiceCompletion
        return VoiceCompletion
    raise AttributeError(name)


class LineDenied(PermissionError):
    """No permission to use this media channel. Never retry by dialing again."""


def _check(condition, reason='voice admission denied'):
    if not condition:
        raise LineDenied(reason)


def _clock():
    return monotonic_ns() // 1_000_000


async def _sleep(delay_ms):
    await asyncio.sleep(delay_ms / 1000)


def _models(policy, pool, stt, llm, tts):
    from . import qwen
    from .audio_pipeline import InferencePool
    from .local_dialogue import LocalLLM, LocalTTS
    from .speech import GigaAMAdapter
    from .voice_experiment_models import WhisperPrefixes, _Piper

    _check(type(policy) is LinePolicy and type(pool) is InferencePool and not pool._closed
           and type(stt) is GigaAMAdapter and type(tts) is LocalTTS and type(llm) is LocalLLM
           and type(stt._backend) is WhisperPrefixes and stt._backend._step is not None
           and type(tts.backend) is _Piper
           and llm.backend is not None and llm.backend is qwen._instance)
    s, l, t = stt.capabilities(), llm.capabilities(), tts.capabilities()
    _check(all(c.get('available') is True for c in (s, l, t))
           and s['final'] is True and s['version'] == policy.stt_version
           and type(getattr(stt._backend, 'ready', None)) is bool
           and not getattr(stt._backend, '_finite', False)
           and (l['model'], l['version']) == (policy.llm_model, policy.llm_version)
           and (t['model'], t['version']) == (policy.tts_model, policy.tts_version)
           and t['free_synthesis'] is True and callable(getattr(tts.backend, 'synthesize', None)))


def _private_socket(s):
    return (s.get('type') == 'websocket' and s.get('scheme') == 'ws' and s.get('path') == '/media'
            and s.get('client') and s['client'][0] == '127.0.0.1'
            and tuple(s.get('server') or ()) == ('127.0.0.1', 9001)
            and not s.get('query_string') and 'media' in s.get('subprotocols', ())
            and not s.get('agrobot.media')
            and not any(k.lower() in (b'forwarded', b'origin') or k.lower().startswith(b'x-forwarded-')
                        for k, _ in s.get('headers', ())))


def _accepted(ws):
    _check(_private_socket(ws.scope) and ws.application_state.name == 'CONNECTED')


def _plan(db, record, event_id):
    row = db.execute("""SELECT p.revision,p.plan FROM dialog_plan_checked p
        JOIN attempt_events e ON e.run=p.run AND e.event_id=:event_id
            AND e.kind='dispatch' AND e.outcome='applied' AND e.attempt_id=:attempt_id
            AND e.line_id=:line_id AND json_extract(e.request,'$.payload.revision')=p.revision
            AND (p.purpose!='call_plan' OR (
                json_extract(e.request,'$.payload.job_id')=p.job_id
                AND json_extract(e.request,'$.payload.reservation_id')=p.reservation_id
                AND json_extract(e.request,'$.payload.admission_version')=p.admission_version
                AND json_extract(e.request,'$.payload.claim_version')=p.claim_version
                AND json_extract(e.request,'$.payload.plan_version')=p.plan_version
                AND json_extract(e.request,'$.payload.snapshot_id')=p.snapshot_id))
        WHERE p.run=:run AND p.job_id=:job_id AND p.status='ready'
            AND p.snapshot_id=:snapshot_id AND p.plan_version=:plan_version
            AND p.admission_version=:reservation_version AND p.reservation_id=:reservation_id
            AND p.claim_version=:claim_version""", dict(record, event_id=event_id)).fetchall()
    _check(len(row) == 1)
    plan = json.loads(row[0]['plan'])
    _check(type(plan) is dict and type(plan.get('facts')) is list and type(plan.get('questions')) is list)
    if plan.get('unified_controller') is True:
        _check(not plan['facts'] and not plan['questions'])
    elif not plan['facts']:
        individual = plan.get('individual')
        _check(type(individual) is dict and not plan['questions']
               and (individual.get('purpose_kind') == 'free'
                    or individual.get('purpose_kind') == 'agreed' and individual.get('agreed_contact') is True))
    return row[0]['revision'], plan


@dataclass
class _Access:
    db: object
    line: AriAdapter
    channel: ExternalMediaChannel | None
    record: dict
    params: dict
    snapshot: dict
    identity: LineIdentity
    policy: LinePolicy
    rights: dispatch.LiveRights
    approval: Callable
    verified_ms: int | None = None

    def live(self, *, require_bridge=True):
        """Short synchronous checks. No ARI request or model work in the audio path."""
        who = self.identity
        now = _clock()
        _check(not require_bridge or self.verified_ms is not None and now - self.verified_ms < 1500, 'bridge_probe_stale')
        _check(self.line.available(self.snapshot['did']), 'caller_id_unavailable')
        if self.channel is None:
            _check(not require_bridge)
        else:
            _check(self.channel.control is self.line._control
                   and self.channel.identity == (who.media_id, self.channel['name'])
                   and self.channel['id'] == who.media_id, 'media_identity_changed')
        grant = self.approval(who)
        _check(type(grant) is LineApproval and grant.permits(who, self.policy, _clock()), 'line_grant_revoked')
        with handoff:
            key = dispatch._database(self.db), who.dispatch_id
            _check(dispatch._adapters.get(key, (None,))[0] is self.line, 'dispatch_binding_revoked')
            try:
                operation_input.active_card(self.db, self.record)
            except ValueError as error:
                if str(error) in ('inactive_call', 'inactive_claim', 'inactive_card'):
                    raise LineDenied('active_card_revoked') from None
                raise
            progress = finish.current_dispatch(self.db, who.dispatch_id, who.attempt_id)
            _check(progress and progress['line_id'] == who.line_id
                   and progress['media_session_id'] in (None, who.session_id)
                   and not progress['voice_drained_at'] and not progress['input_closed'], 'dispatch_generation_closed')
            flags = self.db.execute('SELECT stop_requested,stopped FROM dispatch_receipts WHERE event_id=?',
                                    (who.dispatch_id,)).fetchone()
            _check(flags and tuple(flags) == (0, 0), 'dispatch_stop_requested')
            scope = dict(owner_id=who.owner_id, campaign_id=who.campaign_id, run_id=who.run_id)
            # A new draft or publication is not the script of an existing
            # conversation. Recheck current permissions against its frozen DID
            # and skills, without substituting new terms or a newer voice.
            live = self.rights(scope)
            _check(live.get('blocked') is False, 'live_rights_blocked')
            publication._rights(self.snapshot, live)

    def _probe(self):
        # Never construct an endpoint from request data. Only GET on the existing
        # loopback controller with identifiers checked as single path segments.
        who, line = self.identity, self.line
        deadline = monotonic() + min(0.9, line._event_seconds)
        binding = line._binding(aid=who.attempt_id)
        _check(binding and binding['event_id'] == who.dispatch_id and binding['status'] == 'answered'
               and not binding['ended_at'] and binding['line_id'] == who.line_id, 'human_line_binding_changed')
        remote = line._request('GET', '/channels/' + who.line_id, deadline)
        _check(line._channel_matches(binding, remote) and remote.get('state') == 'Up', 'human_line_not_up')
        media = line._request('GET', '/channels/' + who.media_id, deadline)
        _check(media.get('state') == 'Up' and (media.get('id'), media.get('name')) == self.channel.identity, 'media_channel_not_up')
        bridge = line._request('GET', '/bridges/' + who.bridge_id, deadline)
        members = bridge.get('channels')
        _check(bridge.get('id') == who.bridge_id and type(members) is list and len(members) == 2
               and set(members) == {who.line_id, who.media_id}, 'bridge_membership_changed')

    async def verify(self):
        self.live(require_bridge=False)
        await asyncio.to_thread(self._probe)
        self.live(require_bridge=False)
        self.verified_ms = _clock()

    async def watch(self, pipe):
        while not pipe.revoked.is_set():
            await asyncio.sleep(.35)
            if not pipe.revoked.is_set():
                await self.verify()


def _basis(db, actor, scope, line, session_id, bridge_id, policy):
    _check(type(line) is AriAdapter and line._stand is None and line.source == 'ui'
           and line._url.hostname == '127.0.0.1' and line._controlled()
           and type(policy) is LinePolicy and not db.in_transaction
           and callable(finish.capture))
    record = operation_input.origin(db, actor, scope)
    _check(record and actor.get('manager_id', record['manager_id']) == record['manager_id'])
    operation_input.active_card(db, record)
    snapshot = operation_input.snapshot(db, record)
    _check(snapshot['profile']['voice'] == policy.voice)
    params = json.loads(db.execute('SELECT settings FROM attempt_runs WHERE id=?', (record['run'],)).fetchone()[0])
    _check(line.matches(dispatch._database(db), params))
    binding = line._binding(aid=record['attempt_id'])
    _check(binding and binding['status'] == 'answered' and not binding['ended_at']
           and all(binding[k] == record[k] for k in ('owner_id', 'campaign_id', 'run_id', 'line_id')))
    revision, plan = _plan(db, record, binding['event_id'])
    data = dict(record, contact_id=str(record['contact_id']), session_id=session_id,
                bridge_id=bridge_id, media_id='media-' + session_id, dispatch_id=binding['event_id'], revision=revision)
    who = LineIdentity(**{k: data[k] for k in LineIdentity.__dataclass_fields__})
    return record, params, snapshot, who, plan


def _authorize(db, actor, scope, line, channel, session_id, bridge_id, rights, policy, approval):
    _check(type(rights) is dispatch.LiveRights and callable(approval)
           and type(channel) is ExternalMediaChannel and not channel.claimed
           and channel.control is line._control)
    record, params, snapshot, who, plan = _basis(db, actor, scope, line, session_id, bridge_id, policy)
    access = _Access(db, line, channel, record, params, snapshot, who, policy, rights, approval)
    access.live(require_bridge=False)
    return access, plan


async def run_answered(db, actor, scope, *, line, channel, websocket, bridge_id, session_id,
                       rights, policy, pool, stt, llm, tts, approval, open_flow, dual=None):
    """Own exactly one accepted socket and one fresh recognizer until drained.

    db is a dedicated existing connection on this event loop. approval(identity)
    reads an independent current LineApproval from application memory. open_flow
    receives (identity, published_snapshot, checked_plan) and returns LineFlow.
    Neither callable comes from an HTTP body. Caller must release the physical
    bridge separately and handle missing/unknown line status through reconciliation.
    """
    from .line_session_voice import LineFlow, conversation
    from .audio_pipeline import AudioPipeline
    from .local_dialogue import DialogueSession
    from .speech import LocalVAD, SpeechSession

    media = pipe = completion = None
    watchdog = None
    bound = False
    try:
        try:
            _accepted(websocket)
            _models(policy, pool, stt, llm, tts)
            _check(not stt.ready and not stt._audio and stt._stream_state == 'idle')
            actor, scope = deepcopy(actor), deepcopy(scope)
            access, plan = _authorize(db, actor, scope, line, channel, session_id, bridge_id,
                                      rights, policy, approval)
            _check(plan.get('unified_controller') is not True)
            who = access.identity
            await access.verify()
            flow = open_flow(who, deepcopy(access.snapshot), plan)
            _check(type(flow) is LineFlow)
            flow.validate(who)
            if 'individual' in plan:
                from .dual_line import attach
                flow = attach(flow, who, plan, dual, db, actor, access.snapshot['blocks']['dialogue'])
                flow.validate(who)
            with handoff:
                _check(stt._backend not in _recognizers)
                _recognizers.add(stt._backend)
            access.live()
            async def flushed(response_id, epoch):
                return await flow.flushed(who, response_id, epoch, _clock)

            bound = True  # bind_media closes a rejected handshake itself.
            media = await bind_media(websocket, session_id, channel, supports_flush=True,
                                     wait_empty=flushed)
            await access.verify()
            pipe = AudioPipeline(media, pool, clock_ms=_clock, sleep_ms=_sleep)
            address = dict(attempt_id=who.attempt_id, line_id=who.line_id, session_id=session_id)
            speech = SpeechSession(pipe, pool, LocalVAD(), stt, **address, hangup=line.hangup,
                                   clock_ms=_clock, threshold_ms=policy.threshold_ms, pause_ms=policy.pause_ms)

            def current():
                # On transport stop preserve the genuine scoped view, even
                # after speech rights expire. An unavailable source must not
                # prevent the transport from closing or supply invented facts.
                if pipe.revoked.is_set():
                    try:
                        return flow.view(who, stopped=True)
                    except Exception:
                        return {}
                access.live()
                return flow.view(who, stopped=False)

            dialogue = DialogueSession(pipe, pool, llm, tts, **address, current=current, clock_ms=_clock,
                                       timeout_ms=policy.model_timeout_ms, questions=flow.questions,
                                       check_session=flow.check_session,
                                       individual=flow.individual)
            from .line_speed import bind_speed
            bind_speed(flow, who, speech, dialogue, dual)
            with handoff:
                access.live()
                completion = speech.bind_completion(db, actor, scope)
            _check(completion.dispatch_id == who.dispatch_id and pipe.recording is not None)
            await pipe.start()
        except Exception:
            raise LineDenied('answered line unavailable') from None
        watchdog = asyncio.create_task(access.watch(pipe))
        await conversation(access, pipe, speech, dialogue, flow, watchdog, _clock)
    finally:
        if pipe is not None:
            pipe.stop()
        if watchdog is not None:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        if pipe is not None:
            await pipe.close()
            completion = pipe.completion
            if completion is not None and completion.finished is not None:
                drained = await asyncio.shield(completion.finished)
        if media is not None and (pipe is None or pipe._reader is None):
            await media.close()
        if (not bound and not getattr(websocket, 'scope', {}).get('agrobot.media')
                and callable(getattr(websocket, 'close', None))):
            await websocket.close(code=1008)
    capture = getattr(completion, 'capture_receipt', None)
    if (completion.finished is None or not completion.input_sent
            or not isinstance(capture, dict) or capture.get('outcome') not in ('applied', 'duplicate')
            or drained.get('outcome') not in ('applied', 'duplicate')
            or not pipe.recording.saved or pipe.stats().needs_review):
        return dict(status='review', attempt_id=who.attempt_id, session_id=who.session_id)
    return dict(status='media_drained', attempt_id=who.attempt_id, session_id=who.session_id)
