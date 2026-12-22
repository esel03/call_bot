"""Запуск и автомат попытки. Передача фиксируется отдельно от факта набора."""

import json
from datetime import datetime
from uuid import uuid4

from .commands import _contact, _id, blocked, forbidden, utc
from .delivery import _deadline, _integer, _interval, _window, resolve_timezone
from .funnel import _CALLBACKS, promise_stage, spoken_busy, validate_funnel
from .promises import build_promise
from .resources import balances, bind, close_places, owns, release, reserve, set_limit
from .scheduler import (_axes, _bounds, _needs_reconciliation, admission_policy, promise_bounds,
                        pauses, recheck_promise, release_reservation, resource_facts,
                        resources_ready, review_dispatched, run_policy, dispatch_deadline, tick)
from .storage import LocalStore, begin_write, handoff


_ENDED = ('busy', 'no_answer', 'failed', 'rejected')
_TERMINAL = ('answered', *_ENDED)


def _authorized(actor, scope):
    return (isinstance(actor, dict) and isinstance(scope, dict)
            and set(scope) == {'owner_id', 'campaign_id', 'run_id'}
            and all(map(_id, scope.values()))
            and all(actor.get(k) == scope[k] for k in ('owner_id', 'campaign_id')))


def _settings(data):
    params = dict(data)
    for key in ('profile_id', 'source'):
        if not _id(params.get(key)):
            raise ValueError(key)
    _integer(params.get('attempt_limit'), 'attempt_limit')
    if 'lateness_minutes' in params:
        _interval(params['lateness_minutes'], 'lateness_minutes')
    if 'protection_minutes' in params:
        _interval(params['protection_minutes'], 'protection_minutes')
    if params.get('limit') is not None:
        _integer(params['limit'], 'limit')
    for field in ('busy_minutes', 'no_answer_minutes', 'pause_minutes'):
        _interval(params.get(field), field)
    # Начальный снимок локального запуска до первой настройки очереди.
    delivery = params.setdefault('delivery', dict(days=[1, 2, 3, 4, 5], timezone='UTC',
                                                 window_start='09:00', window_end='19:00', evening_start='18:00'))
    if not isinstance(delivery, dict):
        raise ValueError('delivery')
    _window(delivery)
    _integer(delivery.get('weight', 1), 'weight')
    resolve_timezone(None, delivery.get('timezone'))
    params['starts_at'] = utc(params.get('starts_at'))
    if params.get('ends_at') is not None:
        params['ends_at'] = utc(params['ends_at'])
        if params['ends_at'] <= params['starts_at']:
            raise ValueError('ends_at')
    return params


def _new_job(db, run, jid, cid, basis, due, plan):
    db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                  VALUES (?,?,?,?,?,?)''', (run, jid, cid, basis, due, plan))


def _slot(db, job, params):
    card, = db.execute('SELECT card FROM attempt_cards WHERE run=? AND contact_id=?',
                       (job['run'], job['contact_id'])).fetchone()
    return promise_bounds(db, job, json.loads(card), params)


def expired_for_return(db, job, params, now):
    if params.get('ends_at') and now >= params['ends_at']:
        return True
    if job['basis'] not in _CALLBACKS:
        return False
    if job['state'] == 'dispatched':
        sent_deadline = dispatch_deadline(db, job)
        if sent_deadline and now >= sent_deadline:
            return True
    # Прогноз сверяет исходную договорённость с окном кампании и общим TIME.
    run = db.execute('''SELECT r.owner_id,r.campaign_id,c.spent FROM attempt_runs r
                        JOIN attempt_cards c ON c.run=r.id WHERE r.id=? AND c.contact_id=?''',
                     (job['run'], job['contact_id'])).fetchone()
    contact = _contact(db, run, job['contact_id'])
    instant = datetime.fromisoformat(now)
    forecast = admission_policy(db, job, contact, params, run['spent'], instant, forecast=True)
    deadline = forecast[1].get('D') if forecast else None
    return deadline is None or instant >= deadline


def return_job(db, job, params, now, *, cancel_slot=False):
    run, cid, jid = job['run'], job['contact_id'], job['job_id']
    release_reservation(db, job, now)
    plan = (cid, jid, job['plan_version'], run)
    current = db.execute('''SELECT 1 FROM active_plans
                            WHERE contact_id=? AND job_id=? AND plan_version=?
                            AND run_id=(SELECT run_id FROM attempt_runs WHERE id=?)''', plan).fetchone()
    expired = not cancel_slot and expired_for_return(db, job, params, now)
    remove = cancel_slot or expired or not current
    if remove:
        db.execute('DELETE FROM scheduler_state WHERE run=? AND job_id=?', (run, jid))
        action = 'complete' if cancel_slot else 'manager_review'
        db.execute("""UPDATE attempt_cards SET card=json_set(json_remove(card,'$.callback_at'),'$.action',?)
                      WHERE run=? AND contact_id=?""", (action, run, cid))
        if expired and not cancel_slot and job['basis'] in _CALLBACKS:
            db.execute("""UPDATE attempt_cards SET card=json_set(card,'$.urgent',json('true'))
                          WHERE run=? AND contact_id=?""", (run, cid))
        db.execute('''DELETE FROM active_plans WHERE contact_id=? AND job_id=? AND plan_version=?
                      AND run_id=(SELECT run_id FROM attempt_runs WHERE id=?)''', plan)
        db.execute("UPDATE attempt_jobs SET state='cancelled' WHERE run=? AND job_id=?", (run, jid))


def _admit(db, job, card):
    aid = job['attempt_id'] or uuid4().hex
    run, cid = job['run'], job['contact_id']
    if job['attempt_id'] is None:
        db.execute('''INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,
                      previous_action,status) VALUES (?,?,?,?,?,?,'queued')''',
                   (aid, run, job['job_id'], cid, card['line'], card['action']))
    else:
        db.execute("""UPDATE attempts SET status='queued',line_id=NULL,dispatch_result=NULL,
                      previous_line=?,previous_action=?,dispatched_at=NULL,dispatch_deadline=NULL WHERE attempt_id=?""",
                   (card['line'], card['action'], aid))
    db.execute("UPDATE attempt_jobs SET attempt_id=?,state='admitted' WHERE run=? AND job_id=?",
               (aid, run, job['job_id']))
    _axes(db, run, cid, 'queued', None)
    return aid


def mark_dispatched(db, aid, now, deadline, line=None, result='unknown'):
    db.execute('''UPDATE attempts SET line_id=?,dispatch_result=?,dispatched_at=?,dispatch_deadline=?
                  WHERE attempt_id=?''', (line, result, now, deadline, aid))
    db.execute("UPDATE attempt_jobs SET state='dispatched' WHERE attempt_id=?", (aid,))


def _promise_rules(db, contact, params):
    """Use only the run's immutable publication, never an inbound card's rules."""
    if 'snapshot_id' not in params:
        return None
    sid = params['snapshot_id']
    row = db.execute('SELECT body FROM config_snapshots WHERE snapshot_id=? AND owner_id=?',
                     (sid, contact['owner_id'])).fetchone()
    view = json.loads(row[0]) if row else {}
    if (not _id(sid) or view.get('snapshot_id') != sid or view.get('campaign_id') != contact['campaign_id']
            or any(view.get(k) != params[k] for k in ('manager_id', 'manager_version', 'config_version')
                   if k in params)):
        raise ValueError('promise.snapshot')
    blocks = view['blocks']
    validate_funnel(blocks['schema'], blocks['funnel'])
    return blocks['funnel']


def _promise_card(db, contact, params, data, spent, now):
    card = data['card']
    card.pop('time_agreement', None)
    agreement = data.get('agreement')
    if not isinstance(agreement, dict):
        agreement = {}
    funnel = _promise_rules(db, contact, params)
    busy = spoken_busy(funnel, card, reported=card.get('busy_reported'), line=card.get('line'))
    if busy:
        card['stage'] = promise_stage(funnel, card.get('stage'), busy=True,
                                      card=card, positions=card.get('positions'))

    def review(reason):
        card.pop('callback_at', None)
        card.update(action='manager_review', urgent=True, reason=reason)
        return 'review'

    revisions = agreement.get('revisions')
    if not isinstance(revisions, list) or not revisions or not all(isinstance(r, dict) for r in revisions):
        return review('busy_without_agreed_time' if busy else 'missing_agreement')
    last = revisions[-1]
    refs = ['readback_ref', 'confirmation_ref']
    if len(revisions) > 1 or 'change_ref' in last:
        refs.append('change_ref')
    if not all(_id(last.get(k)) for k in refs):
        return review('missing_evidence')
    try:
        agreed = datetime.fromisoformat(agreement.get('agreed_at'))
        due = utc(data.get('due_at'))
        callback = utc(card['callback_at']) if card.get('callback_at') is not None else due
    except (ValueError, TypeError, OverflowError):
        return review('invalid_time')
    delivery, settings = run_policy(params)
    facts = _bounds(db, dict(data, due_at=due), contact, params, {}, spent)
    # The card was already qualified before checking for missing agreement.
    facts.update(stage=card.get('stage'), positions=card.get('positions', []))
    if last.get('timezone') != (facts['contact_timezone'] or delivery.get('timezone')):
        return review('timezone_mismatch')
    result = build_promise(dict(agreement, agreed_at=agreed), delivery, settings, facts, datetime.fromisoformat(now))
    if result['decision'] == 'offer':
        return 'offer'
    if result['decision'] != 'schedule':
        return review(result['reason'])
    target = utc(result['T'])
    if (result['action'] != data['basis'] or card['action'] != result['action']
            or due != target or callback != target):
        return review('agreement_mismatch')
    proof = {k: last[k] for k in refs}
    proof.update(local_date=result['local_date'], local_time=last['local_time'], timezone=result['timezone'],
                 offset=result['offset'], agreed_at=utc(result['agreed_at']), T=target, D=utc(result['D']))
    card.update(callback_at=target, time_agreement=proof)
    return 'applied'


def _create_job(db, row, params, data, now):
    run, jid = row['id'], data.get('job_id')
    cid, basis = data.get('contact_id'), data.get('basis')
    if type(cid) is not int or cid not in params['selection']:
        return 'forbidden'
    contact = _contact(db, row, cid)
    if blocked(contact):
        return 'blocked'
    card = data.get('card')
    if not _id(jid) or not isinstance(card, dict) or basis not in ('initial', *_CALLBACKS):
        return 'invalid'
    plan = _integer(data.get('plan_version'), 'plan_version')
    if plan >= 2**63 or card.get('contact_id', cid) != cid:
        return 'invalid'
    card.setdefault('line', 'queued')
    card.setdefault('action', None)
    if (card['line'] not in ('queued', *_TERMINAL)
            or (basis == 'initial' and card['action'] is not None)):
        return 'invalid'
    if db.execute('SELECT 1 FROM attempt_cards WHERE run=? AND contact_id=?', (run, cid)).fetchone():
        return 'conflict'
    if db.execute('SELECT 1 FROM attempt_jobs WHERE run=? AND (contact_id=? OR job_id=?)',
                  (run, cid, jid)).fetchone():
        return 'conflict'
    active = db.execute('SELECT * FROM active_plans WHERE contact_id=? OR job_id=?', (cid, jid)).fetchall()
    if active:
        if len(active) != 1 or any(active[0][k] != v for k, v in (
                ('contact_id', cid), ('run_id', row['run_id']), ('job_id', jid), ('plan_version', plan))):
            return 'conflict'
    outcome = 'applied'
    if basis in _CALLBACKS:
        outcome = _promise_card(db, contact, params, data, active[0]['spent'] if active else 0, now)
        if outcome == 'offer':
            return outcome
        if outcome == 'review' and active:
            db.execute('DELETE FROM active_plans WHERE contact_id=? AND run_id=? AND job_id=? AND plan_version=?',
                       (cid, row['run_id'], jid, plan))
    db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES (?,?,?)', (run, cid, json.dumps(card)))
    if outcome == 'review':
        return outcome
    due = card['callback_at'] if basis in _CALLBACKS else utc(data.get('due_at'))
    if not active:
        db.execute('INSERT INTO active_plans(contact_id,run_id,job_id,plan_version) VALUES (?,?,?,?)',
                   (cid, row['run_id'], jid, plan))
    _new_job(db, run, jid, cid, basis, due, plan)
    return 'applied'


def _attempt_disputed(db, attempt_id):
    return db.execute("SELECT 1 FROM attempt_events WHERE attempt_id=? AND outcome='reconcile' LIMIT 1",
                      (attempt_id,)).fetchone() is not None


def _cancel_proven(db, job, data):
    if data.get('proven') is not True or _attempt_disputed(db, job['attempt_id']):
        return False
    # Записанное намерение шлюза могло уйти даже без ответа. Компенсация
    # возможна только в самом dispatch до вызова dial, не по флагу команды.
    if db.execute('''SELECT 1 FROM dispatch_receipts JOIN attempt_events USING(event_id)
                     WHERE attempt_id=? AND outcome='applied' ''', (job['attempt_id'],)).fetchone():
        return False
    attempt = db.execute('SELECT line_id FROM attempts WHERE attempt_id=?', (job['attempt_id'],)).fetchone()
    if not attempt:
        return False
    key = job['run'], job['job_id']
    if 'line_id' in data and (not _id(data['line_id']) or data['line_id'] != attempt['line_id']):
        return False
    if 'claim_version' in data:
        return type(data['claim_version']) is int
    # Линия уникальна в запуске. Старый формат без поколения однозначен только до первой отмены.
    return 'line_id' in data or not db.execute('''SELECT 1 FROM attempt_events WHERE run=?
        AND json_extract(request,'$.payload.job_id')=? AND kind='cancel_before_start'
        AND outcome='applied' LIMIT 1''', key).fetchone()


def _change_pause(db, row, kind, data, now):
    level = data.get('level', 'run')
    manager = json.loads(row['settings']).get('manager_id')
    if level not in ('run', 'campaign', 'manager'):
        return 'invalid'
    if data.get('manager_id', manager) != manager or (level == 'manager' and not manager):
        return 'blocked'
    stopping = kind == 'pause'
    if (level in pauses(db, row)) == stopping:
        return 'blocked'
    if level == 'run':
        db.execute('UPDATE attempt_runs SET state=? WHERE id=?', ('paused' if stopping else 'running', row['id']))
        affected = [row]
    else:
        target = manager if level == 'manager' else row['campaign_id']
        key = row['owner_id'], level, target
        if stopping:
            db.execute('INSERT INTO scope_pauses VALUES (?,?,?)', key)
        else:
            db.execute('DELETE FROM scope_pauses WHERE owner_id=? AND level=? AND target=?', key)
        field = "json_extract(settings,'$.manager_id')" if level == 'manager' else 'campaign_id'
        affected = db.execute(f'SELECT * FROM attempt_runs WHERE owner_id=? AND {field}=?',
                              (row['owner_id'], target)).fetchall()
    for peer in affected:
        run = peer['id']
        params = json.loads(peer['settings'])
        jobs = db.execute('''SELECT * FROM attempt_jobs WHERE run=? AND
                             (state='dispatched' OR (? AND state IN ('reserved','admitted')))''',
                          (run, stopping)).fetchall()
        for job in jobs:
            if job['state'] == 'dispatched':
                review_dispatched(db, job, _slot(db, job, params), now)
            else:
                return_job(db, job, params, now)
        db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=?', (run,))
    for peer in affected:
        # Включаем и обещания, чей обратимый резерв только что сняла пауза.
        waiting = db.execute('''SELECT j.* FROM attempt_jobs j JOIN active_plans p
                                ON p.contact_id=j.contact_id AND p.job_id=j.job_id
                                AND p.plan_version=j.plan_version AND p.run_id=?
                                WHERE j.run=? AND j.state IN ('waiting','held') AND j.basis IN (?,?)''',
                             (peer['run_id'], peer['id'], *_CALLBACKS)).fetchall()
        for job in waiting:
            recheck_promise(db, peer, job, json.loads(peer['settings']), datetime.fromisoformat(now))
    return 'applied'


def _command(db, row, kind, data, now):
    run = row['id']
    params = json.loads(row['settings'])
    if kind in ('pause', 'resume'):
        return _change_pause(db, row, kind, data, now)
    if kind == 'create_job':
        return _create_job(db, row, params, data, now)
    if kind == 'set_limit':
        key = data.get('resource_key')
        if not _id(key) or not db.execute('SELECT 1 FROM run_resources WHERE run=? AND resource_key=?',
                                          (run, key)).fetchone():
            return 'blocked'
        return set_limit(db, key, data.get('limit'), data.get('resource_version'), now)['outcome']
    jid = data.get('job_id')
    if not _id(jid):
        return 'invalid'
    job = db.execute('SELECT * FROM attempt_jobs WHERE run=? AND job_id=?', (run, jid)).fetchone()
    if not job:
        return 'blocked'
    cid, state = job['contact_id'], job['state']
    item = db.execute('SELECT * FROM attempt_cards WHERE run=? AND contact_id=?', (run, cid)).fetchone()
    card = json.loads(item['card'])
    if kind in ('release', 'cancel_before_start', 'admit', 'dispatch'):
        current = db.execute('''SELECT s.reservation_id,s.claim_version,s.admission_version,
                                       s.admission_version AS reservation_version,p.check_id
                                FROM reservations s JOIN reservation_progress p USING(run,reservation_id,admission_version)
                                WHERE run=? AND job_id=? AND released_at IS NULL''', (run, jid)).fetchone()
        if not current or current['reservation_id'] != job['reservation_id']:
            return 'blocked'
        if current['check_id'] and kind in ('admit', 'dispatch'):
            return 'blocked'
        for key in ('reservation_id', 'claim_version', 'admission_version', 'reservation_version'):
            if key in data and (type(data[key]) is not type(current[key]) or data[key] != current[key]):
                return 'blocked'
    if kind == 'release':
        return release(db, row, job, data.get('reservation_id'), data.get('claim_version'), now)
    if kind == 'cancel_before_start':
        if not _cancel_proven(db, job, data):
            return 'blocked'
        if state == 'cancelled':
            # Отказ уже снял план. Подтверждаем только остановку переданной команды.
            updated = db.execute("""UPDATE attempts SET status='cancelled'
                                    WHERE attempt_id=? AND run=? AND job_id=? AND status='queued'
                                      AND dispatched_at IS NOT NULL AND started_at IS NULL AND ended_at IS NULL""",
                                 (job['attempt_id'], run, jid))
            if not updated.rowcount:
                return 'blocked'
            close_places(db, job, now)
            return 'applied'
        if state not in ('admitted', 'dispatched'):
            return 'blocked'
        return_job(db, job, params, now)
        if job['basis'] in _CALLBACKS:
            recheck_promise(db, row, job, params, datetime.fromisoformat(now))
        return 'applied'
    if kind == 'cancel_slot':
        if job['basis'] not in _CALLBACKS or state not in ('waiting', 'held', 'reserved', 'admitted'):
            return 'blocked'
        return_job(db, job, params, now, cancel_slot=True)
        return 'applied'
    if {'reserve': 'waiting', 'admit': 'reserved', 'dispatch': 'admitted'}.get(kind) != state:
        return 'blocked'
    recipient = _contact(db, row, cid)
    if not recipient or blocked(recipient):
        if recipient and recipient['refusal_pending'] and job['basis'] in _CALLBACKS:
            recheck_promise(db, row, job, params, datetime.fromisoformat(now))
        return 'blocked'
    if kind == 'reserve':
        if any(k in data and data[k] != params.get(k) for k in ('manager_id', 'did', 'profile_id')):
            return 'blocked'
        return reserve(db, row, job, data.get('reservation_id'), now, data)
    # Локальная имитация старых запусков не заменяет шлюз опубликованного снимка.
    if 'snapshot_id' in params:
        return 'blocked'
    if 'manager_id' in params and not owns(db, job, recipient):
        return 'blocked'
    unavailable = pauses(db, row) or now < params['starts_at'] or card.get('activity') != 'active'
    instant = datetime.fromisoformat(now)
    admission = admission_policy(db, job, recipient, params, item['spent'], instant)
    if admission is None:
        return 'blocked'
    policy, timing = admission
    if unavailable or now < job['due_at']:
        # Невозможность успеть может быть известна ещё до T.
        if job['basis'] in _CALLBACKS and timing['reason']:
            scope = {k: row[k] for k in ('owner_id', 'campaign_id', 'run_id')}
            tick(db, scope, jid, *policy, instant)
        return 'blocked'
    resources = resource_facts(policy[2], data)
    policy[2].update(resources)
    if (timing['dial_not_before'] != instant or (recipient['holder'] is not None and not owns(db, job, recipient))
            or not resources_ready(resources)):
        scope = {k: row[k] for k in ('owner_id', 'campaign_id', 'run_id')}
        if tick(db, scope, jid, *policy, instant)['decision'] != 'ready':
            return 'blocked'
    elif _needs_reconciliation(db, job, params):
        return 'blocked'
    if kind == 'admit' and state == 'reserved':
        _admit(db, job, card)
    elif kind == 'dispatch' and state == 'admitted':
        line, result = data.get('line_id'), data.get('result')
        if not _id(line) or result not in ('accepted', 'unknown'):
            return 'invalid'
        if db.execute("SELECT 1 FROM attempt_events WHERE run=? AND line_id=? AND kind='dispatch' AND outcome='applied'",
                      (run, line)).fetchone():
            return 'conflict'
        deadline = utc(timing['D']) if timing.get('D') else None
        mark_dispatched(db, job['attempt_id'], now, deadline, line, result)
    else:
        return 'blocked'
    return 'applied'


def _retry_due(params, status, ended):
    field = status + '_minutes'
    return utc(_deadline(datetime.fromisoformat(ended), params[field], field))


def _finish(db, a, job, params, status, ended, now, scope):
    run, cid = a['run'], a['contact_id']
    db.execute("UPDATE attempt_jobs SET state='finished' WHERE attempt_id=?", (a['attempt_id'],))
    plan = db.execute('''SELECT * FROM active_plans WHERE contact_id=? AND run_id=? AND job_id=?
                         AND plan_version=?''', (cid, scope['run_id'], a['job_id'], job['plan_version'])).fetchone()
    if not plan:
        return 'manager_review'
    if (status in ('busy', 'no_answer') and plan['spent'] < params['attempt_limit'] and not _attempt_disputed(db, a['attempt_id'])
            and not blocked(_contact(db, scope, cid))):
        due = _retry_due(params, status, ended)
        if not params.get('ends_at') or max(due, now) < params['ends_at']:
            jid = uuid4().hex
            _new_job(db, run, jid, cid, 'retry', due, plan['plan_version'] + 1)
            db.execute('UPDATE active_plans SET job_id=?,plan_version=plan_version+1 WHERE contact_id=?', (jid, cid))
            retry = db.execute('SELECT * FROM attempt_jobs WHERE run=? AND job_id=?', (run, jid)).fetchone()
            forecast = admission_policy(db, retry, _contact(db, scope, cid), params, plan['spent'],
                                        datetime.fromisoformat(now), forecast=True)
            if forecast and forecast[1]['reason'] not in ('run_end', 'window', 'attempt_limit'):
                return 'retry'
            db.execute('DELETE FROM attempt_jobs WHERE run=? AND job_id=?', (run, jid))
    db.execute('DELETE FROM active_plans WHERE contact_id=?', (cid,))
    return 'manager_review'


def _sequence_conflict(db, run, aid, line, seq, eid):
    # Если хотя бы один кадр опирается на sequence вместо ID, номер
    # должен быть уникален и среди неприменённых событий этой линии.
    rows = db.execute('''SELECT request FROM attempt_events
                         WHERE run=? AND attempt_id=? AND line_id=? AND kind='on_call_event'
                           AND json_type(request,'$.sequence')='integer'
                           AND json_extract(request,'$.sequence')=?''', (run, aid, line, seq))
    return any(not _id(eid) or not _id(json.loads(request).get('event_id'))
               for (request,) in rows)


def _check_terminal(db, a, status, at, seq):
    # Порядок фактов, а не доставки: старт → гудки → исход → конец линии.
    if not a['started_at'] or at < (a['ringing_at'] or a['started_at']):
        return 'reconcile'
    facts = db.execute('''SELECT json_extract(request,'$.status'), occurred_at,
                                 json_extract(request,'$.sequence')
                          FROM attempt_events WHERE run=? AND attempt_id=? AND line_id=?
                            AND kind='on_call_event' AND (outcome='applied' OR
                              (outcome='duplicate' AND json_extract(request,'$.status')='answered'))''',
                       (a['run'], a['attempt_id'], a['line_id']))
    repeated = False
    for kind, when, number in facts:
        numbered = seq is not None and number is not None
        if kind == status:
            # ANSWER и Up могут независимо свидетельствовать об одном соединении.
            if status != 'answered' and at != when:
                return 'reconcile'
            if numbered and ((at < when and seq >= number) or (at > when and seq <= number)):
                return 'reconcile'
            repeated = True
        elif kind == 'line_ended':
            if at > when or (numbered and seq >= number):
                return 'reconcile'
        elif kind in _TERMINAL and status != 'line_ended':
            return 'reconcile'
        elif at < when or (numbered and seq <= number):
            return 'reconcile'
    if repeated:
        return 'duplicate'


def _transition(db, a, params, event, at, now):
    status, seq = event.get('status'), event.get('sequence')
    old, aid = a['status'], a['attempt_id']
    run, cid = a['run'], a['contact_id']
    if old == 'cancelled' or not a['dispatched_at'] or at < a['dispatched_at'] or at > now:
        return 'reconcile'
    if status in ('progress', 'requested', 'timeout', 'disconnected'):
        # Ключ и тело уже проверены. Сохраняем их и для обратного порядка доставки.
        return 'ignored'
    if status not in ('dial_started', 'ringing', 'line_ended', *_TERMINAL):
        return 'reconcile'
    job = db.execute('SELECT * FROM attempt_jobs WHERE attempt_id=?', (aid,)).fetchone()
    # Снятие плана не отменяет факты текущей линии и не разрешает повтор.
    cancelled = job['state'] == 'cancelled'
    if status == 'ringing' and (old in _TERMINAL or a['ended_at']):
        return 'late'
    if status in (*_TERMINAL, 'line_ended'):
        decision = _check_terminal(db, a, status, at, seq)
        if decision:
            return decision
        if status == 'line_ended':
            # Конец и исход доставляются в любом порядке. Не придумывать
            # недозвон, не менять последовательность ещё не полученного исхода.
            db.execute('UPDATE attempts SET ended_at=? WHERE attempt_id=?', (at, aid))
            db.execute('''UPDATE recipients SET last_ended_at=? WHERE recipient_id=
                          (SELECT recipient_id FROM campaign_contacts WHERE contact_id=?)
                          AND (last_ended_at IS NULL OR last_ended_at<?)''', (at, cid, at))
            if old in _ENDED and not cancelled:
                action = _finish(db, a, job, params, old, at, now, event['scope'])
                _axes(db, run, cid, old, action)
            return 'applied'
    elif status == 'dial_started' and a['started_at']:
        return 'duplicate' if at == a['started_at'] else 'reconcile'
    elif status == old:
        return 'duplicate'
    elif seq is not None and a['sequence'] is not None and seq <= a['sequence']:
        return 'reconcile'
    action = 'manager_review' if cancelled else None
    if status == 'dial_started' and old == 'queued':
        deadline = a['dispatch_deadline']
        if not deadline and job['basis'] in _CALLBACKS:
            # В v15 отказ мог удалить снимок допуска. Согласованный D —
            # верхняя граница: до неё нельзя исключить более короткий допуск.
            deadline, = db.execute("""SELECT json_extract(card,'$.time_agreement.D')
                                      FROM attempt_cards WHERE run=? AND contact_id=?""", (run, cid)).fetchone()
            if not deadline or at < deadline:
                return 'reconcile'
        status = 'dialing'
        db.execute('UPDATE attempts SET started_at=? WHERE attempt_id=?', (at, aid))
        db.execute('UPDATE attempt_runs SET spent=spent+1 WHERE id=?', (run,))
        db.execute('UPDATE attempt_cards SET spent=spent+1 WHERE run=? AND contact_id=?', (run, cid))
        db.execute('''UPDATE active_plans SET spent=spent+1 WHERE contact_id=? AND job_id=? AND plan_version=?
                      AND run_id=(SELECT run_id FROM attempt_runs WHERE id=?)''',
                   (cid, job['job_id'], job['plan_version'], run))
        if not cancelled:
            db.execute("UPDATE attempt_jobs SET state='started' WHERE attempt_id=?", (aid,))
        if deadline and at >= deadline:
            # Поздний факт расходует попытку, даже если команда была своевременной.
            db.execute('DELETE FROM active_plans WHERE contact_id=? AND job_id=? AND plan_version=? AND run_id=?',
                       (cid, job['job_id'], job['plan_version'], event['scope']['run_id']))
            db.execute("""UPDATE attempt_cards SET card=json_set(json_remove(card,'$.callback_at'),
                          '$.stop_requested',json('true'),
                          '$.urgent',json('true'),'$.violation','late_start') WHERE run=? AND contact_id=?""",
                       (run, cid))
    elif old not in ('dialing', 'ringing'):
        return 'reconcile'
    elif status == 'ringing':
        if at < a['started_at']:
            return 'reconcile'
        db.execute('UPDATE attempts SET ringing_at=? WHERE attempt_id=?', (at, aid))
    elif status == 'answered':
        if cancelled:
            return 'reconcile'
        db.execute('INSERT INTO attempt_calls VALUES (?,?,?,?,?)', (uuid4().hex, run, aid, cid, at))
        db.execute("UPDATE attempt_jobs SET state='connected' WHERE attempt_id=?", (aid,))
    elif status in _ENDED:
        if a['ended_at'] and not cancelled:
            action = _finish(db, a, job, params, status, a['ended_at'], now, event['scope'])
    else:
        return 'reconcile'
    if job['basis'] in _CALLBACKS and db.execute("""SELECT 1 FROM attempt_cards
            WHERE run=? AND contact_id=? AND (json_extract(card,'$.violation')='late_start'
                OR json_extract(card,'$.action')='manager_review')""",
            (run, cid)).fetchone():
        action = 'manager_review'
    db.execute('UPDATE attempts SET status=?,sequence=coalesce(?,sequence) WHERE attempt_id=?', (status, seq, aid))
    _axes(db, run, cid, status, action)
    return 'applied'


def _dispatch_event(db, run, job_id):
    # Выбрать поколение до commit: после него тот же ID может быть выдан снова.
    event = db.execute('''SELECT e.event_id FROM attempt_events e JOIN attempts a USING(attempt_id)
        WHERE a.run=? AND a.job_id=? AND e.kind='dispatch' AND e.outcome='applied'
        ORDER BY e.rowid DESC LIMIT 1''', (run, job_id)).fetchone()
    return event and event[0]


class AttemptStore(LocalStore):
    def __init__(self, path, clock):
        super().__init__(path)
        self._clock = clock

    def _run(self, scope):
        return self._db.execute('''SELECT * FROM attempt_runs WHERE owner_id=:owner_id
                                   AND campaign_id=:campaign_id AND run_id=:run_id''', scope).fetchone()

    def snapshot(self, actor, scope):
        if not _authorized(actor, scope):
            return forbidden()
        with self._db as db:
            db.execute('BEGIN')
            row = self._run(scope)
            if not row:
                return forbidden()
            levels = pauses(db, row)
            run = dict(json.loads(row['settings']), run_id=row['run_id'], spent=row['spent'],
                       pauses=levels, state='paused' if levels else 'running')
            overlap = [dict(p) for p in db.execute('''SELECT p.contact_id,p.run_id,p.job_id
                       FROM json_each(?, '$.selection') s JOIN active_plans p ON p.contact_id=s.value
                       JOIN campaign_contacts c USING(contact_id) JOIN recipients r USING(recipient_id)
                       WHERE r.owner_id=? AND c.campaign_id=? AND p.run_id<>? ORDER BY s.key''',
                       (row['settings'], row['owner_id'], row['campaign_id'], row['run_id']))]

            def rows(table):
                result = []
                for record in db.execute(f'SELECT * FROM {table} WHERE run=? ORDER BY rowid', (row['id'],)):
                    result.append({k: record[k] for k in record.keys() if k != 'run'})
                return result

            cards = [dict(json.loads(c['card']), contact_id=c['contact_id']) for c in rows('attempt_cards')]
            journal = rows('attempt_events')
            reasons = dict(db.execute('''SELECT event_id,reason FROM dispatch_receipts
                                        JOIN attempt_events USING(event_id) WHERE run=?''', (row['id'],)))
            for entry in journal:
                entry['request'] = json.loads(entry['request'])
                if entry['occurred_at'] == '':
                    entry['occurred_at'] = None
                if entry['event_id'] in reasons:
                    entry['reason'] = reasons[entry['event_id']]
            reservations = rows('reservations')
            for entry in reservations:
                entry['snapshot'] = json.loads(entry['snapshot'])
            decisions = [d for d in rows('admission_decided') if d['reason'] != 'stale_timer']
            versions = dict(db.execute('''SELECT event_id,versions FROM admission_versions
                                          JOIN admission_decided USING(event_id) WHERE run=?''', (row['id'],)))
            for entry in decisions:
                entry['versions'] = json.loads(versions.get(entry['event_id'], '{}'))
            return dict(version=row['version'], run=run, cards=cards, jobs=rows('attempt_jobs'), already_in_work=overlap,
                        reservations=reservations, resources=balances(db, row['id']), admission_decisions=decisions,
                        attempts=rows('attempts'), calls=rows('attempt_calls'), journal=journal)

    def _record(self, row, kind, outcome, key, request, received, aid=None, line=None, *, at=None):
        version = row['version']
        if outcome in ('applied', 'review'):
            version += 1
            # Вложенные проверки и ресурсные операции относятся к одной версии команды.
            self._db.execute('UPDATE attempt_runs SET version=? WHERE id=?', (version, row['id']))
        eid = uuid4().hex
        if at is None:
            at = utc(json.loads(request).get('occurred_at'))
        self._db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,
                            received_at,applied_at,request_key,request,attempt_id,line_id)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                         (eid, row['id'], version, kind, outcome, at, received, utc(self._clock()),
                          key, request, aid, line))
        return dict(event_id=eid, outcome=outcome, version=version)

    def _prior(self, row, key):
        return self._db.execute('SELECT * FROM attempt_events WHERE run=? AND request_key=?',
                                (row['id'], key)).fetchone()

    def execute(self, actor, command):
        scope = command.get('scope')
        if not _authorized(actor, scope):
            return forbidden()
        received = utc(self._clock())
        kind, key = command.get('kind'), command.get('command_id')
        expected, data = command.get('expected_version'), command.get('payload')
        if not _id(kind) or not _id(key) or type(expected) is not int or expected < 0 or not isinstance(data, dict):
            raise ValueError('Некорректная команда запуска')
        if any(data.get(k, v) != v for k, v in scope.items()):
            return forbidden()
        key = 'command:' + key
        request = json.dumps(command, sort_keys=True, allow_nan=False)
        data = json.loads(request)['payload']
        with self._db as db:
            begin_write(db)
            row = self._run(scope)
            if row is None:
                if kind != 'create_run':
                    return forbidden()
                if expected != 0:
                    return dict(outcome='stale', version=0, event_id=None)
                selection = data.get('selection')
                if (not isinstance(selection, list) or not selection
                        or any(not _contact(db, scope, cid) for cid in selection)):
                    return forbidden()
                if len(set(selection)) != len(selection):
                    raise ValueError('selection')
                db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                              VALUES (:owner_id,:campaign_id,:run_id,:settings,'running')''',
                           dict(scope, settings=json.dumps(_settings(data))))
                row = self._run(scope)
                bind(db, row)
                outcome = 'applied'
            else:
                prior = self._prior(row, key)
                if prior:
                    if prior['request'] != request:
                        return dict(outcome='conflict', version=row['version'], event_id=None)
                    return {k: prior[k] for k in ('event_id', 'version', 'outcome')}
                outcome = 'stale' if expected != row['version'] else _command(db, row, kind, data, utc(self._clock()))
                if outcome == 'blocked':
                    row = self._run(scope)
            line = data.get('line_id') if kind == 'dispatch' and outcome == 'applied' else None
            receipt = self._record(row, kind, outcome, key, request, received, line=line)
            retired = None
            if kind == 'cancel_before_start' and outcome == 'applied':
                retired = _dispatch_event(db, row['id'], data['job_id'])
        if retired:
            from .dispatch import retire_line
            retire_line(db, retired)
        return receipt

    def on_call_event(self, actor, event):
        from .completion import line_applied, line_generation

        scope = event.get('scope')
        if not _authorized(actor, scope):
            return forbidden()
        received = utc(self._clock())
        request = json.dumps(event, sort_keys=True, allow_nan=False)
        aid, line = event.get('attempt_id'), event.get('line_id')
        with handoff, self._db as db:
            begin_write(db)
            row = self._run(scope)
            if not row or not _id(aid) or not _id(line):
                return forbidden()
            params = json.loads(row['settings'])
            if any(params[k] != event.get(k) for k in ('source', 'profile_id')):
                return forbidden()
            # При повторном admit линия меняется, но попытка у задания одна.
            a = db.execute('''SELECT a.*,e.event_id FROM attempts a JOIN attempt_events e ON e.run=a.run
                              AND json_extract(e.request,'$.payload.job_id')=a.job_id
                              WHERE a.run=? AND a.attempt_id=? AND e.line_id=?
                                AND e.kind='dispatch' AND e.outcome='applied' ''',
                           (row['id'], aid, line)).fetchone()
            unbound = None
            if not a and event.get('status') == 'dial_started':
                # Потерян ответ dial. Только однозначное поколение и новая
                # линия могут быть связаны по проверенному факту старта.
                a = db.execute('''SELECT a.*,e.event_id FROM attempts a JOIN attempt_events e USING(attempt_id)
                    JOIN dispatch_receipts d USING(event_id)
                    JOIN reservations s ON s.run=a.run AND s.job_id=a.job_id AND s.released_at IS NULL
                        AND s.reservation_id=json_extract(e.request,'$.payload.reservation_id')
                        AND s.admission_version=json_extract(e.request,'$.payload.admission_version')
                    WHERE a.run=? AND a.attempt_id=? AND a.status='queued' AND a.line_id IS NULL
                    AND e.outcome='applied' AND e.line_id IS NULL AND a.dispatch_result='unknown' ''',
                    (row['id'], aid)).fetchone()
                if a:
                    # У старых передач должны быть отдельная линия и доказанная
                    # отмена. Без них оставляем событие в журнале для сверки.
                    ambiguous = db.execute('''SELECT 1 FROM attempt_events p WHERE p.run=?
                        AND p.kind='dispatch' AND p.outcome='applied' AND p.event_id<>?
                        AND (p.line_id=? OR (p.attempt_id=? AND (p.line_id IS NULL OR NOT EXISTS (
                            SELECT 1 FROM attempt_events c WHERE c.run=p.run AND c.kind='cancel_before_start'
                            AND c.outcome='applied' AND c.version>p.version AND c.version<=?
                            AND json_extract(c.request,'$.payload.job_id')=?)))) LIMIT 1''',
                        (row['id'], a['event_id'], line, aid, row['version'], a['job_id'])).fetchone()
                    if not ambiguous:
                        unbound = a['event_id']
            if not a:
                return forbidden()
            seq, eid = event.get('sequence'), event.get('event_id')
            valid_seq = type(seq) is int and 0 <= seq < 2**63
            key = None
            if _id(eid) or valid_seq:
                key = json.dumps([line, 'id', eid] if _id(eid) else [line, 'seq', seq])
            prior = self._prior(row, key)
            if prior and prior['request'] == request:
                return {k: prior[k] for k in ('event_id', 'version', 'outcome')}
            generation = line_generation(db, row, a, event)
            if not generation:
                return forbidden()
            try:
                at = utc(event.get('occurred_at'))
            except (ValueError, OverflowError):
                # В существующей схеме NOT NULL. Пустая отметка означает
                # отсутствие времени факта; исходное значение остаётся в request.
                at = ''
            if prior:
                # Ключ принадлежит первому телу, даже если оно было отклонено.
                key = None
            if key is None or (seq is not None and not valid_seq) or (eid is not None and not _id(eid)):
                outcome = 'reconcile'
            elif not at or (not unbound and line != a['line_id']):
                outcome = 'reconcile'
            elif valid_seq and _sequence_conflict(db, row['id'], aid, line, seq, eid):
                outcome = 'reconcile'
            else:
                outcome = _transition(db, a, params, event, at, received)
            if unbound and outcome == 'applied':
                db.execute('UPDATE attempt_events SET line_id=? WHERE event_id=?', (line, unbound))
                db.execute('UPDATE attempts SET line_id=? WHERE attempt_id=?', (line, aid))
            receipt = self._record(row, 'on_call_event', outcome, key, request, received, aid, line, at=at)
            if outcome == 'applied':
                line_applied(db, row, generation, received)
            late = (outcome == 'applied' and event['status'] == 'dial_started'
                    and a['dispatch_deadline'] and at >= a['dispatch_deadline'])
            if late:
                db.execute('''UPDATE dispatch_receipts SET stop_requested=1 WHERE event_id IN
                              (SELECT event_id FROM attempt_events WHERE attempt_id=? AND line_id=?)''', (aid, line))
        if outcome == 'applied' and event['status'] == 'line_ended':
            from .dispatch import retire_line
            retire_line(db, a['event_id'])
        elif outcome == 'ignored' and event['status'] == 'disconnected':
            from .dispatch import close_voice
            close_voice(db, a['event_id'])
        elif late or unbound:
            from .dispatch import service_line
            service_line(db, aid)
        return receipt
