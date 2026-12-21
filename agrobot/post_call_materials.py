"""Bind the accepted Post-Call decision to operator evidence without rewriting the input.

The finalizer owns the write transaction. Reads recheck the caller and resolve
late audio against the same observations, never against a newer contact card.
"""

from datetime import datetime
import json
import re

from . import evidence
from .facts import _ASSENT, _LINK, _normalize, _speech, _literal, _spoken as requires_readback
from .schema import validate_card


_SCOPE = ('owner_id', 'campaign_id', 'run_id')
_IDENTITIES = (*_SCOPE, 'contact_id', 'attempt_id', 'call_id', 'manager_id', 'line_id', 'job_id')
_AXES = ('technical_status', 'stage', 'next_action', 'refusal_status')
_META = ('urgent', 'reason', 'rule_id', 'decision_id', 'card_version', 'plan_version',
         'plan_ref', 'no_plan_reason', 'refusal_id', 'json_ref', 'occurred_at', 'resolved')


def _same(a, b):
    return evidence._dumps(a) == evidence._dumps(b)


def _pick(data, keys):
    return {k: data[k] for k in keys if k in data}


def _match(data, expected):
    return all(k in data and _same(data[k], v) for k, v in expected.items())


def _cell(value, fact, unit):
    """Drafts and unbound claims are never confirmed by the shape of their JSON."""
    if type(fact) is not dict or 'value' not in fact or not _same(value, fact['value']):
        return dict(value=value, unit=unit, status='missing' if value is None else 'unverified', source=None)
    status = fact.get('confirmation')
    if status not in ('previous', 'withdrawn', 'unknown', 'candidate', 'reference'):
        status = 'unverified'
    if (status in ('withdrawn', 'unknown') and value is not None
            or unit and value is not None and fact.get('unit') != unit):
        status = 'unverified'
    actual_unit = unit if unit and value is not None else fact.get('unit', unit)
    cell = dict(value=value, unit=actual_unit, status=status, source=None)
    cell.update(_pick(fact, ('reason', 'clarifications', 'version', 'currency')))
    return cell


def project_fields(schema, card, facts):
    """Pure typed projection before resolving any addresses. Keep empty sibling tables."""
    data = validate_card(schema, card)['card']
    result = dict(fields={}, tables={})
    for spec in schema['fields']:
        key = spec['key']
        if spec['type'] != 'array<object>':
            result['fields'][key] = _cell(data.get(key), facts.get(key), spec.get('unit'))
            continue
        rows = result['tables'][key] = []
        for record in data.get(key) or []:
            item = record['item_id']
            fields = {}
            for column in spec['fields']:
                name = column['key']
                path = f'{key}/{item}/{name}'
                fields[name] = _cell(record.get(name), facts.get(path), column.get('unit'))
            rows.append(dict(item_id=item, fields=fields))
    return result


def _cells(card):
    for field, cell in card['fields'].items():
        yield field, (None, None, field), cell
    for table, rows in card['tables'].items():
        for row in rows:
            item = row['item_id']
            for field, cell in row['fields'].items():
                yield f'{table}/{item}/{field}', (table, item, field), cell


def _authorized_attempt(db, actor, aid):
    row = evidence._attempt(db, actor, aid)
    if not _match(row, _pick(actor, _IDENTITIES)):
        raise PermissionError('Результат недоступен')
    return row


def _sealed(db, row):
    """The dispatch generation survives release even when the job no longer points at it."""
    rows = db.execute('''SELECT p.packet,p.decision_id,f.request AS accepted,r.snapshot,r.reservation_id,
                         r.admission_version,r.claim_version,j.state AS job_state FROM reservations r
                         JOIN reservation_progress p USING(run,reservation_id,admission_version)
                         JOIN attempt_jobs j ON j.run=r.run AND j.job_id=r.job_id AND j.contact_id=:contact_id
                         JOIN attempt_events f ON f.run=r.run AND f.attempt_id=:attempt_id
                            AND f.line_id IS :line_id AND f.kind='attempt_finished' AND f.outcome='accepted'
                            AND f.request_key='finish:' || :attempt_id
                         WHERE r.run=:run AND r.job_id=:job_id AND p.decision_id IS NOT NULL
                         AND p.background='done'
                         AND json_extract(p.packet,'$.attempt_id')=:attempt_id''', row).fetchall()
    evidence._check(len(rows) == 1, 'Нет единственного применённого решения')
    saved = dict(rows[0])
    packet, reserved = json.loads(saved['packet']), json.loads(saved['snapshot'])
    expected = dict(_pick(row, ('attempt_id', 'call_id', 'contact_id', 'line_id', 'job_id', 'manager_id',
                                'started_at', 'ended_at')),
                    **_pick(saved, ('reservation_id', 'admission_version', 'claim_version')),
                    plan_version=reserved['plan_version'],
                    kind='attempt_finished', scope=_pick(row, _SCOPE), technical_status=row['status'],
                    reservation_version=saved['admission_version'], snapshot_id=reserved.get('snapshot_id'))
    # Cancelling the active plan increments the job's version. The dispatch
    # snapshot and the accepted end-of-call event retain the original one.
    initial = evidence._integer(reserved['plan_version'])
    evidence._check((row['plan_version'] == initial or
                     (saved['job_state'] == 'cancelled' and row['plan_version'] == initial + 1))
                    and _same(packet, json.loads(saved['accepted']))
                    and _match(packet, expected) and _match(row, _pick(packet, _SCOPE))
                    and _match(reserved, _pick(row, ('manager_id', 'contact_id'))),
                    'Пакет относится к другой попытке или версии допуска')
    config = {}
    if packet['snapshot_id'] is not None:
        record = db.execute('SELECT body FROM config_snapshots WHERE owner_id=? AND snapshot_id=?',
                            (row['owner_id'], packet['snapshot_id'])).fetchone()
        evidence._check(record is not None, 'Отсутствует закреплённая конфигурация')
        config = json.loads(record[0])
        evidence._check(_match(config, dict(_pick(row, ('manager_id', 'campaign_id')),
                                           snapshot_id=packet['snapshot_id'])), 'Чужая конфигурация')
        for key in ('manager_version', 'config_version'):
            evidence._integer(config[key], 1)
    versions = {k: config.get(k) for k in ('manager_version', 'config_version')}
    evidence._check(_match(versions, _pick(packet, versions)), 'Версии публикации не совпадают')
    schema = config['blocks']['schema'] if config else {'fields': []}
    return packet, saved['decision_id'], versions, schema


def _address(record):
    return tuple(record.get(k) for k in ('table_key', 'item_id', 'field'))


def _observations(packet):
    state = packet.get('facts_state') or packet
    return state.get('events', state.get('observations', {})), state.get('questions', [])


def _belongs(obj, packet):
    expected = dict(packet['scope'], **_pick(packet, ('attempt_id', 'call_id', 'line_id', 'session_id',
                                                     'manager_id', 'snapshot_id', 'plan_version')))
    return (obj.get('contact_id', packet['contact_id']) in (packet['contact_id'], str(packet['contact_id']))
            and type(obj.get('contact_id', packet['contact_id'])) in (int, str)
            and _match(expected, _pick(obj, expected))
            and _same(obj.get('scope', packet['scope']), packet['scope']))


def _observation(packet, address, fact, schema):
    """Find a sealed observation for this exact value, unit, field and position."""
    source = fact.get('source')
    if type(source) is not dict or not source or not _belongs(source, packet):
        return None
    status = fact.get('confirmation')
    target = dict(zip(('table_key', 'item_id', 'field'), address))
    for part in (source, source.get('statement', {}), source.get('answer', {})):
        if type(part) is not dict or not _match(target, _pick(part, target)):
            return None
    if status not in ('confirmed', 'withdrawn', 'unknown'):
        return None
    if status == 'confirmed' and (fact['value'] is None or
                                  isinstance(fact['value'], str) and not fact['value'].strip()):
        return None
    events, questions = _observations(packet)
    expected = dict(kind=status, attempt_id=packet['attempt_id'], value=fact['value'], unit=fact.get('unit'),
                    source=source.get('statement', source))
    for eid, event in events.items():
        if (not isinstance(eid, str) or not eid.strip() or not _match(event, dict(expected, event_id=eid))
                or _address(event) != address
                or event.get('reason') != fact.get('reason') or not _belongs(event, packet)
                or not _match(event, dict(campaign_id=packet['scope']['campaign_id'], line_id=packet['line_id'],
                                          session_id=packet['session_id']))):
            continue
        if status == 'confirmed' and requires_readback({'schema': schema}, event):
            if (not all(k in source and _match(event, {k: source[k]}) for k in (*_LINK, 'answer'))
                    or not any(_match(q, dict(_pick(event, _LINK), attempt_id=packet['attempt_id'],
                                              event_id=eid, status='processed', outcome='answered'))
                               and _address(q) == address for q in questions)):
                continue
        return eid
    return None


def _spoken(lines, packet, source, role):
    """Match one incoming transcript revision, never an outgoing readback or a similar number."""
    _speech(source)
    if not _belongs(source, packet):
        return None
    turn, revision = source['turn_id'], source['revision']
    voice = [u for u in lines if u['turn_id'] == turn and u['direction'] == 'in']
    if not voice or max(u['revision'] for u in voice) != revision:
        return None
    matches = [u for u in voice if u['revision'] == revision]
    if len(matches) != 1:
        return None
    line = matches[0]
    quote = _normalize(source['quote'])
    if not re.search(r'(?<!\w)' + re.escape(quote) + r'(?!\w)', _normalize(line['text'])):
        return None
    aid = packet['attempt_id']
    uid = line['utterance_id']
    sid = f'transcript:{aid}:{uid}'
    if '+' in uid or len(sid) > 256:
        return None
    return dict(attempt_id=aid, source_id=sid, role=role, turn_id=turn,
                revision=revision, quote=source['quote'])


def _proof(lines, packet, event, address, schema):
    statement = event['source']
    try:
        first = _spoken(lines, packet, statement, 'statement')
        if not first:
            return None
        if event['kind'] != 'confirmed':
            return first
        state = dict(packet.get('facts_state') or {}, schema=schema)
        if not requires_readback(state, event):
            _literal(state, event)
            return first
        answer = event['answer']
        second = _spoken(lines, packet, answer, 'answer')
        if (second and statement['turn_id'] != answer['turn_id'] and statement['time_ms'] < answer['time_ms']
                and _normalize(answer['quote']).rstrip('.!') in _ASSENT):
            return [first, second]
    except (ValueError, KeyError, TypeError):
        return None
    return None


def _origin(db, actor, row, aid, cache):
    if aid not in cache:
        previous = _authorized_attempt(db, actor, aid)
        if previous['contact_id'] != row['contact_id'] or (aid != row['attempt_id'] and (
                not previous['ended_at'] or not row['started_at']
                or datetime.fromisoformat(previous['ended_at']) > datetime.fromisoformat(row['started_at']))):
            raise PermissionError('Недоступная попытка-источник')
        packet, _, _, schema = _sealed(db, previous)
        cache[aid] = packet, evidence._entries(db, aid, 'utterances'), schema
    return cache[aid]


def _wiki_source(db, actor, row, aid, observation_id, address, value):
    """Resolve typed Wiki quote proof to the same operator transcript API."""
    from integration.contracts import DialogueCapture
    from integration.postcall_merge import verified_evidence
    prior = _authorized_attempt(db, actor, aid)
    if prior['contact_id'] != row['contact_id']:
        return None
    if aid != row['attempt_id'] and (not prior['ended_at'] or not row['started_at'] or
            datetime.fromisoformat(prior['ended_at']) > datetime.fromisoformat(row['started_at'])):
        return None
    packet, _, _, _ = _sealed(db, prior)
    if not packet.get('dialogue_capture'):
        return None
    capture = DialogueCapture.model_validate_json(evidence._dumps(packet['dialogue_capture']))
    ob = next((o for o in capture.observations if o.observation_id==observation_id),None)
    if (ob is None or ob.status not in ('confirmed','revoked') or not _same(ob.value,value)
            or (ob.address.table_key,ob.address.item_id,ob.address.field_key) != address):
        return None
    refs=verified_evidence(capture)
    if set(ob.evidence_refs)-refs.keys():
        return None
    quotes=[]
    lines=evidence._entries(db,aid,'utterances')
    for key in ob.evidence_refs:
        ref=refs[key]
        if ref.kind!='transcript_quote':
            continue
        matches=[u for u in lines if u['turn_id']==ref.turn_id and u['direction']=='in'
                 and u['text'][ref.start_char:ref.end_char]==ref.quote]
        if len(matches)!=1:
            return None
        line=matches[0]
        quotes.append(dict(attempt_id=aid,source_id=f"transcript:{aid}:{line['utterance_id']}",
            turn_id=ref.turn_id,revision=line['revision'],quote=ref.quote,start_char=ref.start_char,end_char=ref.end_char,
            role='statement' if not quotes else 'answer'))
    return quotes[0] if len(quotes)==1 else quotes or None


def _attach_wiki(db, actor, row, address, cell, fact):
    source=fact['source']
    aid=source.get('attempt_id')
    identifier=source.get('observation_id')
    if not isinstance(aid,str) or not isinstance(identifier,str):
        return
    cell['wiki_observation']=dict(attempt_id=aid,observation_id=identifier)
    try:
        cell['source']=_wiki_source(db,actor,row,aid,identifier,address,cell['value'])
    except (PermissionError,ValueError):
        cell['source']=None
    if fact.get('confirmation')=='confirmed':
        cell['status']='confirmed' if cell['source'] else 'pending_evidence'


def _attach(db, actor, row, cache, path, address, cell, fact):
    if not _same(cell['value'], fact.get('value')) or not _same(cell['unit'], fact.get('unit')):
        return
    source = fact.get('source')
    if not source or type(source) is not dict:
        return
    aid = fact.get('attempt_id', source.get('attempt_id', row['attempt_id']))
    if type(aid) is not str or not aid.strip():
        return
    try:
        packet, lines, schema = _origin(db, actor, row, aid, cache)
    except PermissionError:
        # A visible value cannot grant the right to open a different run's recording.
        return
    captured = (packet.get('facts_state') or packet).get('facts', {}).get(path, {})
    if not _match(captured, _pick(fact, ('value', 'unit', 'confirmation', 'source'))):
        return
    eid = _observation(packet, address, fact, schema)
    if eid is None:
        return
    if aid != row['attempt_id']:
        prior = evidence._read_result(db, aid)
        if not prior or not any(addr == address and field.get('observation', {}).get('event_id') == eid
                                and _match(field, _pick(cell, ('value', 'unit')))
                                for _, addr, field in _cells(prior)):
            return
    event = _observations(packet)[0][eid]
    cell['observation'] = dict(attempt_id=aid, packet_id=packet['event_id'], event_id=eid)
    cell['source'] = _proof(lines, packet, event, address, schema)
    if fact['confirmation'] == 'confirmed':
        cell['status'] = 'confirmed' if cell['source'] else 'pending_evidence'


def _refresh(db, actor, row, card):
    cache = {}
    for _, address, cell in _cells(card):
        wiki = cell.get('wiki_observation')
        if wiki:
            try:
                cell['source']=_wiki_source(db,actor,row,wiki['attempt_id'],wiki['observation_id'],address,cell['value'])
            except (PermissionError,ValueError):
                cell['source']=None
            if cell['status'] in ('confirmed','pending_evidence'):
                cell['status']='confirmed' if cell['source'] else 'pending_evidence'
            continue
        ref = cell.get('observation')
        if not ref:
            continue
        try:
            packet, lines, schema = _origin(db, actor, row, ref['attempt_id'], cache)
        except PermissionError:
            cell.pop('observation')
            cell['source'] = None
            if cell['status'] in ('confirmed', 'pending_evidence'):
                cell['status'] = 'unverified'
            continue
        event = _observations(packet)[0].get(ref['event_id'])
        evidence._check(packet['event_id'] == ref['packet_id'] and event and _address(event) == address
                        and _match(event, _pick(cell, ('value', 'unit'))), 'Изменилось наблюдение')
        cell['source'] = _proof(lines, packet, event, address, schema)
        if cell['status'] in ('confirmed', 'pending_evidence'):
            cell['status'] = 'confirmed' if cell['source'] else 'pending_evidence'
    card['materials'] = evidence.material_refs(db, actor, row['attempt_id'])
    card['evidence_incomplete'] = any(cell['status'] in ('pending_evidence', 'unverified')
                                      for _, _, cell in _cells(card))
    return card


def _import_source(db, row, field, cell, fact, kind=None):
    """Resolve the first accepted import of this value, independently for each contact field."""
    source = fact.get('source')
    key = 'phone' if field == 'phone_e164' else field
    value = cell['value']
    if (type(value) not in (str, int, float, bool) or type(value) is str and not value.strip()
            or fact.get('confirmation') not in ('confirmed', 'imported')
            or not _same(fact.get('value'), value) or not _same(fact.get('unit'), cell['unit'])
            or type(source) is not dict or source.get('kind', 'import') != 'import'
            or source.keys() - {'import_id', 'row_number', 'kind', 'origin'}
            or type(source.get('row_number')) is not int or source['row_number'] < 2
            or type(source.get('import_id')) is not str or not source['import_id'].strip()):
        return
    # A later import can fill an empty time zone without becoming the source of the
    # enterprise or phone. Match post_call._import_sources in order of application.
    receipts = db.execute('''SELECT p.import_id,p.source,r.value FROM import_previews p
                         JOIN import_events e USING(import_id) JOIN json_each(e.receipt,'$.rows') r
                         WHERE p.owner_id=? AND p.campaign_id=? AND e.kind='import_applied'
                         AND json_extract(e.receipt,'$.import_id')=p.import_id
                         AND json_extract(e.receipt,'$.source')=p.source
                         AND json_extract(r.value,'$.status')='accepted'
                         AND json_extract(r.value,'$.contact_id')=?
                         AND json_extract(r.value,'$.phone')=?
                         ORDER BY e.rowid,r.key''',
                         (row['owner_id'], row['campaign_id'], row['contact_id'], row['phone_e164']))
    expected = dict(contact_id=row['contact_id'], row_number=source['row_number'],
                    phone=row['phone_e164'], status='accepted', errors={})
    for batch, origin, raw in receipts:
        imported = json.loads(raw)
        # Do not interpolate a campaign key into a JSON path; 0 and false are distinct.
        values = imported if key in ('enterprise', 'phone', 'timezone') else imported.get('fields', {})
        if kind and values is not imported and imported.get('field_types', {}).get(key) != kind:
            continue
        if not _match(values, {key: value}) or imported.get('field_units', {}).get(key) != cell['unit']:
            continue
        if (batch == source['import_id'] and origin == source.get('origin', origin)
                and _match(imported, expected)):
            cell.update(status='imported', source=dict(kind='import', import_id=batch,
                                                      row_number=source['row_number'], origin=origin))
        break


def _project_materials(db, actor, row, schema, values, facts, cache):
    """Resolve the actual Post-Call fields before attaching the decision metadata."""
    card = project_fields(schema, values, facts)
    types = {f['key']: f['type'] for f in schema['fields']}
    for path, address, cell in _cells(card):
        fact = facts.get(path, {})
        source = fact.get('source')
        if type(source) is dict and source.get('kind')=='wiki':
            _attach_wiki(db,actor,row,address,cell,fact)
        elif address[0] is None and type(source) is dict and 'import_id' in source:
            _import_source(db, row, path, cell, fact, types[path])
        else:
            _attach(db, actor, row, cache, path, address, cell, fact)
        if fact.get('history'):
            cell['history'] = [_cell(old.get('value'), old, old.get('unit')) for old in fact['history']]
    return card


def _receipt(db, row, packet, decision_id, versions, projection, result):
    """Cross-check the immutable receipt, the journal and the exact persisted projection."""
    expected = dict(_pick(packet, ('scope', 'attempt_id', 'call_id', 'manager_id', 'contact_id', 'job_id',
                                   'line_id', 'snapshot_id', 'reservation_id', 'admission_version',
                                   'claim_version')),
                    kind='result_applied', decision_id=decision_id, packet_id=packet['event_id'],
                    outcome='applied')
    evidence._check(type(result) is dict and type(projection) is dict and _match(result, expected)
                    and type(projection.get('complete')) is bool and type(result.get('urgent')) is bool
                    and type(result.get('resolved')) is bool and 'plan_ref' in result
                    and type(result.get('axes')) is dict and set(result['axes']) == set(_AXES)
                    and result['axes']['technical_status'] == packet['technical_status']
                    and type(result.get('versions')) is dict,
                    'Квитанция не относится к этой проекции')
    receipt = db.execute("""SELECT e.request,e.version,e.event_id,e.occurred_at,p.resolved,r.snapshot,
                           d.decision_id,d.json_ref,d.card_version,d.next_job_id,d.projection
                    FROM post_call_results d JOIN attempt_events e
                      ON e.event_id=d.event_id AND e.run=d.run AND e.attempt_id=d.attempt_id
                    JOIN reservations r ON r.run=d.run AND r.job_id=:job_id
                      AND r.reservation_id=:reservation_id AND r.admission_version=:admission_version
                      AND r.claim_version IS :claim_version
                    JOIN reservation_progress p ON p.run=r.run AND p.reservation_id=r.reservation_id
                      AND p.admission_version=r.admission_version AND p.decision_id=d.decision_id
                    WHERE d.run=:run AND d.attempt_id=:attempt_id AND d.contact_id=:contact_id
                      AND e.kind='result_applied' AND e.outcome='applied' AND e.line_id IS :line_id
                      AND e.request_key='result:' || :attempt_id""", dict(packet,run=row['run'])).fetchone()
    evidence._check(receipt is not None and _same(result,dict(json.loads(receipt['request']),
                    event_id=receipt['event_id'], version=receipt['version'], outcome='applied'))
                    and _match(result,_pick(dict(receipt),('decision_id','json_ref','occurred_at')))
                    and receipt['resolved'] == int(result['resolved'])
                    and _same(json.loads(receipt['projection']),projection),
                    'Нет совпадающей квитанции применения')
    base = evidence._integer(json.loads(receipt['snapshot'])['card'].get('card_version',0))
    number = evidence._integer(receipt['card_version'],base+1)
    previous = evidence._integer(packet['plan_version'])
    action = result['axes']['next_action']
    plan = result['plan_ref']
    if plan is None:
        evidence._check(receipt['next_job_id'] is None and action in ('complete','manager_review'),
                        'Ожидался адрес плана')
    else:
        evidence._check(type(plan) is dict and action in ('retry','callback_evening','schedule_date')
                        and receipt['next_job_id'] and receipt['next_job_id'] != packet['job_id']
                        and _match(plan,dict(job_id=receipt['next_job_id'],basis=action,plan_version=previous+1))
                        and type(plan.get('due_at')) is str and plan['due_at'], 'Другой план продолжения')
    expected_versions = dict(versions,card_version=number,plan_version=None if plan is None else previous+1,
                             previous_plan_version=previous,reservation_version=packet['reservation_version'],
                             claim_version=packet['claim_version'])
    evidence._check(_same(result['versions'],expected_versions), 'Не совпадают версии результата')
    return base


def _applied_card(db, row, result):
    """Check the mutable card and successor only at first binding, never on a historical read."""
    stored = db.execute('SELECT card FROM attempt_cards WHERE run=? AND contact_id=?',
                        (row['run'],row['contact_id'])).fetchone()
    axes = result['axes']
    expected = dict(_pick(result,('decision_id','json_ref','rule_id','reason','urgent')),
                    card_version=result['versions']['card_version'],line=axes['technical_status'],
                    stage=axes['stage'],action=axes['next_action'],activity=axes['refusal_status'])
    evidence._check(stored is not None and _match(json.loads(stored[0]),expected),
                    'Оси или версия карточки не совпадают с решением')
    plan = result['plan_ref']
    if plan is not None:
        successor = db.execute('''SELECT j.job_id,j.plan_version,j.basis,j.due_at FROM attempt_jobs j
            JOIN active_plans p USING(contact_id,job_id,plan_version)
            WHERE j.run=? AND j.contact_id=? AND p.run_id=? AND j.job_id=?
            AND j.state='waiting' AND j.attempt_id IS NULL''',
            (row['run'],row['contact_id'],row['run_id'],plan['job_id'])).fetchone()
        evidence._check(successor is not None and _match(plan,dict(successor)), 'Не найдено следующее задание')
        if plan['basis'] != 'retry':
            evidence._check(_match(json.loads(stored[0]),dict(callback_at=plan['due_at'],
                            time_agreement=plan['time_agreement'])), 'Не совпадает согласованный слот')


def bind_post_call(db, actor, packet, projection, result):
    """Call after completion._advance saves the decision, before the finalizer commits."""
    evidence._check(db.in_transaction, 'Нет транзакции финализации')
    row = _authorized_attempt(db, actor, packet.get('attempt_id'))
    saved, decision_id, versions, schema = _sealed(db, row)
    evidence._check(_same(saved, packet), 'Передан изменённый пакет')
    base = _receipt(db, row, saved, decision_id, versions, projection, result)
    contact = projection.get('contact', {})
    evidence._check(_match(row, _pick(contact, ('contact_id', 'enterprise', 'phone_e164'))),
                    'Другая карточка контакта')
    signature = evidence._hash(evidence._dumps([saved, projection, result]).encode())
    prior = evidence._read_result(db, row['attempt_id'])
    if prior is not None:
        evidence._check(prior.get('binding_sha256') == signature, 'У попытки уже есть другое решение')
        return prior

    _applied_card(db,row,result)
    cache = {row['attempt_id']: (saved, evidence._entries(db, row['attempt_id'], 'utterances'), schema)}
    card = _project_materials(db, actor, row, schema, projection['card'], projection['facts'], cache)
    card.update(_pick(result, (*_META, 'event_id', 'packet_id', 'version', 'axes', 'versions')))
    card.update(result['axes'])
    card.update(result['versions'])
    card.update(_pick(saved, ('job_id', 'snapshot_id', 'reservation_id', 'reservation_version', 'claim_version',
                              'line_id', 'started_at', 'end_reason')))
    card.update(binding_sha256=signature, input_plan_version=saved['plan_version'],
                input_card_version=saved.get('card_version'), reserved_card_version=base,
                previous_card_version=result['versions']['card_version']-1, phone_e164=row['phone_e164'],
                enterprise=row['enterprise'], complete=projection['complete'], incomplete=not projection['complete'],
                missing=projection['missing'], material_gaps_at_finish=saved.get('missing', {}),
                conflicts=[_pick(c, ('path', 'reason')) for c in projection['conflicts']],
                questions=[_pick(q, ('question_id', 'field', 'table_key', 'item_id', 'status', 'outcome',
                                     'kind', 'text', 'event_id')) for q in projection['questions']])
    plan = result['plan_ref']
    if plan is not None:
        card['plan'] = dict(plan,next_action=plan['basis'])
        if plan['basis'] != 'retry':
            card['plan']['callback_at'] = plan['due_at']
    else:
        card['no_plan_reason'] = result['reason']
    card['materials'] = evidence.material_refs(db, actor, row['attempt_id'])
    card['evidence_incomplete'] = any(cell['status'] in ('pending_evidence', 'unverified')
                                      for _, _, cell in _cells(card))
    return evidence.bind_result(db, actor, row['attempt_id'], card)


def current_result(db, actor, attempt_id):
    """Live links for authorized views, separate from the frozen decision and previous exports."""
    with evidence._transaction(db):
        row = _authorized_attempt(db, actor, attempt_id)
        card = evidence._read_result(db, attempt_id)
        if card is None:
            return None
        evidence._check(_match(row, _pick(card, evidence._IDS)), 'Чужой результат')
        if 'binding_sha256' not in card:
            return card
        return _refresh(db, actor, row, card)
