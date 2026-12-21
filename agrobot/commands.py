"""Журнал команд контакта и атомарный захват общего получателя."""

import json
from datetime import datetime, timezone
from uuid import uuid4

from .storage import begin_write, connect


_CONTEXT = ('manager_id', 'manager_version', 'config_version', 'run_id', 'job_id',
            'plan_version', 'reservation_id', 'reservation_version', 'attempt_id', 'call_id')


def _validate_missing(data):
    missing = data.get('missing', {})
    if not isinstance(missing, dict) or any(
        not isinstance(reason, str) or reason.strip().lower() in ('', 'not_provided')
        or data.get(field) is not None for field, reason in missing.items()
    ):
        raise ValueError('Некорректные причины отсутствия объектов')
    return missing


def _validate_context(data, *, legacy=False):
    missing = _validate_missing(data)
    for field in _CONTEXT:
        if legacy and field not in data:
            continue
        value = data.get(field)
        if value is None:
            if field != 'call_id' and field not in missing:
                raise ValueError(f'Нет {field} и причины отсутствия')
        elif field.endswith('_version'):
            if type(value) is not int or value < 0:
                raise ValueError(field)
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(field)


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('Ожидается время с часовым поясом')
    return value.astimezone(timezone.utc).isoformat()


def forbidden():
    return dict(outcome='forbidden', reason='forbidden', event_id=None, version=None)


# В записи разбора contact_id может указывать на уже существующую карточку.
# Вызовы из экспорта ссылаются на исходный ID, а не на ID в целевой базе.
_LOCAL_CARDS = '''
    SELECT owner_id,campaign_id,json_extract(source,'$.contact_id') AS contact_id,
           migration_phone(coalesce(json_extract(source,'$.phone'),
                                    json_extract(source,'$.phone_e164'))) AS phone_e164
    FROM migration_records WHERE entity='contacts' AND issue<>'' AND phone='' AND contact_id>0
'''

# Ошибка общих ограничений не отменяет связь исходного ID с владельцем.
MIGRATION_CARDS = f'''
    SELECT owner_id,campaign_id,contact_id,phone_e164 FROM campaign_contacts JOIN recipients USING(recipient_id)
    UNION ALL
    {_LOCAL_CARDS}
    UNION ALL
    SELECT owner_id,campaign_id,contact_id,phone FROM migration_records
    WHERE entity='contacts' AND issue<>'' AND phone<>'' AND contact_id>0 AND owner_id<>''
'''

def bind_pending_owner(db, cid):
    # Не пересматривать уже доказанную связь при повторном использовании ID.
    db.execute(f'''WITH resolved(owner) AS (
        SELECT min(owner_id) FROM ({MIGRATION_CARDS}) WHERE contact_id=? AND owner_id<>''
        HAVING count(DISTINCT owner_id)=1)
        UPDATE migration_records SET owner_id=(SELECT owner FROM resolved)
        WHERE contact_id=? AND owner_id='' AND issue<>'' AND entity IN ('calls','history','plans')
        AND EXISTS(SELECT 1 FROM resolved)''', (cid, cid))


# Связь может появиться позднее, в том числе через обычный импорт карточек.
MIGRATION_HOLDS = f'''
    WITH cards AS ({MIGRATION_CARDS}),
    pending AS (
        SELECT owner_id,campaign_id,contact_id,phone,manager_id,entity
        FROM migration_records WHERE issue<>''
        UNION ALL
        SELECT c.owner_id,m.campaign_id,m.contact_id,m.phone,m.manager_id,m.entity
        FROM migration_records m JOIN (
            SELECT contact_id,min(owner_id) AS owner_id FROM cards WHERE owner_id<>''
            GROUP BY contact_id HAVING count(DISTINCT owner_id)=1
        ) c USING(contact_id)
        WHERE m.issue<>'' AND m.owner_id='' AND m.entity IN ('calls','history','plans')
    )
    SELECT owner_id,campaign_id,contact_id,phone,manager_id,'' AS local_phone
    FROM pending WHERE NOT (entity='contacts' AND phone='' AND contact_id>0)
    UNION ALL
    SELECT owner_id,campaign_id,CASE WHEN phone_e164 IS NULL THEN contact_id END,'','',phone_e164
    FROM ({_LOCAL_CARDS})
    UNION ALL
    SELECT c.owner_id,c.campaign_id,c.contact_id,
           CASE WHEN m.entity IN ('calls','history') THEN c.phone_e164 ELSE '' END,'',''
    FROM pending m JOIN cards c USING(contact_id)
    WHERE m.entity IN ('calls','history','plans')
      AND (m.owner_id=c.owner_id OR (m.owner_id='' AND m.campaign_id IN ('',c.campaign_id)))
'''


def contact(db, actor, scope):
    if not isinstance(actor, dict) or not isinstance(scope, dict):
        return None
    cid = scope.get('contact_id')
    if type(cid) is not int or not 0 < cid < 2**63:
        return None
    row = db.execute(f'''SELECT c.*, r.owner_id, r.phone_e164, r.holder, r.banned, r.hold_until, r.claim_version, r.last_ended_at,
                        EXISTS(SELECT 1 FROM refusal_holds h WHERE h.recipient_id=r.recipient_id
                               AND (h.contact_id IS NULL OR h.contact_id=c.contact_id))
                        OR EXISTS(SELECT 1 FROM release_holds WHERE recipient_id=r.recipient_id)
                        AS refusal_pending,
                        EXISTS(SELECT 1 FROM ({MIGRATION_HOLDS}) m WHERE m.owner_id=r.owner_id
                               AND (m.phone=r.phone_e164 OR m.manager_id IN
                                    (SELECT manager_id FROM published_campaigns WHERE owner_id=r.owner_id
                                     AND campaign_id=c.campaign_id) OR
                                    (m.campaign_id=c.campaign_id AND
                                     (m.contact_id=c.contact_id OR (m.contact_id=0 AND m.phone='')
                                      OR m.local_phone=r.phone_e164))))
                        AS migration_pending
                        FROM campaign_contacts c JOIN recipients r USING(recipient_id)
                        WHERE c.contact_id=?''', (cid,)).fetchone()
    if row is None:
        return None
    parent = dict(owner_id=row['owner_id'], campaign_id=row['campaign_id'])
    if scope != dict(parent, contact_id=cid) or any(actor.get(k) != v for k, v in parent.items()):
        return None
    return row


def _id(value):
    return isinstance(value, str) and bool(value.strip())


def _contact(db, scope, cid):
    parent = dict(owner_id=scope['owner_id'], campaign_id=scope['campaign_id'])
    return contact(db, parent, dict(parent, contact_id=cid))


def blocked(row):
    return bool(row['banned'] or row['non_target'] or row['refusal_pending'] or row['migration_pending'])


def decision(row, now):
    reason = check_at = None
    if blocked(row):
        reason = 'blocked'
    elif row['holder'] is not None:
        reason = 'busy'
    elif row['hold_until'] and utc(row['hold_until']) > now:
        reason, check_at = 'blocked', utc(row['hold_until'])
    return dict(allowed=reason is None, reason=reason, check_at=check_at)


def cancel_plans(db, source, *, local_contact=None, source_run=None, now=None):
    from .scheduler import release_reservation

    rid = source['recipient_id']
    if local_contact is None:
        db.execute('''UPDATE recipients SET banned=1, claim_version=claim_version+NOT EXISTS(
                      SELECT 1 FROM reservations s JOIN attempt_jobs j USING(run,job_id)
                      WHERE j.contact_id=recipients.holder AND s.claim_version=recipients.claim_version
                      AND s.released_at IS NULL)
                      WHERE recipient_id=?''', (rid,))
    else:
        db.execute('''UPDATE campaign_contacts SET non_target=1, version=version+1
                      WHERE contact_id=?''', (local_contact,))

    plans = db.execute('''SELECT p.contact_id,p.job_id,j.run,j.state,j.attempt_id
                          FROM active_plans p JOIN campaign_contacts c USING(contact_id)
                          LEFT JOIN attempt_runs r ON r.run_id=p.run_id AND r.owner_id=?
                               AND r.campaign_id=c.campaign_id
                          LEFT JOIN attempt_jobs j ON j.run=r.id AND j.contact_id=p.contact_id
                               AND j.job_id=p.job_id
                          WHERE c.recipient_id=? AND (? IS NULL OR c.contact_id=?)
                          ORDER BY p.contact_id''', (source['owner_id'], rid, local_contact, local_contact)).fetchall()
    # Снятие просроченного плана не доказывает завершение переданного вызова.
    stop = db.execute('''SELECT 1 FROM attempts a JOIN campaign_contacts c USING(contact_id)
                         WHERE c.recipient_id=? AND (? IS NULL OR c.contact_id=?)
                           AND a.dispatched_at IS NOT NULL AND a.ended_at IS NULL
                           AND a.status<>'cancelled' LIMIT 1''',
                      (rid, local_contact, local_contact)).fetchone() is not None
    runs = set() if source_run is None else {source_run}
    for plan in plans:
        contact = plan['contact_id']
        db.execute('DELETE FROM active_plans WHERE contact_id=?', (contact,))
        run = plan['run']
        if run is None:
            continue
        runs.add(run)
        db.execute('DELETE FROM scheduler_state WHERE run=? AND job_id=?', (run, plan['job_id']))
        if plan['state'] in ('reserved', 'admitted'):
            release_reservation(db, plan, now or datetime.now(timezone.utc))
        db.execute("""UPDATE attempt_jobs SET state='cancelled',
                      reservation_id=CASE WHEN EXISTS(SELECT 1 FROM reservations s WHERE s.run=attempt_jobs.run
                          AND s.job_id=attempt_jobs.job_id AND s.claim_version IS NOT NULL AND s.released_at IS NULL)
                          THEN reservation_id END,
                      plan_version=plan_version+1 WHERE run=? AND job_id=?""", (run, plan['job_id']))
        db.execute("""UPDATE attempt_cards SET card=json_set(json_remove(card,'$.callback_at'),
                      '$.action','manager_review') WHERE run=? AND contact_id=?""", (run, contact))
    db.executemany('UPDATE attempt_runs SET version=version+1 WHERE id=?', ((run,) for run in runs))
    return [p['job_id'] for p in plans], stop


def _transition(db, row, cmd, now, hold):
    cid = row['contact_id']
    data = cmd['payload']
    at = utc(cmd['occurred_at'])
    previous = db.execute('''SELECT claim_snapshot FROM journal WHERE contact_id=?
                             AND claim_snapshot IS NOT NULL ORDER BY sequence DESC LIMIT 1''',
                          (cid,)).fetchone()
    state = json.loads(previous[0]) if previous else {}
    if cmd['kind'] == 'claim':
        gate = decision(row, now)
        if not gate['allowed']:
            return gate['reason'], None
        activities = db.execute('''SELECT json_extract(j.claim_snapshot, '$.last_activity_at')
                                      FROM campaign_contacts c JOIN journal j USING(contact_id)
                                      WHERE c.recipient_id=? AND j.claim_snapshot IS NOT NULL''',
                                (row['recipient_id'],))
        last_activity = max((utc(value) for value, in activities), default=None)
        if last_activity is not None and at < last_activity:
            raise ValueError('Захват раньше последней активности')
        for key in ('manager_id', 'job_id'):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise ValueError(key)
        db.execute('''UPDATE recipients SET holder=?, claim_version=claim_version+1
                      WHERE recipient_id=?''', (cid, row['recipient_id']))
        state = dict(scope=cmd['scope'], claim_version=row['claim_version'] + 1,
                     claimed_at=at, banned=False, human_ends=state.get('human_ends', {}),
                     ended_at=state.get('ended_at'))
        for key in ('manager_id', 'run_id', 'job_id', 'reservation_id', 'reservation_version', 'attempt_id'):
            state[key] = data.get(key)
    else:
        fence = data.get('claim_version')
        if row['holder'] != cid or type(fence) is not int or fence != row['claim_version']:
            return 'stale', None
        if state.get('claim_version') != fence:
            return 'stale', None
        # У захвата может ещё не быть попытки. Уже известную принадлежность
        # нельзя заменить в release, даже с верным счётчиком получателя.
        for key in ('manager_id', 'run_id', 'job_id', 'reservation_id', 'reservation_version', 'attempt_id'):
            if state.get(key) is not None and data.get(key) != state[key]:
                return 'stale', None
        claimed_at = utc(state['claimed_at'])
        if at < claimed_at:
            raise ValueError('Освобождение раньше захвата')
        if any(type(data.get(k, False)) is not bool for k in ('human', 'banned')):
            raise ValueError('Ожидаются логические признаки human и banned')
        state['banned'] = bool(row['banned'] or data.get('banned'))
        ended = data.get('ended_at')
        if ended is not None:
            ended = utc(ended)
            if not claimed_at <= ended <= at:
                raise ValueError('Окончание вне интервала захвата')
            state['ended_at'] = ended
            if data.get('human'):
                state['human_ends'][row['campaign_id']] = ended
        elif data.get('human'):
            raise ValueError('Для разговора требуется ended_at')
        if data.get('banned') and hold is None:
            return 'hold', None
        if state['banned']:
            _, stop = cancel_plans(db, row, now=now)
            if hold and hold['stop_required']:
                stop = True
            state.update(stop_required=stop, reconciliation_required=stop)
        # Отзыв захвата меняет версию; при запрете её уже сменил cancel_plans.
        db.execute('''UPDATE recipients SET holder=NULL, claim_version=claim_version+?,
                      last_ended_at=coalesce(?, last_ended_at) WHERE recipient_id=?''',
                   (int(not state['banned']), ended, row['recipient_id']))
    state['last_activity_at'] = at
    state['command_state'] = data.get('command_state', cmd['kind'])
    state['reconciliation'] = data.get('reconciliation')
    return 'applied', state


class CommandStore:
    def __init__(self, path, clock):
        self._db = connect(path)
        self._clock = clock

    def close(self):
        self._db.close()

    def _lookup(self, actor, command_id):
        return self._db.execute('''SELECT request, receipt FROM journal
                                   WHERE owner_id=? AND campaign_id=? AND command_id=?''',
                                (actor.get('owner_id'), actor.get('campaign_id'), command_id)).fetchone()

    def receipt(self, actor, command_id):
        if not isinstance(actor, dict):
            return forbidden()
        row = self._lookup(actor, command_id)
        if row is None or contact(self._db, actor, json.loads(row['request'])['scope']) is None:
            return forbidden()
        return json.loads(row['receipt'])

    def events(self, actor, scope):
        if contact(self._db, actor, scope) is None:
            return forbidden()
        result = []
        for row in self._db.execute('SELECT * FROM journal WHERE contact_id=? ORDER BY sequence',
                                    (scope['contact_id'],)):
            cmd = json.loads(row['request'])
            if cmd['scope'] != scope:
                return forbidden()
            event = {**cmd, **json.loads(row['receipt'])}
            data = cmd['payload']
            event['missing'] = data.get('missing', {}).copy()
            if data.get('call_id') is None:
                event['missing'].setdefault('call_id', 'not_connected')
            event.update(occurred_at=utc(cmd['occurred_at']), received_at=row['received_at'],
                         applied_at=row['applied_at'], sequence=row['sequence'],
                         source=cmd['payload']['source'])
            if row['claim_snapshot']:
                event['claim_version'] = json.loads(row['claim_snapshot'])['claim_version']
            result.append(event)
        return result

    def execute(self, actor, command):
        received = utc(self._clock())
        request = json.dumps(command, sort_keys=True, allow_nan=False)
        cmd = json.loads(request)
        while True:
            receipt = self._execute_once(actor, cmd, request, received)
            if receipt is not None:
                if receipt.get('stop_required'):
                    from .dispatch import service_ban
                    service_ban(self._db, cmd['scope']['contact_id'])
                return receipt

    def _execute_once(self, actor, cmd, request, received):
        with self._db as db:
            begin_write(db)
            row = contact(db, actor, cmd.get('scope'))
            if row is None:
                return forbidden()
            key = cmd.get('command_id')
            if not isinstance(key, str) or not key.strip():
                raise ValueError('command_id')
            prior = self._lookup(actor, key)
            if prior:
                if contact(db, actor, json.loads(prior['request'])['scope']) is None:
                    return forbidden()
                if prior['request'] == request:
                    return json.loads(prior['receipt'])
                return dict(command_id=key, event_id=None, version=None,
                            outcome='conflict', reason='changed_duplicate')

            hold = db.execute('''SELECT request,local_version_steps,stop_required
                                 FROM release_holds WHERE recipient_id=?
                                 OR (owner_id=? AND campaign_id=? AND command_id=?)''',
                              (row['recipient_id'], row['owner_id'], row['campaign_id'], key)).fetchone()
            if hold and hold['request'] != request:
                return dict(command_id=key, event_id=None, version=None,
                            outcome='blocked', reason='blocked')

            data = cmd.get('payload')
            expected = cmd.get('expected_version')
            if type(expected) is not int or expected < 0 or not isinstance(data, dict):
                raise ValueError('expected_version или payload')
            if set(cmd) != {'command_id', 'scope', 'kind', 'expected_version', 'cause_id',
                            'occurred_at', 'payload'}:
                raise ValueError('Неверные поля команды')
            if any(data.get(k, v) != v for k, v in cmd['scope'].items()):
                return forbidden()
            _validate_context(data)
            for field in (cmd.get('kind'), cmd.get('cause_id'), data.get('source')):
                if not isinstance(field, str) or not field.strip():
                    raise ValueError('kind, cause_id и source обязательны')
            utc(cmd.get('occurred_at'))
            version = row['version']
            snapshot = None
            outcome = 'applied'
            if hold:
                expected += hold['local_version_steps']
            if expected != version:
                outcome = 'stale'
            elif cmd['kind'] in ('claim', 'release'):
                outcome, snapshot = _transition(db, row, cmd, utc(self._clock()), hold)
            if outcome == 'hold':
                # Сначала фиксируем только удержание: журнал может вызвать полный ROLLBACK.
                db.execute('''INSERT INTO release_holds(recipient_id,contact_id,owner_id,
                              campaign_id,command_id,request) VALUES(?,?,?,?,?,?)''',
                           (row['recipient_id'], row['contact_id'], row['owner_id'],
                            row['campaign_id'], key, request))
                return None
            if hold and outcome != 'applied':
                return dict(command_id=key, event_id=None, version=version,
                            outcome='reconcile', reason=outcome, reconciliation_required=True)
            if outcome == 'applied':
                if hold:
                    db.execute('DELETE FROM release_holds WHERE recipient_id=? AND request=?',
                               (row['recipient_id'], request))
                version += 1
                db.execute('UPDATE campaign_contacts SET version=? WHERE contact_id=?',
                           (version, row['contact_id']))
            receipt = dict(command_id=key, event_id=uuid4().hex, version=version,
                           outcome=outcome, reason=outcome)
            if snapshot and snapshot['banned']:
                receipt.update(stop_required=snapshot['stop_required'],
                               reconciliation_required=snapshot['reconciliation_required'])
            if outcome == 'stale':
                receipt['diff'] = (dict(expected=expected, actual=version) if expected != version
                                   else dict(claim_version='not_current'))
            db.execute('''INSERT INTO journal(owner_id,campaign_id,command_id,event_id,contact_id,
                          request,receipt,received_at,applied_at,claim_snapshot)
                          VALUES(?,?,?,?,?,?,?,?,?,?)''',
                       (row['owner_id'], row['campaign_id'], key, receipt['event_id'],
                        row['contact_id'], request, json.dumps(receipt),
                        received, utc(self._clock()), json.dumps(snapshot) if snapshot else None))
            return receipt
