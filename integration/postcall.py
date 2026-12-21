"""One accepted finish and durable extraction job per isolated test attempt.

The live adapter additionally uses the existing AgroBot reservation queue; see
``LivePostCallWorker``. Both transports share the address merge and DeepSeek
provider. No model request is made while a write transaction is held.
"""
import asyncio
from contextlib import contextmanager, closing
from datetime import datetime, UTC, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import time
from typing import TypeVar
from uuid import uuid4, uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo

from agrobot import delivery, funnel
from agrobot.schema import validate_card
from integration.contracts import CampaignSnapshot, CallScope, DialogueCapture, FieldAddress, validate_binding
from integration.extraction import DeepSeekExtractor, ExtractionUnavailable
from integration.postcall_merge import full_card, merge_capture, validate_proposal, verified_evidence
from integration.postcall_models import (AttemptFinished, ClosedMaterials, ExtractionProposal, BusinessDecision,
    FinishReceipt, ResultAxes, ResultCard, Review, SuccessorPlan)


_T = TypeVar('_T')


def _dump(value):
    if hasattr(value, 'model_dump'):
        value = value.model_dump(mode='json')
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _dto(cls: type[_T], value) -> _T:
    return value if isinstance(value, cls) else cls.model_validate_json(_dump(value))


def _id(*parts):
    return uuid5(NAMESPACE_URL, 'call_bot:' + ':'.join(str(p) for p in parts)).hex


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timestamp needs timezone')
    return value.astimezone(UTC).isoformat()


def _now():
    return datetime.now(UTC).isoformat()


def _material_packet(snapshot, scope, capture, *, technical_status, end_reason, started_at,
                     ended_at, answered_at=None, base_card_version, audio_refs=(), audio_status=None,
                     missing_reasons=(), partial_transcript=False, additional=None):
    validate_binding(scope, snapshot)
    started_at, ended_at = _utc(started_at), _utc(ended_at)
    if ended_at < started_at:
        raise ValueError('finish before start')
    if capture is not None and (capture.scope != scope or capture.base_card_version != base_card_version):
        raise ValueError('foreign or outdated capture')
    if technical_status == 'answered':
        if answered_at is None:
            raise ValueError('answered_at required')
        answered_at = _utc(answered_at)
        if not started_at <= answered_at <= ended_at:
            raise ValueError('answer outside attempt')
        transcription = 'partial' if partial_transcript else 'complete'
        if not capture or not capture.transcripts:
            transcription = 'missing'
            missing_reasons = (*missing_reasons, 'transcript_missing')
        if transcription == 'partial':
            missing_reasons = (*missing_reasons, 'transcript_partial')
        audio_status = audio_status or ('complete' if audio_refs else 'missing')
        if audio_status != 'complete':
            missing_reasons = (*missing_reasons, 'audio_' + audio_status)
    else:
        if capture is not None or audio_refs or answered_at is not None:
            raise ValueError('unanswered attempt contains voice material')
        transcription = audio_status = 'not_applicable'
        missing_reasons = (*missing_reasons, technical_status)
    ref = _id(scope.attempt_id, 'capture') if capture is not None else None
    n = 0 if capture is None else sum(len(getattr(capture, k)) for k in (
        'observations', 'transcripts', 'playback', 'speech', 'tool_receipts'))
    materials = ClosedMaterials(first_seq=1 if n else 0, last_seq=n,
        transcript_ref=_id(scope.attempt_id, 'transcripts') if transcription in ('complete', 'partial') else None,
        capture_ref=ref, audio_refs=tuple(audio_refs), transcript_status=transcription,
        audio_status=audio_status, missing_reasons=tuple(dict.fromkeys(missing_reasons)))
    packet = dict(event_id=_id(scope.mode, scope.attempt_id, 'finish'), attempt_id=scope.attempt_id,
                  scope=scope, snapshot_id=scope.snapshot_id, base_card_version=base_card_version,
                  technical_status=technical_status, end_reason=end_reason, started_at=started_at,
                  answered_at=answered_at, ended_at=ended_at, materials=materials)
    digest_payload = dict(packet={k: v.model_dump(mode='json') if hasattr(v, 'model_dump') else v for k,v in packet.items()},
                          capture=capture.model_dump(mode='json') if capture else None,
                          snapshot=snapshot.model_dump(mode='json'), additional=additional)
    return AttemptFinished(**packet, packet_digest='sha256:' + sha256(_dump(digest_payload).encode()).hexdigest())


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS callbot_finish (
    attempt_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
    packet TEXT NOT NULL, digest TEXT NOT NULL, snapshot TEXT NOT NULL, capture TEXT,
    base_card TEXT NOT NULL, prior_stage TEXT, retry_allowed INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','processing','done')),
    generation INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    lease_until REAL, available_at REAL NOT NULL, last_error TEXT
);
CREATE INDEX IF NOT EXISTS callbot_finish_queue ON callbot_finish(state,available_at,lease_until);
CREATE TABLE IF NOT EXISTS callbot_test_cards (
    attempt_id TEXT PRIMARY KEY REFERENCES callbot_finish(attempt_id),
    version INTEGER NOT NULL, fields TEXT NOT NULL, provenance TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS callbot_result (
    attempt_id TEXT PRIMARY KEY REFERENCES callbot_finish(attempt_id),
    decision_id TEXT UNIQUE NOT NULL, decision TEXT NOT NULL, provenance TEXT NOT NULL,
    proposal TEXT, conflicts TEXT NOT NULL, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS callbot_finish_conflicts (
    attempt_id TEXT NOT NULL REFERENCES callbot_finish(attempt_id), digest TEXT NOT NULL,
    packet TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY (attempt_id,digest)
);
'''


def _callback_proof(snapshot, packet, capture, zone_name=None):
    if not capture or not capture.callback_at or not capture.callback_evidence_refs:
        return None
    from agrobot.collection import _YES
    from agrobot.field_values import canonical, normalize_quote, render_readback
    refs=verified_evidence(capture)
    bound=[refs[r] for r in capture.callback_evidence_refs if r in refs]
    if len(bound)!=len(capture.callback_evidence_refs):
        return None
    try:
        zone=ZoneInfo(zone_name or snapshot.blocks['delivery']['timezone'])
        stamp=datetime.fromisoformat(_utc(capture.callback_at))
        t_index={t.turn_id:i for i,t in enumerate(capture.transcripts)}
        spec={'key':'callback','type':'datetime','label':'Перезвонить'}
        for statement in bound:
            if statement.kind!='transcript_quote':
                continue
            value=normalize_quote(spec,statement.quote,at=packet.started_at,timezone=zone.key)
            if value is None or datetime.fromisoformat(value)!=stamp:
                continue
            expected=render_readback(spec,value)
            for delivery_ref in bound:
                if delivery_ref.kind!='speech_delivery':
                    continue
                speech=next((x for x in capture.speech if x.response_id==delivery_ref.response_id
                    and x.playback_epoch==delivery_ref.playback_epoch),None)
                if speech is None or not speech.text.endswith(expected):
                    continue
                for assent in bound:
                    if (assent.kind=='transcript_quote' and
                        (assent.assent_for == speech.response_id or
                         (assent.assent_for is None and canonical(assent.quote).strip(' .!?') in _YES))
                        and t_index.get(assent.turn_id,-1)>max(t_index.get(statement.turn_id,-1),
                            t_index.get(speech.turn_id,-1))):
                        local=stamp.astimezone(zone)
                        return dict(local_date=local.date().isoformat(),local_time=local.strftime('%H:%M'),
                            timezone=zone.key,repeated=True,confirmed=True,
                            readback_ref=delivery_ref.evidence_id,confirmation_ref=assent.evidence_id,
                            target=stamp.isoformat())
    except (ValueError,TypeError,KeyError,OverflowError):
        pass
    return None


def _callback_slot(snapshot,packet,capture):
    proof=_callback_proof(snapshot,packet,capture)
    if not proof:
        return None
    try:
        profile=snapshot.blocks['delivery']
        zone=ZoneInfo(proof['timezone'])
        stamp=datetime.fromisoformat(proof['target'])
        result=delivery.calculate_timing(profile,{'version':0,'values':{}},
                    {'promised_at':stamp,'attempts':0},datetime.fromisoformat(packet.ended_at))
        allowed=result.get('reason') is None and result.get('dial_not_before')==stamp
        return dict(confirmed=True,allowed=allowed,callback_at=stamp.isoformat(),
                    agreed_local_date=datetime.fromisoformat(packet.ended_at).astimezone(zone).date().isoformat(),
                    local_date=proof['local_date'])
    except (ValueError,KeyError,TypeError,OverflowError):
        return None


def _verified_busy(capture):
    if capture is None or not getattr(capture,'busy_reported',False):
        return False
    refs=verified_evidence(capture)
    return bool(capture.busy_evidence_refs and all(r in refs and refs[r].kind=='transcript_quote'
                for r in capture.busy_evidence_refs))


class CompletionCoordinator:
    """Browser test data is kept physically apart from the live contact registry."""
    def __init__(self, db_path, extractor=None, *, mode='browser_test', max_attempts=3,
                 lease_seconds=45, retry_delay=1.0, clock=time):
        if mode != 'browser_test':
            raise ValueError('use LivePostCallWorker for existing live reservation jobs')
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.extractor = extractor or DeepSeekExtractor.from_env()
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.retry_delay = retry_delay
        self.clock = clock
        if type(max_attempts) is not int or max_attempts < 1 or lease_seconds <= 0 or retry_delay < 0:
            raise ValueError('invalid job settings')
        with closing(self._connect()) as db:
            # Refuse to attach a test registry to the live SQLite database.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt_runs'").fetchone():
                raise ValueError('browser test database must be separate from live database')
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(_SCHEMA)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    @contextmanager
    def _transaction(self):
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def accept_finish(self, snapshot, scope, capture=None, *, technical_status, end_reason,
                      started_at, ended_at, answered_at=None, base_card=None, base_card_version=None,
                      prior_stage=None, retry_allowed=False, audio_refs=(), audio_status=None,
                      missing_reasons=(), terminal_confirmed=True, partial_transcript=False):
        if terminal_confirmed is not True:
            raise ValueError('unconfirmed terminal status')
        snapshot, scope = _dto(CampaignSnapshot, snapshot), _dto(CallScope, scope)
        capture = _dto(DialogueCapture, capture) if capture is not None else None
        if scope.mode != 'browser_test':
            raise PermissionError('foreign live scope')
        if base_card_version is None:
            base_card_version = scope.base_card_version
        if base_card_version != scope.base_card_version:
            raise ValueError('base version mismatch')
        base = full_card(snapshot.blocks['schema'], base_card or {})
        if prior_stage is not None and prior_stage not in snapshot.blocks['funnel']['stages']:
            raise ValueError('invalid prior stage')
        packet = _material_packet(snapshot, scope, capture, technical_status=technical_status,
            end_reason=end_reason, started_at=started_at, ended_at=ended_at, answered_at=answered_at,
            base_card_version=base_card_version, audio_refs=audio_refs, audio_status=audio_status,
            missing_reasons=tuple(missing_reasons), partial_transcript=partial_transcript,
            additional=dict(base=base, stage=prior_stage, retry_allowed=retry_allowed))
        with self._transaction() as db:
            prior = db.execute('SELECT owner_id,campaign_id,packet,digest FROM callbot_finish WHERE attempt_id=?',
                               (scope.attempt_id,)).fetchone()
            if prior:
                if (prior['owner_id'], prior['campaign_id']) != (scope.owner_id, scope.campaign_id):
                    raise PermissionError('foreign attempt')
                original = AttemptFinished.model_validate_json(prior['packet'])
                if prior['digest'] != packet.packet_digest:
                    db.execute('INSERT OR IGNORE INTO callbot_finish_conflicts VALUES(?,?,?,?)',
                               (packet.attempt_id,packet.packet_digest,_dump(packet),_now()))
                    outcome = 'conflict'
                else:
                    outcome = 'duplicate'
                return FinishReceipt(attempt_id=original.attempt_id,event_id=original.event_id,
                                     digest=original.packet_digest,outcome=outcome)
            db.execute('''INSERT INTO callbot_finish(attempt_id,owner_id,campaign_id,packet,digest,snapshot,capture,
                base_card,prior_stage,retry_allowed,state,available_at) VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?)''',
                (scope.attempt_id,scope.owner_id,scope.campaign_id,_dump(packet),packet.packet_digest,_dump(snapshot),
                _dump(capture) if capture else None,_dump(base),prior_stage,int(retry_allowed),self.clock()))
            db.execute('INSERT INTO callbot_test_cards VALUES(?,?,?,?)',
                       (scope.attempt_id,base_card_version,_dump(base),'{}'))
        return FinishReceipt(attempt_id=packet.attempt_id,event_id=packet.event_id,
                             digest=packet.packet_digest,outcome='accepted')

    def _claim(self):
        now = self.clock()
        with self._transaction() as db:
            return db.execute('''UPDATE callbot_finish SET state='processing',generation=generation+1,
                attempts=attempts+1,lease_until=? WHERE attempt_id=(SELECT attempt_id FROM callbot_finish
                WHERE state='pending' AND available_at<=? OR state='processing' AND lease_until<=?
                ORDER BY available_at,rowid LIMIT 1) RETURNING *''', (now+self.lease_seconds,now,now)).fetchone()

    def _fail(self, row, code):
        with self._transaction() as db:
            changed = db.execute('''UPDATE callbot_finish SET state='pending', available_at=?, lease_until=NULL,
                last_error=? WHERE attempt_id=? AND state='processing' AND generation=? AND lease_until>?''',
                (self.clock()+self.retry_delay*row['attempts'],code,row['attempt_id'],row['generation'],self.clock()))
            return bool(changed.rowcount)

    async def process_one(self):
        row = self._claim()
        if row is None:
            return None
        packet = AttemptFinished.model_validate_json(row['packet'])
        snapshot = CampaignSnapshot.model_validate_json(row['snapshot'])
        capture = DialogueCapture.model_validate_json(row['capture']) if row['capture'] else None
        proposal, error = None, None
        if packet.technical_status == 'answered':
            if capture is None:
                error = 'capture_missing'
            elif row['attempts'] > self.max_attempts:
                error = 'postcall_attempt_limit'
            else:
                try:
                    proposal = await self.extractor.extract(snapshot, packet, capture)
                    proposal = _dto(ExtractionProposal, proposal)
                    validate_proposal(proposal, packet, snapshot.blocks['schema'], capture)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    error = exc.code if isinstance(exc, ExtractionUnavailable) else 'extraction_invalid'
                    retryable = not isinstance(exc, ExtractionUnavailable) or exc.retryable
                    if retryable and row['attempts'] < self.max_attempts:
                        self._fail(row,error)
                        return None
                    proposal = None
        return self._apply(row, packet, snapshot, capture, proposal,error)

    def _apply(self,row,packet,snapshot,capture,proposal,error):
        with self._transaction() as db:
            active = db.execute('SELECT * FROM callbot_finish WHERE attempt_id=?',(row['attempt_id'],)).fetchone()
            if active['state']=='done':
                return BusinessDecision.model_validate_json(db.execute('SELECT decision FROM callbot_result WHERE attempt_id=?',
                    (row['attempt_id'],)).fetchone()[0])
            if (active['state']!='processing' or active['generation']!=row['generation'] or active['lease_until']<=self.clock()):
                return None
            current = db.execute('SELECT * FROM callbot_test_cards WHERE attempt_id=?',(row['attempt_id'],)).fetchone()
            base = json.loads(row['base_card'])
            projection = merge_capture(snapshot,packet,capture,base,json.loads(current['fields']),
                                       json.loads(current['provenance']),proposal)
            reasons = projection['issues'][:]
            if error: reasons.append(error)
            if projection['conflicts']: reasons.append('fact_conflict')
            if capture and capture.status in ('open','manager_review'): reasons.append('incomplete_dialogue')
            if capture and any(r.mode=='write' and r.outcome not in ('succeeded','rejected') for r in capture.tool_receipts):
                reasons.append('operation_reconciliation')
            card = projection['card']
            if (packet.technical_status=='answered' and not validate_card(snapshot.blocks['schema'],card)['complete']
                    and not (capture and (capture.callback_at or capture.refusal_reason))):
                reasons.append('required_fields_missing')
            if db.execute('SELECT 1 FROM callbot_finish_conflicts WHERE attempt_id=?',(packet.attempt_id,)).fetchone():
                reasons.append('finish_conflict')
            slot = _callback_slot(snapshot,packet,capture)
            if capture and capture.callback_at and slot is None: reasons.append('unconfirmed_callback')
            context=dict(technical_status=packet.technical_status,stage=row['prior_stage'],
                retry_allowed=bool(row['retry_allowed']), mandatory_review=bool(reasons),
                qualify=bool(capture and capture.transcripts), refusal_reason=capture.refusal_reason if capture else None,
                busy=_verified_busy(capture))
            if slot is not None: context['slot']=slot
            decision=funnel.preview(snapshot.blocks['schema'],snapshot.blocks['funnel'],card,context)
            did=_id(packet.attempt_id,'result')
            plan=None
            if decision['next_action'] in ('retry','callback_evening','schedule_date'):
                action=decision['next_action']
                due=decision['plan'].get('callback_at')
                if due is None:
                    try:
                        retry=delivery.calculate_timing(snapshot.blocks['delivery'],{'version':0,'values':{}},
                            {'outcome':packet.technical_status,'ended_at':datetime.fromisoformat(packet.ended_at),'attempts':0},
                            datetime.fromisoformat(packet.ended_at))
                        due=retry.get('dial_not_before')
                    except (ValueError,TypeError,KeyError):
                        due=None
                if due is None:
                    decision.update(next_action='manager_review',reason='retry_unavailable')
                else:
                    plan=SuccessorPlan(job_id=_id(did,'plan'),contact_id=None,plan_version=1,basis=action,
                        due_at=_utc(due),source_decision_id=did,timezone=snapshot.blocks['delivery'].get('timezone'),
                        agreement_ref=capture.callback_evidence_refs[-1] if capture and action!='retry' else None)
            review=None
            if decision['next_action']=='manager_review':
                review=Review(review_id=_id(did,'review'),reasons=tuple(dict.fromkeys(reasons+[decision['reason']])),
                              affected_addresses=tuple(_dto(FieldAddress,c['address'])
                                                       for c in projection['conflicts']),urgent=decision.get('urgent',True))
            version=current['version']+1
            result=BusinessDecision(decision_id=did,attempt_id=packet.attempt_id,finish_event_id=packet.event_id,
                snapshot_id=packet.snapshot_id, axes=ResultAxes(**{k:decision[k] for k in ResultAxes.model_fields}),
                card=ResultCard(contact_id=None,version=version,fields=card),provenance_ref=_id(did,'provenance'),
                json_ref=_id(did,'json'),next_plan=plan,review=review,
                refusal_id=_id(did,'refusal') if decision['refusal_status']!='active' else None,
                rule_id=decision['rule_id'],reason=decision['reason'],applied_at=_now())
            db.execute('UPDATE callbot_test_cards SET version=?,fields=?,provenance=? WHERE attempt_id=?',
                (version,_dump(card),_dump(projection['provenance']),packet.attempt_id))
            db.execute('INSERT INTO callbot_result VALUES(?,?,?,?,?,?,?)',(packet.attempt_id,did,_dump(result),
                _dump(projection['provenance']),_dump(proposal) if proposal else None,_dump(projection['conflicts']),result.applied_at))
            db.execute("UPDATE callbot_finish SET state='done',lease_until=NULL,last_error=? WHERE attempt_id=?",(error,packet.attempt_id))
        return result

    def result(self,attempt_id,*,owner_id,campaign_id):
        with closing(self._connect()) as db:
            row=db.execute('''SELECT r.decision FROM callbot_result r JOIN callbot_finish f USING(attempt_id)
                WHERE f.attempt_id=? AND f.owner_id=? AND f.campaign_id=?''',(attempt_id,owner_id,campaign_id)).fetchone()
        return BusinessDecision.model_validate_json(row[0]) if row else None

    def materials(self,attempt_id,*,owner_id,campaign_id):
        with closing(self._connect()) as db:
            row=db.execute('''SELECT f.packet,f.capture,r.provenance,r.proposal,r.conflicts FROM callbot_finish f
                LEFT JOIN callbot_result r USING(attempt_id) WHERE f.attempt_id=? AND f.owner_id=? AND f.campaign_id=?''',
                (attempt_id,owner_id,campaign_id)).fetchone()
        return {key: json.loads(value) if value else None for key,value in dict(row).items()} if row else None

    def job_status(self,attempt_id,*,owner_id,campaign_id):
        with closing(self._connect()) as db:
            row=db.execute('''SELECT state,generation,attempts,last_error,lease_until,available_at FROM callbot_finish
                WHERE attempt_id=? AND owner_id=? AND campaign_id=?''',(attempt_id,owner_id,campaign_id)).fetchone()
        return dict(row) if row else None

    def update_test_card(self,attempt_id,*,owner_id,campaign_id,expected_version,fields):
        with self._transaction() as db:
            row=db.execute('''SELECT f.snapshot,c.version FROM callbot_finish f JOIN callbot_test_cards c USING(attempt_id)
                WHERE f.attempt_id=? AND owner_id=? AND campaign_id=? AND f.state!='done' ''',
                (attempt_id,owner_id,campaign_id)).fetchone()
            if not row or row['version'] != expected_version:
                raise ValueError('stale or foreign card')
            schema=json.loads(row['snapshot'])['blocks']['schema']
            fields=full_card(schema,fields)
            db.execute('UPDATE callbot_test_cards SET version=?,fields=? WHERE attempt_id=?',
                       (expected_version+1,_dump(fields),attempt_id))

    async def run_worker(self,stop: asyncio.Event,poll_seconds=0.25):
        while not stop.is_set():
            await self.process_one()
            try:
                await asyncio.wait_for(stop.wait(),timeout=poll_seconds)
            except TimeoutError:
                pass


class LivePostCallWorker:
    """Lease the original reservation_progress job; retain its existing finalizer."""

    def __init__(self, extractor=None, *, max_attempts=3, lease_seconds=45, retry_delay=1.0, clock=time):
        from concurrent.futures import ThreadPoolExecutor
        self.extractor = extractor or DeepSeekExtractor.from_env()
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.retry_delay = retry_delay
        self.clock = clock
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='deepseek-postcall')
        self._inflight = None

    @staticmethod
    def _install(db):
        from agrobot.storage import begin_write, handoff
        definitions = {'callbot_generation':'INTEGER NOT NULL DEFAULT 0',
                       'callbot_tries':'INTEGER NOT NULL DEFAULT 0',
                       'callbot_lease_until':'REAL', 'callbot_next_at':'REAL NOT NULL DEFAULT 0',
                       'callbot_error':'TEXT'}
        with handoff, db:
            begin_write(db)
            names = {row['name'] for row in db.execute('PRAGMA table_info(reservation_progress)')}
            for name, declaration in definitions.items():
                if name not in names:
                    db.execute(f'ALTER TABLE reservation_progress ADD COLUMN {name} {declaration}')

    def _claim(self, db, owner):
        from agrobot.storage import begin_write, handoff
        now = self.clock()
        with handoff, db:
            begin_write(db)
            return db.execute('''UPDATE reservation_progress SET background='running',
                callbot_generation=callbot_generation+1,callbot_tries=callbot_tries+1,callbot_lease_until=?
                WHERE rowid=(SELECT p.rowid FROM reservation_progress p JOIN attempt_runs r ON r.id=p.run
                    WHERE r.owner_id=? AND p.decision_id IS NULL AND p.packet IS NOT NULL
                    AND ((p.background='queued' AND p.callbot_next_at<=?) OR (p.background='running'
                        AND coalesce(p.callbot_lease_until,0)<=?))
                    AND NOT EXISTS (SELECT 1 FROM refusal_holds h JOIN campaign_contacts c USING(recipient_id)
                        WHERE h.run=p.run AND c.campaign_id=r.campaign_id
                            AND c.contact_id=json_extract(p.packet,'$.contact_id')
                            AND json_extract(h.request,'$.attempt_id')=json_extract(p.packet,'$.attempt_id'))
                    ORDER BY p.queued_at,p.rowid LIMIT 1)
                    RETURNING *''', (now+self.lease_seconds,owner,now,now)).fetchone()

    def finish_one(self, db, owner):
        # The dialer stays available while a bounded provider call runs on a
        # separate worker. Only the leased generation may commit its result.
        if self._inflight is not None:
            if not self._inflight.done():
                return None
            try:
                self._inflight.result()
            finally:
                self._inflight = None
        self._install(db)
        row = self._claim(db, owner)
        if row is None:
            return None
        path = db.execute('PRAGMA database_list').fetchone()['file']
        self._inflight = self._pool.submit(self._perform,path,dict(row))
        return None

    def _key(self,job):
        return job['run'],job['reservation_id'],job['admission_version'],job['callbot_generation']

    def _retry(self,db,job,reason):
        from agrobot.storage import begin_write,handoff
        with handoff,db:
            begin_write(db)
            db.execute('''UPDATE reservation_progress SET background='queued',callbot_next_at=?,
                callbot_error=?,callbot_lease_until=NULL WHERE run=? AND reservation_id=? AND admission_version=?
                AND callbot_generation=? AND decision_id IS NULL AND callbot_lease_until>?''',
                (self.clock()+self.retry_delay*job['callbot_tries'],reason,*self._key(job),self.clock()))

    def _perform(self,path,job):
        from agrobot import completion,post_call,storage
        packet = json.loads(job['packet'])
        actor = packet['scope']
        with closing(storage.connect(path)) as db:
            proposal = error = materials = snapshot = typed = None
            if packet['technical_status']=='answered':
                try:
                    if not packet.get('dialogue_capture'):
                        raise ExtractionUnavailable('capture_missing',retryable=False)
                    materials=DialogueCapture.model_validate_json(_dump(packet['dialogue_capture']))
                    # No transaction crosses the provider operation. The finalizer
                    # reopens the current DB state and rebases before commit.
                    with db:
                        db.execute('BEGIN')
                        _,row=post_call._accepted(db,actor,packet)
                        inputs=post_call._projection_inputs(db,row)
                    snapshot=CampaignSnapshot.from_view(inputs['view'],materials.scope)
                    typed=_material_packet(snapshot,materials.scope,materials,technical_status='answered',
                        started_at=packet['started_at'],ended_at=packet['ended_at'],answered_at=row['answered_at'],
                        end_reason=packet['end_reason'] or 'unknown_termination',base_card_version=materials.base_card_version,
                        audio_refs=tuple(filter(None,(packet.get('recording_ref'),))),
                        partial_transcript=packet['asr'] not in completion._VERIFIED,
                        additional=dict(legacy_event_id=packet['event_id']))
                    # Preserve the actual accepted finish ID in every outward proposal.
                    typed=typed.model_copy(update={'event_id':packet['event_id']})
                    if job['callbot_tries']>self.max_attempts:
                        raise ExtractionUnavailable('postcall_attempt_limit',retryable=False)
                    if hasattr(self.extractor,'extract_sync'):
                        proposal=self.extractor.extract_sync(snapshot,typed,materials)
                    else:
                        proposal=asyncio.run(self.extractor.extract(snapshot,typed,materials))
                    proposal=_dto(ExtractionProposal,proposal)
                    validate_proposal(proposal,typed,snapshot.blocks['schema'],materials)
                except Exception as exc:
                    error=exc.code if isinstance(exc,ExtractionUnavailable) else 'extraction_invalid'
                    if (not isinstance(exc,ExtractionUnavailable) or exc.retryable) and job['callbot_tries']<self.max_attempts:
                        self._retry(db,job,error)
                        return None
                    proposal=None

            def guard(connection,row):
                return (row.get('callbot_generation')==job['callbot_generation'] and
                        row.get('callbot_lease_until') is not None and row['callbot_lease_until']>self.clock())

            def transform(inputs,projection):
                if materials is None or typed is None:
                    return projection,{},error
                schema=inputs['view']['blocks']['schema']
                # Preserve the legacy imported/base/previous evidence, and fold
                # the checked Wiki observations against the actual admission card.
                base, _=post_call._card(schema,inputs['snapshot']['card'],
                    {**inputs['snapshot']['card'].get('fields',{}),**inputs['snapshot']['contact']},inputs['sources'])
                merged=merge_capture(snapshot,typed,materials,base,projection['card'],
                    inputs['stored'].get('wiki_provenance',{}),proposal)
                projection['card']=merged['card']
                projection['wiki_provenance']=merged['provenance']
                projection['wiki_extraction']={'proposal':proposal.model_dump(mode='json') if proposal else None,
                                                'error':error,'issues':merged['issues']}
                projection['conflicts'] += [dict(c,path='/'.join(str(c['address'][k]) for k in
                    ('table_key','item_id','field_key') if c['address'].get(k) is not None)) for c in merged['conflicts']]
                # Legacy report renderer can resolve these typed observation IDs
                # against the sealed packet. Old imported/legacy facts stay intact.
                from agrobot.field_values import field_spec
                for path,ob in merged['provenance'].items():
                    if ob.get('observation_id') not in {o.observation_id for o in materials.observations}:
                        continue
                    previous=projection['facts'].get(path)
                    address=ob['address']
                    spec=field_spec(schema,address.get('table_key'),address['field_key'])
                    projection['facts'][path]=dict(value=ob['value'],unit=spec.get('unit'),
                        confirmation='confirmed' if ob['status']=='confirmed' else 'withdrawn',
                        source=dict(kind='wiki',attempt_id=packet['attempt_id'],observation_id=ob['observation_id']),
                        attempt_id=packet['attempt_id'],reason=None,clarifications=0,
                        history=[*previous.get('history',[]),{k:v for k,v in previous.items() if k!='history'}] if previous else [])
                checked=validate_card(schema,projection['card'])
                projection.update(complete=checked['complete'],missing=checked['missing'])
                issue=error or (merged['issues'][0] if merged['issues'] else None)
                if (materials.status in ('open','manager_review') or not checked['complete'] and
                            not (materials.callback_at or materials.refusal_reason)):
                    issue=issue or 'incomplete_dialogue'
                if materials.refusal_reason and packet['refusal_status']=='active':
                    issue=issue or 'refusal_not_committed'
                callback=_callback_proof(snapshot,typed,materials,inputs['contact'].get('timezone'))
                if materials.callback_at and not callback and not packet.get('time_agreement'):
                    issue=issue or 'callback_requires_scheduler_proof'
                context=dict(qualify=bool(materials.transcripts),silence=not bool(materials.transcripts),
                    open_question=materials.status in ('open','manager_review') or not checked['complete'],
                    busy=_verified_busy(materials),callback_proof=callback)
                return projection,context,issue

            result=post_call.finalize(db,actor,packet,guard=guard,transform=transform)
            if result.get('outcome')=='blocked' and result.get('reason')=='refusal_pending':
                self._retry(db,job,'refusal_pending')
                return None
            if result.get('outcome') in ('stale','forbidden'):
                return None
            return result.get('decision_id')


def live_finish_worker(path, owner, extractor=None):
    """Factory matching the application composition root's callback signature."""
    return LivePostCallWorker(extractor).finish_one
