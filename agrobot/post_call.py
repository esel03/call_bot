"""Приём среза попытки, предпросмотр и однократное применение Post-Call."""

import json
import re
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from itertools import dropwhile
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import completion, funnel, promises, scheduler
from .attempts import AttemptStore, _attempt_disputed, _authorized, _new_job, _retry_due
from .commands import _contact, _id, blocked, forbidden, utc
from .facts import _counts, is_assent, observed_changes, preserves_known, project_facts
from .finish_identity import FinishIdentity, _same_payload, compare_finish
from .publication import PublicationStore
from .schema import validate_card
from .storage import begin_write, handoff


_BINDING = (*completion._KEY, 'reservation_version', 'contact_id', 'manager_id', 'snapshot_id',
            'plan_version', 'attempt_id', 'line_id', 'call_id', 'session_id')

# Эти имена принадлежат проекции запуска, но не запрещены в схеме кампании.
_CARD_META = {'line', 'stage', 'action', 'activity', 'contact_id', 'card_version', 'decision_id', 'json_ref',
              'rule_id', 'reason', 'urgent', 'callback_at', 'time_agreement', 'stop_requested', 'violation',
              'facts', 'questions', 'lot_bindings', 'missing', 'complete', 'conflicts', 'schema_fields', 'fields',
              'wiki_provenance', 'wiki_extraction'}


def _receipt(event):
    return {k: event[k] for k in ('event_id', 'version', 'outcome')}


def _accept(db, actor, packet, received, *, generation=None):
    """Внутри транзакции писателя. Только координатор передаёт готовое поколение."""
    store = AttemptStore(db, completion._now)
    run = store._run(packet['scope'])
    key = 'finish:' + packet['attempt_id']
    prior = run and store._prior(run, key)
    if generation is not None:
        # Приём и постановка работы неделимы. Уже принятый итог без своего
        # пакета в reservation_progress — не основание ставить вторую работу.
        if not run or run['id'] != generation['run'] or prior:
            raise ValueError('Нарушена связь итога с резервом')
        generation.update(packet=packet, queued_at=received, background='queued')
        return store._record(run, 'attempt_finished', 'accepted', key, json.dumps(packet, allow_nan=False),
                             received, generation['attempt_id'], generation['line_id'], at=generation['ended_at'])

    # Внешний пакет сам по себе не доказывает ни отбой, ни решение по ASR.
    if not prior:
        return forbidden()
    original = json.loads(prior['request'])
    binding = dict(original['scope'], **{k: original[k] for k in _BINDING})
    if packet.get('line_id') != prior['line_id'] or not completion._consistent(actor, binding):
        return forbidden()
    try:
        identity = compare_finish(original, packet)
        if identity == FinishIdentity.DIFFERENT_ATTEMPT:
            return forbidden()
        if identity == FinishIdentity.DUPLICATE:
            return _receipt(prior)
        body = packet.copy()
        body.pop('transport', None)
        request = json.dumps(dict(reason=identity.value, accepted_id=prior['event_id'], packet=body),
                             sort_keys=True, allow_nan=False)
    except (ValueError, RecursionError, OverflowError):
        return dict(outcome='invalid', event_id=None, version=None)

    # Одно свидетельство на несовместимый вход, без влияния на исход линии.
    key = 'finish-conflict:' + sha256(request.encode()).hexdigest()
    saved = store._prior(run, key)
    receipt = _receipt(saved) if saved else store._record(
        run, 'attempt_finished', 'conflict', key, request, received,
        prior['attempt_id'], prior['line_id'], at=prior['occurred_at'])
    return dict(receipt, reason=identity.value)


def accept(db, actor, packet):
    """Доставить пакет повторно, в том числе после выдачи работы или потери ответа."""
    received = utc(completion._now())
    with handoff, db:
        begin_write(db)
        if (type(packet) is not dict or packet.get('kind') != 'attempt_finished'
                or not _authorized(actor, packet.get('scope'))
                or not _id(packet.get('attempt_id')) or not _id(packet.get('event_id'))):
            return forbidden()
        receipt = _accept(db, actor, packet, received)
    return receipt


def _import_sources(db, row, contact, schema=None):
    # Повторный импорт может дополнить только один реквизит. Ссылка нужна
    # на первую принятую строку с этим значением, а не последний preview.
    sources = {}
    specs = {f['key']: f for f in schema['fields']} if schema else {}
    for key, raw in db.execute('''SELECT e.import_id, r.value FROM import_previews p
            JOIN import_events e USING(import_id) JOIN json_each(e.receipt,'$.rows') r
            WHERE p.owner_id=:owner_id AND p.campaign_id=:campaign_id AND e.kind='import_applied'
              AND json_extract(e.receipt,'$.import_id')=p.import_id AND json_extract(e.receipt,'$.source')=p.source
              AND json_extract(r.value,'$.contact_id')=:contact_id
              AND json_extract(r.value,'$.phone')=:phone_e164
              AND json_extract(r.value,'$.status')='accepted' ORDER BY e.rowid''', row):
        imported = json.loads(raw)
        for field, value in contact.items():
            name = 'phone' if field == 'phone_e164' else field
            data = imported if name in ('phone', 'enterprise', 'timezone') else imported.get('fields', {})
            if schema and data is not imported and (
                    imported.get('field_units', {}).get(name) != specs.get(field, {}).get('unit')
                    or imported.get('field_types', {}).get(name) != specs.get(field, {}).get('type')):
                continue
            if value is not None and type(data.get(name)) is type(value) and data[name] == value:
                sources.setdefault(field, dict(import_id=key, row_number=imported['row_number']))
    return sources


def _accepted(db, actor, packet):
    """Историческая принадлежность обязательна даже при повторе после снятия захвата."""
    if not completion._valid_key(actor, packet):
        raise PermissionError('Нет доступа к попытке')
    run = AttemptStore(db, completion._now)._run(packet['scope'])
    row = run and completion._load(db, run, packet)
    if not row or not row['packet'] or compare_finish(row['packet'], packet) != FinishIdentity.DUPLICATE:
        raise PermissionError('Нет принятого среза попытки')
    packet = row['packet']
    snapshot = row['snapshot']
    binding = dict(packet['scope'], **{k: packet[k] for k in _BINDING})
    expected = completion._binding(row)
    if not packet.get('capture_id') and not packet['input_closed']:
        # При потере входа до привязки голоса call_id не доказывает сессию.
        expected['session_id'] = row['media_session_id']
    if (not completion._consistent(actor, dict(binding, dispatch_id=row['dispatch_id'], scope=packet['scope']))
            or snapshot.get('contact_id') != row['contact_id'] or snapshot.get('manager_id') != packet['manager_id']
            or not completion._consistent(packet, expected)):
        raise PermissionError('Чужая попытка')
    return run, row


def _projection_inputs(db, row):
    packet, snapshot = row['packet'], row['snapshot']
    if 'card' not in snapshot or not _id(packet['snapshot_id']):
        raise ValueError('Нет базы карточки на допуске')
    view = PublicationStore(db).snapshot(row['owner_id'], packet['snapshot_id'])
    if (view['campaign_id'] != row['campaign_id'] or view['manager_id'] != packet['manager_id']
            or view['snapshot_id'] != packet['snapshot_id']):
        raise PermissionError('Чужой снимок')
    schema = view['blocks']['schema']
    raw, enterprise, zone = db.execute('''SELECT a.card,c.enterprise,c.timezone FROM campaign_contacts c
        JOIN attempt_cards a USING(contact_id) WHERE a.run=:run AND c.contact_id=:contact_id''', row).fetchone()
    pinned = snapshot['card'].get('fields', {})
    contact = {f['key']: pinned[f['key']] for f in schema['fields']
               if f['type'] != 'array<object>' and f['key'] in pinned}
    contact.update(enterprise=enterprise, phone=row['phone_e164'], timezone=zone)
    sources = _import_sources(db, row, contact, schema) if any(f['key'] in contact for f in schema['fields']) else {}
    return dict(packet=packet, view=view, snapshot=snapshot, stored=json.loads(raw), contact=contact, sources=sources)


def _fields(schema, stored):
    fields = {}
    for field in schema['fields']:
        key = field['key']
        source = stored.get('schema_fields', {}) if key in _CARD_META else stored
        if key in source:
            fields[key] = source[key]
    return fields


def _put_fields(card, fields):
    for key, value in fields.items():
        target = card.setdefault('schema_fields', {}) if key in _CARD_META else card
        target[key] = value


def resume_card(db, job, card, snapshot_id, owner_id):
    """При допуске в другом запуске продолжаем карточку, но не его план и разрешения."""
    head = db.execute('''SELECT p.run,a.card FROM post_call_results p JOIN attempt_cards a USING(run,contact_id)
                         WHERE p.contact_id=? ORDER BY p.card_version DESC LIMIT 1''', (job['contact_id'],)).fetchone()
    if not head or head['run'] == job['run']:
        return
    previous = json.loads(head['card'])
    if card.get('card_version', 0) >= previous['card_version']:
        return
    blocks = PublicationStore(db).snapshot(owner_id, snapshot_id)['blocks']
    # Брать живые значения, включая более свежую правку после прошлого решения.
    _put_fields(card, _fields(blocks['schema'], previous))
    for key in ('card_version', 'facts', 'questions', 'lot_bindings'):
        card[key] = previous[key]
    if previous['stage'] in blocks['funnel']['stages']:
        card['stage'] = previous['stage']
    db.execute('UPDATE attempt_cards SET card=? WHERE run=? AND contact_id=?',
               (json.dumps(card, allow_nan=False), job['run'], job['contact_id']))


def _card(schema, stored, contact, sources):
    # В проекции запуска рядом с данными лежат служебные оси и план.
    # В типизированный объект попадают только ключи закреплённой схемы.
    card = _fields(schema, stored)
    facts = stored.get('facts', {}).copy()
    for field in schema['fields']:
        key = field['key']
        if field['type'] == 'array<object>':
            card.setdefault(key, [])
        elif contact.get(key) is not None and key not in facts:
            if card.get(key) is None:
                card[key] = contact[key]
            if key in sources and type(card[key]) is type(contact[key]) and card[key] == contact[key]:
                facts[key] = dict(value=card[key], unit=field.get('unit'), confirmation='confirmed',
                                  source=sources[key], reason=None, clarifications=0, history=[])
    return validate_card(schema, card)['card'], facts


def _rows(card):
    rows = {(None, None): card}
    for table, items in card.items():
        if isinstance(items, list):
            rows.update({(table, item['item_id']): item for item in items})
    return rows


def _dependency(rows, facts, address, path):
    table, item, field = address
    row = rows.get((table, item))
    # В 1:1 сравниваем отдельный реквизит. Для позиции важны также сами
    # условия партии (в том числе различитель) и единица в свидетельстве.
    value = row.get(field) if table is None else row
    return dict(value=value, fact=facts.get(path))


def _replace(row, field, facts, path, changes, origin):
    previous = facts.get(path)
    history = []
    if previous:
        history = [*previous.get('history', ()), {k: v for k, v in previous.items() if k != 'history'}]
    elif row.get(field) is not None:
        # У старой карточки может не быть цитаты. Ссылаемся на сам срез,
        # не приписывая поставщику подтверждения или единицы новой версии.
        history.append(dict(value=row[field], unit=None, confirmation=None, source=origin))
    row[field] = changes[-1]['value']
    facts[path] = dict(changes[-1], history=history + changes[:-1])


def _merge(packet, view, snapshot, stored, contact, sources):
    schema = view['blocks']['schema']
    base = snapshot['card']
    version, latest = base.get('card_version', 0), stored.get('card_version', 0)
    if not completion._number(version) or not completion._number(latest, version):
        raise ValueError('Неверная версия карточки')
    before, initial = _card(schema, base, {**base.get('fields', {}), **snapshot['contact']}, sources)
    current, facts = _card(schema, stored, contact, sources)
    state, queue = packet['facts_state'], packet['question_state']
    if state is None and queue is None:
        # Недозвон не начинает новый опрос и не стирает предыдущий.
        checked = validate_card(schema, current)
        return dict(card=current, facts=facts, questions=stored.get('questions', []),
                    lot_bindings=stored.get('lot_bindings', []), conflicts=[],
                    missing=checked['missing'], complete=checked['complete'])
    if state is None:
        state = dict(attempt_id=packet['attempt_id'], questions=[], facts={})
    # Resolve relative dates against the original call and the contact's admission
    # snapshot. A new publication or a delayed replay must not shift an appointment.
    clock = packet.get('started_at')
    zone = snapshot['contact'].get('timezone') or packet.get('timezone') or view['blocks']['delivery'].get('timezone')
    state = dict(state, started_at=clock, timezone=zone)
    old_rows, live_rows = _rows(before), _rows(current)
    card = deepcopy(current)
    rows = _rows(card)
    conflicts = []
    origin = dict(reservation_id=packet['reservation_id'], admission_version=packet['admission_version'],
                  card_version=version)
    bindings = state.get('lot_bindings', [])
    reserved = {(b['table_key'], b['item_id']) for b in bindings if b['attempt_id'] == packet['attempt_id']}
    for address, path, changes in observed_changes(state, queue, schema, version):
        table, item, field = address
        key = table, item
        if key not in old_rows and key not in reserved:
            raise ValueError('Нет привязки новой позиции')
        # В разреженном черновике неудача могла записаться как новое null,
        # хотя значение уже было известно. Это не правка и не конфликт.
        if any(index.get(key, {}).get(field) is not None for index in (old_rows, live_rows)):
            # После явного отзыва сохраняем и последующие попытки уточнения.
            changes = list(dropwhile(lambda c: preserves_known(c['confirmation'], c['reason']), changes))
            if not changes:
                continue
        prior = _dependency(old_rows, initial, address, path)
        live = _dependency(live_rows, facts, address, path)
        if not _same_payload(prior, live) or key in reserved and key in old_rows:
            conflicts.append(dict(path=path, base_version=version, current_version=latest,
                                  base=prior, current=live, proposed=changes))
            continue
        if key not in rows:
            if card.get(table) is None:
                card[table] = []
            rows[key] = dict(item_id=item)
            card[table].append(rows[key])
        _replace(rows[key], field, facts, path, changes, origin)
    result, _ = project_facts(dict(state, card=card, facts=facts), schema, queue=queue)
    return dict(result, lot_bindings=bindings, conflicts=conflicts)


def project(db, actor, packet):
    """Один срез чтения; не завершать транзакцию вызвавшего нас писателя."""
    with nullcontext() if db.in_transaction else db:
        if not db.in_transaction:
            db.execute('BEGIN')
        _, row = _accepted(db, actor, packet)
        inputs = _projection_inputs(db, row)
    return _merge(**inputs)


def _time_answer(packet, projection, last):
    """Связь изменения, полной выдачи и ответа уже проверена project по журналу вопросов."""
    queue = packet['question_state']
    if not queue or not packet['facts_state']:
        return None
    response = last['readback_ref']
    # Ссылка без поколения не должна выбирать между двумя выдачами с одним ID.
    history = queue['history'][queue['attempt_history_start']:]
    if (sum(h['response_id'] == response for h in history) != 1
            or queue['active'] and queue['active']['response_id'] == response):
        return None
    for q in projection['questions']:
        if (q['attempt_id'] != packet['attempt_id'] or q.get('response_id') != response
                or q['status'] != 'processed' or q.get('outcome') != 'answered'):
            continue
        origin = queue['questions'][q['question_id']]
        if 'change_ref' in last and origin['turn_id'] != last['change_ref']:
            return None
        answer = q['answer']
        if answer['turn_id'] != last['confirmation_ref'] or not is_assent(answer['quote']):
            return None
        final = packet['final']
        if final and final['turn_id'] == answer['turn_id'] and (
                final['revision'] != answer['revision'] or not is_assent(final['text'])):
            return None
        path = q['field'] if q['table_key'] is None else f"{q['table_key']}/{q['item_id']}/{q['field']}"
        fact = projection['facts'].get(path, {})
        if fact.get('event_id') == q['event_id'] and fact.get('source') == answer:
            return q['text']
    return None


def _matches_time(text, result, agreed_day):
    """Сверяем произнесённые реквизиты с T, не извлекаем новое время из текста."""
    local = result['T'].astimezone(ZoneInfo(result['timezone']))
    day = local.date()
    months = 'января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split()
    named = f'{day.day} {months[day.month - 1]}'
    dates = [day.isoformat(), day.strftime('%d.%m.%Y'), f'{named} {day.year}']
    relative = {0: 'сегодня', 1: 'завтра'}.get((day - agreed_day).days)
    if relative:
        dates.extend([relative, f'{relative} {named}', f'{relative} {day.isoformat()}'])
    zones = [local.tzinfo.key, 'UTC' + result['offset']]
    if local.tzname() == 'MSK':
        zones.extend(['МСК', 'по Москве', 'по московскому времени'])
    date_part = '|'.join(map(re.escape, dates))
    zone_part = '|'.join(map(re.escape, zones))
    words = ' '.join(text.replace(',', ' ').split()).rstrip('?.!')
    return re.fullmatch(r'(?:(?:пере)?звон(?:ить|ю|им|ок)(?: вам)? )?'
                        rf'(?:{date_part}) (?:в )?{local:%H:%M} (?:{zone_part})', words, re.I) is not None


def _slot(db, packet, projection, view, contact, params, job, now):
    agreement = packet['time_agreement'] or {}
    revisions = agreement.get('revisions')
    if not isinstance(revisions, list) or not revisions or not isinstance(revisions[-1], dict):
        return None, 'missing_agreement'
    last = revisions[-1]
    proposals = packet['time_proposals']
    refs = ['readback_ref', 'confirmation_ref']
    if len(revisions) > 1 or len(proposals) > 1 or 'change_ref' in last:
        refs.append('change_ref')
    if not all(_id(last.get(k)) for k in refs):
        return None, 'missing_evidence'
    if proposals:
        latest = proposals[-1]
        if (not isinstance(latest, dict) or any(latest.get(k) != last.get(k)
                for k in ('local_date', 'local_time', 'timezone', *refs) if k in latest)):
            return None, 'agreement_mismatch'
    text = _time_answer(packet, projection, last)
    if not text:
        return None, 'unconfirmed'
    try:
        agreed = datetime.fromisoformat(utc(agreement.get('agreed_at')))
        candidate = utc(packet['callback_at']) if packet['callback_at'] is not None else None
    except (ValueError, OverflowError):
        return None, 'invalid_time'
    # started_at — начало набора. Во время гудков получить согласие нельзя.
    if not datetime.fromisoformat(job['answered_at']) <= agreed <= datetime.fromisoformat(packet['ended_at']):
        return None, 'agreement_time'

    delivery, settings = scheduler.run_policy(params)
    delivery.update(view['delivery'])
    delivery['attempt_limit'] = min(delivery['attempt_limit'], params['attempt_limit'])
    settings = scheduler._owner_time(db, contact['owner_id'], settings)
    bounds = scheduler._bounds(db, job, contact, params, {}, max(job['card_spent'], job['spent']))
    zone = bounds['contact_timezone'] or delivery['timezone']
    if last.get('timezone') != zone or packet['timezone'] not in (None, zone):
        return None, 'timezone_mismatch'
    result = promises.build_promise(dict(agreement, agreed_at=agreed), delivery, settings, bounds, now)
    if result['decision'] != 'schedule':
        return None, result['reason']
    target = utc(result['T'])
    agreed_day = agreed.astimezone(ZoneInfo(zone)).date()
    if candidate not in (None, target) or not _matches_time(text, result, agreed_day):
        return None, 'agreement_mismatch'
    proof = {k: last[k] for k in refs}
    proof.update(local_date=result['local_date'], local_time=last['local_time'], timezone=zone,
                 offset=result['offset'], agreed_at=utc(agreed), T=target, D=utc(result['D']))
    return dict(confirmed=True, allowed=True, agreed_local_date=agreed_day.isoformat(),
                local_date=proof['local_date'], callback_at=target, time_agreement=proof), None


def _wiki_slot(db, packet, proof, view, contact, params, job, now):
    """Recalculate a typed Wiki confirmation through the existing scheduling policy."""
    delivery, settings = scheduler.run_policy(params)
    delivery.update(view['delivery'])
    delivery['attempt_limit'] = min(delivery['attempt_limit'], params['attempt_limit'])
    settings = scheduler._owner_time(db, contact['owner_id'], settings)
    bounds = scheduler._bounds(db, job, contact, params, {}, max(job['card_spent'], job['spent']))
    zone = bounds['contact_timezone'] or delivery['timezone']
    if proof['timezone'] != zone:
        return None, 'timezone_mismatch'
    # The closed input proves the assent occurred within this call. Use the
    # terminal timestamp as the conservative lower bound for a successor slot.
    agreed = datetime.fromisoformat(packet['ended_at'])
    result = promises.build_promise(dict(revisions=[proof], agreed_at=agreed),delivery,settings,bounds,now)
    if result['decision'] != 'schedule':
        return None,result['reason']
    target=utc(result['T'])
    if target!=proof['target']:
        return None,'agreement_mismatch'
    agreement={k:proof[k] for k in ('readback_ref','confirmation_ref','local_time')}
    agreement.update(local_date=result['local_date'],timezone=zone,offset=result['offset'],
                     agreed_at=utc(result['agreed_at']),T=target,D=utc(result['D']))
    return dict(confirmed=True,allowed=True,agreed_local_date=agreed.astimezone(ZoneInfo(zone)).date().isoformat(),
                local_date=agreement['local_date'],callback_at=target,time_agreement=agreement),None


def _is_retry(packet, job):
    # _finish уже создаёт преемника при любом порядке доставки конца и исхода.
    # Ни снятый повтор, ни более новая версия плана им не являются.
    return (packet['technical_status'] in ('busy', 'no_answer') and job is not None
            and job['basis'] == 'retry' and job['state'] == 'waiting' and job['attempt_id'] is None
            and job['plan_version'] == packet['plan_version'] + 1)


def _retry(db, packet, contact, params, job, now):
    if (not _is_retry(packet, job)
            or job['due_at'] != _retry_due(params, packet['technical_status'], packet['ended_at'])):
        return False
    forecast = scheduler.admission_policy(db, job, contact, params, job['card_spent'], now, forecast=True)
    return bool(forecast and not forecast[1]['reason'])


def _review_reason(db, row, projection, contact):
    packet = row['packet']
    if blocked(contact):
        return 'blocked'
    if _attempt_disputed(db, packet['attempt_id']):
        return 'line_conflict'
    if packet['asr'] == 'review' or row['asr'] == 'review':
        return 'asr_review'
    if projection['conflicts'] or any(c.get('outcome') == 'conflict' for c in packet['dialogue_checks']):
        return 'fact_conflict'
    # Только состояние на отбой. Поздняя сверка принадлежит операции, не решению.
    for op in packet['operations']:
        if op['review'] or op['state'] not in ('confirmed', 'declined'):
            return 'operation_' + op['state']
    if packet['facts_state'] and any(c.threshold_reached for c in _counts(packet['facts_state']).values()):
        return 'clarification_limit'


def _conversation(packet, projection):
    def cited(ref):
        transcript = packet['transcript_ref']
        return (_id(transcript) and _id(ref) and ref.startswith(transcript + ':')
                and _id(ref[len(transcript) + 1:]))

    busy = packet['busy_reported'] and cited(packet['busy_source'])
    evening = cited(packet['evening_request'])
    events = (packet['facts_state'] or {}).get('events', {})
    observations = (events.get(f.get('event_id')) for f in projection['facts'].values())
    # Ссылка на прерванную выдачу не является репликой человека.
    heard = any(e and e['attempt_id'] == packet['attempt_id'] and _id(e['source'].get('turn_id'))
                for e in observations)
    queue = packet['question_state'] or {}
    pending = (not projection['complete'] or queue.get('incomplete') or queue.get('active')
               or queue.get('queue') or queue.get('post_call')
               or any(f.get('confirmation') == 'unknown' for f in projection['facts'].values())
               or any(q['attempt_id'] == packet['attempt_id'] and q['status'] == 'planned'
                      for q in projection['questions']))
    machine = packet['end_reason'] in ('hangup_machine', 'answering_machine')
    qualify = not machine and (heard or busy or evening)
    return dict(busy=busy, evening_requested=evening, qualify=qualify, silence=not qualify,
                open_question=bool(pending), hangup=machine)


def _evaluate(db, run, row, *, prepared=None, report=None, transform=None):
    """Одна проекция для правила и записи. Допуск проверяется в той же транзакции."""
    inputs = _projection_inputs(db, row)
    projection = _merge(**inputs)
    extra_context, extraction_issue = {}, None
    if transform is not None:
        projection, extra_context, extraction_issue = transform(inputs, projection)
    if prepared is not None:
        from . import dual_final
        report.update(dual_final.apply(db, row, inputs, projection, prepared))
    packet, stored, view = row['packet'], inputs['stored'], inputs['view']
    params = json.loads(run['settings'])
    contact = _contact(db, run, row['contact_id'])
    job = db.execute('''SELECT j.*,p.spent,a.spent AS card_spent,c.answered_at FROM attempt_jobs j
        JOIN active_plans p USING(contact_id,job_id,plan_version) JOIN attempt_cards a USING(run,contact_id)
        LEFT JOIN attempt_calls c ON c.run=j.run AND c.contact_id=j.contact_id
            AND c.attempt_id=j.attempt_id AND c.call_id=:call_id
        WHERE j.run=:run AND j.contact_id=:contact_id AND p.run_id=:run_id''', row).fetchone()

    # Отказ в карточке относится к источнику. Общая блокировка у соседа
    # снимает допуск, но не переносит к нему отказ и его маршрут.
    status = stored.get('activity', 'active')
    refusal = packet['refusal_status']
    line = packet['technical_status']
    ctx = dict(technical_status=line, stage=stored.get('stage'), refusal_status=status,
               refusal_reason=None if refusal == 'active' else refusal.removeprefix('refused_'))
    issue = _review_reason(db, row, projection, contact) or extraction_issue
    if not issue and report and (report.get('mandatory') or report.get('status') == 'manual_review'):
        issue = 'dual_review_required'
    if not issue and stored.get('stop_requested'):
        issue = 'stop_requested'
    now = completion._now()
    if line == 'answered':
        ctx.update(_conversation(packet, projection))
        if report and any(c['decision'] == 'verified' for c in report.get('changes', ())):
            ctx.update(qualify=not ctx['hangup'], silence=ctx['hangup'])
        if report and report.get('stopped') == 'busy':
            ctx.update(busy=True, open_question=True)
        if issue == 'blocked' and status == refusal == 'active':
            ctx['qualify'] = False
        if not issue and (not job or job['job_id'] != packet['job_id'] or job['attempt_id'] != packet['attempt_id']
                          or job['plan_version'] != packet['plan_version'] or job['state'] != 'connected'
                          or not job['answered_at']):
            issue = 'stale_plan'
        if not issue and not ctx['hangup'] and extra_context.get('callback_proof') is not None:
            ctx['slot'], issue = _wiki_slot(db, packet, extra_context['callback_proof'], view, contact, params, job, now)
        elif not issue and not ctx['hangup'] and (packet['time_agreement'] is not None
                or packet['time_proposals'] or packet['callback_at'] is not None):
            ctx['slot'], issue = _slot(db, packet, projection, view, contact, params, job, now)
    elif not issue and line in ('busy', 'no_answer'):
        ctx['retry_allowed'] = _retry(db, packet, contact, params, job, now)
    # The integration transform is a trusted application callback, not model output.
    # Existing operational statuses and scheduler checks remain authoritative.
    if line == 'answered':
        ctx.update({k: v for k, v in extra_context.items() if k in ('qualify', 'silence', 'open_question', 'busy')})
    ctx['mandatory_review'] = issue is not None
    blocks = view['blocks']
    decision = funnel.preview(blocks['schema'], blocks['funnel'], projection['card'], ctx)
    if issue and decision['reason'] == 'mandatory_review':
        decision['reason'] = issue
    if decision['next_action'] == 'retry':
        decision['plan'].update({k: job[k] for k in ('job_id', 'plan_version', 'due_at')})
    elif decision['next_action'] in funnel._CALLBACKS:
        decision['plan']['time_agreement'] = ctx['slot']['time_agreement']
    return decision, projection, stored, view, job


def decide(db, actor, packet):
    """Предпросмотр одного решения. Не создаёт задание и не завершает работу Post-Call."""
    with nullcontext() if db.in_transaction else db:
        if not db.in_transaction:
            db.execute('BEGIN')
        run, row = _accepted(db, actor, packet)
        return _evaluate(db, run, row)[0]


def _successor(db, row, job, decision):
    """После закрытия исходного job. Чужой или уже снятый план не заменяем."""
    packet, action, plan = row['packet'], decision['next_action'], decision['plan']
    if action == 'retry':
        return {k: job[k] for k in ('job_id', 'plan_version', 'basis', 'due_at')}
    if not plan:
        # Между _finish и take мог появиться конфликт линии или закончиться окно.
        if _is_retry(packet, job):
            scheduler._review(db, job, False)
            db.execute('DELETE FROM scheduler_state WHERE run=? AND job_id=? AND plan_version=?',
                       (job['run'], job['job_id'], job['plan_version']))
        return None

    jid, version = uuid4().hex, packet['plan_version'] + 1
    _new_job(db, row['run'], jid, row['contact_id'], action, plan['callback_at'], version)
    db.execute('''INSERT INTO active_plans(contact_id,run_id,job_id,plan_version,spent)
                  VALUES (?,?,?,?,?)''', (row['contact_id'], row['run_id'], jid, version, job['spent']))
    return dict(job_id=jid, plan_version=version, basis=action, due_at=plan['callback_at'],
                time_agreement=plan['time_agreement'])


def _save_card(db, row, stored, projection, decision, event):
    card = stored.copy()
    _put_fields(card, projection['card'])
    card.update({k: v for k, v in projection.items() if k != 'card'})
    card.update(line=decision['technical_status'], stage=decision['stage'], action=decision['next_action'],
                activity=decision['refusal_status'], rule_id=decision['rule_id'], reason=decision['reason'],
                urgent=decision['urgent'], card_version=event['versions']['card_version'],
                decision_id=event['decision_id'], json_ref=event['json_ref'])
    # Предыдущее обещание остаётся в истории решения, не в действующем плане.
    card.pop('callback_at', None)
    card.pop('time_agreement', None)
    if decision['next_action'] in funnel._CALLBACKS:
        plan = decision['plan']
        card.update(callback_at=plan['callback_at'], time_agreement=plan['time_agreement'])
    db.execute('UPDATE attempt_cards SET card=? WHERE run=? AND contact_id=?',
               (json.dumps(card, allow_nan=False), row['run'], row['contact_id']))


def finalize(db, actor, packet, *, dual=None, guard=None, transform=None):
    """Применить выданную работу либо прочесть неизменную квитанцию её применения."""
    report, prepared = {}, None
    if dual is not None:
        from . import dual_final
        prepared = dual_final.prepare(db, actor, packet, dual)
    with handoff, db:
        begin_write(db)
        run, row = _accepted(db, actor, packet)
        packet = row['packet']
        store = AttemptStore(db, completion._now)
        key = 'result:' + row['attempt_id']
        prior = store._prior(run, key)
        if prior:
            event = json.loads(prior['request'])
            if event['decision_id'] != row['decision_id'] or event['packet_id'] != packet['event_id']:
                raise ValueError('Нарушена связь решения с пакетом')
            return dict(event, **_receipt(prior))

        # Проверки только первого применения. После отмены или нового захвата
        # повтор не открывает ни карточку, ни план, ни текущие операции.
        if (row['background'] != 'running' or row['decision_id'] or row['claim_returned_at']
                or not completion._current(row) or row['status'] != packet['technical_status']
                or row['started_at'] != packet['started_at'] or row['ended_at'] != packet['ended_at']):
            return forbidden()
        if guard is not None and not guard(db, row):
            return dict(outcome='stale', reason='worker_lease')
        if db.execute('''SELECT 1 FROM refusal_holds WHERE run=:run AND recipient_id=:recipient_id
                         AND json_extract(request,'$.attempt_id')=:attempt_id''', row).fetchone():
            # Запрет фиксирует RefusalStore независимо от отката Post-Call.
            return dict(outcome='blocked', reason='refusal_pending')

        decision, projection, stored, view, job = _evaluate(db, run, row, prepared=prepared, report=report, transform=transform)
        now = completion._now()
        stamp = utc(now)
        event = dict(completion._key(row), kind='result_applied', occurred_at=stamp, packet_id=packet['event_id'],
                     attempt_id=row['attempt_id'], line_id=row['line_id'], call_id=row['call_id'],
                     contact_id=row['contact_id'], snapshot_id=packet['snapshot_id'], manager_id=packet['manager_id'],
                     decision_id=uuid4().hex, json_ref=uuid4().hex, resolved=row['asr'] in completion._VERIFIED,
                     rule_id=decision['rule_id'], reason=decision['reason'], urgent=decision['urgent'],
                     axes={k: decision[k] for k in ('technical_status', 'stage', 'next_action', 'refusal_status')})
        if completion._change(db, run, row, event, stamp) != 'applied':
            raise ValueError('Работа Post-Call уже не актуальна')
        plan = _successor(db, row, job, decision)
        version = stored.get('card_version', 0) + 1
        event['versions'] = dict(card_version=version, plan_version=plan and plan['plan_version'],
                                 previous_plan_version=packet['plan_version'], config_version=view['config_version'],
                                 manager_version=view['manager_version'], reservation_version=row['admission_version'],
                                 claim_version=row['claim_version'])
        event['plan_ref'] = plan
        refusal = db.execute('''UPDATE refusals SET audio_ref=coalesce(audio_ref,:recording_ref),
            transcript_ref=coalesce(transcript_ref,:transcript_ref) WHERE attempt_id=:attempt_id
            RETURNING refusal_id''', packet).fetchone()
        event['refusal_id'] = refusal and refusal['refusal_id']
        _save_card(db, row, stored, projection, decision, event)
        receipt = store._record(run, event['kind'], 'applied', key, json.dumps(event, allow_nan=False),
                                stamp, row['attempt_id'], row['line_id'])
        db.execute('''INSERT INTO post_call_results(decision_id,attempt_id,event_id,json_ref,projection,
                      run,contact_id,card_version,next_job_id) VALUES (?,?,?,?,?,?,?,?,?)''',
                   (event['decision_id'], row['attempt_id'], receipt['event_id'], event['json_ref'],
                    json.dumps(projection, allow_nan=False), row['run'], row['contact_id'], version,
                    plan and plan['job_id']))
        completion._advance(db, row, completion._settings(db, run), now)
        # Keep the evidence and the card in the same transaction.
        from . import evidence, post_call_materials
        evidence.install(db)
        if report:
            dual_final.save(db, row, event, report)
        post_call_materials.bind_post_call(db, actor, packet, projection, dict(event, **receipt))
    return dict(event, **receipt)
