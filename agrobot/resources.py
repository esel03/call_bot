"""Места и захват получателя. Изменения выполняются в транзакции команды запуска."""

import json
from dataclasses import dataclass
from datetime import datetime

from .commands import _contact, _id, blocked, utc
from .delivery import _DEFAULTS, _integer, _interval
from .funnel import _CALLBACKS
from .promises import prioritize


def _assignment(db, owner, campaign):
    # Неперенесённые реестры сохраняют прежнюю защиту первого назначения.
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='web_assignments'").fetchone():
        return None
    return db.execute("""SELECT new_manager,config_version FROM web_assignments
                         WHERE owner_id=? AND campaign_id=? ORDER BY config_version DESC LIMIT 1""",
                      (owner, campaign)).fetchone()


def _pinned_assignment(db, owner, campaign, params, move):
    from .publication import current_view, kb_pair

    manager, minimum = move
    if params.get('manager_id') != manager or not _id(params.get('snapshot_id')):
        return False
    saved = db.execute("""SELECT body FROM config_snapshots WHERE owner_id=? AND snapshot_id=?""",
                       (owner, params['snapshot_id'])).fetchone()
    if not saved:
        return False
    current = current_view(db, owner, campaign)
    view = json.loads(saved[0])
    if view.pop('snapshot_id', None) != params['snapshot_id']:
        return False
    reserved = view.pop('kb_versions', None)
    return (view == current and current['config_version'] >= minimum and current['manager_id'] == manager
            and reserved == kb_pair(db, owner, manager, campaign)
            and params.get('config_version') == current['config_version']
            and params.get('manager_version') == current['manager_version']
            and params.get('did') == current['did'] and params.get('delivery') == current['delivery']
            and params.get('profile_id') == current['delivery'].get('line_id'))


def bind(db, run):
    params = json.loads(run['settings'])
    owner, campaign = run['owner_id'], run['campaign_id']
    keys = {}
    limits = params.get('resource_limits', {})
    assigned = db.execute('''SELECT json_extract(settings,'$.manager_id'),settings FROM attempt_runs
                             WHERE owner_id=? AND campaign_id=? AND id<>?
                               AND json_extract(settings,'$.manager_id') IS NOT NULL ORDER BY id DESC LIMIT 1''',
                          (owner, campaign, run['id'])).fetchone()
    move = _assignment(db, owner, campaign)
    changed = assigned and assigned[0] != params.get('manager_id')
    if (move and not _pinned_assignment(db, owner, campaign, params, move)) or (changed and not move):
        raise ValueError('manager_id')
    weight = params['delivery'].get('weight', 1)
    if weight >= 2**63 or (assigned and not changed and json.loads(assigned[1])['delivery'].get('weight', 1) != weight):
        raise ValueError('delivery.weight')
    if {'manager_id', 'did', 'resource_limits'} & params.keys():
        if not isinstance(limits, dict) or not all(_id(params.get(k)) for k in ('manager_id', 'did')):
            raise ValueError('manager_id/did/resource_limits')
        manager = params['manager_id']
        keys = dict(platform='platform', compute='compute', owner=json.dumps(['owner', owner]))
        for kind, value in dict(manager=manager, campaign=campaign, did=params['did'], oats=params['profile_id']).items():
            keys[kind] = json.dumps([kind, owner, value])
        if limits.keys() - keys.keys():
            raise ValueError('resource_limits')
    if params.get('limit') is not None:
        keys['run'] = 'run:' + str(run['id'])
        limits['run'] = params['limit']
    for kind, key in keys.items():
        value = limits.get(kind)
        if value is not None and _integer(value, kind) >= 2**63:
            raise ValueError(kind)
        # Повторное открытие общего ресурса не меняет опубликованный предел.
        db.execute('INSERT OR IGNORE INTO resource_limits(resource_key,kind,capacity) VALUES (?,?,?)',
                   (key, kind, value))
        db.execute('INSERT INTO run_resources VALUES (?,?)', (run['id'], key))


def balances(db, run_id):
    return [dict(row) for row in db.execute('''SELECT l.resource_key,l.kind,l.capacity AS "limit",l.version,
        (SELECT count(*) FROM resource_places p JOIN reservations s USING(run,reservation_id,admission_version)
         WHERE p.resource_key=l.resource_key AND s.released_at IS NULL) AS used
        FROM run_resources b JOIN resource_limits l USING(resource_key)
        WHERE b.run=? ORDER BY l.resource_key''', (run_id,))]


def _remaining(rows):
    return {r['resource_key']: max(0, (r['limit'] or 0) - r['used']) for r in rows}


@dataclass
class PromiseForecast:
    """Входы одного допуска под handoff, до записи собственного намерения."""

    slots: list
    capacities: dict
    keys: tuple
    job_id: str
    promised: bool
    until: datetime | None = None

    def rank(self, now):
        eligible, changes = [], []
        for slot in self.slots:
            start, deadline, ready = slot['T'], slot['D'], slot['ready_at']
            if now >= deadline:
                continue
            if now < start:
                # Защита до T не требует свободного получателя. В T уже требует.
                lead = _interval(slot['protection_minutes'], 'protection_minutes')
                changes.append(start - lead if start - now > lead else start)
            elif ready is None:
                continue
            elif now < ready:
                changes.append(ready)
                continue
            else:
                changes.append(deadline)
            eligible.append(slot)
        self.until = min(changes, default=None)
        return prioritize(eligible, self.capacities, now)

    def allows(self, rank):
        if rank['order'] and rank['order'][0] != self.job_id:
            return False
        return self.promised or all(rank['remaining'][key] for key in self.keys)


def _promises(db, now, capacities, job, current, projecting):
    from .scheduler import _needs_reconciliation, admission_policy, pauses, resource_facts, resources_ready

    slots = []
    keys = tuple(capacities)
    # Снимок проверенного резерва остаётся кандидатом и после записи
    # намерения: в БД он уже dispatched и сам выглядит занятым вызовом.
    if current and job['state'] == 'reserved' and job['basis'] in _CALLBACKS:
        timing = current[2]
        if timing.get('D') and timing['dial_not_before'] == now:
            slots.append(dict(job_id=job['job_id'], state='waiting', action=job['basis'],
                              resources=list(capacities), T=datetime.fromisoformat(job['due_at']),
                              D=timing['D'], ready_at=now))
    for other in db.execute('''SELECT j.*,c.spent,r.owner_id,r.campaign_id,r.settings,r.state AS local_state
            FROM attempt_jobs j JOIN attempt_runs r ON r.id=j.run JOIN attempt_cards c USING(run,contact_id)
            WHERE j.state='waiting' AND j.basis IN (?,?)
              AND json_extract(c.card,'$.activity')='active' AND json_extract(r.settings,'$.manager_id') IS NOT NULL''',
            _CALLBACKS):
        if pauses(db, dict(other, state=other['local_state'])):
            continue
        contact = _contact(db, other, other['contact_id'])
        params = json.loads(other['settings'])
        if not contact or blocked(contact) or _needs_reconciliation(db, other, params):
            continue
        if current and (other['run'], other['job_id']) == (job['run'], job['job_id']):
            settings, facts, timing = current
        else:
            forecast = admission_policy(db, other, contact, params, other['spent'], now, forecast=True)
            if not forecast:
                continue
            (_, settings, facts), timing = forecast
        if facts.get('compatible', True) is not True or timing['reason'] or not timing.get('D'):
            continue
        start = datetime.fromisoformat(other['due_at'])
        ready = timing['dial_not_before']
        if projecting or start <= now:
            if ((contact['holder'] is not None and not owns(db, other, contact))
                    or not resources_ready(resource_facts(facts, {}))):
                ready = None
            if not projecting and start <= now and ready != now:
                continue
        places = _remaining(balances(db, other['run']))
        for key, free in places.items():
            capacities.setdefault(key, free)
        minutes = params.get('protection_minutes', _DEFAULTS['protection_minutes'])
        slots.append(dict(job_id=other['job_id'], state='waiting', action=other['basis'], resources=list(places),
                          T=start, D=timing['D'], ready_at=ready,
                          protection_minutes=settings['values'].get('protection_minutes', minutes)))
    return PromiseForecast(slots, capacities, keys, job['job_id'], job['basis'] in _CALLBACKS)


def availability(db, run, job, now, *, current=None, own_places=(), ceilings=None):
    from .scheduler import run_priority

    now = datetime.fromisoformat(utc(now))
    rows = balances(db, run['id'])
    # Только места проверенного поколения. Вычитаем до ограничения снизу,
    # иначе переполненный ресурс выглядел бы как последнее свободное место.
    for row in rows:
        if ceilings and row['kind'] in ceilings and row['limit'] is not None:
            row['limit'] = min(row['limit'], ceilings[row['kind']])
        if row['resource_key'] in own_places:
            row['used'] -= 1
    remaining = _remaining(rows)
    params = json.loads(run['settings'])
    fallback = len(params['selection'])
    if 'manager_id' in params:
        if len(rows) != 7 + int(params.get('limit') is not None):
            return dict(free=0, remaining=remaining, limiter='missing_resource', priority=False, versions={})
        forecast = _promises(db, now, remaining.copy(), job, current, bool(own_places))
        rank = forecast.rank(now)
    else:
        key = 'run:' + str(run['id'])
        protection = params.get('protection_minutes', _DEFAULTS['protection_minutes'])
        rank = run_priority(db, run, params, job, now, remaining.get(key, fallback), protection, current)
        if job['basis'] not in _CALLBACKS:
            fallback = rank['remaining']['run']
            if key in remaining:
                remaining[key] = fallback
            if current:
                for resource in current[1]['resources']:
                    remaining.setdefault(resource, rank['remaining'].get(resource, 0))
    priority = not rank['order'] or rank['order'][0] == job['job_id']
    if 'manager_id' in params and job['basis'] not in _CALLBACKS:
        remaining = {k: rank['remaining'][k] for k in remaining}
    limiter = min(remaining, key=remaining.get, default=None)
    result = dict(free=remaining.get(limiter, fallback), remaining=remaining,
                  limiter=limiter, priority=priority, versions={r['resource_key']: r['version'] for r in rows})
    if own_places and 'manager_id' in params:
        result['forecast'] = forecast
    return result


def owns(db, job, contact):
    return contact['holder'] == job['contact_id'] and db.execute('''SELECT 1 FROM reservations
        WHERE run=? AND job_id=? AND reservation_id=? AND claim_version=? AND released_at IS NULL''',
        (job['run'], job['job_id'], job['reservation_id'], contact['claim_version'])).fetchone() is not None


def reserve(db, run, job, reservation_id, now, updates=None):
    from .scheduler import admission_policy, advance_queue, pauses, resource_facts, tick

    if not db.in_transaction:
        raise RuntimeError('reserve requires a write transaction')
    now = datetime.fromisoformat(utc(now))
    rid, jid = run['id'], job['job_id']
    run = db.execute('SELECT * FROM attempt_runs WHERE id=? AND version=?', (rid, run['version'])).fetchone()
    if not run:
        return 'stale'
    params = json.loads(run['settings'])
    move = _assignment(db, run['owner_id'], run['campaign_id'])
    if move and (move[0] != params.get('manager_id') or type(params.get('config_version')) is not int
                 or params['config_version'] < move[1]):
        return 'blocked'
    snapshot_id = params.get('snapshot_id')
    if updates and 'snapshot_id' in updates:
        snapshot_id = updates['snapshot_id']
        if 'snapshot_id' not in params or not _id(snapshot_id):
            return 'invalid'
        config = db.execute('SELECT body FROM config_snapshots WHERE owner_id=? AND snapshot_id=?',
                            (run['owner_id'], snapshot_id)).fetchone()
        if not config:
            return 'blocked'
        view = json.loads(config[0])
        if (view.get('campaign_id') != run['campaign_id'] or view.get('manager_id') != params.get('manager_id')
                or view.get('did') != params.get('did') or view.get('snapshot_id') != snapshot_id):
            return 'blocked'
    if not _id(reservation_id) or db.execute('''SELECT 1 FROM reservations WHERE run=? AND reservation_id=?
                                              AND released_at IS NULL''', (rid, reservation_id)).fetchone():
        return 'invalid'
    current = db.execute('''SELECT j.*,c.spent,c.card FROM attempt_jobs j JOIN attempt_cards c USING(run,contact_id)
                            WHERE j.run=? AND j.job_id=?''', (rid, jid)).fetchone()
    if not current or job['run'] != rid or current['state'] != 'waiting' or current['plan_version'] != job['plan_version']:
        return 'blocked'
    job = current
    contact = _contact(db, run, job['contact_id'])
    if not contact or blocked(contact):
        return 'blocked'
    policy = admission_policy(db, job, contact, params, job['spent'], now)
    if not policy:
        return 'blocked'
    (delivery, settings, facts), timing = policy
    facts.update(resource_facts(facts, updates or {}))
    scope = {k: run[k] for k in ('owner_id', 'campaign_id', 'run_id')}
    card = json.loads(job['card'])
    if (pauses(db, run) or utc(now) < max(params['starts_at'], job['due_at'])
            or card.get('activity') != 'active'):
        if 'manager_id' in params or (job['basis'] in _CALLBACKS and timing['reason']):
            tick(db, scope, jid, delivery, settings, facts, now)
        return 'blocked'
    result = tick(db, scope, jid, delivery, settings, facts, now, reserving=True)
    if result['decision'] != 'ready' or contact['holder'] is not None:
        return 'blocked'
    rows = balances(db, rid)
    claim = None
    if 'manager_id' in params:
        claim = contact['claim_version'] + 1
        db.execute('UPDATE recipients SET holder=?,claim_version=? WHERE recipient_id=?',
                   (job['contact_id'], claim, contact['recipient_id']))
    snapshot = dict(resources=rows, plan_version=job['plan_version'], settings_version=settings['version'],
                    manager_id=params.get('manager_id'), contact_id=job['contact_id'])
    if 'snapshot_id' in params:
        from .post_call import resume_card

        # Обе ветви (оператор и диалог) могут получить одну и ту же следующую
        # версию. Базу сравнения сохраняем до них, в транзакции захвата.
        resume_card(db, job, card, snapshot_id, run['owner_id'])
        snapshot.update(snapshot_id=snapshot_id, card=card,
                        contact=dict(enterprise=contact['enterprise'], phone=contact['phone_e164'],
                                     timezone=contact['timezone']))
    if 'queue' in result:
        snapshot['queue'] = result['queue']
        advance_queue(db, result['queue'])
    db.execute('''INSERT INTO reservations(run,job_id,reservation_id,claim_version,admission_version,snapshot,reserved_at)
                  VALUES (?,?,?,?,?,?,?)''', (rid, jid, reservation_id, claim, run['version']+1, json.dumps(snapshot), utc(now)))
    db.execute('INSERT INTO reservation_progress(run,reservation_id,admission_version) VALUES (?,?,?)',
               (rid, reservation_id, run['version']+1))
    db.executemany('INSERT INTO resource_places VALUES (?,?,?,?)',
                   ((r['resource_key'], rid, reservation_id, run['version']+1) for r in rows))
    db.execute("UPDATE attempt_jobs SET state='reserved',reservation_id=? WHERE run=? AND job_id=?",
               (reservation_id, rid, jid))
    db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=?', (rid,))
    return 'applied'


def return_places(db, generation, *, ended, drained):
    """После передачи независимы канал, вычисления и общие места. Не трогаем holder."""
    db.execute('''DELETE FROM resource_places
                  WHERE run=:run AND reservation_id=:reservation_id AND admission_version=:admission_version
                    AND resource_key IN (SELECT resource_key FROM resource_limits WHERE
                        (:ended AND kind IN ('oats','did')) OR (:drained AND kind='compute')
                        OR (:ended AND :drained))''', dict(generation, ended=ended, drained=drained))


def return_claim(db, generation, now):
    """Снятие подтверждённого захвата не откатывает job и не стирает историю номера."""
    if generation['claim_version'] is not None:
        released = db.execute('''UPDATE recipients SET holder=NULL,claim_version=claim_version+1
            WHERE recipient_id=:recipient_id AND holder=:contact_id AND claim_version=:claim_version
              AND EXISTS (SELECT 1 FROM reservations WHERE run=:run AND job_id=:job_id
                AND reservation_id=:reservation_id AND admission_version=:admission_version
                AND claim_version=:claim_version AND released_at IS NULL)''', generation)
        if not released.rowcount:
            return False
    generation['claim_returned_at'] = now
    return True


def finish_reservation(db, generation, now):
    key = dict(generation, now=now)
    done = db.execute('''UPDATE reservations SET released_at=:now
        WHERE run=:run AND job_id=:job_id AND reservation_id=:reservation_id
          AND admission_version=:admission_version AND claim_version IS :claim_version
          AND released_at IS NULL''', key)
    if done.rowcount:
        db.execute('''UPDATE attempt_jobs SET reservation_id=NULL
            WHERE run=:run AND job_id=:job_id AND reservation_id=:reservation_id''', key)


def close_places(db, job, now):
    """Компенсация до передачи или при доказанной отмене, не завершение звонка."""
    key = job['run'], job['job_id']
    current = db.execute('SELECT * FROM reservations WHERE run=? AND job_id=? AND released_at IS NULL', key).fetchone()
    if not current:
        return
    if current['claim_version'] is not None:
        db.execute('UPDATE recipients SET holder=NULL,claim_version=claim_version+1 WHERE holder=? AND claim_version=?',
                   (job['contact_id'], current['claim_version']))
    finish_reservation(db, current, utc(now))


def release(db, run, job, reservation_id, claim_version, now):
    from .attempts import return_job

    if not db.in_transaction:
        raise RuntimeError('release requires a write transaction')
    if type(claim_version) is not int or not _id(reservation_id) or job['run'] != run['id']:
        return 'blocked'
    current = db.execute('''SELECT j.*,r.settings FROM attempt_jobs j JOIN attempt_runs r ON r.id=j.run
                            WHERE j.run=? AND j.job_id=? AND j.reservation_id=? AND r.version=?
                              AND j.state IN ('reserved','admitted')''',
                         (run['id'], job['job_id'], reservation_id, run['version'])).fetchone()
    if not current:
        return 'blocked'
    contact = _contact(db, run, current['contact_id'])
    if not contact or claim_version != contact['claim_version'] or not owns(db, current, contact):
        return 'blocked'
    return_job(db, current, json.loads(current['settings']), utc(now))
    db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=?', (current['run'],))
    return 'applied'


def set_limit(db, resource_key, limit, expected_version, now):
    from .attempts import expired_for_return, return_job

    if not db.in_transaction:
        raise RuntimeError('set_limit requires a write transaction')
    if (not _id(resource_key) or type(expected_version) is not int or not 1 <= expected_version < 2**63
            or type(limit) is not int or not 1 <= limit < 2**63):
        return dict(outcome='invalid')
    changed = db.execute('''UPDATE resource_limits SET capacity=?,version=version+1
                            WHERE resource_key=? AND version=?''', (limit, resource_key, expected_version))
    if not changed.rowcount:
        return dict(outcome='stale')
    # Приоритет действующих резервов — по последнему допуску каждого job.
    # Срок возврата плана в очередь проверяется отдельно по текущему TIME.
    jobs = db.execute('''SELECT j.*,r.settings FROM resource_places p JOIN reservations s USING(run,reservation_id,admission_version)
        JOIN attempt_jobs j USING(run,job_id) JOIN attempt_cards c USING(run,contact_id)
        JOIN attempt_runs r ON r.id=j.run
        LEFT JOIN scheduler_state t ON t.run=j.run AND t.job_id=j.job_id AND t.plan_version=j.plan_version
        LEFT JOIN attempts a USING(attempt_id) WHERE p.resource_key=? AND s.released_at IS NULL
        ORDER BY CASE j.basis WHEN 'initial' THEN 3 WHEN 'retry' THEN
            CASE coalesce(a.previous_line,json_extract(c.card,'$.line')) WHEN 'busy' THEN 1 ELSE 2 END ELSE 0 END DESC,
            CASE WHEN j.basis NOT IN ('initial','retry') THEN coalesce(json_extract(t.timing_policy,'$.deadline'),
                json_extract(c.card,'$.time_agreement.D')) END DESC,j.due_at DESC,j.job_id DESC''', (resource_key,)).fetchall()
    now = utc(now)
    expired, reversible = [], []
    for job in jobs:
        if job['state'] not in ('reserved', 'admitted'):
            continue
        params = json.loads(job['settings'])
        if expired_for_return(db, job, params, now):
            expired.append((job, params))
        else:
            reversible.append((job, params))
    excess = max(0, len(jobs) - len(expired) - limit)
    revoked, affected = [], set()
    for job, params in expired + reversible[:excess]:
        return_job(db, job, params, now)
        revoked.append(job['reservation_id'])
        affected.add(job['run'])
    db.executemany('UPDATE attempt_runs SET version=version+1 WHERE id=?', ((r,) for r in affected))
    return dict(outcome='applied', version=expected_version+1, revoked=revoked)
