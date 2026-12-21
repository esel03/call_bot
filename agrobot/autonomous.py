"""Optional UI queue pump. No registration, connection or worker at import time.

Construct once per database in the trusted application. The default step is a
read-only projection, not an admission. For live use see autonomous_live.
Never pass configuration, LiveRights or adapter objects from a request body.
"""

import asyncio
import json
import logging
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Event, Lock

from . import attempts, commands, dialog_plan, resources, scheduler, storage
from .api_campaigns import now
from .dispatch import LiveRights, _publication
from .telephony import AriAdapter


# The scheduler and its handoff barrier are process-local. Do not start a
# second boot reconciliation during another pump's reserve -> dispatch gap.
_pumping = set()
_pump_lock = Lock()


def _path(path):
    if str(path) == ':memory:' or not Path(path).is_file():
        raise ValueError('Требуется существующий файл БД очереди')
    return Path(path).resolve(strict=True)


def _runs(db, owner):
    # source alone is not proof of a UI start. The receipt and the complete
    # selection were committed in the same transaction by Queue.command.
    return db.execute('''SELECT r.*,c.body FROM attempt_runs r
        LEFT JOIN config_snapshots c ON c.owner_id=r.owner_id
             AND c.snapshot_id=json_extract(r.settings,'$.snapshot_id')
        WHERE r.owner_id=? AND json_extract(r.settings,'$.source')='ui'
          AND EXISTS (SELECT 1 FROM attempt_events e WHERE e.run=r.id
                      AND e.kind='start' AND e.outcome='applied') ORDER BY r.id''', (owner,)).fetchall()


def _scope(run):
    return {k: run[k] for k in ('owner_id', 'campaign_id', 'run_id')}


def _jobs(db, run):
    return db.execute('''SELECT j.*,c.spent,c.card,s.decision,s.next_check_at,s.conflict_id,s.checked_at,
            s.dial_not_before,s.timing_policy,s.settings_version,a.status AS line_status,
            a.dispatch_result,a.line_id,a.started_at,a.ended_at,t.call_id,b.admission_version,b.claim_version,
            b.reservation_id AS generation_id,b.released_at,p.background,p.check_id,p.stop_status,
            p.asr,p.voice_drained_at,p.claim_returned_at,p.decision_id
        FROM attempt_jobs j JOIN attempt_cards c USING(run,contact_id)
        LEFT JOIN scheduler_state s USING(run,job_id,plan_version)
        LEFT JOIN attempts a ON a.run=j.run AND a.job_id=j.job_id AND a.attempt_id=j.attempt_id
        LEFT JOIN attempt_calls t ON t.run=a.run AND t.attempt_id=a.attempt_id
        LEFT JOIN reservations b ON b.run=j.run AND b.job_id=j.job_id
            AND b.admission_version=(SELECT max(x.admission_version) FROM reservations x
                WHERE x.run=j.run AND x.job_id=j.job_id)
        LEFT JOIN reservation_progress p ON p.run=b.run AND p.reservation_id=b.reservation_id
            AND p.admission_version=b.admission_version
        WHERE j.run=? ORDER BY j.due_at,j.job_id''', (run['id'],)).fetchall()


def _policy(scope, snapshot, *, unified=False):
    """Compile only the published local schema. No model or invented answers."""
    if unified:
        return dict(mode='LOCAL_ONLY', unified_controller=True)
    individual = snapshot['blocks']['dialogue'].get('individual_required', False)
    policy = dict(mode='LOCAL_ONLY', individual_required=individual)
    if individual is False:
        try:
            fields = dialog_plan._fields(snapshot)
        except ValueError:
            # A schema may be publishable but have ambiguous dotted paths.
            # No template: prepare_dialog_plan will hold just this job.
            return policy
        facts = [dict(path=path, type=field['type'], required=bool(field.get('required_for_completion')),
                      branches=[]) for path, field in fields.items()]
        policy['template'] = dict(scope=scope, revision=1, facts=facts)
    return policy


def _publication_error(db, run, params, snapshot, contact, live):
    if (not snapshot or not contact or snapshot.get('snapshot_id') != params.get('snapshot_id')
            or snapshot.get('manager_version') != params.get('manager_version')
            or snapshot.get('config_version') != params.get('config_version')
            or snapshot.get('delivery') != params.get('delivery')
            or params['profile_id'] != params['delivery'].get('line_id')):
        return 'binding'
    return _publication(db, _scope(run), snapshot, params, contact, live, 'did')


def _inspect(db, run, params, snapshot, job, live, instant):
    item = {k: job[k] for k in ('job_id', 'plan_version', 'basis', 'state', 'spent', 'attempt_id',
            'reservation_id', 'admission_version', 'claim_version', 'decision', 'next_check_at',
            'checked_at', 'dial_not_before', 'settings_version', 'line_status', 'dispatch_result',
            'line_id', 'call_id', 'started_at', 'ended_at', 'generation_id', 'released_at', 'stop_status',
            'asr', 'background', 'decision_id', 'check_id', 'voice_drained_at', 'claim_returned_at')}
    if job['state'] != 'waiting':
        return dict(item, reason=job['state'])
    contact = commands._contact(db, run, job['contact_id'])
    if not contact or commands.blocked(contact):
        return dict(item, reason='blocked')
    item['rights_error'] = _publication_error(db, run, params, snapshot, contact, live)
    admission = scheduler.admission_policy(db, job, contact, params, job['spent'], instant)
    if not admission:
        return dict(item, reason='inactive')
    (_, settings, facts), timing = admission
    item.update(settings_version=settings['version'], dial_not_before=scheduler._stamp(timing['dial_not_before']),
                deadline=scheduler._stamp(timing.get('D')))
    if scheduler.pauses(db, run) or run['state'] != 'running':
        return dict(item, reason='paused')
    if job['next_check_at']:
        return dict(item, reason='check_due' if job['next_check_at'] <= commands.utc(instant) else 'recheck_pending')
    if contact['holder'] is not None:
        return dict(item, reason='contact_locked', dial_not_before=None)
    if scheduler._needs_reconciliation(db, job, params):
        return dict(item, reason='reconciliation')
    if timing['reason'] or timing['dial_not_before'] != instant:
        return dict(item, reason=timing['reason'] or timing['limiter'])
    places = resources.availability(db, run, job, instant)
    missing = scheduler.resource_limiter(scheduler.resource_facts(facts, {}))
    if missing or not places['free']:
        return dict(item, reason='capacity', limiter=missing or places['limiter'])
    return dict(item, reason='eligible' if places['priority'] else 'priority')


def _finish_one(db, owner, *, dual=None):
    """Continue an interrupted UI result first. It never needs a live ARI control.

    A pending refusal owns its recipient, not the database-wide background slot.
    A restarted consumer may see an already owned packet. Finalize rechecks it.
    """
    runs = {run['id']: _scope(run) for run in _runs(db, owner)}
    if not runs:
        return None
    pending = db.execute("""SELECT p.run,p.reservation_id,p.admission_version,p.background,p.packet
        FROM reservation_progress p JOIN attempt_runs r ON r.id=p.run
        WHERE r.owner_id=? AND p.decision_id IS NULL AND p.packet IS NOT NULL
              AND p.background IN ('running','queued')
              AND (p.background='running' OR NOT EXISTS (
                  SELECT 1 FROM refusal_holds h JOIN campaign_contacts c USING(recipient_id)
                  WHERE h.run=p.run AND c.campaign_id=r.campaign_id
                    AND c.contact_id=json_extract(p.packet,'$.contact_id')
                    AND json_extract(h.request,'$.attempt_id')=json_extract(p.packet,'$.attempt_id')))
        ORDER BY p.background='running' DESC,p.queued_at,p.rowid""", (owner,)).fetchall()
    for entry in pending:
        scope = runs.get(entry['run'])
        if scope is None:
            continue
        from . import completion, post_call
        packet = json.loads(entry['packet'])
        if (not completion._valid_key(scope, packet) or packet['scope'] != scope
                or packet.get('kind') != 'attempt_finished'
                or packet.get('reservation_id') != entry['reservation_id']
                or packet.get('admission_version') != entry['admission_version']):
            raise ValueError('Post-Call scope mismatch')
        key = (entry['run'], entry['reservation_id'], entry['admission_version'], entry['packet'])
        # completion.take picks the first packet of a run, including a held one.
        # Claim this exact generation under the same single-worker constraint.
        if entry['background'] == 'queued':
            with db:
                storage.begin_write(db)
                claimed = db.execute("""UPDATE reservation_progress SET background='running'
                    WHERE run=? AND reservation_id=? AND admission_version=? AND packet=?
                      AND background='queued' AND decision_id IS NULL
                      AND NOT EXISTS (SELECT 1 FROM reservation_progress WHERE background='running')""", key)
                if not claimed.rowcount:
                    if db.execute("SELECT 1 FROM reservation_progress WHERE background='running'").fetchone():
                        return None
                    continue
        result = post_call.finalize(db, scope, packet, dual=dual)
        if result.get('outcome') == 'blocked' and result.get('reason') == 'refusal_pending':
            # A hold may arrive after selection or survive a crash. Retain the
            # original order, packet, claim and refusal for the normal retry.
            with db:
                storage.begin_write(db)
                db.execute("""UPDATE reservation_progress SET background='queued'
                    WHERE run=? AND reservation_id=? AND admission_version=? AND packet=?
                      AND background='running' AND decision_id IS NULL""", key)
            continue
        row = db.execute("""SELECT decision_id FROM reservation_progress
            WHERE run=? AND reservation_id=? AND admission_version=? AND json_extract(packet,'$.event_id')=?""",
            (entry['run'], packet['reservation_id'], packet['admission_version'], packet['event_id'])).fetchone()
        if not row or not commands._id(row['decision_id']):
            raise RuntimeError('Post-Call decision unavailable')
        return row['decision_id']
    return None


class LineEvents:
    """Supply as AriAdapter's on_event. Keep receiving after admission stops."""

    def __init__(self, path, owner_id, *, observer=None):
        self.path = _path(path)
        self.owner = owner_id
        self.observer = observer

    def __call__(self, event):
        scope = event.get('scope') if isinstance(event, dict) else None
        if not isinstance(scope, dict) or scope.get('owner_id') != self.owner or event.get('source') != 'ui':
            return commands.forbidden()
        actor = dict(owner_id=self.owner, campaign_id=scope.get('campaign_id'))
        with closing(attempts.AttemptStore(self.path, now)) as store:
            receipt = store.on_call_event(actor, event)
        if self.observer is not None and receipt.get('outcome') == 'applied':
            self.observer(event, receipt)
        return receipt


class AutonomousQueue:
    """One synchronous step per tick, at most one transfer. No implicit grant.

    limits maps the exact shared resource_key values from Queue.queue to
    operator-confirmed ceilings. live is the application's LiveRights indexed
    by (owner_id, campaign_id, run_id). Missing rights never mean 'inherit'.
    """

    def __init__(self, db_path, owner_id='local', *, enabled=False, adapters=(), limits=None,
                 live=None, status_session=None, dual=None, finish_one=None, before_step=None, unified_plan=False):
        self.path = _path(db_path)
        if not commands._id(owner_id) or type(enabled) is not bool:
            raise ValueError('owner_id/enabled')
        self.owner = owner_id
        self._stop = Event()
        self._live = live
        self._limits = {} if limits is None else dict(limits)
        if any(not commands._id(k) or not dialog_plan._version(v) for k, v in self._limits.items()):
            raise ValueError('resource limits')
        if live is not None and type(live) is not LiveRights:
            raise TypeError('LiveRights')
        self._adapters = {}
        for adapter in adapters:
            if (type(adapter) is not AriAdapter or not adapter.matches(str(self.path),
                    dict(source='ui', profile_id=adapter.profile_id)) or adapter.profile_id in self._adapters
                    or type(adapter._on_event) is not LineEvents or adapter._on_event.path != self.path
                    or adapter._on_event.owner != owner_id):
                raise ValueError('Требуется отдельный профиль ARI с обработчиком этой очереди')
            self._adapters[adapter.profile_id] = adapter
        self._process_results = enabled
        self._enabled = bool(enabled and self._adapters and self._limits and live is not None)
        if type(unified_plan) is not bool or unified_plan and (dual is not None or not callable(finish_one)):
            raise ValueError('Unified queue requires its own completion worker and no legacy Dual')
        self._unified_plan = unified_plan
        self._dual = dual
        self._finish_one = finish_one
        self._before_step = before_step
        self._status_session = status_session
        self._recovered = {}
        self._restart_pending = {}

    def observe(self):
        """One read transaction. No migrations, timer delivery, recovery or ARI."""
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.create_function('migration_phone', 1, storage._migration_phone, deterministic=True)
            db.execute('BEGIN')
            instant = now()
            result = dict(mode='observe', at=commands.utc(instant), runs=[], candidate=None, receipt=None)
            ordinary = scheduler.select_next(db, instant)
            for run in _runs(db, self.owner):
                snapshot = json.loads(run['body']) if run['body'] else None
                params = json.loads(run['settings'])
                scope = _scope(run)
                paths = []
                ready_plan = False
                if snapshot:
                    policy = _policy(scope, snapshot, unified=self._unified_plan)
                    if self._unified_plan:
                        try:
                            from .schema import validate_schema
                            validate_schema(snapshot['blocks']['schema'])
                        except (KeyError, ValueError):
                            pass
                        else:
                            ready_plan = True
                    elif 'template' in policy:
                        try:
                            checked = dialog_plan.validate_dialog_plan(policy['template'], snapshot,
                                                                       scope=scope, revision=1)
                        except ValueError:
                            pass
                        else:
                            paths = [fact['path'] for fact in checked['facts']]
                            ready_plan = bool(paths)
                jobs = [_inspect(db, run, params, snapshot, job, self._live, instant) for job in _jobs(db, run)]
                for job in jobs:
                    if job['reason'] != 'eligible' or job['rights_error'] or not ready_plan:
                        continue
                    if (job['basis'] in attempts._CALLBACKS or ordinary and ordinary['job_id'] == job['job_id']
                            and all(ordinary[k] == v for k, v in scope.items())):
                        result['candidate'] = dict(scope=scope, job_id=job['job_id'], plan_version=job['plan_version'])
                result['runs'].append(dict(scope=scope, version=run['version'], pauses=scheduler.pauses(db, run),
                    snapshot_id=params.get('snapshot_id'), template_paths=paths, jobs=jobs,
                    resources=resources.balances(db, run['id'])))
            return result

    def stop(self):
        """Fence new transfers at the same barrier as dial; never release an uncertain line."""
        with storage.handoff:
            self._stop.set()

    def step(self):
        """Call in a worker thread (recovery has its own async provider lookups)."""
        if self._stop.is_set():
            return dict(mode='stopped', receipt=None)
        if not self._process_results:
            return self.observe()
        with _pump_lock:
            if self.path in _pumping:
                return dict(mode='busy', receipt=None)
            _pumping.add(self.path)
        try:
            with closing(storage.connect(self.path)) as db:
                if self._stop.is_set():
                    return dict(mode='stopped', receipt=None)
                if self._before_step is not None:
                    self._before_step(db)
                if self._finish_one is not None:
                    self._finish_one(db, self.owner)
                else:
                    _finish_one(db, self.owner, dual=self._dual)
            if not self._enabled or not any(a._controlled() and a._dids for a in self._adapters.values()):
                return self.observe()
            # Later-stage recovery and its dependencies are optional for UI 38.
            try:
                from .autonomous_live import advance
            except ImportError:
                return dict(self.observe(), reason='recovery_unavailable')
            return advance(self)
        finally:
            with _pump_lock:
                _pumping.remove(self.path)

    @asynccontextmanager
    async def lifespan(self, app):
        """Nest inside web.create_app's lifespan; the existing UI timers stay in place."""
        done = asyncio.Event()

        async def monitor():
            while not done.is_set() and not self._stop.is_set():
                try:
                    app.state.autonomous = await asyncio.to_thread(self.step)
                except Exception as exc:
                    self.stop()
                    app.state.autonomous = dict(mode='stopped', reason=type(exc).__name__, receipt=None)
                    logging.getLogger(__name__).error('Выдача остановлена: %s', type(exc).__name__)
                    return
                try:
                    await asyncio.wait_for(done.wait(), 1)
                except TimeoutError:
                    pass

        task = asyncio.create_task(monitor())
        try:
            yield self
        finally:
            done.set()
            await asyncio.to_thread(self.stop)
            await task
