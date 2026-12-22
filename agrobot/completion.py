"""Завершение поколения резерва. Все решения принимаются под записью SQLite.

События линии проходят через AttemptStore, включая события адаптера без явного K.
Остальные события обязаны предъявить K. Проверка зависания не является возвратом.
"""

import json
import re
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from . import resources
from .attempts import AttemptStore, _ENDED, _attempt_disputed, _authorized
from .commands import _id, forbidden, utc
from .delivery import validate_time
from .operations import OperationStore
from .question_session import QuestionSession
from .reconciliation_deadlines import asr_deadline, reservation_deadline
from .refusals import RefusalStore
from .scheduler import _owner_time, run_policy
from .storage import begin_write, handoff


_KEY = ('job_id', 'reservation_id', 'admission_version', 'claim_version')
_ADDRESS = ('session_id', 'turn_id', 'playback_epoch')
_SESSION = ('attempt_id', 'session_id', 'line_id')
_MATERIALS = ('recording_ref', 'transcript_ref', 'delivery_ref')
_VERIFIED = ('received', 'no_speech', 'not_connected')
_MS = timedelta(milliseconds=1)


def _now():
    return datetime.now(UTC)


def _time(stamp):
    return datetime.fromisoformat(stamp)


def _scope(row):
    return {k: row[k] for k in ('owner_id', 'campaign_id', 'run_id')}


def _key(row):
    return dict(scope=_scope(row), **{k: row[k] for k in _KEY})


def _binding(row):
    return dict(_scope(row), contact_id=row['contact_id'], reservation_version=row['admission_version'],
                attempt_id=row['attempt_id'], line_id=row['line_id'], call_id=row['call_id'],
                session_id=row['media_session_id'] or row['call_id'], dispatch_id=row['dispatch_id'],
                plan_version=row['snapshot'].get('plan_version'), snapshot_id=row['snapshot'].get('snapshot_id'))


def _settings(db, run):
    _, fallback = run_policy(json.loads(run['settings']))
    return validate_time(_owner_time(db, run['owner_id'], fallback)['values'])


def _number(value, minimum=0):
    return type(value) is int and minimum <= value < 2**63


def _valid_key(actor, key):
    return (isinstance(key, dict) and _authorized(actor, key.get('scope'))
            and all(_id(key.get(k)) for k in ('job_id', 'reservation_id'))
            and all(_number(key.get(k), 1) for k in ('admission_version', 'claim_version'))
            and _consistent(key, dict(key['scope'], reservation_version=key['admission_version'])))


def _consistent(data, expected):
    # True и 1.0 не являются версией 1. Отсутствие необязательного поля допустимо.
    return all(k not in data or (type(data[k]) is type(v) and data[k] == v) for k, v in expected.items())


_GENERATION = '''SELECT p.*,s.job_id,s.claim_version,s.reserved_at,s.released_at,s.snapshot,
        r.owner_id,r.campaign_id,r.run_id,j.contact_id,j.state AS job_state,j.reservation_id AS current_id,
        c.recipient_id,n.holder,n.claim_version AS current_claim,n.phone_e164,
        a.attempt_id,a.line_id,a.dispatch_result,a.status,a.started_at,a.ended_at,
        t.call_id,t.answered_at,e.event_id AS dispatch_id,e.request AS dispatch_request,
        e.attempt_id AS dispatch_attempt
    FROM reservations s JOIN reservation_progress p USING(run,reservation_id,admission_version)
    JOIN attempt_runs r ON r.id=s.run JOIN attempt_jobs j USING(run,job_id)
    JOIN campaign_contacts c ON c.contact_id=j.contact_id AND c.campaign_id=r.campaign_id
    JOIN recipients n ON n.recipient_id=c.recipient_id AND n.owner_id=r.owner_id
    LEFT JOIN attempts a ON a.run=s.run AND a.job_id=s.job_id AND a.attempt_id=j.attempt_id
        AND a.contact_id=j.contact_id AND a.status<>'cancelled' AND a.dispatched_at>=s.reserved_at
        AND (s.released_at IS NULL OR a.dispatched_at<=s.released_at)
    LEFT JOIN attempt_calls t ON t.attempt_id=a.attempt_id AND t.run=s.run AND t.contact_id=j.contact_id
    LEFT JOIN attempt_events e ON e.run=s.run AND e.line_id IS a.line_id AND a.attempt_id IS NOT NULL
        AND e.kind='dispatch' AND e.outcome='applied' AND json_extract(e.request,'$.payload.job_id')=s.job_id
    WHERE s.run=:run AND s.job_id=:job_id'''


def _load(db, run, key, *, current=False):
    query = _GENERATION
    if current:
        query += ' AND s.released_at IS NULL'
    else:
        query += ''' AND s.reservation_id=:reservation_id AND s.admission_version=:admission_version
                     AND s.claim_version IS :claim_version'''
    rows = db.execute(query, dict(key, run=run['id'])).fetchall()
    if len(rows) != 1:
        return None
    row = dict(rows[0])
    row['snapshot'] = json.loads(row['snapshot'])
    for name in ('input_closed', 'final', 'packet'):
        if row[name]:
            row[name] = json.loads(row[name])
    return row


def _current(row):
    if (row['released_at'] or row['current_id'] != row['reservation_id']
            or row['claim_version'] is not None and not row['claim_returned_at'] and
            (row['holder'] != row['contact_id'] or row['current_claim'] != row['claim_version'])):
        return False
    if not row['attempt_id']:
        return row['job_state'] in ('reserved', 'admitted')
    if not row['dispatch_id']:
        return False
    request = json.loads(row['dispatch_request'])
    data = request.get('payload')
    snapshot = row['snapshot']
    if (request.get('scope') != _scope(row) or not isinstance(data, dict)
            or data.get('job_id') != row['job_id'] or not isinstance(snapshot, dict)):
        return False
    if row['dispatch_attempt'] is None:
        # Старый локальный путь: уникальная линия вместо выданной шлюзом квитанции.
        return 'snapshot_id' not in snapshot and _consistent(data, _key(row))
    expected = {k: row[k] for k in _KEY}
    expected.update(plan_version=snapshot.get('plan_version'), snapshot_id=snapshot.get('snapshot_id'))
    return (row['dispatch_attempt'] == row['attempt_id'] and row['contact_id'] == snapshot.get('contact_id')
            and _id(expected['snapshot_id']) and _number(expected['plan_version'])
            and expected.keys() <= data.keys() and _consistent(data, expected))


def current_dispatch(db, event_id, attempt_id):
    """Revalidate the dispatch after I/O; attempt_id alone can be reused."""
    attempt = db.execute('SELECT run,job_id FROM attempts WHERE attempt_id=?', (attempt_id,)).fetchone()
    if not attempt:
        return None
    row = _load(db, {'id': attempt['run']}, attempt, current=True)
    if (row and _current(row) and row['dispatch_id'] == event_id
            and row['attempt_id'] == attempt_id and not row['ended_at']):
        return row


def line_generation(db, run, attempt, event):
    """Восстановить K по передаче, а не только по переиспользуемому attempt_id."""
    row = _load(db, run, attempt, current=True)
    if not row or not _current(row) or row['dispatch_id'] != attempt['event_id']:
        return None
    expected = dict(_key(row), **_scope(row), contact_id=row['contact_id'], call_id=row['call_id'],
                    plan_version=row['snapshot'].get('plan_version'), snapshot_id=row['snapshot'].get('snapshot_id'),
                    reservation_version=row['admission_version'], to=row['phone_e164'])
    params = json.loads(run['settings'])
    if 'did' in params:
        expected['callerId'] = params['did']
    if _consistent(event, expected):
        return row


def _save(db, row):
    values = row.copy()
    for name in ('input_closed', 'final', 'packet'):
        if values[name] is not None:
            values[name] = json.dumps(values[name], allow_nan=False)
    db.execute('''UPDATE reservation_progress SET last_activity_at=:last_activity_at,
        check_id=:check_id,check_reason=:check_reason,voice_drained_at=:voice_drained_at,
        claim_returned_at=:claim_returned_at,input_closed=:input_closed,partial_revision=:partial_revision,
        final=:final,asr=:asr,asr_due_at=:asr_due_at,packet=:packet,queued_at=:queued_at,
        background=:background,decision_id=:decision_id,resolved=:resolved
        WHERE run=:run AND reservation_id=:reservation_id AND admission_version=:admission_version''', values)


def _activity(row, received):
    if not row['last_activity_at'] or received > row['last_activity_at']:
        row.update(last_activity_at=received, check_id=None, check_reason=None)


def _check_time(row, settings, now):
    # Относительная шкала сохраняет микросекунды отметки основания.
    start = _time(row['last_activity_at'] or row['reserved_at'])
    delay, due = reservation_deadline(acquired_ms=0, last_activity_ms=None,
                                      now_ms=(now - start) // _MS, timeout_s=settings['stale_seconds'])
    return utc(start + delay * _MS), due


def _check_asr(row, settings, now):
    if row['packet'] or not row['ended_at']:
        return
    if row['status'] in _ENDED:
        row['asr'] = 'not_connected'
        return
    if not row['call_id']:
        return  # Даже истёкший таймер не доказывает исход на линии.
    end = _time(row['ended_at'])
    received = None
    if row['final']:
        # Округление вверх: даже +1 мкс за границей уже не вовремя.
        received = -((end - _time(row['final']['received_at'])) // _MS)
    delay, result = asr_deadline(ended_ms=0, now_ms=(now - end) // _MS,
                                 final_received_ms=received, timeout_s=settings['asr_final_seconds'])
    row['asr_due_at'] = utc(end + delay * _MS)
    closed = row['input_closed']
    if row['asr'] == 'review' or closed and closed['state'] in ('input_loss', 'no_input', 'conflict'):
        result = 'review'
    elif closed and closed['state'] == 'no_speech':
        result = 'no_speech'
    row['asr'] = result


def _capture_key(row):
    return 'dialogue:' + json.dumps([row['call_id'], row['media_session_id'] or row['call_id']])


def _fact_version(state, expected):
    if (type(state) is not dict or not all(k in state for k in ('campaign_id', 'contact_id', *_SESSION))
            or not _consistent(state, expected) or not _number(state.get('version'))
            or type(state.get('facts')) is not dict or type(state.get('card')) is not dict
            or type(state.get('questions')) is not list or type(state.get('lot_bindings', [])) is not list
            or type(state.get('events', {})) is not dict):
        raise ValueError('Неверная привязка или версия фактов')
    # Восстановленная история вправе ссылаться на прежнюю попытку того же контакта.
    contact = {k: expected[k] for k in ('owner_id', 'campaign_id', 'contact_id')}
    for records in (state.get('events', {}).values(), state.get('lot_bindings', ()), state['questions']):
        for item in records:
            if type(item) is not dict or not _consistent(item, contact):
                raise ValueError('Чужая история контакта')
            if item.get('attempt_id') == expected['attempt_id'] and not _consistent(item, expected):
                raise ValueError('Чужое свидетельство сессии')
    return state['version']


def _evidence(row, view, snapshot):
    # У контакта в SQLite числовой ключ, у фактов и очереди вопросов — строковый.
    expected = dict(_key(row), **_binding(row), manager_id=row['snapshot'].get('manager_id'))
    expected['contact_id'] = str(row['contact_id'])
    if (type(view) is not dict or not all(k in view for k in _SESSION)
            or not _consistent(view, expected)):
        raise ValueError('Чужая сессия диалога')
    queue = None
    if snapshot is not None:
        if (snapshot.contact != (row['owner_id'], row['campaign_id'], expected['contact_id'])
                or snapshot.address != tuple(expected[k] for k in _SESSION)):
            raise ValueError('Чужая очередь вопросов')
        queue = asdict(snapshot.state)

    state = view.get('facts_state')
    version = view.get('card_version')
    if state is not None:
        version = _fact_version(state, expected)
        if not _consistent(view, {'card_version': version}):
            raise ValueError('Расхождение версий карточки')
    checks = view.get('dialogue_checks', [])
    if (version is not None and not _number(version)
            or any(view.get(k) is not None and not _id(view[k]) for k in (*_MATERIALS, 'timezone', 'callback_at'))
            or type(view.get('busy_reported', False)) is not bool
            or type(view.get('time_proposals', [])) is not list
            or view.get('time_agreement') is not None and type(view['time_agreement']) is not dict
            or type(checks) is not list or any(type(c) is not dict or not _consistent(c, expected) for c in checks)):
        raise ValueError('Неверные свидетельства диалога')
    # Не переносим разрешения, текущие операции или готовое решение из рабочего view.
    evidence = {k: view[k] for k in (*_MATERIALS, 'timezone', 'busy_reported', 'busy_source',
                'evening_request', 'time_proposals', 'time_agreement', 'callback_at', 'dialogue_checks') if k in view}
    if 'dialogue_capture' in view:
        # The Wiki controller contributes a typed capture to the same accepted
        # legacy packet. It does not create another attempt or background job.
        from integration.contracts import DialogueCapture
        capture = DialogueCapture.model_validate_json(json.dumps(view['dialogue_capture'], allow_nan=False))
        scope = capture.scope
        binding = _binding(row) | dict(manager_id=expected['manager_id'], recipient_id=row['recipient_id'],
                                       contact_id=row['contact_id'], run_id=row['run_id'], job_id=row['job_id'],
                                       reservation_id=row['reservation_id'], claim_version=row['claim_version'])
        for name in ('owner_id', 'campaign_id', 'manager_id', 'snapshot_id', 'contact_id', 'recipient_id',
                     'run_id', 'job_id', 'attempt_id', 'line_id', 'call_id', 'session_id', 'reservation_id',
                     'reservation_version', 'claim_version', 'plan_version'):
            if getattr(scope, name) != binding.get(name):
                raise ValueError('Foreign Wiki capture: ' + name)
        base_version = row['snapshot'].get('card', {}).get('card_version', 0)
        if scope.mode != 'live' or capture.base_card_version != base_version or scope.base_card_version != base_version:
            raise ValueError('Wiki capture version mismatch')
        version = base_version
        evidence['dialogue_capture'] = capture.model_dump(mode='json')
    return dict(evidence, card_version=version, facts_state=state, question_state=queue)


def capture(db, actor, key, *, view, questions):
    """Зафиксировать диалог один раз до input_closed, не закрывая линию и не ставя работу."""
    if not _valid_key(actor, key):
        return forbidden()
    if questions is not None and not isinstance(questions, QuestionSession):
        return dict(outcome='invalid')
    # Не ждать блокировки очереди под блокировкой писателя SQLite.
    snapshot = questions.snapshot() if questions is not None else None
    store = AttemptStore(db, _now)
    with handoff, db:
        begin_write(db)
        run = store._run(key['scope'])
        row = run and _load(db, run, key)
        if (not row or not _current(row) or not row['call_id'] or row['status'] != 'answered'
                or not _consistent(key, _binding(row)) or not _consistent(actor, _binding(row))):
            return forbidden()
        # У привязанного Media именно подтверждение конца может инициировать закрытие входа.
        if (row['input_closed'] or row['packet'] or row['voice_drained_at']
                or row['ended_at'] and not row['media_session_id']):
            return dict(outcome='late')
        name = _capture_key(row)
        prior = store._prior(run, name)
        stamp = prior['occurred_at'] if prior else utc(_now())
        try:
            event = dict(_key(row), **_binding(row), kind='dialogue_captured', occurred_at=stamp,
                         evidence=_evidence(row, view, snapshot))
            request = json.dumps(event, sort_keys=True, allow_nan=False)
        except (ValueError, TypeError, RecursionError, OverflowError):
            return dict(outcome='invalid')
        if prior:
            if prior['request'] != request:
                return dict(outcome='conflict')
            return {k: prior[k] for k in ('outcome', 'version', 'event_id')}
        return store._record(run, event['kind'], 'applied', name, request, stamp, row['attempt_id'], row['line_id'])


def _packet(db, row):
    scope = _scope(row)
    snapshot = row['snapshot']
    closed = row['input_closed'] or {}
    ops = []
    if row['call_id'] and snapshot.get('snapshot_id'):
        ops = OperationStore(db).at_hangup(scope, dict(scope, attempt_id=row['attempt_id']))
        if not isinstance(ops, list):
            raise ValueError('Не подтверждена принадлежность операций вызову')
    # При обратной доставке исхода и отбоя причина всё равно принадлежит первому
    # принятому концу этой линии, а не событию, которое запустило сборку пакета.
    end = db.execute('''SELECT event_id,request FROM attempt_events WHERE run=:run AND attempt_id=:attempt_id
        AND line_id=:line_id AND occurred_at=:ended_at AND kind='on_call_event' AND outcome='applied'
        AND json_extract(request,'$.status')='line_ended' ''', row).fetchone()
    reason = end and json.loads(end['request']).get('end_reason')
    # Финал может прийти уже после конца линии. Тогда в этой транзакции есть
    # свидетельство запрета, но ещё нет квитанции о его применении.
    refusal = db.execute('''SELECT reason,applied FROM (
            SELECT reason,1 AS applied FROM refusals WHERE attempt_id=:attempt_id
            UNION ALL SELECT json_extract(request,'$.reason'),0 FROM refusal_holds
            WHERE run=:run AND recipient_id=:recipient_id AND json_extract(request,'$.attempt_id')=:attempt_id
        ) ORDER BY reason='do_not_call' DESC,applied DESC LIMIT 1''', row).fetchone()
    packet = dict(_key(row), kind='attempt_finished', event_id=uuid4().hex,
                  reservation_version=row['admission_version'], contact_id=row['contact_id'],
                  manager_id=snapshot.get('manager_id'), snapshot_id=snapshot.get('snapshot_id'),
                  plan_version=snapshot.get('plan_version'), attempt_id=row['attempt_id'],
                  line_id=row['line_id'], call_id=row['call_id'], started_at=row['started_at'],
                  ended_at=row['ended_at'], technical_status=row['status'],
                  end_event_id=end and end['event_id'], end_reason=reason if _id(reason) else None,
                  session_id=row['media_session_id'] or closed.get('session_id'),
                  recording_ref=None, transcript_ref=None, delivery_ref=None, operations=ops,
                  tool_refs=[ref for op in ops for ref in op['tool_refs']],
                  card_version=None, facts_state=None, question_state=None, dialogue_checks=[],
                  refusal_status='refused_' + refusal['reason'] if refusal else 'active',
                  ban_applied=bool(refusal and refusal['applied']),
                  busy_reported=False, busy_source=None, evening_request=None, time_proposals=[],
                  time_agreement=None, callback_at=None, timezone=None,
                  last_sequence=closed.get('last_sequence'), input_closed=row['input_closed'],
                  asr=row['asr'], asr_due_at=row['asr_due_at'], partial_revision=row['partial_revision'],
                  final=row['final'] if row['asr'] == 'received' else None)
    if row['call_id']:
        saved = db.execute('''SELECT event_id,request FROM attempt_events WHERE run=:run AND request_key=:name
            AND attempt_id=:attempt_id AND line_id=:line_id AND kind='dialogue_captured' AND outcome='applied' ''',
            dict(row, name=_capture_key(row))).fetchone()
        if saved:
            event = json.loads(saved['request'])
            packet.update(event['evidence'], capture_id=saved['event_id'], session_id=event['session_id'])
    if row['call_id']:
        # A recording may finish later. Capture only existing addresses here.
        # The immutable packet and its list of tool operations survive a late append.
        from .evidence import material_refs
        refs = material_refs(db, scope, row['attempt_id'])
        for key in _MATERIALS:
            if refs[key] is not None and packet[key] is None:
                packet[key] = refs[key]
        for ref in refs['tool_refs']:
            if ref not in packet['tool_refs']:
                packet['tool_refs'].append(ref)
    missing = 'unavailable' if row['call_id'] else 'not_connected'
    packet['missing'] = {k: missing for k in ('call_id', *_MATERIALS) if packet[k] is None}
    if packet['end_reason'] is None:
        packet['missing']['end_reason'] = 'unavailable'
    if 'dialogue_capture' in packet:
        from hashlib import sha256
        packet['schema_version'] = 1
        packet['packet_digest'] = 'sha256:' + sha256(json.dumps(
            packet, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()).hexdigest()
    return packet


def _advance(db, row, settings, now, *, line_event=False):
    """Проекция независимых фактов, общая для события, таймера и восстановления."""
    ended = row['ended_at'] is not None
    if row['status'] in _ENDED and not row['voice_drained_at']:
        row['voice_drained_at'] = utc(now)  # Нет голосовой сессии у недозвона.
    drained = row['voice_drained_at'] is not None
    if ended or drained:
        resources.return_places(db, row, ended=ended, drained=drained)
    _check_asr(row, settings, now)
    if row['media_session_id'] and not row['input_closed'] and not row['packet'] and row['asr'] == 'review':
        from .dispatch import input_pending
        # Отложенный отбой сам инициирует сдачу среза. Опрос не должен обогнать
        # её, но после перезапуска без владельца действителен исходный срок.
        if line_event or input_pending(db, row['dispatch_id'], row['asr_due_at']):
            row['asr'] = 'waiting'
    if ended and row['asr'] in (*_VERIFIED, 'review') and not row['packet']:
        from .post_call import _accept
        # Приём, закрытие попытки и _save очереди принадлежат одной транзакции.
        _accept(db, _scope(row), _packet(db, row), utc(now), generation=row)
    if (ended and not row['claim_returned_at'] and row['resolved'] and row['asr'] in _VERIFIED
            and now >= _time(row['ended_at']) + timedelta(minutes=settings['pause_minutes'])
            and not _attempt_disputed(db, row['attempt_id'])
            and not db.execute('SELECT 1 FROM refusal_holds WHERE recipient_id=?', (row['recipient_id'],)).fetchone()):
        resources.return_claim(db, row, utc(now))
    if ended and drained and row['claim_returned_at']:
        resources.finish_reservation(db, row, utc(now))
        row['released_at'] = utc(now)
    _save(db, row)


def line_applied(db, run, generation, received):
    row = _load(db, run, generation)
    _activity(row, received)
    _advance(db, row, _settings(db, run), _time(received), line_event=True)


def _hold(row):
    if row['released_at']:
        return None
    if row['asr'] == 'review':
        return 'asr_review'
    if row['check_reason']:
        return row['check_reason']
    if not row['ended_at']:
        if row['stop_status'] == 'unknown':
            return 'hangup_unknown'
        if row['dispatch_result'] == 'unknown' and not row['started_at']:
            return 'dispatch_unknown'
        return 'line_pending'
    if not row['asr']:
        return 'outcome_missing'
    if row['asr'] == 'waiting':
        return 'asr_waiting'
    if not row['resolved']:
        return 'result_review' if row['decision_id'] else 'result_pending'
    return 'voice_pending' if row['claim_returned_at'] else 'pause'


def state(db, actor, key):
    if not _valid_key(actor, key):
        return forbidden()
    with db:
        db.execute('BEGIN')
        run = AttemptStore(db, _now)._run(key['scope'])
        row = run and _load(db, run, key)
        if not row:
            return forbidden()
        settings, now = _settings(db, run), _now()
        check_at, _ = _check_time(row, settings, now)
        result = {k: row[k] for k in ('last_activity_at', 'check_id', 'asr_due_at', 'asr', 'packet', 'stop_status',
                                       'background', 'decision_id', 'claim_returned_at', 'final', 'input_closed')}
        reason = _hold(row)
        if not row['released_at'] and _attempt_disputed(db, row['attempt_id']):
            reason = 'line_disputed'
        return dict(result, line_ended=bool(row['ended_at']), voice_drained=bool(row['voice_drained_at']),
                    check_at=check_at, hold_reason=reason)


def _input(row, event, received):
    kind = event['kind']
    no_turn = kind == 'input_closed' and event.get('state') in ('no_input', 'input_loss')
    if (event.get('session_id') != (row['media_session_id'] or row['call_id'])
            or not (_id(event.get('turn_id')) or no_turn and 'turn_id' in event and event['turn_id'] is None)
            or not _number(event.get('playback_epoch'))):
        return 'invalid'
    address = {k: event[k] for k in _ADDRESS}
    closed = row['input_closed']
    if kind == 'input_closed':
        if (event.get('state') not in ('speech', 'no_speech', 'no_input', 'input_loss', 'conflict')
                or not _number(event.get('last_sequence'), -1 if event['state'] in ('no_input', 'input_loss') else 0)):
            return 'invalid'
        frame = dict(address, state=event['state'], last_sequence=event['last_sequence'])
        if closed:
            if frame == closed:
                return 'duplicate'
            row['asr'] = 'review'
            return 'conflict'
        row['input_closed'] = frame
        return 'applied'
    if not closed or closed['state'] != 'speech' or not _consistent(closed, address):
        return 'stale'
    revision = event.get('revision')
    if not _number(revision) or not _id(event.get('text')):
        return 'invalid'
    if row['partial_revision'] is not None and revision < row['partial_revision']:
        return 'stale'
    if kind == 'partial':
        if row['final'] or row['packet']:
            return 'late'
        if revision == row['partial_revision']:
            return 'duplicate'
        row['partial_revision'] = revision
        return 'applied'
    if row['final']:
        if row['final']['text'] == event['text']:
            return 'duplicate'
        row['asr'] = 'review'
        return 'conflict'
    row['final'] = dict(address, text=event['text'], revision=revision, received_at=received,
                        occurred_at=event['occurred_at'], event_id=event['event_id'])
    return 'applied'


def _stage_ban(db, row):
    # Только прямой запрет последней принятой реплики, не вхождение в цитату,
    # не произвольное поле результата и не предположение по partial.
    final = row['final']
    words = ' '.join(final['text'].casefold().split()).strip(' .!')
    if not re.fullmatch(r'(?:пожалуйста,? )?(?:(?:мне|нам) )?(?:больше )?не (?:звоните|звони|перезванивайте)'
                        r'(?: (?:мне|нам))?(?: больше)?(?:,? пожалуйста)?', words):
        return
    refusal = dict(scope=_scope(row), attempt_id=row['attempt_id'], contact_id=row['contact_id'],
                   event_id='asr:' + uuid4().hex, occurred_at=final['occurred_at'],
                   quote=final['text'], reason='do_not_call', source_turn_id=final['turn_id'],
                   source_revision=final['revision'])
    # Не оставлять окно допуска между сохранением финала и применением отказа.
    db.execute('INSERT INTO refusal_holds VALUES (?,NULL,?,?,?)',
               (row['recipient_id'], row['run'], refusal['event_id'], json.dumps(refusal, sort_keys=True)))


def _pending_bans(db, actor, run):
    rows = db.execute("""SELECT request FROM refusal_holds WHERE run=? AND event_id LIKE 'asr:%' """,
                      (run['id'],)).fetchall()
    store = RefusalStore(db, _now)
    for request, in rows:
        store.apply_refusal(actor, json.loads(request))


def _reconcile(db, run, row, event, received):
    if not row['check_id'] or event.get('check_id') != row['check_id']:
        return 'stale'
    if not _check_time(row, _settings(db, run), _time(received))[1]:
        return 'stale'
    status = event.get('status')
    if status == 'not_sent' and not row['dispatch_id'] and row['job_state'] in ('reserved', 'admitted'):
        # Никакой передачи не было. Отзыв под тем же барьером исключает старый допуск.
        job = db.execute('SELECT * FROM attempt_jobs WHERE run=:run AND job_id=:job_id', row).fetchone()
        if db.execute('''SELECT 1 FROM attempt_events WHERE run=:run AND kind='dispatch' AND outcome='applied'
                AND json_extract(request,'$.payload.job_id')=:job_id
                AND json_extract(request,'$.payload.admission_version')=:admission_version''', row).fetchone():
            return 'blocked'
        result = resources.release(db, run, job, row['reservation_id'], row['claim_version'], received)
        if result == 'applied':
            row.update(released_at=received, claim_returned_at=received, check_id=None, check_reason=None)
            _save(db, row)
        return result
    if status == 'active' and row['started_at'] and not row['ended_at']:
        _activity(row, received)
        return 'applied'
    if status == 'unknown':
        if row['check_reason'] == 'line_unknown':
            return 'duplicate'
        row['check_reason'] = 'line_unknown'
        return 'applied'
    # Окончание принимается только обычным проверенным фактом линии. Флаг
    # proven не доказывает неотправку после commit намерения.
    return 'blocked'


def _change(db, run, row, event, received):
    kind = event['kind']
    if kind == 'result_applied' and row['decision_id']:
        if (row['decision_id'] == event.get('decision_id') and event.get('resolved') is bool(row['resolved'])
                and _consistent(event, dict(packet_id=row['packet']['event_id']))):
            return 'duplicate'
        return 'conflict'
    if not _current(row):
        return 'stale'
    if kind == 'heartbeat':
        if row['ended_at'] and row['voice_drained_at']:
            return 'stale'
        _activity(row, received)
        return 'applied'
    if kind == 'reconciliation':
        return _reconcile(db, run, row, event, received)
    if not row['attempt_id'] or not row['started_at']:
        return 'blocked'
    if kind == 'result_applied':
        if not _id(event.get('decision_id')) or type(event.get('resolved')) is not bool:
            return 'invalid'
        if (row['background'] != 'running' or not row['packet'] or utc(event['occurred_at']) < row['queued_at']
                or not _consistent(event, dict(packet_id=row['packet']['event_id']))):
            return 'blocked'
        row.update(decision_id=event['decision_id'], resolved=event['resolved'], background='done')
        db.execute("UPDATE attempt_jobs SET state='finished' WHERE attempt_id=? AND state='connected'",
                   (row['attempt_id'],))
        db.execute('''DELETE FROM active_plans WHERE contact_id=:contact_id AND run_id=:run_id
                      AND job_id=:job_id AND plan_version=:plan_version''',
                   dict(row, plan_version=row['snapshot']['plan_version']))
        return 'applied'
    if not row['call_id'] or utc(event['occurred_at']) < row['answered_at']:
        return 'blocked'
    if kind == 'voice_drained':
        if row['voice_drained_at']:
            return 'duplicate'
        row['voice_drained_at'] = received
        return 'applied'
    if kind in ('input_closed', 'partial', 'final'):
        outcome = _input(row, event, received)
        if kind == 'final' and outcome == 'applied':
            _stage_ban(db, row)
        return outcome
    return 'invalid'


def _apply(db, actor, event, received, *, accepted_final=None):
    if not _valid_key(actor, event):
        return forbidden()
    try:
        request = json.dumps(event, sort_keys=True, allow_nan=False)
        request.encode('utf-8')
        event = json.loads(request)
        for value in (*event.values(), *event['scope'].values()):
            if isinstance(value, str):
                value.encode('utf-8')
    except (TypeError, ValueError, RecursionError, OverflowError):
        return forbidden()
    store = AttemptStore(db, _now)
    kind = event.get('kind')
    if kind == 'line':
        return store.on_call_event(actor, event)
    if not _id(kind) or not _id(event.get('event_id')):
        return forbidden()
    try:
        occurred = utc(event.get('occurred_at'))
    except (ValueError, OverflowError):
        return forbidden()
    with handoff, db:
        begin_write(db)
        run = store._run(event['scope'])
        if not run:
            return forbidden()
        key = 'completion:' + event['event_id']
        prior = store._prior(run, key)
        if prior:
            if prior['request'] != request:
                return dict(outcome='conflict', event_id=None, version=run['version'])
            receipt = {k: prior[k] for k in ('outcome', 'version', 'event_id')}
        else:
            row = _load(db, run, event)
            if not row or not row['reserved_at'] <= occurred <= received:
                return forbidden()
            expected = _binding(row)
            if row['media_session_id'] and kind == 'voice_drained' and 'session_id' not in event:
                return forbidden()
            if (not _consistent(event, expected) or any(row[k] and k not in event
                    for k in ('attempt_id', 'line_id', 'call_id'))):
                return forbidden()
            outcome = _change(db, run, row, event, received)
            receipt = store._record(run, kind, outcome, key, request, received, row['attempt_id'], row['line_id'])
            if kind == 'input_closed' and outcome == 'applied' and accepted_final is not None:
                # Only the bound recognizer supplies this timestamp, never a request field.
                # Commit the accepted address and its final before evaluating the timer.
                final = dict(event, **accepted_final, kind='final', event_id=uuid4().hex)
                final.pop('state')
                final.pop('last_sequence')
                stamp = final['occurred_at']
                if stamp > received or _change(db, run, row, final, stamp) != 'applied':
                    raise ValueError('Invalid accepted final')
                store._record(store._run(event['scope']), 'final', 'applied', 'completion:' + final['event_id'],
                              json.dumps(final, sort_keys=True), stamp, row['attempt_id'], row['line_id'])
            if (outcome == 'applied' or outcome == 'conflict' and kind in ('input_closed', 'final')) and _current(row):
                if kind in ('input_closed', 'final', 'voice_drained') and outcome == 'applied':
                    _activity(row, received)
                _advance(db, row, _settings(db, run), _time(received))
    if receipt['outcome'] == 'applied' and (kind == 'final' or accepted_final is not None):
        _pending_bans(db, actor, run)
    return receipt


def apply(db, actor, event):
    return _apply(db, actor, event, utc(_now()))


def _check(store, row, now):
    event = dict(_key(row), kind='reservation_check', occurred_at=now, job_state=row['job_state'],
                 dispatch_id=row['dispatch_id'], dispatch_result=row['dispatch_result'],
                 attempt_id=row['attempt_id'], line_id=row['line_id'], status=row['status'],
                 last_activity_at=row['last_activity_at'])
    run = store._run(event['scope'])
    receipt = store._record(run, event['kind'], 'applied', None, json.dumps(event), now,
                            row['attempt_id'], row['line_id'])
    row.update(check_id=receipt['event_id'], check_reason='reservation_check')
    return receipt


def poll(db, actor, scope):
    if not _authorized(actor, scope):
        return []
    store = AttemptStore(db, _now)
    checks = []
    pending = []
    with handoff, db:
        begin_write(db)
        run = store._run(scope)
        if not run:
            return []
        settings, now = _settings(db, run), _now()
        keys = db.execute('SELECT * FROM reservations WHERE run=? AND released_at IS NULL',
                          (run['id'],)).fetchall()
        for key in keys:
            row = _load(db, run, key)
            if not row or not _current(row):
                continue
            if row['ended_at']:
                _advance(db, row, settings, now)
            if row['ended_at'] and row['voice_drained_at']:
                continue
            due = _check_time(row, settings, now)[1]
            if not due and row['check_id']:
                row.update(check_id=None, check_reason=None)
                _save(db, row)
            if due and not row['check_id']:
                checks.append(_check(store, row, utc(now)))
                _save(db, row)
                if row['dispatch_id'] and not row['ended_at']:
                    pending.append((row['dispatch_id'], row['attempt_id'], row['check_id']))
    _pending_bans(db, actor, run)
    if pending:
        from .dispatch import check_reservation
        for check in pending:
            check_reservation(db, actor, *check)
    return checks


def take(db, actor, scope):
    """Одна фоновая работа на БД. Занятость не участвует в ресурсах речи."""
    if not _authorized(actor, scope):
        return None
    with db:
        begin_write(db)
        run = AttemptStore(db, _now)._run(scope)
        if not run:
            return None
        row = db.execute('''UPDATE reservation_progress SET background='running'
            WHERE rowid=(SELECT rowid FROM reservation_progress WHERE run=? AND background='queued'
                          ORDER BY queued_at,rowid LIMIT 1)
              AND NOT EXISTS (SELECT 1 FROM reservation_progress WHERE background='running')
            RETURNING packet''', (run['id'],)).fetchone()
        return json.loads(row[0]) if row else None
