"""Подготовка плана между резервированием и допуском к набору."""

import json
from copy import deepcopy
from time import monotonic
from uuid import uuid4

from . import data_policy, resources, scheduler
from .commands import _contact, _id, blocked, utc
from .schema import _valid_scalar, validate_schema
from .storage import begin_write


_SCOPE = {'owner_id', 'campaign_id', 'run_id'}


def field_descriptor(field):
    """Local only. The provider receives only the data_policy projection in _payload."""
    meta = {k: deepcopy(field[k]) for k in ('key', 'type', 'unit', 'unit_aliases', 'options',
                                             'branch_values', 'confirmation') if k in field}
    meta['label'] = field.get('label') or field['key']
    meta['question'] = field.get('question') or f"Уточните, пожалуйста, {meta['label']}?"
    return meta


def _version(value):
    return type(value) is int and 0 < value < 2**63


def _matches(scope, snapshot):
    # У опубликованного снимка владелец хранится отдельной колонкой, запуск
    # задаётся резервом. Если эти ключи присутствуют и в теле, они обязательны к сверке.
    return (isinstance(scope, dict) and set(scope) == _SCOPE and all(map(_id, scope.values()))
            and isinstance(snapshot, dict) and snapshot.get('campaign_id') == scope['campaign_id']
            and all(snapshot.get(k, v) == v for k, v in scope.items()))


def _fields(snapshot):
    blocks = snapshot.get('blocks')
    schema = blocks.get('schema') if isinstance(blocks, dict) else None
    validate_schema(schema)
    fields = {}
    for parent in schema['fields']:
        if '.' in parent['key']:
            raise ValueError('ambiguous key')
        table = parent['type'] == 'array<object>'
        for field in parent['fields'] if table else [parent]:
            if '.' in field['key']:
                raise ValueError('ambiguous key')
            if field.get('ask_in_call') or field.get('required_for_completion'):
                path = (parent['key'] + '.' if table else '') + field['key']
                fields[path] = field
    return fields


def validate_dialog_plan(plan, snapshot, *, scope, revision):
    if (not _matches(scope, snapshot) or not _version(revision) or not isinstance(plan, dict)
            or set(plan) != {'scope', 'revision', 'facts'} or plan['scope'] != scope
            or not _version(plan['revision']) or plan['revision'] != revision
            or not isinstance(plan['facts'], list) or not plan['facts']):
        raise ValueError('plan')
    fields = _fields(snapshot)
    required = {key for key, f in fields.items() if f.get('required_for_completion')}
    seen = set()
    for fact in plan['facts']:
        if not isinstance(fact, dict) or set(fact) != {'path', 'type', 'required', 'branches'}:
            raise ValueError('fact')
        path = fact['path']
        if (not _id(path) or path not in fields or path in seen or fact['type'] != fields[path]['type']
                or fact['required'] is not (path in required) or not isinstance(fact['branches'], list)):
            raise ValueError('fact mismatch')
        seen.add(path)
        conditions = set()
        for branch in fact['branches']:
            if (not isinstance(branch, dict) or set(branch) != {'field', 'op', 'value'}
                    or not _id(branch['field']) or branch['field'] not in fields or branch['op'] != 'eq'):
                raise ValueError('branch')
            target, value = branch['field'], branch['value']
            if (not _valid_scalar(fields[target], value) or (target, value) in conditions
                    or fields[target]['type'] == 'string' and value not in fields[target].get('branch_values', ())):
                raise ValueError('operand')
            conditions.add((target, value))
    if not required <= seen:
        raise ValueError('missing facts')
    # Необязательные для полноты поля могут не входить в запрос модели.
    # Дополняем их локально, сохраняя порядок и условия проверенных фактов.
    facts = deepcopy(plan['facts'])
    for path, field in fields.items():
        if path not in seen and field.get('ask_in_call'):
            facts.append(dict(path=path, type=field['type'], required=False, branches=[]))
    questions = []
    for fact in facts:
        field = fields[fact['path']]
        if not field.get('ask_in_call'):
            continue
        questions.append(dict(path=fact['path'], text=field_descriptor(field)['question']))
    return dict(facts=facts, questions=questions)


def _payload(snapshot):
    dialogue = snapshot['blocks']['dialogue']
    fields = [dict(path=path, type=f['type'], required=True) for path, f in _fields(snapshot).items()
              if f.get('required_for_completion')]
    refs = [dict(ref=r['ref'], text=r['text']) for r in snapshot.get('references', [])
            if r.get('allowed') is True and r.get('available') is True]
    return dict(goal=dialogue['goal'], subject=dialogue['subject'], fields=fields, references=refs)


def _gate(mode, policy, snapshot):
    try:
        payload = _payload(snapshot) if mode == 'CLOUD_SYNTHETIC' else {}
        decision = data_policy.filter_outbound(mode, 'dialog_plan', payload,
                                               permissions=policy.get('permissions'), provenance=policy.get('provenance'))
        if (type(decision['allowed']) is not bool or decision['filter_version'] != data_policy.FILTER_VERSION
                or not _id(decision['reason']) or not isinstance(decision['payload'], dict)
                or decision['allowed'] and (not decision['payload'] or mode != 'CLOUD_SYNTHETIC')):
            raise ValueError('filter decision')
        return decision
    except Exception:
        # Отказ границы экспорта: исключение может содержать исходный текст.
        return dict(allowed=False, reason='filter_error', filter_version=data_policy.FILTER_VERSION)


def _prepare(gate, policy, client, scope, snapshot, revision):
    reason = gate['reason']
    if policy.get('unified_controller') is True:
        # Wiki's DialogueController owns all questions and field state. The
        # historical admission ledger only needs a validated pinned schema;
        # it must not require a separate model-generated call plan.
        try:
            if policy.get('mode') != 'LOCAL_ONLY' or client is not None or not _matches(scope, snapshot):
                raise ValueError('foreign unified plan')
            validate_schema(snapshot['blocks']['schema'])
        except (KeyError, ValueError):
            return dict(status='held', reason='invalid_schema', source='none', plan=None)
        return dict(status='ready', reason='unified_controller', source='local_template',
                    plan=dict(facts=[], questions=[], unified_controller=True))
    if gate['allowed']:
        # Возвращаемую метку проверяем вместо отправки внутренних ключей области.
        alias = uuid4().hex
        try:
            reply = client.request_plan(dict(gate['payload'], scope=alias, revision=revision))
        except Exception:
            reason = 'provider_error'
        else:
            if isinstance(reply, dict) and reply.get('scope') == alias:
                reply = dict(reply, scope=scope)
            try:
                checked = validate_dialog_plan(reply, snapshot, scope=scope, revision=revision)
            except ValueError:
                reason = 'invalid_response'
            else:
                return dict(status='ready', reason='validated', source='deepseek', plan=checked)
    if policy.get('individual_required', False) is False:
        try:
            template = policy.get('template')
            if 'template' not in policy and policy.get('mode', 'LOCAL_ONLY') == 'LOCAL_ONLY':
                template = dict(scope=scope, revision=revision, facts=[
                    dict(path=path, type=f['type'], required=bool(f.get('required_for_completion')), branches=[])
                    for path, f in _fields(snapshot).items()])
            checked = validate_dialog_plan(template, snapshot, scope=scope, revision=revision)
        except ValueError:
            reason += ':invalid_template'
        else:
            return dict(status='ready', reason=reason, source='local_template', plan=checked)
    else:
        reason += ':individual_required'
    return dict(status='held', reason=reason, source='none', plan=None)


def _current(db, scope, job_id, reservation_id, claim_version, admission_version, snapshot):
    job = db.execute('''SELECT j.*,s.snapshot,r.settings,c.body,s.claim_version AS reservation_claim,
               s.admission_version AS reservation_generation,a.timing_policy FROM attempt_runs r
        JOIN attempt_jobs j ON j.run=r.id JOIN reservations s USING(run,job_id,reservation_id)
        JOIN reservation_progress g ON g.run=s.run AND g.reservation_id=s.reservation_id
            AND g.admission_version=s.admission_version AND g.check_id IS NULL
        JOIN scheduler_state a ON a.run=j.run AND a.job_id=j.job_id AND a.plan_version=j.plan_version
            AND a.decision='ready'
        JOIN active_plans p ON p.run_id=r.run_id AND p.contact_id=j.contact_id
            AND p.job_id=j.job_id AND p.plan_version=j.plan_version
        JOIN config_snapshots c ON c.owner_id=r.owner_id AND c.snapshot_id=json_extract(s.snapshot,'$.snapshot_id')
        WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
          AND j.job_id=:job AND j.state='reserved' AND j.reservation_id=:reservation
          AND s.released_at IS NULL AND s.claim_version=:claim AND s.admission_version=:admission''',
        dict(scope, job=job_id, reservation=reservation_id, claim=claim_version, admission=admission_version)).fetchone()
    if not job:
        return None
    contact = _contact(db, scope, job['contact_id'])
    if not contact or blocked(contact) or not resources.owns(db, job, contact):
        return None
    bound = json.loads(job['snapshot'])
    if (not _id(snapshot.get('snapshot_id')) or bound.get('plan_version') != job['plan_version']
            or bound.get('contact_id') != job['contact_id']
            or bound.get('manager_id') != snapshot.get('manager_id')
            or bound.get('snapshot_id') != snapshot.get('snapshot_id')
            or json.dumps(json.loads(job['body']), sort_keys=True) != json.dumps(snapshot, sort_keys=True)):
        return None
    places = {row[0] for row in db.execute('''SELECT resource_key FROM resource_places
        WHERE run=? AND reservation_id=? AND admission_version=?''', (job['run'], reservation_id, admission_version))}
    required = {row[0] for row in db.execute('SELECT resource_key FROM run_resources WHERE run=?', (job['run'],))}
    if places and places == required == {r['resource_key'] for r in bound['resources']}:
        return job
    return None


def prepare_dialog_plan(db, scope, job_id, *, reservation_id, claim_version, admission_version,
                        snapshot, revision, policy, client, now, dual=None):
    placed = monotonic()
    stale = dict(status='stale', reason='not_current', source='none', plan=None)
    if (not _matches(scope, snapshot) or not _id(job_id) or not _id(reservation_id)
            or not all(map(_version, (claim_version, admission_version, revision)))):
        return stale
    scope, snapshot = scope.copy(), deepcopy(snapshot)
    binding = scope, job_id, reservation_id, claim_version, admission_version, snapshot
    options = None
    if dual is not None:
        if policy.get('unified_controller') is True:
            return stale
        from . import dual_plan
        path = db.execute('PRAGMA database_list').fetchone()[2]
        options = dual_plan.settings(dual, scope['owner_id'], scope['campaign_id'], path=path)
    active = options and options['active']
    with db:
        begin_write(db)
        job = _current(db, *binding)
        if not job:
            return stale
        key = job['run'], job_id, admission_version
        previous = db.execute('''SELECT * FROM dialog_plan_checked WHERE run=? AND job_id=? AND admission_version=?
                                 ORDER BY revision DESC LIMIT 1''', key).fetchone()
        if previous and previous['revision'] >= revision:
            if (previous['revision'] == revision and previous['status'] == 'ready'
                    and previous['snapshot_id'] == snapshot['snapshot_id'] and previous['plan_version'] == job['plan_version']
                    and previous['reservation_id'] == reservation_id and previous['claim_version'] == claim_version):
                cached = json.loads(previous['plan'])
                if ((cached.get('unified_controller') is True) != (policy.get('unified_controller') is True)):
                    return stale
                if previous['purpose'] == 'call_plan':
                    # No old model is loaded merely to inspect a cached legacy
                    # plan when the selected runtime has no such provider.
                    if not active:
                        return stale
                    chosen = dual_plan.session_map(cached)
                    if (not chosen or dual_plan.current(
                            db, job, scope, snapshot, now(), mapping=chosen, dual=dual)):
                        return stale
                elif active:
                    return stale
                return dict(status='ready', reason=previous['reason'], source=previous['source'], plan=cached)
            return stale
        started = utc(now())
        mode = policy.get('mode', 'LOCAL_ONLY')
        if mode not in ('LOCAL_ONLY', 'CLOUD_SYNTHETIC', 'CLOUD_FILTERED'):
            mode = 'unknown'
        gate = _gate(mode, policy, snapshot)
        denial = None
        context = None
        if options:
            denial = dual_plan.current(db, job, scope, snapshot, started)
            if not denial:
                try:
                    context = dual_plan.reservation_context(job, snapshot, scope, revision, dual, options,
                                                            started, now, placed)
                except (KeyError, TypeError, ValueError, OverflowError):
                    denial = 'plan_invalid'
        if active:
            mode = options['mode']
            gate = dict(allowed=bool(options['enabled'] and not denial), filter_version='call_plan.v1',
                        reason=denial or 'preparing')
        db.execute('''INSERT INTO dialog_plan_checked
            (run,job_id,admission_version,revision,reservation_id,claim_version,plan_version,snapshot_id,
             mode,filter_version,purpose,allowed,status,reason,source,checked_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'preparing',?,'none',?)''',
            (*key, revision, reservation_id, claim_version, job['plan_version'], snapshot['snapshot_id'],
             mode, gate['filter_version'], 'call_plan' if active else 'dialog_plan', gate['allowed'], gate['reason'], started))

    if active and denial:
        result = dict(status='held', reason=denial, source='none', plan=None)
    elif active:
        result = dual_plan.prepare(job, snapshot, revision, dual, options, started, context=context)
    else:
        if options and options['enabled'] and not denial:
            # Теневой режим не меняет ни публикацию, ни допуск исходной кампании.
            dual_plan.prepare(job, snapshot, revision, dual, options, started, context=context)
        result = _prepare(gate, policy, client, scope, snapshot, revision)
    with db:
        begin_write(db)
        stamp = now()
        current = _current(db, *binding)
        latest = db.execute('''SELECT max(revision) FROM dialog_plan_checked
                               WHERE run=? AND job_id=? AND admission_version=?''', key).fetchone()[0]
        if not current or current['run'] != job['run'] or current['snapshot'] != job['snapshot'] or latest != revision:
            result = stale
        elif active:
            denial = dual_plan.current(db, current, scope, snapshot, stamp, dual=dual,
                                       mapping=dual_plan.session_map(result['plan']))
            if denial:
                result = dict(status='held', reason=denial, source='none', plan=None)
        if result['status'] == 'held':
            scheduler.release_reservation(db, job, utc(stamp))
            db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=?', (job['run'],))
            if result['reason'] in ('review_no_questions', 'plan_expired'):
                from .attempts import _CALLBACKS
                scheduler._review(db, job, job['basis'] in _CALLBACKS)
                db.execute('DELETE FROM scheduler_state WHERE run=? AND job_id=?', key[:2])
            else:
                db.execute("UPDATE attempt_jobs SET state='held' WHERE run=? AND job_id=?", key[:2])
                scheduler.recheck_promise(db, scope, job, json.loads(job['settings']), stamp)
        db.execute('''UPDATE dialog_plan_checked SET status=?,reason=?,source=?,plan=?,checked_at=?
                      WHERE run=? AND job_id=? AND admission_version=? AND revision=?''',
                   (result['status'], result['reason'], result['source'],
                    json.dumps(result['plan']) if result['plan'] else None, utc(stamp), *key, revision))
    return result
