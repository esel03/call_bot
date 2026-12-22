"""Opt-in single-process UI handoff. Loaded only with the recovery stack.

The host owns the connected ARI profiles (source='ui'), media, Post-Call
consumer and LiveRights. Supply LineEvents(path, owner_id) to AriAdapter.
An optional status_session(db, scope) must return the real detached WriteSession
on that same connection. No operation send, synthetic line event or automatic
result acknowledgement is performed here.
"""

import asyncio
import json
from contextlib import closing
from uuid import uuid4

from . import attempts, commands, completion, dialog_plan, dispatch, recovery, resources, scheduler, storage
from .api_campaigns import now
from .autonomous import _jobs, _policy, _publication_error, _runs, _scope


_SHARED = {'platform', 'compute', 'owner', 'oats', 'did'}
_ROUTE = 'autonomous:route'


class _Gateway(dispatch.DispatchStore):
    """The connection may have taken time to open. Stop must still win then."""

    def __init__(self, pump, adapter):
        self._stop = pump._stop
        self._control = adapter._control
        super().__init__(pump.path, now, adapter, pump._live, dual=pump._dual)

    def _prepare(self, cmd, request, received, transfer):
        # Called inside the real handoff and intent transaction, before _admit.
        if self._stop.is_set() or self._control is not self._adapter._control:
            return dispatch._denied('stopped'), None
        return super()._prepare(cmd, request, received, transfer)


def _route(pump, online, params):
    adapter = online.get(params['profile_id'])
    if adapter and adapter.matches(str(pump.path), params) and adapter.available(params['did']):
        return adapter
    return None


async def _recover(pump, db, runs, online):
    for run in runs:
        scope = _scope(run)
        params = json.loads(run['settings'])
        adapter = _route(pump, online, params)
        if not adapter or pump._recovered.get(run['id']) is adapter._control or pump._stop.is_set():
            continue
        control = adapter._control
        session = pump._status_session(db, scope.copy()) if pump._status_session else None
        result = await recovery.recovery_checked(db, scope, scope, uuid4().hex, ari=adapter, writes=session)
        # Keep only original in-flight keys, never sweep subsequent live calls.
        pump._restart_pending[run['id']] = {
            op['idempotency_key']: op['pending_id'] for op in result['operations']
            if op.get('next') == 'wait' and op.get('pending_id')}
        pump._recovered[run['id']] = control


async def _resume_status(pump, db, run):
    pending = pump._restart_pending.get(run['id'])
    if not pending or pump._stop.is_set():
        return
    scope = _scope(run)
    store = recovery.OperationStore(db)
    for key, original in list(pending.items()):
        if pump._stop.is_set():
            return
        state = store.get(scope, key)
        if state.get('pending_id') == original:
            state = store.recover(scope, key)
        if state.get('pending_id') == original:
            continue
        if state.get('next') == 'reconcile' and pump._status_session:
            session = pump._status_session(db, scope.copy())
            if (not isinstance(session, recovery.WriteSession) or session._store._db is not db
                    or session._conversation is not None):
                raise ValueError('detached status session required')
            if pump._stop.is_set():
                return
            await session.reconcile(scope, key)
        del pending[key]


def _limits(db, run, ceilings, instant):
    """Fill only unknown physical limits. Never increase a UI reduction."""
    rows = resources.balances(db, run['id'])
    if not _SHARED <= {r['kind'] for r in rows}:
        return False
    for row in rows:
        key = row['resource_key']
        if row['kind'] in _SHARED and key not in ceilings:
            return False
        if row['limit'] is None and (key not in ceilings or row['used']):
            return False
        if key in ceilings and row['limit'] is not None and row['limit'] > ceilings[key]:
            return False
    for row in rows:
        if row['limit'] is None:
            key = row['resource_key']
            result = resources.set_limit(db, key, ceilings[key], row['version'], instant)
            if result['outcome'] != 'applied':
                raise RuntimeError('resource version')
    return True


def _refresh(db, run, job, contact, params, allowed, instant):
    """Give the core a route veto without overwriting another resource fact."""
    if job['timing_policy']:
        delivery, settings, facts = scheduler._saved_policy(job)
    else:
        delivery, settings = scheduler.run_policy(params)
        facts = {}
    settings = scheduler._owner_time(db, run['owner_id'], settings)
    keys = list(facts.get('resources', []))
    change = (_ROUTE in keys) == allowed
    if change:
        if allowed:
            keys.remove(_ROUTE)
        else:
            # Absent capacity for a required route is a veto, not a free place.
            keys.append(_ROUTE)
        facts['resources'] = keys
    stamp = commands.utc(instant)
    timer_due = job['next_check_at'] and job['next_check_at'] <= stamp
    if timer_due:
        facts.update(conflict_id=job['conflict_id'], plan_version=job['plan_version'])
    expired = params.get('ends_at') and params['ends_at'] <= stamp
    promised = job['basis'] in attempts._CALLBACKS
    if not (change or timer_due or expired or not job['timing_policy'] or promised
            or settings['version'] != job['settings_version']):
        if job['next_check_at'] or (job['decision'] == 'wait' and job['dial_not_before']
                                     and job['dial_not_before'] > stamp):
            return
        if not allowed or job['state'] == 'held':
            return
        if contact['holder'] is None and job['decision'] in ('ready', 'hold'):
            # select_next recomputes eligibility even after a capacity hold.
            # Do not append the same decision to the journal every second.
            return
    # The scan does not own the writer. Do not refresh a newer timer or a
    # different worker's reservation using facts from the previous read.
    with storage.handoff, db:
        storage.begin_write(db)
        current = db.execute('''SELECT j.state,j.plan_version,s.timing_policy,s.conflict_id,s.next_check_at
                FROM attempt_jobs j LEFT JOIN scheduler_state s USING(run,job_id,plan_version)
                WHERE j.run=? AND j.job_id=?''', (run['id'], job['job_id'])).fetchone()
        if current and all(current[k] == job[k] for k in current.keys()):
            scheduler.tick(db, _scope(run), job['job_id'], delivery, settings, facts, now())


def _candidates(db, pump, online):
    """Refresh timer facts without locking out pauses and bans for the entire scan."""
    eligible = {}
    for run in _runs(db, pump.owner):
        params = json.loads(run['settings'])
        snapshot = json.loads(run['body']) if run['body'] else None
        adapter = _route(pump, online, params)
        bound = (adapter is not None and pump._recovered.get(run['id']) is adapter._control
                 and run['state'] == 'running')
        capacity_known = None
        for job in _jobs(db, run):
            if pump._stop.is_set():
                return {}
            if job['state'] not in ('waiting', 'held', 'dispatched'):
                continue
            if job['state'] == 'dispatched' and job['basis'] not in attempts._CALLBACKS:
                continue
            if not db.execute('''SELECT 1 FROM active_plans WHERE contact_id=? AND run_id=?
                    AND job_id=? AND plan_version=?''', (job['contact_id'], run['run_id'],
                    job['job_id'], job['plan_version'])).fetchone():
                continue
            contact = commands._contact(db, run, job['contact_id'])
            allowed = (bound and contact is not None and not commands.blocked(contact)
                       and not _publication_error(db, run, params, snapshot, contact, pump._live))
            if allowed and capacity_known is None:
                with storage.handoff, db:
                    storage.begin_write(db)
                    capacity_known = _limits(db, run, pump._limits, now())
            allowed = allowed and bool(capacity_known)
            _refresh(db, run, job, contact, params, allowed, now())
            if allowed and job['state'] == 'waiting' and not job['reservation_id']:
                eligible[job['job_id']] = run, job, snapshot, adapter
    return eligible


def _pick(db, eligible):
    """A global pick outside this owner is never adopted."""
    # select_next handles ordinary jobs only. Use exactly the forecast used
    # by availability/reserve for due promises, including their D,T,ID order.
    instant = now()
    if any(entry[1]['basis'] in attempts._CALLBACKS for entry in eligible.values()):
        reference = next(iter(eligible.values()))[1]
        order = resources._promises(db, instant, {}, reference, None, False).rank(instant)['order']
        if order:
            return eligible.get(order[0])
    pick = scheduler.select_next(db, instant)
    if pick and pick['job_id'] in eligible:
        entry = eligible[pick['job_id']]
        if all(pick[k] == v for k, v in _scope(entry[0]).items()):
            return entry
    return None


def _reserve(db, pump, online):
    eligible = _candidates(db, pump, online)
    if not eligible:
        return None
    with storage.handoff, db:
        storage.begin_write(db)
        if pump._stop.is_set():
            return None
        choice = _pick(db, eligible)
        if not choice:
            return None
        run, job, snapshot, adapter = choice
        scope = _scope(run)
        store = attempts.AttemptStore(db, now)
        current = store._run(scope)
        if not current or current['settings'] != run['settings'] or current['state'] != 'running':
            return None
        run = current
        contact = commands._contact(db, run, job['contact_id'])
        params = json.loads(run['settings'])
        if (not contact or commands.blocked(contact) or scheduler.pauses(db, run)
                or _publication_error(db, run, params, snapshot, contact, pump._live)
                or not _limits(db, run, pump._limits, now())):
            return None
        if not db.execute('''SELECT 1 FROM attempt_jobs WHERE run=? AND job_id=? AND contact_id=?
                AND plan_version=? AND state='waiting' AND reservation_id IS NULL''',
                (run['id'], job['job_id'], job['contact_id'], job['plan_version'])).fetchone():
            return None
        stamp = commands.utc(now())
        data = dict(job_id=job['job_id'], reservation_id=uuid4().hex, snapshot_id=snapshot['snapshot_id'])
        control = pump._recovered[run['id']]
        if not adapter.available(snapshot['did']) or adapter._control is not control:
            return None
        # Like Queue.command: selection, cursor CAS, claim, places and receipt
        # in one transaction. No vendor I/O while either lock is held.
        if attempts._command(db, run, 'reserve', data, stamp) != 'applied':
            return None
        cmd = dict(scope=scope, kind='reserve', command_id=uuid4().hex, expected_version=run['version'],
                   occurred_at=stamp, payload=data)
        receipt = store._record(run, 'reserve', 'applied', 'command:' + cmd['command_id'],
                                json.dumps(cmd, sort_keys=True), stamp)
        reservation = db.execute('''SELECT claim_version,admission_version FROM reservations
                WHERE run=? AND reservation_id=? AND job_id=? AND released_at IS NULL''',
                (run['id'], data['reservation_id'], job['job_id'])).fetchone()
        if not reservation or reservation['admission_version'] != receipt['version']:
            raise RuntimeError('reservation generation')
        data.update(reservation, plan_version=job['plan_version'], revision=1)
        return scope, data, snapshot, adapter, control


def _transfer(db, pump, choice):
    scope, data, snapshot, adapter, control = choice
    generation = {k: data[k] for k in ('reservation_id', 'claim_version', 'admission_version')}
    try:
        if pump._stop.is_set():
            return dict(outcome='stopped')
        plan = dialog_plan.prepare_dialog_plan(db, scope, data['job_id'], **generation,
                snapshot=snapshot, revision=data['revision'], policy=_policy(scope, snapshot, unified=pump._unified_plan),
                client=None, now=now, dual=pump._dual)
        if plan['status'] != 'ready':
            return dict(outcome=plan['status'], reason=plan['reason'])
        with closing(_Gateway(pump, adapter)) as gateway:
            if pump._stop.is_set() or gateway._control is not control or not adapter.available(snapshot['did']):
                return dict(outcome='stopped')
            # A published run has no separate legacy 'admit' command. The real
            # gateway creates the attempt atomically with the dispatch intent.
            command = dict(scope=scope, kind='dispatch', command_id=uuid4().hex,
                           expected_version=data['admission_version'], occurred_at=commands.utc(now()), payload=data)
            return gateway.dispatch(scope, command)
    finally:
        # Also on stale version, revoke, plan exception, ARI disconnect or
        # shutdown. Never infer absence of dispatch from a missing response.
        with storage.handoff, db:
            storage.begin_write(db)
            recovery._return_unsent(db, attempts.AttemptStore(db, now), scope, {recovery._generation(data)})


def advance(pump):
    if not pump._enabled or pump._stop.is_set():
        return pump.observe()
    with closing(storage.connect(pump.path)) as db:
        runs = _runs(db, pump.owner)
        routes = {a for run in runs if (a := _route(pump, pump._adapters, json.loads(run['settings'])))}
        if not routes:
            return pump.observe()
        # DispatchStore restores all bindings for the profile, not just a run.
        # Refuse ambiguous shared profiles instead of servicing another owner.
        for row in db.execute('''SELECT settings FROM attempt_runs WHERE owner_id<>?
                AND json_extract(settings,'$.source')='ui' ''', (pump.owner,)):
            if json.loads(row[0])['profile_id'] in {a.profile_id for a in routes}:
                raise PermissionError('ARI profile shared across owners')
        # A live WS alone is not evidence that the endpoint is online. Check
        # outside SQLite and handoff. outbound() will check again before dial.
        online = {a.profile_id: a for a in routes if not pump._stop.is_set() and a.listCallerIds()}
        if not online:
            return pump.observe()
        fresh = {a for run in runs if (a := _route(pump, online, json.loads(run['settings'])))
                 and pump._recovered.get(run['id']) is not a._control}
        if fresh:
            asyncio.run(_recover(pump, db, runs, online))
            for adapter in fresh:
                if pump._stop.is_set():
                    return dict(mode='stopped', receipt=None)
                with closing(_Gateway(pump, adapter)):
                    pass  # restore watches and pending stops even without a new candidate
        for run in runs:
            if pump._restart_pending.get(run['id']):
                asyncio.run(_resume_status(pump, db, run))
            if run['id'] in pump._recovered and db.execute('''SELECT 1 FROM reservations
                    WHERE run=? AND released_at IS NULL''', (run['id'],)).fetchone():
                scope = _scope(run)
                completion.poll(db, scope, scope)
        choice = _reserve(db, pump, online)
        receipt = _transfer(db, pump, choice) if choice else None
    return dict(pump.observe(), mode='live', receipt=receipt)
