"""T-CORE-12. Boot-time reconciliation, before opening admission.

Use a new check_id per pass (including after a still-pending REST deadline).
The same id replays its durable audit, never the effects. Supply the actual
ARI and status session only on a connected installation. Neither dial nor
WriteSession.send is reachable from recovery_checked. The two opt-in cut
stores are for the original, externally supervised integration pass only.
"""
import asyncio
from datetime import UTC, datetime
import json
from threading import Lock

from . import completion, resources
from .attempts import AttemptStore, _authorized
from .commands import _contact, blocked, utc
from .dispatch import DispatchStore, _database
from .operations import OperationStore
from .storage import begin_write, handoff
from .telephony import AriAdapter
from .write_tools import WriteSession


class InterruptedBeforeReceipt(RuntimeError):
    """The integration harness must close the interrupted instance, not retry it."""


class CrashWindow:
    """Opt-in single-shot cut in a harness after the actual effect, before local ack."""
    def __init__(self, kind, key):
        if kind not in ('dial', 'write', 'reserve') or not isinstance(key, str) or not key.strip():
            raise ValueError('interruption target')
        self._target = (kind, key)
        self._lock = Lock()

    def after_effect(self, kind, key):
        with self._lock:
            if self._target == (kind, key):
                self._target = None
                raise InterruptedBeforeReceipt(kind)


def _now():
    return datetime.now(UTC)


class CutDispatchStore(DispatchStore):
    """Real dispatch path. Interrupt a timely accepted response by command_id.

    The normal late-response callback is not a successful cut. Only an
    InterruptedBeforeReceipt observed by the caller counts as interruption.
    """
    def __init__(self, path, clock, adapter, live, *, command_id):
        if not isinstance(adapter, AriAdapter):
            raise ValueError('real ARI required')
        self.cut = CrashWindow('dial', command_id)
        super().__init__(path, clock, adapter, live)

    def _ack(self, db, receipt, reply):
        if isinstance(reply, dict) and reply.get('result') == 'accepted':
            row = completion.current_dispatch(db, receipt['event_id'], receipt['attempt_id'])
            if row and row['line_id'] and row['line_id'] == reply.get('line_id'):
                self.cut.after_effect('dial', json.loads(row['dispatch_request'])['command_id'])
        super()._ack(db, receipt, reply)


class CutOperationStore(OperationStore):
    """Pass to the real WriteSession. Cut after validation, before local commit."""
    def __init__(self, path, *, idempotency_key):
        self.cut = CrashWindow('write', idempotency_key)
        super().__init__(path)

    def _append(self, op, kind, payload, received, **changes):
        if (changes.get('state') == 'confirmed' and changes.get('external_id')
                and payload.get('kind') == 'response' and op.receipt.get('state') == 'sent'
                and payload.get('tool_call_id') == op.receipt['tool_call_id']):
            self.cut.after_effect('write', op.key)
        return super()._append(op, kind, payload, received, **changes)


def _replay(store, run, key):
    prior = store._prior(run, key)
    if prior:
        return dict(event_id=prior['event_id'], **json.loads(prior['request']))


def _generation(row):
    return tuple(row[k] for k in ('job_id', 'reservation_id', 'admission_version', 'claim_version'))


def _current(db, run):
    return db.execute('''SELECT * FROM reservations WHERE run=? AND released_at IS NULL
                         ORDER BY admission_version''', (run['id'],)).fetchall()


def _pending_lines(db, run):
    return db.execute('''SELECT a.attempt_id,a.line_id,e.event_id,b.app,b.trunk
        FROM attempts a JOIN attempt_events e ON a.run=e.run AND a.attempt_id=e.attempt_id
        JOIN ari_bindings b ON b.event_id=e.event_id AND b.channel_id=a.line_id
        WHERE a.run=? AND e.kind='dispatch' AND e.outcome='applied' AND a.ended_at IS NULL
          AND a.status<>'cancelled' AND a.dispatched_at IS NOT NULL''', (run['id'],)).fetchall()


async def _check_lines(db, run, ari):
    evidence = {}
    if ari is None or not ari.matches(_database(db), json.loads(run['settings'])):
        return evidence
    for line in _pending_lines(db, run):
        eid, aid = line['event_id'], line['attempt_id']
        if ari.route != (line['app'], line['trunk']) or not completion.current_dispatch(db, eid, aid):
            continue
        evidence[eid] = 'unknown'
        try:
            status = await asyncio.to_thread(ari.reconcile, aid)
        except OSError:
            continue
        if (status.get('attempt_id') == aid and status.get('line_id') == line['line_id']
                and status.get('status') in ('answered', 'ringing') and not status.get('ended_at')):
            evidence[eid] = status['status']
    return evidence


def _keys(db, run):
    return [r[0] for r in db.execute('''SELECT i.idempotency_key FROM operation_intents i
        JOIN attempts a USING(attempt_id) WHERE a.run=? ORDER BY i.rowid''', (run['id'],))]


def _operations(db, run, scope):
    result = []
    for key in _keys(db, run):
        receipt = OperationStore(db).get(scope, key)
        calls = db.execute('''SELECT purpose,tool_call_id FROM operation_calls
                             WHERE idempotency_key=? ORDER BY rowid''', (key,)).fetchall()
        confirmed = receipt.get('state') == 'confirmed' and bool(receipt.get('external_id'))
        result.append(dict(idempotency_key=key, state=receipt.get('state'), version=receipt.get('version'),
                           external_id=receipt.get('external_id'),
                           pending_id=receipt.get('pending_id'), next=receipt.get('next'),
                           held=not confirmed or bool(receipt.get('review')),
                           writes=[r[1] for r in calls if r[0] == 'write'],
                           lookups=[r[1] for r in calls if r[0] == 'status']))
    return result


def _return_unsent(db, store, scope, original):
    """Only a matching pre-transfer generation. A missing line id proves nothing."""
    released = []
    for reservation in _current(db, store._run(scope)):
        if _generation(reservation) not in original:
            continue
        run = store._run(scope)
        job = db.execute('SELECT * FROM attempt_jobs WHERE run=? AND job_id=?',
                         (run['id'], reservation['job_id'])).fetchone()
        if job['state'] not in ('reserved', 'admitted'):
            continue
        contact = _contact(db, run, job['contact_id'])
        if not contact or blocked(contact):
            continue
        if db.execute('''SELECT 1 FROM attempts WHERE run=? AND job_id=? AND
                   (dispatched_at IS NOT NULL OR started_at IS NOT NULL OR line_id IS NOT NULL)''',
                      (run['id'], job['job_id'])).fetchone():
            continue
        if db.execute('''SELECT 1 FROM attempt_events WHERE run=? AND kind='dispatch'
                AND outcome='applied' AND json_extract(request,'$.payload.job_id')=?
                AND json_extract(request,'$.payload.admission_version')=?''',
                      (run['id'], job['job_id'], reservation['admission_version'])).fetchone():
            continue
        if not db.execute('''SELECT 1 FROM active_plans WHERE contact_id=? AND run_id=?
                             AND job_id=? AND plan_version=?''', (job['contact_id'], run['run_id'],
                             job['job_id'], job['plan_version'])).fetchone():
            continue
        stamp = utc(_now())
        if resources.release(db, run, job, reservation['reservation_id'], reservation['claim_version'],
                             stamp) == 'applied':
            db.execute('''UPDATE reservation_progress SET claim_returned_at=?,check_id=NULL,check_reason=NULL
                          WHERE run=? AND reservation_id=? AND admission_version=?''',
                       (stamp, run['id'], reservation['reservation_id'], reservation['admission_version']))
            released.append({k: reservation[k] for k in ('job_id', 'reservation_id', 'admission_version',
                                                        'claim_version', 'reserved_at')})
    return released


def _inventory(db, run, evidence):
    rows = db.execute('''SELECT j.job_id,j.contact_id,j.state,j.plan_version,j.basis,j.due_at,
        j.attempt_id,j.reservation_id,a.line_id,a.dispatched_at,a.started_at,a.ended_at,
        a.dispatch_result,s.claim_version,s.admission_version,s.reserved_at,p.asr,p.asr_due_at,
        p.check_id,p.voice_drained_at,p.claim_returned_at,p.decision_id,p.resolved,
        r.claim_version AS current_claim,r.holder=j.contact_id AS owns_claim,r.holder IS NOT NULL AS occupied,
        r.banned,c.non_target,r.hold_until,r.last_ended_at,
        EXISTS(SELECT 1 FROM active_plans pl WHERE pl.contact_id=j.contact_id AND pl.run_id=?
               AND pl.job_id=j.job_id AND pl.plan_version=j.plan_version) AS has_plan
        FROM attempt_jobs j JOIN campaign_contacts c USING(contact_id) JOIN recipients r USING(recipient_id)
        LEFT JOIN attempts a ON a.run=j.run AND a.attempt_id=j.attempt_id
        LEFT JOIN reservations s ON s.run=j.run AND s.job_id=j.job_id AND s.released_at IS NULL
        LEFT JOIN reservation_progress p ON p.run=s.run AND p.reservation_id=s.reservation_id
             AND p.admission_version=s.admission_version WHERE j.run=? ORDER BY j.job_id''',
                      (run['run_id'], run['id'])).fetchall()
    result = []
    for item in rows:
        row = dict(item)
        row['line_check'] = None
        row['blocked'] = blocked(_contact(db, run, row['contact_id']))
        if row['dispatched_at'] and not row['ended_at']:
            row['line_check'] = 'unverified'
            for eid, status in evidence.items():
                current = completion.current_dispatch(db, eid, row['attempt_id'])
                if current and current['line_id'] == row['line_id']:
                    row['line_check'] = status
                    break
        row['held'] = bool(row['blocked'] or row['reservation_id'] or row['line_check'] or row['occupied']
                           or row['hold_until'] and row['hold_until'] > utc(_now())
                           or (row['state'] == 'waiting' and not row['has_plan']))
        result.append(row)
    return result


async def recovery_checked(db, actor, scope, check_id, *, ari=None, writes=None):
    """Use storage.connect. No SQLite transaction spans a provider lookup.

    Call before starting queue workers. A second boot must use a fresh id.
    No result of a GET is converted into a synthetic call or termination.
    """
    if db.in_transaction or not _authorized(actor, scope):
        raise PermissionError('recovery scope')
    if not isinstance(check_id, str) or not check_id.strip():
        raise ValueError('check_id')
    if ari is not None and not isinstance(ari, AriAdapter):
        raise ValueError('ARI binding')
    if writes is not None and (not isinstance(writes, WriteSession) or writes._store._db is not db
                               or writes._conversation is not None):
        raise ValueError('use a detached status session on this connection')
    actor, scope = dict(actor), dict(scope)
    store = AttemptStore(db, _now)
    request_key = 'recovery:' + check_id
    with db:
        db.execute('BEGIN')
        run = store._run(scope)
        if run is None:
            raise PermissionError('unknown run')
        replay = _replay(store, run, request_key)
        if replay:
            return replay
        original = {_generation(r) for r in _current(db, run)}
        keys = _keys(db, run)
    # Resume the same ASR deadlines, refusal handling and split resource returns.
    completion.poll(db, actor, scope)
    evidence = await _check_lines(db, run, ari)
    for key in keys:
        receipt = OperationStore(db).recover(scope, key)
        if writes is not None and receipt.get('next') == 'reconcile':
            await writes.reconcile(scope, key)
    with handoff, db:
        begin_write(db)
        run = store._run(scope)
        replay = _replay(store, run, request_key)
        if replay:
            return replay
        returned = _return_unsent(db, store, scope, original)
        run = store._run(scope)
        stamp = utc(_now())
        report = dict(kind='recovery_checked', scope=scope, check_id=check_id, occurred_at=stamp,
                      manager_id=json.loads(run['settings']).get('manager_id'), version=run['version'],
                      returned=returned, jobs=_inventory(db, run, evidence),
                      operations=_operations(db, run, scope), resources=resources.balances(db, run['id']))
        receipt = store._record(run, 'recovery_checked', 'checked', request_key,
                                json.dumps(report, allow_nan=False, sort_keys=True), stamp)
        return dict(event_id=receipt['event_id'], **report)


def restore_local(db, actor, scope, check_id):
    """Synchronous startup on machines without a telephony or write provider.

    Pending external effects stay unresolved. Within an event loop the caller
    must use recovery_checked directly so no second loop can race its handles.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(recovery_checked(db, actor, scope, check_id))
    raise RuntimeError('await recovery_checked in the active event loop')
