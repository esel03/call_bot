"""Trusted local ARI composition. Browser and telephone share Wiki voice.

The dialer, admission, line event ledger and existing completion queue remain
in the Agro registry. The private endpoint owns temporary ARI resources; no
speech or Post-Call path issues a second originate. Configure the PJSIP trunk,
DIDs and allowed targets in the host environment before starting the runtime.
"""
import asyncio
from contextlib import closing, nullcontext, suppress
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
from threading import Event
from uuid import uuid4

import uvicorn
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute

from app.contracts import StreamingSpeechRecognizer, StreamingSpeechSynthesizer
from agrobot import completion, dispatch, evidence, operation_input, publication, storage
from agrobot.api_campaigns import now
from agrobot.autonomous import AutonomousQueue, LineEvents, _runs, _scope
from agrobot.call_recording import CallRecording
from agrobot.commands import utc
from agrobot.line_session import LineDenied, _clock
from agrobot.line_session_ari import MediaApproval, MediaEndpoint
from agrobot.line_session_policy import LineApproval, LinePolicy
from agrobot.media import bind_media
from agrobot.phones import normalize_phone
from agrobot.post_call import _fields
from agrobot.refusals import RefusalStore
from agrobot.telephony import AriAdapter
from integration.contracts import CallScope, CampaignSnapshot, ToolReceipt
from integration.model_dialogue import ModelDialogueController
from integration.media import AsteriskPlayback, PhoneMedia
from integration.voice import business_conversation


class RefusalOnlyEffects:
    """Fail closed on unavailable tools; preserve an explicit live refusal."""
    def __init__(self, path):
        self.path = path

    async def execute(self, effect):
        scope = effect.scope
        if effect.kind == 'refusal':
            actor = dict(owner_id=scope.owner_id, campaign_id=scope.campaign_id)
            event = dict(scope=dict(actor, run_id=scope.run_id), attempt_id=scope.attempt_id,
                         contact_id=scope.contact_id, line_id=scope.line_id, event_id=effect.effect_id,
                         occurred_at=utc(now()), reason=effect.refusal_reason, quote=effect.text)
            def apply():
                with closing(RefusalStore(self.path, now)) as store:
                    return store.apply_refusal(actor, event)
            receipt = await asyncio.to_thread(apply)
            if receipt.get('outcome') not in ('applied', 'duplicate'):
                raise RuntimeError('Refusal requires reconciliation')
            return None
        if effect.intent is not None:
            return ToolReceipt(receipt_id=uuid4().hex, tool_call_id=effect.intent.tool_call_id,
                               scope=scope, mode=effect.intent.mode, outcome='forbidden',
                               reason='No configured live action provider')
        return None


class _LineLease:
    """Adapter for the existing dispatch stop/reconcile callbacks."""
    def __init__(self):
        self.revoked = Event()
        self.stopped = asyncio.Event()
        self.completion = self
        self.sealed = False

    def stop(self):
        self.revoked.set()
        self.stopped.set()

    def input_pending(self, _due_at):
        return not self.sealed


class LiveRuntime:
    def __init__(self, db_path, owner_id, *, ari_config, skills=(), allowed_targets=(), capacity=1,
                 finish_one=None):
        if type(capacity) is not int or capacity < 1:
            raise ValueError('Live capacity must be positive')
        if not allowed_targets or any(normalize_phone(num) != num for num in allowed_targets):
            raise ValueError('Configure allowed E.164 destinations in the trusted live host')
        self.path = Path(db_path).resolve()
        with closing(storage.connect(self.path)):
            pass
        self.owner = owner_id
        self.skills = tuple(skills)
        self.targets = tuple(allowed_targets)
        self.capacity = capacity
        self._closed = False
        self._rights_version = 0
        self._loop = None
        self._sessions = {}
        self._seen = set()
        self._approvals = {}
        self.rights = dispatch.LiveRights()
        self.endpoint = MediaEndpoint()
        config = dict(ari_config, db_path=str(self.path), source='ui', native_event_ids=True)
        if config.get('base_url') != 'http://127.0.0.1:8088/ari' or config.get('app') == 'agrobot':
            raise ValueError('Use the dedicated local /ari profile and application')
        self.adapter = AriAdapter(config, now, LineEvents(self.path, owner_id, observer=self._event))
        limits = {'platform': capacity, 'compute': capacity, json.dumps(['owner', owner_id]): capacity,
                  json.dumps(['oats', owner_id, self.adapter.profile_id]): capacity}
        limits.update({json.dumps(['did', owner_id, did]): capacity for did in self.adapter._dids})
        if finish_one is None:
            from integration.postcall import LivePostCallWorker
            finish_one = LivePostCallWorker().finish_one
        self.executor = AutonomousQueue(self.path, owner_id, enabled=True, adapters=(self.adapter,),
                                        limits=limits, live=self.rights, before_step=self._refresh,
                                        finish_one=finish_one, unified_plan=True)

    def _refresh(self, db):
        self._rights_version += 1
        for run in _runs(db, self.owner):
            params = json.loads(run['settings'])
            scope = _scope(run)
            kb_versions = publication.kb_pair(db, self.owner, params['manager_id'], run['campaign_id'])
            self.rights.replace(scope, self._rights_version,
                                dict(blocked=self._closed or params['profile_id'] != self.adapter.profile_id,
                                     dids=self.adapter._dids, skills=self.skills, kb_versions=kb_versions,
                                     allowed_targets=self.targets))

    async def start(self, services, settings, detector_factory, effects_factory=None, services_factory=None):
        if (self._loop is not None or settings.llm_model != 'gigachat4' or detector_factory is None
                or not isinstance(services.stt, StreamingSpeechRecognizer)
                or not isinstance(services.tts, StreamingSpeechSynthesizer)):
            raise ValueError('Live requires the selected Wiki streaming providers and separate VAD per call')
        self.services = services
        self.settings = settings
        self.detector_factory = detector_factory
        self.effects_factory = effects_factory
        self.services_factory = services_factory or (lambda _voice: services)
        self._loop = asyncio.get_running_loop()
        private_app = Starlette(routes=[WebSocketRoute('/media', self.endpoint.receive)])
        self._server = uvicorn.Server(uvicorn.Config(private_app, host='127.0.0.1', port=9001,
                                                      log_level='warning', access_log=False,
                                                      proxy_headers=False, ws_max_size=128000,
                                                      lifespan='off'))
        self._server.install_signal_handlers = lambda: None
        self._server.capture_signals = nullcontext
        self._listener = asyncio.create_task(self._server.serve())
        async with asyncio.timeout(5):
            while not self._server.started:
                if self._listener.done():
                    raise RuntimeError('Private media listener failed')
                await asyncio.sleep(.02)
        self._connector = asyncio.create_task(self._connect())

    async def _connect(self):
        while not self._closed:
            if not self.adapter._controlled():
                await asyncio.to_thread(self.adapter.connect)
            await asyncio.sleep(1)

    def _event(self, event, _receipt):
        # Called from the authenticated ARI event reader after the persisted
        # transition, never from a browser/WebSocket close event.
        if not self._closed and self._loop is not None and event['status'] == 'answered':
            self._loop.call_soon_threadsafe(self._schedule, event.copy())

    def _schedule(self, event):
        attempt_id = event['attempt_id']
        if self._closed or attempt_id in self._seen:
            return
        self._seen.add(attempt_id)
        task = asyncio.create_task(self._answered(event))
        self._sessions[attempt_id] = task
        task.add_done_callback(lambda completed: self._session_done(attempt_id, completed))

    def _session_done(self, attempt_id, task):
        self._sessions.pop(attempt_id, None)
        if not task.cancelled() and task.exception() is not None:
            import logging
            error = task.exception()
            reason = str(error) if isinstance(error, LineDenied) else type(error).__name__
            logging.getLogger(__name__).error('ARI session %s requires review: %s', attempt_id, reason)

    async def _answered(self, event):
        actor = event['scope'].copy()
        scope = dict(actor, attempt_id=event['attempt_id'])
        with closing(storage.connect(self.path)) as db:
            source = operation_input.origin(db, actor, scope)
            if source is None:
                return
            snapshot = operation_input.snapshot(db, source)
            settings = self.settings
            # Resolve the selected providers for this pinned voice before
            # preparing the dedicated media endpoint.
            services = self.services_factory(snapshot['profile']['voice'])
            policy = LinePolicy(voice=snapshot['profile']['voice'], stt_version=settings.active_stt_model,
                                llm_model=settings.llm_model, llm_version=settings.llm_model,
                                tts_model=settings.tts_provider, tts_version=settings.tts_model,
                                threshold_ms=8000)
            offer = self.endpoint.prepare(db, actor, scope, line=self.adapter, policy=policy)
            identity = offer.identity
            if self._closed or event['line_id'] != identity.line_id:
                self.endpoint.discard(offer)
                return
            self._approvals[identity] = policy
            try:
                await self.endpoint.run(offer, rights=self.rights,
                                        permission=self._permission,
                                        wiki_runtime=lambda access, ws: self._run_voice(access, ws, services))
            except (Exception, asyncio.CancelledError):
                # Media failure does not establish a terminal result. Ask the
                # verified adapter to hang up the owned channel and let ARI
                # independently prove its end (unknown remains reconcile).
                with suppress(OSError):
                    await asyncio.to_thread(self.adapter.hangup, identity.line_id)
                raise
            finally:
                self._approvals.pop(identity, None)

    def _permission(self, identity):
        policy = self._approvals.get(identity)
        if not self._closed and policy is not None and self.adapter._controlled():
            approval = LineApproval(identity, policy, _clock() + 1500, True, True, True, True, True)
            return MediaApproval(approval, self.adapter.profile_id, self.adapter.route[0],
                                 'agrobot-work-media', 'ws://127.0.0.1:9001/media', True, True, True)
        raise LineDenied('Live voice authorization unavailable')

    async def _run_voice(self, access, websocket, services):
        db, who = access.db, access.identity
        actor = dict(owner_id=who.owner_id, campaign_id=who.campaign_id, run_id=who.run_id)
        operation_input.active_card(db, access.record)
        with storage.handoff, db:
            storage.begin_write(db)
            row = completion.current_dispatch(db, who.dispatch_id, who.attempt_id)
            if row is None or row['media_session_id'] or row['input_closed']:
                raise LineDenied('Voice session already registered')
            db.execute('''UPDATE reservation_progress SET media_session_id=:session_id WHERE run=:run
                          AND reservation_id=:reservation_id AND admission_version=:admission_version''',
                       dict(row, session_id=who.session_id))
        card = row['snapshot'].get('card', {})
        version = card.get('card_version', 0)
        address = dict(completion._key(row), attempt_id=who.attempt_id, call_id=who.call_id,
                       session_id=who.session_id, line_id=who.line_id)
        scope = CallScope(owner_id=who.owner_id, manager_id=who.manager_id, campaign_id=who.campaign_id,
                          snapshot_id=who.snapshot_id, attempt_id=who.attempt_id, session_id=who.session_id,
                          mode='live', contact_id=int(who.contact_id), recipient_id=row['recipient_id'],
                          run_id=who.run_id, job_id=row['job_id'], line_id=who.line_id, call_id=who.call_id,
                          reservation_id=who.reservation_id, reservation_version=who.reservation_version,
                          admission_version=who.reservation_version, claim_version=who.claim_version,
                          plan_version=who.plan_version, config_version=who.config_version,
                          manager_version=who.manager_version, base_card_version=version)
        snapshot = CampaignSnapshot.from_view(access.snapshot, scope)
        effects = self.effects_factory(scope, snapshot) if self.effects_factory else RefusalOnlyEffects(self.path)
        controller = ModelDialogueController(snapshot, scope, services.dialogue.llm, effects,
                                        initial_card=_fields(snapshot.blocks['schema'], card), base_card_version=version,
                                        started_at=row['started_at'])
        recording = CallRecording.from_call(db, actor, address, _clock())
        lease = _LineLease()
        playback = AsteriskPlayback()
        media = phone = runtime = None
        serve = watch = stopped = None
        dispatch.register_voice(db, who.dispatch_id, lease)
        try:
            media = await bind_media(websocket, who.session_id, access.channel, supports_flush=True,
                                     wait_empty=playback.wait_empty, on_control=playback.control, reframe_input=True)
            playback.media = media
            async def hangup():
                await asyncio.to_thread(self.adapter.hangup, who.line_id)
            phone = PhoneMedia(media, playback, recording, check=access.live, stop_line=hangup)
            runtime = business_conversation(services, self.settings, self.detector_factory, controller, phone.emit)
            serve = asyncio.create_task(phone.serve(runtime, silence_ms=access.policy.threshold_ms))
            watch = asyncio.create_task(self._watch(access, lease, actor, address))
            stopped = asyncio.create_task(lease.stopped.wait())
            done, _ = await asyncio.wait((serve, watch, stopped), return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                watch.result()
            if serve in done:
                serve.result()
        except LineDenied:
            # Refusal updates the live card and rights before the physical
            # stop is delivered to this event loop. The resulting admission
            # revocation is normal when backed by the already persisted ban
            # or terminal ARI fact. Unexpected denials still require review.
            if not self._confirmed_stop(db, who):
                raise
        finally:
            for task in (serve, watch, stopped):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(t for t in (serve, watch, stopped) if t is not None), return_exceptions=True)
            try:
                if runtime is not None:
                    if runtime.active is not None and runtime.active.recording:
                        phone.input_loss = True
                    await runtime.close()
                    capture = await runtime.capture()
                else:
                    capture = await controller.finish()
                if media is not None and phone is None:
                    await media.close()
                evidence.install(db)
                # The media socket may close immediately before the independent
                # ARI terminal event. Request an owned line stop if no other
                # path already did, and allow ARI to settle outside a write
                # transaction before sealing the sample timeline.
                if not (lease.stopped.is_set() or phone and phone.hangup_requested.is_set()
                        or self._confirmed_stop(db, who)):
                    with suppress(OSError):
                        await asyncio.to_thread(self.adapter.hangup, who.line_id)
                await self._wait_recording_boundary(db, actor, who)
                self._persist_recording(db, actor, recording)
                refs = evidence.material_refs(db, actor, who.attempt_id)
                view = dict(attempt_id=who.attempt_id, line_id=who.line_id, session_id=who.session_id,
                            card_version=version, dialogue_capture=capture.model_dump(mode='json'),
                            **{k: refs[k] for k in ('recording_ref', 'transcript_ref', 'delivery_ref')})
                saved = completion.capture(db, actor, address, view=view, questions=None)
                if saved.get('outcome') not in ('applied', 'duplicate'):
                    raise RuntimeError('Capture requires reconciliation')
                self._seal(db, actor, address, phone)
            finally:
                lease.sealed = True
                dispatch.unregister_voice(db, who.dispatch_id, lease)
        return dict(status='drained', attempt_id=who.attempt_id, session_id=who.session_id)

    @staticmethod
    async def _wait_recording_boundary(db, actor, who):
        deadline = _clock() + 2000
        while True:
            row = evidence._attempt(db, actor, who.attempt_id)
            if row['line_id'] != who.line_id:
                raise LineDenied('recording_line_changed')
            if row['ended_at'] or _clock() >= deadline:
                return
            await asyncio.sleep(.05)

    @staticmethod
    def _persist_recording(db, actor, recording):
        try:
            recording.save(db, actor)
        except (ValueError, OSError, sqlite3.Error) as error:
            logger = logging.getLogger(__name__)
            attempt_id = recording.address['attempt_id']
            logger.error('Recording %s unavailable: %s', attempt_id, type(error).__name__)
            try:
                with evidence._transaction(db, write=True):
                    row = evidence._attempt(db, actor, attempt_id)
                    if any(row[key] != recording.address[key] for key in ('line_id', 'call_id')):
                        return
                    evidence.store_evidence(db, actor, attempt_id, events=[dict(
                        event_id='media:unavailable', kind='recording_unavailable', at_ms=0)])
            except (ValueError, OSError, sqlite3.Error) as failure:
                logger.error('Recording %s failure event unavailable: %s', attempt_id, type(failure).__name__)

    @staticmethod
    def _confirmed_stop(db, who):
        return bool(db.execute("""SELECT 1 FROM attempts a JOIN attempt_runs r ON r.id=a.run
            WHERE a.attempt_id=? AND a.line_id=? AND r.owner_id=? AND r.campaign_id=?
              AND (a.ended_at IS NOT NULL OR EXISTS (SELECT 1 FROM refusals WHERE attempt_id=a.attempt_id))""",
                               (who.attempt_id, who.line_id, who.owner_id, who.campaign_id)).fetchone())

    @staticmethod
    async def _watch(access, lease, actor, address):
        heartbeat_at = _clock()
        while not lease.revoked.is_set():
            await asyncio.sleep(.35)
            if not lease.revoked.is_set():
                await access.verify()
                if _clock() - heartbeat_at >= 10000:
                    heartbeat = completion.apply(access.db, actor, dict(address, kind='heartbeat',
                                                 event_id=uuid4().hex, occurred_at=utc(now())))
                    if heartbeat.get('outcome') not in ('applied', 'duplicate'):
                        raise LineDenied('voice_heartbeat_rejected')
                    heartbeat_at = _clock()

    @staticmethod
    def _seal(db, actor, address, phone):
        last_sequence = phone.last_sequence if phone else -1
        transcript = phone.last_transcript if phone else None
        state = 'input_loss' if phone and phone.input_loss else 'speech' if transcript else (
            'no_input' if last_sequence < 0 else 'no_speech')
        turn_id, epoch, final = None, 0, None
        if state == 'speech':
            turn_id, epoch, text, at = transcript
            final = dict(text=text, revision=0, occurred_at=at)
        elif state == 'no_speech':
            turn_id = 'no-speech'
        stamp = utc(now())
        event = dict(address, kind='input_closed', event_id=uuid4().hex, occurred_at=stamp,
                     state=state, turn_id=turn_id, playback_epoch=epoch, last_sequence=last_sequence)
        receipt = completion._apply(db, actor, event, stamp, accepted_final=final)
        if receipt.get('outcome') not in ('applied', 'duplicate'):
            raise RuntimeError('Input closure requires reconciliation')
        completion.apply(db, actor, dict(address, kind='voice_drained', event_id=uuid4().hex,
                                          occurred_at=utc(now())))

    async def close(self):
        self._closed = True
        self.executor.stop()
        if self._loop is None:
            self.adapter.close()
            return
        self._connector.cancel()
        await asyncio.gather(self._connector, return_exceptions=True)
        for task in tuple(self._sessions.values()):
            task.cancel()
        await asyncio.gather(*self._sessions.values(), return_exceptions=True)
        self._server.should_exit = True
        await self._listener
        await asyncio.to_thread(self.adapter.close)
