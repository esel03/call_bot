"""Очередь: проверка захвата не является выдачей на линию."""

import json
from contextlib import nullcontext
from datetime import datetime
from itertools import groupby
from uuid import uuid4

from .commands import _contact, _id, blocked, utc
from .delivery import _integer, _utc, _version, calculate_timing
from .finish_identity import _same_payload
from .funnel import _CALLBACKS
from .promises import confirmed_revision, prioritize
from .resources import availability, close_places, owns
from .storage import begin_write


def _time(value):
    return datetime.fromisoformat(value) if value else None


def _stamp(value):
    return utc(value) if value is not None else None


def pauses(db, run):
    levels = ['run'] if run['state'] == 'paused' else []
    manager = json.loads(run['settings']).get('manager_id')
    levels.extend(r[0] for r in db.execute('''SELECT level FROM scope_pauses WHERE owner_id=? AND
                  ((level='campaign' AND target=?) OR (level='manager' AND target=?)) ORDER BY level''',
                  (run['owner_id'], run['campaign_id'], manager)))
    return levels


def _bounds(db, job, contact, params, facts, attempts, slot=None):
    rid = contact['recipient_id']
    bounds = dict(run_start=_time(params['starts_at']), run_end=_time(params.get('ends_at')),
                  due_at=slot['promised_at'] if slot else _time(job['due_at']), attempts=attempts,
                  contact_timezone=contact['timezone'] or facts.get('contact_timezone'))
    if slot:
        bounds.update(slot)
        bounds['contact_timezone'] = contact['timezone']
    elif job['basis'] in _CALLBACKS:
        bounds['promised_at'] = bounds['due_at']
        bounds['contact_timezone'] = contact['timezone']
    if 'released_at' in facts:
        bounds['released_at'] = facts['released_at']
    if contact['hold_until']:
        bounds['hold_until'] = _time(contact['hold_until'])

    # Последний недозвон и последний разговор — независимые источники.
    ended = db.execute('''SELECT MAX(a.ended_at) FROM attempts a JOIN campaign_contacts c USING(contact_id)
                          WHERE c.recipient_id=? AND a.started_at IS NOT NULL''', (rid,)).fetchone()[0]
    latest = max((_time(t) for t in (ended, contact['last_ended_at']) if t), default=None)
    if latest:
        bounds['ended_at'] = latest
    ends = db.execute('''SELECT h.value FROM campaign_contacts c JOIN journal j USING(contact_id),
                          json_each(j.claim_snapshot,'$.human_ends') h
                          WHERE c.recipient_id=? AND h.key<>?''', (rid, contact['campaign_id']))
    human = max((_time(value) for value, in ends), default=None)
    if human:
        bounds['cross_campaign_ended_at'] = human
    return bounds


def resource_facts(previous, updates):
    """Свободные места для кандидата, не захват. Состав комплекта сохраняется между проверками."""
    facts = {k: updates.get(k, previous.get(k, default)) for k, default in (
        ('resources', []), ('capacities', {}), ('compatible', True), ('capacity_available', True))}
    keys, free = facts['resources'], facts['capacities']
    if not isinstance(keys, list) or not all(_id(k) for k in keys):
        raise ValueError('resources')
    if not isinstance(free, dict) or not all(_id(k) for k in free):
        raise ValueError('capacities')
    for n in free.values():
        _integer(n, 'capacity', 0)
    return facts


def resource_limiter(facts):
    for flag in ('compatible', 'capacity_available'):
        if facts[flag] is not True:
            return flag
    for key in facts['resources']:
        if facts['capacities'].get(key, 0) == 0:
            return key
    return None


def resources_ready(facts):
    return resource_limiter(facts) is None


def run_policy(params):
    delivery = dict(params['delivery'], attempt_limit=params['attempt_limit'])
    values = {k: params[k] for k in ('pause_minutes', 'lateness_minutes') if k in params}
    return delivery, dict(version=0, values=values)


def _with_release(facts, snapshot):
    # Отсутствие нового факта не отменяет срок; явный None означает неизвестный срок.
    if 'released_at' in snapshot and 'released_at' not in facts:
        return dict(facts, released_at=_time(snapshot['released_at']))
    return facts


def promise_bounds(db, job, card, params):
    # У преемника источник — зафиксированное решение, не команда create_job
    # родителя и не изменяемая карточка. Сам retry обещание не наследует.
    result = db.execute('''SELECT e.request FROM post_call_results p JOIN attempt_events e
                           USING(run,attempt_id,event_id) WHERE p.run=? AND p.next_job_id=? AND p.contact_id=?
                           AND e.kind='result_applied' AND e.outcome='applied' ''',
                        (job['run'], job['job_id'], job['contact_id'])).fetchone()
    if result:
        payload = json.loads(result['request'])['plan_ref']
    else:
        event = db.execute('''SELECT request FROM attempt_events
                              WHERE kind='create_job' AND outcome='applied' AND run=?
                                AND json_extract(request,'$.payload.job_id')=?
                                AND json_extract(request,'$.payload.contact_id')=?
                                AND json_extract(request,'$.payload.plan_version')=?
                              ORDER BY version DESC, rowid DESC LIMIT 1''',
                           (job['run'], job['job_id'], job['contact_id'], job['plan_version'])).fetchone()
        payload = json.loads(event['request'])['payload'] if event else {}
    if job['basis'] not in _CALLBACKS and payload.get('basis') not in _CALLBACKS:
        return {}
    proof = _verified_agreement(payload, job, card, params, finalized=result is not None)
    return dict(promised_at=_time(job['due_at']) if proof is not None else None,
                time_agreement=proof)


def _verified_agreement(payload, job, card, params, *, finalized=False):
    proof = card.get('time_agreement')
    # После снятия плана позднее событие сверяем с историей, а не с активным слотом.
    reviewed = job['state'] == 'dispatched' and card.get('action') == 'manager_review'
    if not isinstance(proof, dict) or (not reviewed and card.get('callback_at') != job['due_at']):
        return None
    if finalized:
        # T, D и ссылки проверены при применении с учётом TIME на тот момент.
        # Текущие ограничения calculate_timing может ужесточить, но не продлить D.
        fields = ('job_id', 'plan_version', 'basis', 'due_at')
        if (all(_same_payload(payload.get(k), job[k]) for k in fields)
                and _same_payload(payload.get('time_agreement'), proof) and proof.get('T') == job['due_at']):
            return proof
        return None
    agreement = payload.get('agreement')
    if not isinstance(agreement, dict) or payload.get('basis') != job['basis']:
        return None
    revisions = agreement.get('revisions')
    if not isinstance(revisions, list) or not revisions or not isinstance(revisions[-1], dict):
        return None
    last = revisions[-1]
    if not confirmed_revision(revisions):
        return None
    try:
        if (utc(payload.get('due_at')) != job['due_at']
                or utc(agreement.get('agreed_at')) != proof.get('agreed_at')):
            return None
    except (ValueError, OverflowError):
        return None
    fields = ['local_date', 'local_time', 'timezone', 'readback_ref', 'confirmation_ref']
    if len(revisions) > 1 or 'change_ref' in last or 'change_ref' in proof:
        fields.append('change_ref')
    if any(key not in last or last[key] != proof.get(key) for key in fields):
        return None
    # Восстанавливаем D из настроек запуска, а не из обновляемой политики tick.
    delivery, settings = run_policy(params)
    target = _time(job['due_at'])
    original = calculate_timing(delivery, settings, dict(promised_at=target,
                                contact_timezone=last['timezone'], run_end=_time(params.get('ends_at'))), target)
    if original['reason'] or utc(original['D']) != proof.get('D'):
        return None
    return proof


def _owner_time(db, owner_id, settings):
    row = db.execute('SELECT version,time_values FROM owner_time WHERE owner_id=?', (owner_id,)).fetchone()
    if row and row['version'] >= settings['version']:
        return dict(version=row['version'], values=json.loads(row['time_values']))
    return settings


def _saved_policy(state):
    snapshot = json.loads(state['timing_policy'])
    settings = dict(version=state['settings_version'], values=snapshot['values'])
    facts = dict(snapshot.get('resources', {}), contact_timezone=snapshot.get('contact_timezone'))
    return snapshot['delivery'], settings, _with_release(facts, snapshot)


def _retry_source(db, job):
    if job['basis'] != 'retry':
        return None
    return db.execute('''SELECT s.* FROM scheduler_state s JOIN attempt_jobs j USING(run,job_id)
                         WHERE j.run=? AND j.contact_id=? AND j.state='finished'
                         AND j.plan_version=?''',
                      (job['run'], job['contact_id'], job['plan_version'] - 1)).fetchone()


def recheck_promise(db, row, job, params, now):
    state = db.execute('''SELECT settings_version,timing_policy FROM scheduler_state
                          WHERE run=? AND job_id=? AND plan_version=?''',
                       (job['run'], job['job_id'], job['plan_version'])).fetchone()
    # До первого опроса известны только настройки запуска.
    policy = _saved_policy(state) if state else (*run_policy(params), {})
    scope = {k: row[k] for k in ('owner_id', 'campaign_id', 'run_id')}
    tick(db, scope, job['job_id'], *policy, now)


def admission_policy(db, job, contact, params, spent, now, *, forecast=False):
    """Снимок и допустимость времени набора; None — нет основания для пересчёта."""
    key = job['run'], job['job_id']
    plan = db.execute('''SELECT p.spent,c.card FROM active_plans p JOIN attempt_runs r ON r.run_id=p.run_id
                         JOIN attempt_cards c ON c.run=r.id AND c.contact_id=p.contact_id
                         WHERE r.id=? AND p.job_id=? AND p.contact_id=? AND p.plan_version=?''',
                      (*key, job['contact_id'], job['plan_version'])).fetchone()
    if not plan:
        return None
    spent = max(spent, plan['spent'])
    state = db.execute('SELECT * FROM scheduler_state WHERE run=? AND job_id=?', key).fetchone()
    if state and (state['plan_version'] != job['plan_version'] or not state['timing_policy']):
        return None
    slot = promise_bounds(db, job, json.loads(plan['card']), params)
    if job['state'] != 'waiting' and (not state or not forecast and state['decision'] != 'ready'):
        return None
    # Повтор наследует политику, но не решение и не таймер прошлой попытки.
    source = state or _retry_source(db, job)
    if source and source['timing_policy']:
        delivery, settings, facts = _saved_policy(source)
    elif not source and params.get('delivery'):
        delivery, settings = run_policy(params)
        facts = {}
    else:
        return None
    settings = _owner_time(db, contact['owner_id'], settings)
    bounds = _bounds(db, job, contact, params, facts, spent, slot)
    if state and state['next_check_at']:
        bounds['conflict_at'] = _time(state['conflict_at'])
    timing = calculate_timing(delivery, settings, bounds, now)
    return (delivery, settings, facts), timing


def _needs_reconciliation(db, candidate, params, *, locked=False):
    contact_id = candidate['contact_id']
    if db.execute('''SELECT 1 FROM attempt_events e JOIN attempts a USING(attempt_id)
                     JOIN campaign_contacts c ON c.contact_id=a.contact_id
                     WHERE c.recipient_id=(SELECT recipient_id FROM campaign_contacts WHERE contact_id=?)
                       AND e.outcome='reconcile' LIMIT 1''', (contact_id,)).fetchone():
        return True
    # Чужой захват уже учитывает занятость. Не подменяем его таймер
    # ожиданием сверки только из-за перехода к набору или разговору.
    if locked:
        return False
    # Старые локальные запуски не ведут holder. Для атомарной выдачи их
    # занятость обязательна с резерва, даже если план уже снят.
    occupied = db.execute('''SELECT 1 FROM campaign_contacts c JOIN attempt_jobs j USING(contact_id)
                             JOIN attempt_runs r ON r.id=j.run
                             LEFT JOIN active_plans p ON p.contact_id=j.contact_id AND p.job_id=j.job_id
                                  AND p.plan_version=j.plan_version AND p.run_id=r.run_id
                             WHERE c.recipient_id=(SELECT recipient_id FROM campaign_contacts WHERE contact_id=:cid)
                               AND (j.state IN ('dispatched','started')
                                    OR (:managed
                                        AND json_extract(r.settings,'$.manager_id') IS NULL
                                        AND j.state IN ('reserved','admitted'))
                                    OR (j.state='connected' AND (p.run_id IS NULL OR :managed OR :promised
                                        OR j.basis IN (:today,:future)))
                                    OR (j.state='cancelled' AND EXISTS (
                                        SELECT 1 FROM attempts a WHERE a.attempt_id=j.attempt_id
                                          AND a.dispatched_at IS NOT NULL AND a.ended_at IS NULL
                                          AND a.status<>'cancelled' AND (a.status<>'answered' OR :managed
                                              OR :promised OR j.basis IN (:today,:future)))))
                             LIMIT 1''', dict(cid=contact_id, today=_CALLBACKS[0], future=_CALLBACKS[1],
                                             managed='manager_id' in params, promised=candidate['basis'] in _CALLBACKS))
    return occupied.fetchone() is not None


def _after_hangup(db, contact):
    # Запрос о том же получателе из другой кампании не раскрывает чужую попытку.
    return db.execute('''SELECT p.resolved,p.asr FROM reservations s
        JOIN reservation_progress p USING(run,reservation_id,admission_version)
        JOIN attempt_jobs j USING(run,job_id,reservation_id) JOIN attempts a USING(attempt_id)
        WHERE j.contact_id=? AND s.claim_version=? AND s.released_at IS NULL
          AND a.ended_at IS NOT NULL AND p.claim_returned_at IS NULL''',
        (contact['holder'], contact['claim_version'])).fetchone()


def run_priority(db, row, params, job, now, free, protection_minutes, current):
    """Ограничение выдачи внутри запуска. Ни номер, ни место здесь не занимаются."""
    slots = []
    facts = current[1] if current else resource_facts({}, {})
    capacities = dict(facts['capacities'], run=free)
    if pauses(db, row):
        return prioritize([], capacities, now, protection_minutes)
    for other in db.execute('''SELECT j.*, c.spent FROM attempt_jobs j JOIN attempt_cards c USING(run,contact_id)
                               WHERE j.run=? AND j.state='waiting' AND j.basis IN (?,?)
                               AND json_extract(c.card,'$.activity')='active' ''', (row['id'], *_CALLBACKS)):
        contact = _contact(db, row, other['contact_id'])
        if not contact or blocked(contact) or _needs_reconciliation(db, other, params):
            continue
        if current and other['job_id'] == job['job_id']:
            settings, requirements, timing = current
        else:
            forecast = admission_policy(db, other, contact, params, other['spent'], now, forecast=True)
            if not forecast:
                continue
            (_, settings, requirements), timing = forecast
        if requirements.get('compatible', True) is not True:
            continue
        if timing['reason'] or not timing.get('D'):
            continue
        start = _time(other['due_at'])
        if start <= now and (contact['holder'] is not None or timing['dial_not_before'] != now
                             or requirements.get('capacity_available', True) is not True):
            continue
        resources = requirements.get('resources', [])
        # Кандидат может сообщить только свой комплект. Свежие значения приоритетны.
        for key in resources:
            capacities.setdefault(key, requirements['capacities'].get(key, 0))
        slots.append(dict(job_id=other['job_id'], state='waiting', action=other['basis'],
                          protection_minutes=settings['values'].get('protection_minutes', protection_minutes),
                          T=start, D=timing['D'], resources=['run', *resources]))
    return prioritize(slots, capacities, now, protection_minutes)


def _axes(db, run, cid, line, action):
    db.execute('''UPDATE attempt_cards SET card=json_set(card,'$.line',?,'$.action',?)
                  WHERE run=? AND contact_id=?''', (line, action, run, cid))


def release_reservation(db, job, now):
    """Вернуть задание в очередь без удаления плана и идентификатора попытки."""
    restored = {}
    if job['state'] in ('admitted', 'dispatched'):
        aid = job['attempt_id']
        line, action = db.execute('SELECT previous_line,previous_action FROM attempts WHERE attempt_id=?',
                                  (aid,)).fetchone()
        _axes(db, job['run'], job['contact_id'], line, action)
        restored = dict(line=line, action=action)
        db.execute("UPDATE attempts SET status='cancelled' WHERE attempt_id=?", (aid,))
    close_places(db, job, now)
    db.execute("UPDATE attempt_jobs SET state='waiting' WHERE run=? AND job_id=?",
               (job['run'], job['job_id']))
    return restored


def _review(db, job, promised):
    db.execute('''DELETE FROM active_plans WHERE contact_id=? AND job_id=? AND plan_version=?
                  AND run_id=(SELECT run_id FROM attempt_runs WHERE id=?)''',
               (job['contact_id'], job['job_id'], job['plan_version'], job['run']))
    if job['state'] != 'dispatched':
        db.execute("UPDATE attempt_jobs SET state='cancelled' WHERE run=? AND job_id=?",
                   (job['run'], job['job_id']))
    db.execute("""UPDATE attempt_cards SET card=json_set(card,'$.action','manager_review')
                  WHERE run=? AND contact_id=?""", (job['run'], job['contact_id']))
    if promised:
        db.execute("""UPDATE attempt_cards SET card=json_set(json_remove(card,'$.callback_at'),
                      '$.urgent',json('true')) WHERE run=? AND contact_id=?""", (job['run'], job['contact_id']))


def dispatch_deadline(db, job):
    return db.execute('SELECT dispatch_deadline FROM attempts WHERE attempt_id=?',
                      (job['attempt_id'],)).fetchone()[0]


def review_dispatched(db, job, slot, now):
    if not slot:
        return False
    # До доказанной отмены проверяем только границы самой передачи.
    agreement = slot['time_agreement']
    deadline = dispatch_deadline(db, job)
    if agreement and now < agreement['D'] and (not deadline or now < deadline):
        return False
    # Передача не доказывает старт. Сохраняем резерв и срок для сверки факта.
    _review(db, job, True)
    db.execute("""UPDATE scheduler_state SET decision='manager_review',dial_not_before=NULL
                  WHERE run=? AND job_id=? AND plan_version=?""",
               (job['run'], job['job_id'], job['plan_version']))
    return True


def _ordinary_ready(db, job, now):
    run = db.execute('SELECT * FROM attempt_runs WHERE id=?', (job['run'],)).fetchone()
    if pauses(db, run):
        return False
    contact = _contact(db, run, job['contact_id'])
    if not contact or blocked(contact) or contact['holder'] is not None:
        return False
    params = json.loads(run['settings'])
    if _needs_reconciliation(db, job, params):
        return False
    policy = admission_policy(db, job, contact, params, job['spent'], now)
    if not policy:
        return False
    (_, _, facts), timing = policy
    if timing['dial_not_before'] != now or not resources_ready(resource_facts(facts, {})):
        return False
    places = availability(db, run, job, now)
    return places['free'] > 0 and places['priority']


def _choose(db, now):
    cursor = db.execute('SELECT * FROM queue_cursor WHERE id=1').fetchone()
    last = cursor['owner_id'], cursor['campaign_id']
    # Начинаем с незаконченной кампании либо с её преемника, затем обходим начало списка.
    jobs = db.execute('''SELECT j.*,c.spent,r.owner_id,r.campaign_id,r.run_id,r.settings,
                        prev.status AS outcome FROM attempt_jobs j JOIN attempt_runs r ON r.id=j.run
                        JOIN attempt_cards c USING(run,contact_id)
                        LEFT JOIN attempt_jobs prior ON prior.run=j.run AND prior.contact_id=j.contact_id
                            AND prior.plan_version=j.plan_version-1 AND prior.state='finished'
                        LEFT JOIN attempts prev ON prev.attempt_id=prior.attempt_id
                        WHERE j.state='waiting' AND j.due_at<=:now AND j.reservation_id IS NULL
                          AND json_extract(r.settings,'$.manager_id') IS NOT NULL
                          AND json_extract(c.card,'$.activity')='active'
                          AND (j.basis='initial' OR (j.basis='retry' AND prev.status IN ('busy','no_answer')))
                        ORDER BY CASE WHEN (r.owner_id,r.campaign_id)=(:owner,:campaign) AND :left>0 THEN 0
                                      WHEN (r.owner_id,r.campaign_id)>(:owner,:campaign) THEN 1 ELSE 2 END,
                          r.owner_id,r.campaign_id,CASE prev.status WHEN 'busy' THEN 0 WHEN 'no_answer' THEN 1 ELSE 2 END,
                          j.due_at,j.job_id''', dict(now=utc(now), owner=last[0], campaign=last[1], left=cursor['remaining']))
    for key, group in groupby(jobs, lambda j: (j['owner_id'], j['campaign_id'])):
        continuing = key == last and cursor['remaining'] > 0
        mark = db.execute('SELECT run,job_id FROM displaced_initial WHERE owner_id=? AND campaign_id=?', key).fetchone()
        displaced = tuple(mark) if mark else None
        retry = initial = protected = None
        for job in group:
            if job['basis'] == 'retry' and retry is not None:
                continue
            if not _ordinary_ready(db, job, now):
                continue
            if job['basis'] == 'retry':
                retry = job
                continue
            if initial is None:
                initial = job
            if (job['run'], job['job_id']) == displaced:
                protected = job
            if not displaced or protected is not None:
                break
        chosen = (None if continuing else protected) or retry or initial
        if chosen is None:
            continue
        weight = json.loads(chosen['settings'])['delivery'].get('weight', 1)
        remaining = cursor['remaining'] if continuing else weight
        # Отметка должна пережить весь ход кампании, а не только последнюю выдачу.
        waiting = protected if continuing else initial
        mark = (waiting['run'], waiting['job_id']) if waiting and chosen is retry else None
        pick = {k: chosen[k] for k in ('owner_id', 'campaign_id', 'run_id', 'job_id')}
        pick['queue_version'] = cursor['version']
        audit = dict(queue=cursor['version'], cursor=key, weight=weight, remaining=remaining-1,
                     priority='protected' if not continuing and chosen is protected else chosen['outcome'] or 'initial',
                     displaced=mark)
        return pick, audit
    return None, None


def select_next(db, now):
    """Один согласованный снимок без записи и расхода веса."""
    with nullcontext() if db.in_transaction else db:
        if not db.in_transaction:
            db.execute('BEGIN')
        return _choose(db, _utc(now, 'now'))[0]


def advance_queue(db, audit):
    key = audit['cursor']
    updated = db.execute('''UPDATE queue_cursor SET version=version+1,owner_id=?,campaign_id=?,remaining=?
                            WHERE id=1 AND version=?''', (*key, audit['remaining'], audit['queue']))
    if not updated.rowcount:
        raise RuntimeError('queue changed inside reserve transaction')
    db.execute('DELETE FROM displaced_initial WHERE owner_id=? AND campaign_id=?', key)
    if audit['displaced']:
        db.execute('INSERT INTO displaced_initial VALUES (?,?,?,?)', (*key, *audit['displaced']))


def _check_places(db, run, job, now, current, final):
    places = availability(db, run, job, now, current=current,
                          own_places=final['places'] if final else (),
                          ceilings=final['ceilings'] if final else None)
    missing = resource_limiter(current[1])
    if final and places['versions'] != final['places']:
        missing = next((k for k, v in final['places'].items() if places['versions'].get(k) != v),
                       'missing_resource')
    if not places['free']:
        return places, places['limiter'] or 'run'
    if not places['priority']:
        return places, 'priority'
    return places, missing


def dispatch_ready(inputs, final, since, clock):
    """Под handoff меняется только время. Не читаем БД после записи intent."""
    policy, settings, bounds, forecast = inputs
    allowed = True  # исходный ранг уже проверен в tick
    while True:
        now = _time(utc(clock()))
        if now < since:
            final['denial'] = 'clock_rollback'
            return False, now
        if forecast.until is None or now < forecast.until:
            timing = calculate_timing(policy, settings, bounds, now)
            return allowed and timing['dial_not_before'] == now, now
        allowed = forecast.allows(forecast.rank(now))
        # За время ранжирования могла наступить ещё одна граница.
        since = now


def tick(db, scope, job_id, delivery, settings, facts, now, *, reserving=False, final=None):
    """Опрос без ключа; для доставки таймера передать facts.conflict_id и plan_version."""
    now = _utc(now, 'now')
    if (not isinstance(scope, dict) or set(scope) != {'owner_id', 'campaign_id', 'run_id'}
            or not all(map(_id, scope.values())) or not _id(job_id)):
        raise ValueError('scope/job_id')
    result = dict(job_id=job_id, decision='cancelled', reason='inactive', next_check_at=None,
                  checked_at=None, dial_not_before=None)
    # При повторном допуске транзакцией владеет команда запуска.
    with nullcontext() if db.in_transaction else db:
        if not db.in_transaction:
            begin_write(db)
        job = db.execute('''SELECT j.*, r.settings, a.spent, a.card,
                            p.spent AS plan_spent FROM attempt_runs r JOIN attempt_jobs j ON j.run=r.id
                            JOIN attempt_cards a ON a.run=j.run AND a.contact_id=j.contact_id
                            LEFT JOIN active_plans p ON p.contact_id=j.contact_id AND p.job_id=j.job_id
                                AND p.run_id=r.run_id AND p.plan_version=j.plan_version
                            WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id
                                AND r.run_id=:run_id AND j.job_id=:job_id''', dict(scope, job_id=job_id)).fetchone()
        if job is None:
            return result
        card = json.loads(job['card'])
        contact = _contact(db, scope, job['contact_id'])
        forbidden = not contact or contact['banned'] or contact['non_target']
        key = job['run'], job_id, job['plan_version']
        state = db.execute('''SELECT * FROM scheduler_state WHERE run=? AND job_id=? AND plan_version=?''',
                           key).fetchone()
        timer = facts.get('conflict_id')
        if 'conflict_id' in facts and not _id(timer):
            raise ValueError('conflict_id')
        if timer and 'plan_version' not in facts:
            raise ValueError('plan_version')
        plan = _integer(facts.get('plan_version', job['plan_version']), 'plan_version')
        if plan >= 2**63:
            raise ValueError('plan_version')
        version = _version(settings)
        axes = {k: card.get(k) for k in ('line', 'stage', 'action', 'activity')}
        before = json.dumps(axes)

        versions = dict(plan=plan, settings=version, claim=contact['claim_version'] if contact else None)
        if final:
            versions.update(final['versions'])

        def record(cid, at, due, actual, following):
            if final and final.get('intent_id'):
                # Передача не состоялась: завершить то же решение с исходными версиями.
                db.execute('''UPDATE admission_decided SET occurred_at=?,dial_not_before=?,
                              limiter=?,decision=?,reason=?,axes_after=? WHERE event_id=?''',
                           (utc(now), _stamp(dial), limiter, decision, reason, json.dumps(axes),
                            final['intent_id']))
                return
            eid = uuid4().hex
            if final:
                result['intent_id'] = eid
            db.execute('''INSERT INTO admission_decided
                          (event_id,run,job_id,plan_version,settings_version,occurred_at,conflict_id,
                           conflict_at,scheduled_at,checked_at,next_check_at,dial_not_before,limiter,
                           decision,reason,spent_before,spent_after,axes_before,axes_after)
                          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (eid, job['run'], job_id, plan, version, utc(now), cid, _stamp(at),
                        _stamp(due), _stamp(actual), _stamp(following), _stamp(dial), limiter,
                        decision, reason, job['spent'], job['spent'], before, json.dumps(axes)))
            db.execute('INSERT INTO admission_versions VALUES (?,?)', (eid, json.dumps(versions)))

        inactive = forbidden or job['plan_spent'] is None or job['state'] != 'waiting'
        stale = plan != job['plan_version'] or (timer and (
            inactive or not state or not state['next_check_at'] or timer != state['conflict_id']))
        if stale or (forbidden and job['state'] == 'cancelled'):
            prior = db.execute('''SELECT conflict_id,conflict_at,scheduled_at FROM admission_decided
                                  WHERE run=? AND job_id=? AND plan_version=? AND next_check_at IS NOT NULL
                                    AND (? IS NULL OR conflict_id=?) ORDER BY rowid DESC LIMIT 1''',
                               (job['run'], job_id, plan, timer, timer)).fetchone()
            if stale or prior:
                decision = 'cancelled' if inactive else 'hold'
                reason = limiter = 'stale_timer'
                dial = None
                record(prior['conflict_id'] if prior else timer, prior and _time(prior['conflict_at']),
                       prior and _time(prior['scheduled_at']), None, None)
                return dict(result, decision=decision, reason=reason,
                            next_check_at=state and _time(state['next_check_at']))
        if forbidden:
            return dict(result, reason='forbidden')
        if contact['migration_pending']:
            decision, reason, dial = 'hold', 'migration_review', None
            limiter = reason
            if state:
                db.execute('''UPDATE scheduler_state SET decision=?,checked_at=?,dial_not_before=NULL,
                              next_check_at=NULL WHERE run=? AND job_id=? AND plan_version=?''',
                           (decision, utc(now), *key))
            record(state['conflict_id'] if state else timer, _time(state['conflict_at']) if state else None,
                   _time(state['next_check_at']) if state else None, now, None)
            return dict(result, decision=decision, reason=reason, checked_at=now, plan_version=plan)
        if job['plan_spent'] is None:
            if card.get('action') == 'manager_review':
                return dict(result, decision='manager_review', reason='manager_review')
            return result
        params = json.loads(job['settings'])
        slot = promise_bounds(db, job, card, params)
        dispatched = job['state'] == 'dispatched'
        if dispatched:
            if review_dispatched(db, job, slot, utc(now)):
                decision = axes['action'] = 'manager_review'
                reason = limiter = 'start_unconfirmed' if slot['time_agreement'] else 'agreement_mismatch'
                dial = None
                db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=?', (job['run'],))
                record(None, None, None, None, None)
                return dict(result, decision=decision, reason=reason, plan_version=plan)
        refreshing = state and job['state'] in ('reserved', 'admitted')
        # Факты освобождения и доступности меняются независимо от версии L.
        update_next = dispatched and slot and state
        held = job['state'] == 'held'
        if job['state'] != 'waiting' and not held and not refreshing and not update_next:
            return dict(result, decision='hold', reason='not_ordinary_waiting')

        promised = bool(slot)
        source = state or _retry_source(db, job)
        previous = json.loads(source['timing_policy']) if source and source['timing_policy'] else {}
        if previous and version < source['settings_version']:
            delivery = previous['delivery']
            facts = dict(facts, contact_timezone=previous.get('contact_timezone'))
        settings = _owner_time(db, scope['owner_id'], settings)
        version = versions['settings'] = settings['version']
        policy = dict(delivery, attempt_limit=params['attempt_limit'])
        facts = _with_release(facts, previous)
        bounds = _bounds(db, job, contact, params, facts, max(job['spent'], job['plan_spent']), slot)
        conflict = origin = None
        if state and state['next_check_at']:
            conflict = state['conflict_id']
            origin = bounds['conflict_at'] = _time(state['conflict_at'])
        timing = calculate_timing(policy, settings, bounds, now)
        resources = resource_facts(previous.get('resources', {}), facts)
        # Версия 0 — локальные значения запуска до первого снимка TIME владельца.
        if version:
            db.execute('''INSERT INTO owner_time VALUES (?,?,?) ON CONFLICT(owner_id) DO UPDATE
                          SET version=excluded.version,time_values=excluded.time_values
                          WHERE excluded.version>owner_time.version''',
                       (scope['owner_id'], version, json.dumps(settings['values'])))
        snapshot = dict(delivery=policy, values=settings['values'], contact_timezone=facts.get('contact_timezone'),
                        resources=resources)
        if 'released_at' in facts:
            snapshot['released_at'] = _stamp(facts['released_at'])
        if promised:
            snapshot['deadline'] = _stamp(timing.get('D'))
        if update_next:
            db.execute('''UPDATE scheduler_state SET settings_version=?,timing_policy=?
                          WHERE run=? AND job_id=? AND plan_version=?''',
                       (version, json.dumps(snapshot), *key))
            return dict(result, decision='hold', reason='not_ordinary_waiting')
        locked = contact['holder'] is not None and not contact['refusal_pending'] and not owns(db, job, contact)
        after = _after_hangup(db, contact) if locked else None
        if after:
            locked = False  # Пауза или проверка финала не начинают новую отсрочку.
        run = db.execute('SELECT * FROM attempt_runs WHERE id=?', (job['run'],)).fetchone()
        active = not pauses(db, run) and card.get('activity') == 'active'
        if job['state'] == 'waiting' or final:
            places, missing = _check_places(db, run, job, now, (settings, resources, timing), final)
            versions.update(resources=places['versions'], run=run['version'], settings=version)
        else:
            missing = resource_limiter(resources)
        capacity = missing is None
        if refreshing and not final and active and timing['dial_not_before'] == now and not locked and capacity:
            # Новый снимок после резерва не выдаёт задание повторно.
            db.execute('''UPDATE scheduler_state SET settings_version=?,timing_policy=?,dial_not_before=?
                          WHERE run=? AND job_id=? AND plan_version=?''',
                       (version, json.dumps(snapshot), _stamp(timing['dial_not_before']), *key))
            return dict(result, decision='hold', reason='not_ordinary_waiting')
        if refreshing and not final:
            axes.update(release_reservation(db, job, now))
        scheduled = timing['next_check_at']
        checked = now if scheduled and now >= scheduled else None
        expired = bounds['run_end'] is not None and now >= bounds['run_end']
        pending = None if checked or expired else scheduled
        if final and state['next_check_at'] and not expired and not promised and not timing['reason']:
            # Передача не заменяет ещё не выполненную проверку конфликта.
            pending = scheduled = _time(state['next_check_at'])
            checked = None
        dial, limiter = timing['dial_not_before'], timing['limiter']
        reconcile = (contact['refusal_pending'] or _needs_reconciliation(db, job, params, locked=locked)
                     or after and (not after['resolved'] or after['asr'] not in ('received', 'no_speech', 'not_connected')))
        candidate = not held and active and capacity and not reconcile and dial == now
        new_conflict = not promised and locked and not pending and not expired and (checked is not None or candidate)
        next_id, next_origin = conflict, origin
        if new_conflict:
            next_id, next_origin = uuid4().hex, now
            pending = calculate_timing(policy, settings, dict(bounds, conflict_at=now), now)['next_check_at']
        if locked and (pending or new_conflict):
            dial, limiter = None, 'contact_locked'
        if pending:
            decision, reason = 'wait', 'contact_locked' if locked else 'recheck_pending'
        elif (expired or timing['reason'] in ('run_end', 'window', 'attempt_limit')
              or promised and timing['reason'] in ('lateness_minutes', 'window_end', 'promised_at outside window',
                                                   'timezone', 'agreement_mismatch', 'agreement_deadline')):
            decision = 'manager_review'
            reason = limiter = 'run_end' if expired else timing['reason']
            _review(db, job, promised)
        elif final and final['denial']:
            decision, reason, limiter, dial = 'hold', final['denial'], final['denial'], None
        elif held:
            decision, reason, limiter, dial = 'hold', 'dialog_plan', 'dialog_plan', None
        elif reconcile:
            decision, reason, dial = 'hold', 'reconciliation', None
            limiter = reason
        elif timing['reason']:
            decision, reason = 'hold', timing['reason']
        elif not active:
            decision, reason = 'hold', 'inactive'
            limiter = reason
        elif resources['compatible'] is not True:
            decision, reason, limiter = 'hold', 'incompatible', 'compatible'
        elif dial > now:
            decision, reason = 'wait', limiter
        elif after:
            decision, reason, limiter = 'hold', 'release_pending', 'release_pending'
        elif promised and locked:
            decision, reason, dial = 'hold', 'contact_locked', None
            limiter = reason
        elif not capacity:
            decision, reason, limiter = 'hold', 'capacity', missing
        else:
            decision, reason = 'ready', 'eligible'

        if final:
            if decision == 'ready':
                axes.update(line='queued', action=None)
                result['dispatch_deadline'] = _stamp(timing.get('D'))
                result['dispatch_inputs'] = policy, settings, bounds, places['forecast']
            else:
                close_places(db, job, now)
                if decision != 'manager_review':
                    target = 'held' if reason == 'dialog_plan' else 'waiting'
                    db.execute('UPDATE attempt_jobs SET state=? WHERE run=? AND job_id=?', (target, *key[:2]))
        if (refreshing or decision == 'manager_review') and not (final and final.get('intent_id')):
            db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=?', (job['run'],))
        result.update(decision=decision, reason=reason, next_check_at=pending, checked_at=checked,
                      dial_not_before=dial, conflict_id=next_id if pending else None, plan_version=plan)
        if reason == 'contact_locked':
            result['message'] = 'Номер обрабатывает другой робот'
        if decision == 'manager_review':
            db.execute('DELETE FROM scheduler_state WHERE run=? AND job_id=?', key[:2])
            axes['action'] = decision
        else:
            db.execute('''INSERT OR REPLACE INTO scheduler_state
                          (run,job_id,plan_version,settings_version,conflict_id,conflict_at,
                           next_check_at,checked_at,dial_not_before,decision,timing_policy) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                       (*key, version, next_id, _stamp(next_origin), _stamp(pending),
                        _stamp(checked) or (state and state['checked_at']), _stamp(dial), decision,
                        json.dumps(snapshot)))

        if reserving and decision == 'ready' and not promised and 'manager_id' in params:
            pick, audit = _choose(db, now)
            if not pick or pick['job_id'] != job_id or any(pick[k] != v for k, v in scope.items()):
                decision, reason, limiter = 'hold', 'queue_priority', 'queue'
                result.update(decision=decision, reason=reason)
                db.execute('UPDATE scheduler_state SET decision=? WHERE run=? AND job_id=?', (decision, *key[:2]))
            else:
                versions.update(audit)
                result['queue'] = audit

        if checked and new_conflict:
            record(conflict, origin, scheduled, checked, None)
        if new_conflict:
            record(next_id, now, pending, None, pending)
        else:
            record(conflict, origin, scheduled, checked, pending)
        return result
