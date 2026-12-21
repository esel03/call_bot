"""Последняя обратимая точка. Вход только из готового к передаче адаптера."""

import asyncio
import json
from concurrent.futures import CancelledError, Future
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from uuid import uuid4

from .attempts import AttemptStore, _admit, _authorized, mark_dispatched
from .commands import _contact, _id, utc
from .dialog_plan import _current, _version
from .imports import imported_fields, initial_fields
from .schema import validate_card
from .phones import normalize_phone
from .publication import check_publication
from .scheduler import _owner_time, _saved_policy, dispatch_ready, tick
from .storage import begin_write, connect, handoff
from .telephony import AriAdapter


# Маршрут обратного сигнала в одном процессе. Источник состояния — только БД.
_adapters = {}
_voices = {}
_servicing = set()
_DIAL_REPLY_SECONDS = 2
_DID_ERROR = 'Выберите доступный номер'


class LiveRights:
    """Локальный источник live(scope): отзыв и передача используют один барьер."""

    def __init__(self):
        self._states = {}

    def replace(self, scope, version, rights):
        key = tuple(sorted(scope.items()))
        with handoff:
            if not _version(version) or version <= self._states.get(key, (0,))[0]:
                return False
            self._states[key] = version, deepcopy(rights)
            return True

    def __call__(self, scope):
        with handoff:
            return deepcopy(self._states[tuple(sorted(scope.items()))][1])


def _database(db):
    return db.execute('PRAGMA database_list').fetchone()[2] or id(db)


def register_voice(db, event_id, pipeline):
    with handoff:
        key = _database(db), event_id
        if key in _voices:
            raise ValueError('У линии уже есть владелец звука')
        _voices[key] = asyncio.get_running_loop(), pipeline


def unregister_voice(db, event_id, pipeline):
    with handoff:
        key = _database(db), event_id
        if key in _voices and _voices[key][1] is pipeline:
            del _voices[key]


def input_pending(db, event_id, due_at):
    """Только живой владелец этой передачи может ещё сдавать принятый вход."""
    with handoff:
        voice = _voices.get((_database(db), event_id))
        return bool(voice and voice[0].is_running() and voice[1].completion.input_pending(due_at))


def retire_line(db, event_id):
    with handoff:
        _adapters.pop((_database(db), event_id), None)
        close_voice(db, event_id)


def close_voice(db, event_id):
    with handoff:
        _stop_voice((_database(db), event_id))


def disconnect_voice(adapter):
    with handoff:
        for key in tuple(_voices):
            if _adapters.get(key, (None,))[0] is adapter:
                _stop_voice(key)


def _stop_voice(key):
    voice = _voices.get(key)
    if voice:
        loop, pipeline = voice
        if loop.is_closed():
            pipeline.revoked.set()
            del _voices[key]
        elif not pipeline.revoked.is_set():
            pipeline.revoked.set()
            loop.call_soon_threadsafe(pipeline.stop)


def check_reservation(db, actor, event_id, aid, check_id):
    """Проверка N-19. Ответ GET не подменяет факт старта или конца линии."""
    from . import completion

    with handoff:
        key = _database(db), event_id
        adapter = _adapters.get(key, (None,))[0]
        if not isinstance(adapter, AriAdapter):
            return
        row = completion.current_dispatch(db, event_id, aid)
        if not row or row['check_id'] != check_id:
            return
    try:
        result = adapter.reconcile(aid)
    except OSError:
        result = None
    status = 'unknown'
    if (isinstance(result, dict) and result.get('attempt_id') == aid and result.get('line_id') == row['line_id']
            and result.get('status') in ('answered', 'ringing') and row['started_at'] and not result.get('ended_at')):
        status = 'active'
    event = dict(completion._key(row), kind='reconciliation', check_id=check_id, event_id=uuid4().hex,
                 occurred_at=utc(completion._now()), attempt_id=aid, line_id=row['line_id'],
                 call_id=row['call_id'], status=status)
    with handoff:
        if _adapters.get(key, (None,))[0] is adapter:
            completion.apply(db, actor, event)


def service_line(db, aid, *, event_id=None):
    with handoff:
        if event_id is None:
            event = db.execute('''SELECT event_id FROM attempt_events WHERE attempt_id=?
                AND kind='dispatch' AND outcome='applied' ORDER BY rowid DESC LIMIT 1''', (aid,)).fetchone()
            if not event:
                return
            event_id = event[0]
        key = _database(db), event_id
    _service_action(db, aid, key, 'stop')
    _service_action(db, aid, key, 'reconcile')


def _active_line(db, aid, key):
    return db.execute('''SELECT d.*,a.line_id,a.dispatch_result,a.started_at,
                r.banned,c.non_target FROM dispatch_receipts d JOIN attempt_events e USING(event_id)
                JOIN attempts a USING(attempt_id) JOIN campaign_contacts c USING(contact_id)
                JOIN recipients r USING(recipient_id)
                WHERE e.event_id=? AND a.attempt_id=? AND a.ended_at IS NULL AND a.status<>'cancelled'
                AND NOT EXISTS (SELECT 1 FROM attempt_events p WHERE p.attempt_id=a.attempt_id
                    AND p.kind='dispatch' AND p.outcome='applied' AND p.rowid>e.rowid)''', (key[1], aid)).fetchone()


def _service_action(db, aid, key, action):
    token = key, action
    attempted = 0
    while True:
        with handoff:
            adapter, checked = _adapters.get(key, (None, 0))
            if adapter is None or token in _servicing:
                return
            row = _active_line(db, aid, key)
            if not row:
                return
            stop = row['stop_requested'] or row['banned'] or row['non_target']
            if action == 'stop':
                if not stop or not row['line_id'] or row['stopped']:
                    return
            else:
                unknown = row['dispatch_result'] == 'unknown' and not row['started_at']
                level = 2 if stop else 1 if unknown else 0
                if level <= max(attempted, checked, row['reconciled']):
                    return
                attempted = level
            _servicing.add(token)
        try:
            if action == 'stop':
                adapter.stop(row['line_id'])
            else:
                result = adapter.reconcile(aid)
                if isinstance(result, dict) and result.get('status', result.get('result')) == 'unknown':
                    # Подавить повтор команды только на этом подключении. Новый
                    # адаптер после восстановления должен заново проверить линию.
                    with handoff:
                        if _adapters.get(key, (None,))[0] is adapter:
                            _adapters[key] = adapter, level
                    continue
        except OSError:
            pass  # Неизвестный исход не подтверждаем и не повторяем в этом проходе.
        else:
            with handoff, db:
                begin_write(db)
                if _adapters.get(key, (None,))[0] is not adapter or not _active_line(db, aid, key):
                    return
                if action == 'stop':
                    db.execute('UPDATE dispatch_receipts SET stopped=1 WHERE event_id=?', (key[1],))
                else:
                    db.execute('UPDATE dispatch_receipts SET reconciled=max(reconciled,?) WHERE event_id=?',
                               (level, key[1]))
        finally:
            with handoff:
                _servicing.remove(token)
        # Пока шла сверка неизвестного исхода, мог появиться запрет.
        if action == 'stop' or attempted == 2:
            return


def service_ban(db, cid, *, local=False):
    rows = db.execute('''SELECT a.attempt_id FROM attempts a JOIN campaign_contacts c USING(contact_id)
        WHERE c.recipient_id=(SELECT recipient_id FROM campaign_contacts WHERE contact_id=?)
        AND (NOT ? OR a.contact_id=?) AND a.dispatched_at IS NOT NULL AND a.ended_at IS NULL
        AND a.status<>'cancelled' ''', (cid, local, cid)).fetchall()
    for aid, in rows:
        service_line(db, aid)


def _denied(reason, version=None):
    return dict(outcome=reason, reason=reason, version=version, event_id=None, attempt_id=None)


def _publication(db, scope, snapshot, params, contact, live, did_error, *, reserved=None):
    if type(live) is not LiveRights:
        return 'rights'
    view = snapshot.copy()
    view.pop('snapshot_id')
    kb_versions = view.pop('kb_versions', None)
    if (view['campaign_id'] != scope['campaign_id'] or view['manager_id'] != params.get('manager_id')
            or view['did'] != params.get('did')):
        return 'binding'
    schema = view['blocks']['schema']
    supplied = imported_fields(db, scope['owner_id'], scope['campaign_id'], contact['contact_id'], schema)
    pinned = (reserved or {}).get('card', {}).get('fields', {})
    # A later import cannot silently change the input of an existing reservation.
    for spec in schema['fields']:
        key = spec['key']
        if spec.get('required_before_call') and key not in ('enterprise', 'timezone', 'phone', 'phone_e164'):
            if (not isinstance(pinned, dict) or key not in supplied or type(pinned.get(key)) is not type(supplied[key])
                    or pinned.get(key) != supplied[key]):
                return 'required_field'
    try:
        if not validate_card(schema, initial_fields(schema, contact, supplied))['can_call']:
            return 'required_field'
    except ValueError:
        return 'required_field'
    try:
        for number in (contact['phone_e164'], view['did']):
            if number != normalize_phone(number):
                return 'invalid_phone'
        rights = live(scope.copy())
        if 'allowed_targets' in rights and contact['phone_e164'] not in rights['allowed_targets']:
            return 'target_not_permitted'
    except (ValueError, KeyError, OSError):
        return 'unconfirmed'
    return check_publication(db, scope['owner_id'], view, kb_versions, rights, did_error=did_error)


def _compatible_delivery(published, delivery, params):
    if published.get('weight', 1) != delivery.get('weight', 1):
        return False
    # Краткая публикация не задаёт расписания; полная допускает только сужение.
    if 'line_id' not in published:
        return True
    return (published['line_id'] == params['profile_id'] == delivery.get('line_id', params['profile_id'])
            and delivery.get('did', params['did']) == params['did']
            and delivery['timezone'] == published['timezone']
            and set(delivery['days']) <= set(published['days'])
            and delivery['window_start'] >= published['window_start']
            and delivery['window_end'] <= published['window_end']
            and delivery['evening_start'] >= published['evening_start']
            and params['attempt_limit'] <= published['attempt_limit']
            and all(params[k] >= published[k] for k in ('busy_minutes', 'no_answer_minutes')))


class DispatchStore(AttemptStore):
    def __init__(self, path, clock, adapter, live, *, dual=None):
        super().__init__(path, clock)
        self._adapter = adapter
        self._live = live
        self._dual = dual
        self._path = path
        # После рестарта не ждать повтора команды или запрета.
        with handoff:
            self._database = _database(self._db)
            pending = self._db.execute('''SELECT e.event_id,a.attempt_id,r.settings,b.app,b.trunk FROM attempts a
                JOIN attempt_runs r ON r.id=a.run
                JOIN attempt_events e USING(attempt_id) JOIN dispatch_receipts d USING(event_id)
                LEFT JOIN ari_bindings b ON b.event_id=e.event_id AND b.channel_id=a.line_id
                WHERE a.ended_at IS NULL AND a.status<>'cancelled' AND e.outcome='applied'
                AND e.rowid=(SELECT max(p.rowid) FROM attempt_events p WHERE p.attempt_id=a.attempt_id
                             AND p.kind='dispatch' AND p.outcome='applied')''').fetchall()
            restored = []
            for eid, aid, settings, app, trunk in pending:
                key = self._database, eid
                if isinstance(adapter, AriAdapter):
                    if not adapter.matches(self._database, json.loads(settings)) or adapter.route != (app, trunk):
                        continue
                    if _adapters.get(key, (None,))[0] is not adapter:
                        _adapters[key] = adapter, 0
                elif app:
                    continue
                else:
                    _adapters.setdefault(key, (adapter, 0))
                restored.append((eid, aid))
        for eid, aid in restored:
            service_line(self._db, aid, event_id=eid)
            if isinstance(adapter, AriAdapter):
                from .completion import current_dispatch
                row = current_dispatch(self._db, eid, aid)
                if row and row['check_id']:
                    check_reservation(self._db, row, eid, aid, row['check_id'])
                adapter.watch(aid)

    def dispatch(self, actor, command):
        scope = command.get('scope') if isinstance(command, dict) else None
        if not _authorized(actor, scope):
            return _denied('forbidden')
        data = command.get('payload')
        names = ('job_id', 'reservation_id', 'snapshot_id')
        versions = ('claim_version', 'admission_version', 'plan_version', 'revision')
        if (command.get('kind') != 'dispatch' or not _id(command.get('command_id'))
                or not _version(command.get('expected_version')) or not isinstance(data, dict)
                or set(data) != set(names + versions) or not all(_id(data[k]) for k in names)
                or not all(_version(data[k]) for k in versions)):
            return _denied('invalid')
        request = json.dumps(command, sort_keys=True, allow_nan=False)
        received = utc(self._clock())
        if isinstance(self._adapter, AriAdapter):
            with self._adapter.outbound() as transfer:
                return self._dispatch(request, received, transfer)
        return self._dispatch(request, received, None)

    def _dispatch(self, request, received, transfer):
        with handoff:
            with self._db as db:
                begin_write(db)
                receipt, target = self._prepare(json.loads(request), request, received, transfer)
            aid = receipt['attempt_id']
            if target:
                _adapters[self._database, receipt['event_id']] = self._adapter, 0
                # dial передаёт сразу. Для отложенного ответа возвращается Future.
                try:
                    if transfer:
                        reply = self._adapter.dial(*target, aid, _transfer=transfer)
                    else:
                        reply = self._adapter.dial(*target, aid)
                except (OSError, CancelledError):
                    reply = None
                if not isinstance(reply, Future):
                    self._ack(db, receipt, reply)
        if target and transfer:
            self._adapter.watch(aid)
        if target and isinstance(reply, Future):
            try:
                error = reply.exception(timeout=_DIAL_REPLY_SECONDS)
            except TimeoutError:
                saved, path = receipt.copy(), self._path
                reply.add_done_callback(lambda future: DispatchStore._late_reply(path, saved, future))
            except CancelledError:
                pass  # Передача уже состоялась, отменено только ожидание.
            else:
                if error is None:
                    self._ack(db, receipt, reply.result(timeout=0))
        if aid:
            service_line(db, aid, event_id=receipt['event_id'])
        return receipt

    def _prepare(self, cmd, request, received, transfer):
        db, scope, data = self._db, cmd['scope'], cmd['payload']
        run = self._run(scope)
        if not run:
            return _denied('forbidden'), None
        key = 'command:' + cmd['command_id']
        prior = self._prior(run, key)
        if prior:
            saved = db.execute('SELECT reason FROM dispatch_receipts WHERE event_id=?', (prior['event_id'],)).fetchone()
            if prior['request'] != request or not saved:
                return _denied('conflict', run['version']), None
            return dict(reason=saved[0], **{k: prior[k] for k in ('event_id','version','attempt_id','outcome')}), None

        def record(outcome, reason, aid=None, target=None):
            row = run if aid else self._run(scope)
            line = transfer.line if transfer and target else None
            result = self._record(row, 'dispatch', outcome, key, request, received, aid, line)
            db.execute('INSERT INTO dispatch_receipts(event_id,reason) VALUES (?,?)', (result['event_id'], reason))
            if line:
                db.execute('INSERT INTO ari_bindings VALUES (?,?,?,?,?,?)',
                           (result['event_id'], line, *target, *self._adapter.route))
            return dict(result, reason=reason, attempt_id=aid), target

        if cmd['expected_version'] != run['version']:
            return record('stale', 'run_version')
        jid, rid = data['job_id'], data['reservation_id']
        claim, admission = data['claim_version'], data['admission_version']
        config = db.execute('SELECT body FROM config_snapshots WHERE owner_id=? AND snapshot_id=?',
                            (scope['owner_id'], data['snapshot_id'])).fetchone()
        if not config:
            return record('stale', 'snapshot')
        snapshot = json.loads(config[0])
        job = _current(db, scope, jid, rid, claim, admission, snapshot)
        params = json.loads(run['settings'])
        if (not job or job['plan_version'] != data['plan_version'] or snapshot.get('snapshot_id') != data['snapshot_id']
                or 'snapshot_id' not in params):
            return record('stale', 'reservation')
        old = db.execute('SELECT * FROM attempts WHERE run=? AND job_id=?', (run['id'], jid)).fetchone()
        if (old and (old['attempt_id'] != job['attempt_id'] or old['status'] != 'cancelled'
                     or old['started_at'] or old['contact_id'] != job['contact_id'])) or (not old and job['attempt_id']):
            return record('blocked', 'attempt')
        plan = db.execute('''SELECT * FROM dialog_plan_checked WHERE run=? AND job_id=? AND admission_version=?
                             ORDER BY revision DESC LIMIT 1''', (run['id'], jid, admission)).fetchone()
        if plan and any(plan[k] != data[k] for k in data):
            return record('stale', 'revision')
        contact = _contact(db, scope, job['contact_id'])

        def verify_line():
            ari = isinstance(self._adapter, AriAdapter)
            denial = _publication(db, scope, snapshot, params, contact, self._live, _DID_ERROR if ari else None,
                                  reserved=json.loads(job['snapshot']))
            if denial or not ari:
                return denial
            if (not transfer or not self._adapter.matches(self._database, params)
                    or not self._adapter.available(snapshot['did'])):
                return _DID_ERROR

        denial = verify_line()
        if not plan or plan['status'] != 'ready' or not plan['plan']:
            denial = 'dialog_plan'
        now = datetime.fromisoformat(utc(self._clock()))
        body, = db.execute('SELECT card FROM attempt_cards WHERE run=? AND contact_id=?',
                           (run['id'], job['contact_id'])).fetchone()
        card = json.loads(body)
        if not denial and plan['purpose'] == 'call_plan':
            from . import dual_plan
            mapping = dual_plan.session_map(json.loads(plan['plan']))
            if not mapping or mapping.get('revision') != plan['revision'] or mapping.get('source') != plan['source']:
                denial = 'dialog_plan'
            else:
                denial = dual_plan.current(db, job, scope, snapshot, now, mapping=mapping, dual=self._dual)
        expected_action = None if job['basis'] == 'initial' else job['basis']
        if (job['contact_id'] not in params['selection'] or run['state'] != 'running'
                or card.get('action') != expected_action
                or job['basis'] == 'retry' and card.get('line') not in ('busy', 'no_answer')):
            denial = 'inactive'
        state = db.execute('SELECT * FROM scheduler_state WHERE run=? AND job_id=?', (run['id'], jid)).fetchone()
        if not state['timing_policy']:
            return record('blocked', 'policy')
        delivery, settings, facts = _saved_policy(state)
        published = snapshot['delivery']
        if not denial and not _compatible_delivery(published, delivery, params):
            denial = 'delivery'
        settings = _owner_time(db, scope['owner_id'], settings)
        bound = json.loads(job['snapshot'])
        if bound['settings_version'] != settings['version']:
            denial = 'settings_version'
        places = {r['resource_key']: r['version'] for r in bound['resources']}
        versions = dict(data, manager=snapshot['manager_version'], config=snapshot['config_version'],
                        kb=snapshot['kb_versions'], reserved_resources=places)
        ceilings = dict(manager=snapshot['profile']['limit'], campaign=published['limit'])
        final = dict(places=places, versions=versions, denial=denial, ceilings=ceilings)
        db.execute('SAVEPOINT intent')
        result = tick(db, scope, jid, delivery, settings, facts, now, final=final)
        if result['decision'] != 'ready':
            return record('blocked', result['reason'])
        aid = _admit(db, job, card)
        mark_dispatched(db, aid, utc(now), result['dispatch_deadline'], transfer.line if transfer else None)
        prepared = record('applied', 'eligible', aid, (contact['phone_e164'], snapshot['did']))
        # Последнее чтение после расчёта и записи. Барьер действует до dial.
        denial = verify_line()
        inputs = result['dispatch_inputs']
        ready, now = dispatch_ready(inputs, final, now, self._clock)
        if denial or not ready:
            db.execute('ROLLBACK TO intent')
            final['denial'] = denial or final['denial']
            result = tick(db, scope, jid, delivery, settings, facts, now, final=final)
            return record('blocked', result['reason'])

        db.commit()
        ready, now = dispatch_ready(inputs, final, now, self._clock)
        if ready:
            if transfer:
                transfer.target = (*prepared[1], aid)
            return prepared

        # Только этот стек под handoff до входа в dial доказывает отсутствие
        # передачи. После рестарта такое намерение остаётся на сверке.
        # Отдельная атомарная компенсация под тем же handoff. Первая
        # операция — запись; при ошибке внешний with db откатит её целиком.
        db.execute('SAVEPOINT cancel_unsent')
        receipt, _ = prepared
        eid = receipt['event_id']
        if transfer:
            db.execute('DELETE FROM ari_bindings WHERE event_id=?', (eid,))
        db.execute("""UPDATE attempts SET status='cancelled',dispatched_at=NULL,line_id=NULL,
                      dispatch_result=NULL,dispatch_deadline=NULL WHERE attempt_id=?""", (aid,))
        db.execute("UPDATE attempt_jobs SET state='reserved' WHERE attempt_id=?", (aid,))
        db.execute('UPDATE attempt_cards SET card=? WHERE run=? AND contact_id=?',
                   (body, run['id'], job['contact_id']))
        final['intent_id'] = result['intent_id']
        refused = tick(db, scope, jid, delivery, settings, facts, now, final=final)
        reason = refused['reason']
        db.execute("""UPDATE attempt_events SET outcome='blocked',attempt_id=NULL,line_id=NULL,applied_at=?
                      WHERE event_id=?""", (utc(now), eid))
        db.execute('UPDATE dispatch_receipts SET reason=? WHERE event_id=?', (reason, eid))
        db.execute('RELEASE cancel_unsent')
        return dict(receipt, outcome='blocked', reason=reason, attempt_id=None), None

    @staticmethod
    def _late_reply(path, receipt, future):
        if future.cancelled() or future.exception(timeout=0) is not None:
            return
        with closing(connect(path)) as db:
            DispatchStore._ack(db, receipt, future.result(timeout=0))
            service_line(db, receipt['attempt_id'], event_id=receipt['event_id'])

    @staticmethod
    def _ack(db, receipt, reply):
        from .completion import _consistent, _key, current_dispatch

        if not isinstance(reply, dict) or not _id(reply.get('line_id')):
            return
        line = reply['line_id']
        result = 'accepted' if reply.get('result') == 'accepted' else 'unknown'
        with handoff, db:
            begin_write(db)
            row = current_dispatch(db, receipt['event_id'], receipt['attempt_id'])
            if not row or not _consistent(reply, dict(_key(row), attempt_id=row['attempt_id'],
                                                     reservation_version=row['admission_version'])):
                return
            if row['line_id'] is not None:
                if line == row['line_id'] and result == 'accepted':
                    db.execute("UPDATE attempts SET dispatch_result='accepted' WHERE attempt_id=? AND line_id=?",
                               (row['attempt_id'], line))
                return
            changed = db.execute('''UPDATE attempt_events AS e SET line_id=? WHERE event_id=? AND line_id IS NULL
                AND NOT EXISTS (SELECT 1 FROM attempt_events WHERE run=e.run AND kind='dispatch'
                                AND outcome='applied' AND line_id=?)''',
                (line, receipt['event_id'], line))
            if changed.rowcount:
                db.execute('UPDATE attempts SET line_id=?,dispatch_result=? WHERE attempt_id=?',
                           (line, result, receipt['attempt_id']))
