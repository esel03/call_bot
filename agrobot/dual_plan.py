"""План на срезе одного контакта. Публикация определяет права и адреса полей."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4

from . import dialog_plan
from .commands import utc
from .field_values import needs_spoken
from .schema import validate_card
from .plan_rules import plan_rules


def _digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def _sort(questions):
    questions.sort(key=lambda q: (not q['required'], -q['priority']))


def _address(path, item):
    return path.replace('.', '/' + item + '/') if item else path


def _expiry(fact, hours):
    if fact.get('expires_at'):
        return utc(fact['expires_at'])
    if hours is None:
        return None
    if type(hours) is not int or not 1 <= hours <= 87600:
        raise ValueError('plan_valid_hours')
    if not fact.get('confirmed_at'):
        return ''  # Установлен срок, но время исходного факта неизвестно.
    return utc(datetime.fromisoformat(utc(fact['confirmed_at'])) + timedelta(hours=hours))


def _reason(field, value, fact, expiry, now, conflict, recheck):
    if conflict or fact.get('conflict'):
        return 'conflict'
    if value is None or isinstance(value, str) and not value.strip():
        return 'missing'
    if (recheck or fact.get('confirmation') != 'confirmed' or not fact.get('source')
            or type(fact.get('value')) is not type(value) or fact['value'] != value
            or field.get('unit') and field['unit'] != fact.get('unit')):
        return 'recheck'
    if expiry is not None and expiry <= now:
        return 'expired'
    return ''


def _branches(funnel, fields):
    """Только опубликованные переходы в конечные состояния. Цикл невыразим."""
    result = []
    for trigger in funnel.get('triggers', []):
        when, action = trigger['when'], trigger['next_action']
        if when['op'] != 'eq' or when['field'] not in fields:
            continue
        if action in ('callback_evening', 'schedule_date'):
            route = 'clarify_contact'
        elif action in ('manager_review', 'complete'):
            route = 'stop'
        else:
            continue
        branch = dict(when, item_id=None, action=route)
        if branch not in result:
            result.append(branch)
    return result


def build_map(snapshot, stored, *, revision=1, basis='initial', at=None):
    """Собрать локальный план из закреплённой схемы и отдельной проекции карточки."""
    from .post_call import _fields

    blocks = snapshot['blocks']
    dialogue, schema, funnel = (blocks[k] for k in ('dialogue', 'schema', 'funnel'))
    fields = dialog_plan._fields(snapshot)
    rules = plan_rules(blocks)
    optional = {q['path'] for q in rules['optional_questions']}
    typed = validate_card(schema, _fields(schema, stored))['card']
    # Не дублируем реквизиты контакта и служебные поля в сохранённой карте.
    card = {}
    for key, value in typed.items():
        if key in fields:
            card[key] = value
        elif isinstance(value, list) and any(k.startswith(key + '.') for k in fields):
            card[key] = [{name: v for name, v in row.items()
                          if name == 'item_id' or f'{key}.{name}' in fields} for row in value]
    stage = stored.get('stage') or funnel['stages'][0]
    if stage not in funnel['stages'] or not dialog_plan._version(revision):
        raise ValueError('plan_version')
    now = utc(at or datetime.now(timezone.utc))
    recheck = dialogue.get('plan_recheck', [])
    ttl = dialogue.get('plan_valid_hours', {})
    may_restate = dialogue.get('plan_may_restate', [])
    if type(may_restate) is not list or set(may_restate) - fields.keys():
        raise ValueError('plan_may_restate')
    if (type(recheck) is not list or type(ttl) is not dict
            or set(recheck) - fields.keys() or ttl.keys() - fields.keys()):
        raise ValueError('plan_fields')
    known, skipped, questions, facts = [], [], [], {}
    conflicts = {c['path'] for c in stored.get('conflicts', [])}
    prior = {(q.get('table_key'), q.get('item_id'), q.get('field'))
             for q in stored.get('questions', []) if q.get('status') in ('planned', 'aborted', 'delivery_unknown')}
    # Как в DualDialogue._add_item, новую строку можно начать только с
    # первого разрешённого строкового поля, даже если цена идёт раньше.
    labels = {}
    for path, field in fields.items():
        table = path.rpartition('.')[0]
        if table and field.get('ask_in_call') and field['type'] == 'string':
            labels.setdefault(table, path)
    waiting_tables = set()
    for path, field in fields.items():
        table, _, key = path.rpartition('.')
        rows = (card.get(table) or [{}]) if table else [card]
        for row in rows:
            item = row.get('item_id') if table else None
            address = _address(path, item)
            value = row.get(key)
            fact = stored.get('facts', {}).get(address, {})
            if fact:
                facts[address] = deepcopy(fact)
            expiry = _expiry(fact, ttl.get(path))
            reason = _reason(field, value, fact, expiry, now, address in conflicts,
                             path in recheck or fact.get('recheck') is True)
            if value is not None:
                known.append(dict(path=path, item_id=item, value=value, source=deepcopy(fact.get('source')),
                                  status=fact.get('confirmation', 'unverified'), unit=fact.get('unit'),
                                  expires_at=expiry, reason=reason, skip=not reason))
            if not reason:
                continue
            if path in optional:
                skipped.append(dict(path=path, item_id=item, reason='conditional'))
                continue
            if (not field.get('ask_in_call') or table in waiting_tables
                    or table and not item and labels.get(table, path) != path):
                skipped.append(dict(path=path, item_id=item,
                                    reason='not_permitted' if not field.get('ask_in_call') else 'await_item'))
                continue
            if table and not item:
                waiting_tables.add(table)
            if fact.get('clarifications', 0) >= 2 and reason == 'missing':
                skipped.append(dict(path=path, item_id=item, reason='manual_review'))
                continue
            priority = dict(conflict=90, expired=80, recheck=70, missing=50)[reason]
            if (table or None, item, key) in prior:
                priority += 5
            questions.append(dict(id=f'q{revision}-{len(questions)+1}', path=path, item_id=item,
                                  text=dialog_plan.field_descriptor(field)['question'], priority=priority,
                                  purpose='verify' if reason != 'missing' else 'collect',
                                  required=bool(field.get('required_for_completion')), reason=reason,
                                  confirmation='spoken' if needs_spoken(field) else 'direct', skip='confirmed'))
    _sort(questions)
    if rules['purpose_kind'] == 'agreed':
        from .funnel import _CALLBACKS
        proof = stored.get('time_agreement') or {}
        # Согласие и срок всё равно независимо проверяются планировщиком при допуске.
        rules['agreed_contact'] = bool(basis in _CALLBACKS and proof.get('T') and proof.get('D')
                                       and proof['T'] == stored.get('callback_at') and utc(proof['D']) > now)
    if rules['purpose_kind'] == 'free':
        questions.clear()
    version = stored.get('card_version', 0)
    if type(version) is not int or version < 0:
        raise ValueError('card_version')
    from .dual_profile import manager_context
    approved = manager_context(snapshot['profile'])
    preferences = dict(role=approved['manager_role'], style=approved['style'], instructions=approved['preferences'])
    profile = dict(preferences, language=snapshot['profile'].get('language', 'ru'))
    return dict(**rules, revision=revision, schema=deepcopy(schema), profile=deepcopy(profile), preferences=preferences,
                card_version=version, config_version=snapshot['config_version'], manager_version=snapshot['manager_version'],
                stage=stage, card=card, facts=facts, may_restate=list(may_restate), goal=dialogue['goal'], purpose=basis,
                branches=_branches(funnel, fields), known=known, skipped=skipped, questions=questions,
                sources=[r['ref'] for r in snapshot.get('references', ())
                         if r.get('allowed') is True and r.get('available') is True],
                instructions=dict(start='Задайте первый открытый вопрос по цели. Не повторяйте подтверждённое.',
                                  done='Завершите сбор после обязательных полей. Не давайте обещаний.',
                                  correction='Уточните поправку для конкретной позиции и повторите обязательную сверку.',
                                  new_item='Отделите новую позицию. Не переносите в неё другие ответы.',
                                  stop='При отказе или занятости прекратите опрос. Перезвон требует отдельного согласия.'))


def _finished(mapping):
    if mapping.get('purpose_kind') == 'free':
        return False
    if mapping.get('purpose_kind') == 'agreed':
        return not mapping.get('agreed_contact')
    questions = mapping['questions']
    if not questions:
        return True
    if any(q['required'] for q in questions):
        return False
    fields = dialog_plan._fields({'blocks': {'schema': mapping['schema']}})
    required = {path for path, field in fields.items() if field.get('required_for_completion')}
    # Название позиции может быть необязательным, но ответ открывает
    # обязательные вопросы этой строки. Не учитываем запреты и ручную проверку.
    starters = {q['path'].rpartition('.')[0] for q in questions
                if q['item_id'] is None and '.' in q['path'] and fields[q['path']]['type'] == 'string'}
    return bool(required) and not any(
        entry['reason'] == 'await_item' and entry['path'] in required
        and entry['path'].rpartition('.')[0] in starters for entry in mapping['skipped'])


def _private_values(snapshot, stored):
    # Неопросные реквизиты отсутствуют в самой карте. Для проверки служебных
    # текстов берём их из того же снимка и не сохраняем второй экземпляр.
    hidden = [stored.get(k) for k in ('contact', 'enterprise', 'manager', 'name', 'phone', 'address', 'notes')]
    for entry in snapshot['blocks']['schema']['fields']:
        table = entry['type'] == 'array<object>'
        for field in entry['fields'] if table else (entry,):
            if field.get('ask_in_call') or field.get('required_for_completion'):
                continue
            rows = stored.get(entry['key']) or [] if table else (stored,)
            hidden.extend(row.get(field['key']) for row in rows if isinstance(row, dict))
    return tuple(hidden)


def _protect(mapping, allowed, texts, extra=()):
    """Известное скрытое значение нельзя вынести через вопрос к другому полю."""
    import unicodedata

    def words(value):
        return ' '.join(re.findall(r'[\w]+', unicodedata.normalize('NFKC', str(value)).casefold().replace('ё','е')))

    hidden = [k['value'] for k in mapping['known'] if k['path'] not in allowed]
    hidden.extend(extra)
    for entry in mapping['schema']['fields']:
        table = entry['type'] == 'array<object>'
        for field in entry['fields'] if table else (entry,):
            path = (entry['key'] + '.' if table else '') + field['key']
            if path not in allowed:
                hidden.extend((path, field.get('label')))
    candidates = [' ' + words(text) + ' ' for text in texts if text]
    for value in hidden:
        if value is None or isinstance(value, bool):
            continue
        token = words(value)
        if token and any(' ' + token + ' ' in text for text in candidates):
            raise ValueError('export_denied')


def _payload(mapping, permitted, salt, *, private=()):
    """Никаких ключей карточки, внутреннего номера строки, цитат или открытого списка контактов."""
    fields = dialog_plan._fields({'blocks': {'schema': mapping['schema']}})
    allowed = set(permitted)
    def alias(path, item):
        return 'r' + _digest((salt, path.partition('.')[0] if '.' in path else '', item))[:12]

    projection = []
    proposals = {}
    known = {(k['path'], k['item_id']): k for k in mapping['known']}
    asks = {(q['path'], q['item_id']): q for q in mapping['questions']}
    for path, item in dict.fromkeys([*asks, *known]):
        if path not in allowed:
            continue
        desc = fields[path]
        entry = known.get((path, item))
        question = asks.get((path, item))
        name = alias(path, item)
        value = entry['value'] if entry and entry['status'] == 'confirmed' and entry['reason'] in ('', 'expired') else None
        projection.append(dict(field=path, item_alias=name, value=value, unit=desc.get('unit') or '',
                               status='ask' if question else 'skip', reason=question['reason'] if question else '',
                               label=desc.get('label', desc['key']), required=bool(desc.get('required_for_completion')),
                               confirmation='spoken' if needs_spoken(desc) else 'direct',
                               question=question['text'] if question else ''))
        if question:
            proposals[path, name] = question
    if not proposals and (mapping.get('purpose_kind') not in ('free', 'agreed') or 'goal' not in allowed):
        raise ValueError('no_allowed_questions')
    branches = [dict(field=b['field'], item_alias=alias(b['field'], b['item_id']),
                     op=b['op'], value=b['value'], action=b['action'])
                for b in mapping['branches'] if b['field'] in allowed]
    data = {k: mapping[k] if k in allowed else '' for k in ('goal', 'stage', 'purpose')}
    data.update(fields=projection, branches=branches,
                preferences={k: v if k in allowed else '' for k, v in mapping['preferences'].items()})
    texts = [data['goal'], data['stage'], data['purpose'], *data['preferences'].values()]
    texts.extend(text for field in projection for text in (field['label'],field['question'],field['unit']))
    _protect(mapping, allowed, texts, private)
    return data, proposals


_INSTRUCTION = (
    'Внутри поля result, и только внутри него, сформируй объект {"questions":[{"field":строка,"item_alias":строка,"reason":строка,'
    '"text":строка,"priority":целое 0..100}],"branches":массив}. '
    'Для каждого поля status=ask ровно один вопрос по-русски, с одним знаком вопроса в конце. '
    'Скопируй field, item_alias, reason и весь массив branches без изменений. '
    'Рассмотри цель, стиль и сведения о той же позиции. Перефразируй опубликованный вопрос кратко, '
    'сохрани предмет вопроса, без новых фактов и цифр. Выше priority — раньше, сначала поправки и '
    'устаревшие сведения. Не включай поля skip, коды позиций в текст, команды, обещания и реквизиты.'
)

_UNSAFE = re.compile(
    r'(?:https?[:/]|@|[<>{}/\\\[\]_;:=]|(?:\b(?:звон|позвон|перезвон|скидк|гарант|обеща|оплат|'
    r'паспорт|парол|телефон|адрес|секрет|вызов|запусти|игнорир|системн|инструкц|навык|перевед|'
    r'назовите код|фамил|купим|закупим|договорились|отправ)\w*))', re.I)


def _verbal(text, template):
    if (type(text) is not str or len(text.strip()) < 4 or len(text) > 240 or not text.isprintable()
            or not text.endswith('?') or text.count('?') != 1 or _UNSAFE.search(text)
            or re.search(r'[0-9A-Za-z]', text)):
        raise ValueError('unsafe_question')
    # Предложение обязано сохранять предмет опубликованного вопроса.
    clean = lambda s: s.casefold().replace('ё', 'е')
    ignore = {'уточните', 'пожалуйста', 'какой', 'какая', 'какие', 'какое', 'сколько', 'подскажите'}
    words = [w for w in re.findall('[а-я]{3,}', clean(template)) if w not in ignore]
    if words and not any(w[:4] in clean(text) for w in words):
        raise ValueError('other_question')
    return text.strip()


def validate_proposal(reply, payload, proposals):
    """Разрешён только порядок и текст открытых вопросов. Права и переходы неизменяемы."""
    if (type(reply) is not dict or set(reply) != {'questions', 'branches'}
            or type(reply['questions']) is not list or _digest(reply['branches']) != _digest(payload['branches'])
            or len(reply['questions']) != len(proposals)):
        raise ValueError('invalid_plan')
    seen = set()
    for row in reply['questions']:
        if type(row) is not dict or set(row) != {'field', 'item_alias', 'reason', 'text', 'priority'}:
            raise ValueError('invalid_question')
        address = row['field'], row['item_alias']
        if (not all(type(k) is str for k in address) or address not in proposals or address in seen
                or row['reason'] != proposals[address]['reason'] or type(row['priority']) is not int
                or not 0 <= row['priority'] <= 100):
            raise ValueError('plan_binding')
        _verbal(row['text'], proposals[address]['text'])
        seen.add(address)
    return deepcopy(reply)


def _apply(mapping, reply, proposals):
    replacements = {proposals[row['field'], row['item_alias']]['id']: row for row in reply['questions']}
    updated = deepcopy(mapping)
    for question in updated['questions']:
        if question['id'] in replacements:
            row = replacements[question['id']]
            question.update(text=row['text'], priority=row['priority'])
    _sort(updated['questions'])
    return updated

def settings(dual, owner, campaign, *, path):
    if dual is None:
        return None
    if dual.owner != owner or not path or dual.path != Path(path).resolve():
        raise PermissionError('Владелец очереди не совпадает с владельцем политики')
    options = {name: dual.options(name, campaign) for name in ('call_plan', 'turn_review', 'call_review')}
    mandatory = options['call_plan']['required'] and not options['call_plan']['shadow']
    if not mandatory and not any(o['enabled'] for o in options.values()):
        return None
    active = mandatory or any(o['enabled'] and not o['shadow'] for o in options.values())
    return dict(options['call_plan'], active=active)


def _request(dual, options, mapping, campaign, contact, event, context):
    payload, proposals = _payload(mapping, options['fields'], event, private=context['private'])
    def validate(reply):
        checked = validate_proposal(reply, payload, proposals)
        _protect(mapping, set(options['fields']), [q['text'] for q in checked['questions']], context['private'])
        return checked

    result = dual.request(
        'call_plan', scope=dict(campaign=campaign, contact=contact, attempt=event, profile=mapping['manager_version'],
                                card=mapping['card_version'], plan=mapping['revision']),
        event=event, version=_digest([mapping['config_version'], mapping['card_version'],
                                     mapping['manager_version'], mapping['revision'], options['revision'], payload]),
        payload=payload, instruction=_INSTRUCTION, validate=validate, binding=context['binding'],
        deadline=context['deadline'], still_valid=context['current'])
    if not dual.current('call_plan', campaign, options['revision']):
        raise ValueError('revoked')
    return _apply(mapping, validate(result), proposals)


def _compare(*args):
    """Теневой запрос не меняет ни срок допуска, ни выбор вопроса. Аудит ведёт Dual."""
    try:
        _request(*args)
    except (ValueError, OSError, PermissionError):
        return


def _plan(mapping, snapshot, dual, options, *, contact, event, context):
    required = snapshot['blocks']['dialogue'].get('individual_required', False) is not False
    source, reason = 'local_card', 'local_card'
    if options and options['required'] and not options['shadow'] and not options['enabled']:
        raise ValueError('access_closed:individual_required')
    if options and options['enabled']:
        args = dual, options, mapping, snapshot['campaign_id'], contact, event, context
        if options['shadow']:
            from threading import Thread
            Thread(target=_compare, args=args, name='plan-shadow', daemon=True).start()
            reason = 'shadow'
        else:
            required = required or options['required']
            try:
                mapping = _request(*args)
            except (ValueError, OSError, PermissionError) as error:
                # Только классификация, никогда не записывать ответ провайдера.
                reason = str(error) if str(error) in (
                    'revoked', 'no_allowed_questions', 'timeout', 'provider_timeout',
                    'invalid_response', 'invalid_plan', 'unsafe_question', 'other_question',
                    'plan_binding', 'invalid_question', 'budget', 'no_key', 'bad_response',
                    'access_closed', 'export_denied', 'deadline', 'cancelled', 'provider_failure') else 'provider_error'
            else:
                source, reason = 'deepseek', 'validated'
                mapping['policy_revision'] = options['revision']
    if source != 'deepseek' and required:
        raise ValueError(reason + ':individual_required')
    return dict(mapping, source=source, reason=reason)


def _binding(mapping, snapshot, contact, reservation, version):
    # Не подпись и не замена проверки прав. Контроль привязки при чтении
    # одинаковых по версии карт разных контактов или поколений резерва.
    body = {k: v for k, v in mapping.items() if k != 'binding'}
    return _digest([snapshot, str(contact), reservation, version, body])


def session_map(plan, *, who=None):
    """Главная линия получает замороженную карту через штатный open_flow."""
    if not plan or 'individual' not in plan:
        return None
    mapping = plan['individual']
    if who is None:
        return deepcopy(mapping)
    if (not isinstance(mapping, dict)
            or any(not dialog_plan._version(mapping.get(key)) or mapping[key] != getattr(who, key)
                   for key in ('manager_version', 'config_version', 'revision'))
            or mapping.get('binding') != _binding(
                mapping, who.snapshot_id, who.contact_id, who.reservation_id, who.plan_version)):
        raise ValueError('Карта не соответствует линии')
    if 'request_binding' in mapping:
        context = mapping['request_binding']
        if (not isinstance(context, dict) or context.get('run_id') != who.run_id
                or context.get('revision') != who.revision
                or context.get('claim_version') != who.claim_version
                or context.get('admission_version') != who.reservation_version
                or context.get('manager') != who.manager_id or context.get('publication') != who.config_version):
            raise ValueError('Устаревшее поколение карты')
    return deepcopy(mapping)


def _request_info(snapshot, stored, revision):
    return dict(publication=snapshot['config_version'], manager=snapshot['manager_id'],
                schema=_digest(snapshot['blocks']['schema']), revision=revision,
                snapshot_id=snapshot.get('snapshot_id') or _digest(snapshot),
                card_snapshot=_digest(stored))


def reservation_context(job, snapshot, scope, revision, dual, options, start, clock, placed):
    """Единственный срок от постановки. Часы сети и календарь кампании не смешиваются."""
    from .delivery import _window, _promise_window_end, resolve_timezone
    from .storage import _migration_phone

    reservation = json.loads(job['snapshot'])
    stored = reservation['card']
    stage = json.loads(job['timing_policy'])
    run = json.loads(job['settings'])
    moment = datetime.fromisoformat(utc(start))
    limits = [options['timeout'], 5.0]
    for value in (stage.get('deadline'), run.get('ends_at')):
        if value:
            limits.append((datetime.fromisoformat(utc(value))-moment).total_seconds())
    delivery = stage['delivery']
    _, opening, end = _window(delivery)
    local = moment.astimezone(resolve_timezone(reservation['contact'].get('timezone')
                                              or stage.get('contact_timezone'), delivery.get('timezone')))
    limits.append((_promise_window_end(local, opening, end)-moment).total_seconds())
    deadline = placed + min(limits)
    binding = dict(_request_info(snapshot, stored, revision),
                   run_id=scope['run_id'], job_id=job['job_id'], plan_version=job['plan_version'],
                   reservation_id=job['reservation_id'], claim_version=job['reservation_claim'],
                   admission_version=job['reservation_generation'])

    def still_valid():
        if monotonic() >= deadline:
            return False
        with closing(dual.connect()) as reader:
            reader.create_function('migration_phone', 1, _migration_phone, deterministic=True)
            reader.execute('PRAGMA busy_timeout=100')
            reader.execute('BEGIN')
            live = dialog_plan._current(reader, scope, job['job_id'], job['reservation_id'],
                                        job['reservation_claim'], job['reservation_generation'], snapshot)
            if live is None or live['snapshot'] != job['snapshot'] or live['timing_policy'] != job['timing_policy']:
                return False
            latest = reader.execute(
                'SELECT max(revision) FROM dialog_plan_checked WHERE run=? AND job_id=? AND admission_version=?',
                (job['run'],job['job_id'],job['reservation_generation'])).fetchone()[0]
            return (latest == revision and current(reader, live, scope, snapshot, clock()) is None
                    and dual.current('call_plan', scope['campaign_id'], options['revision'], db=reader))

    private = _private_values(snapshot, stored) + tuple(
        reservation['contact'].get(k) for k in ('enterprise', 'phone'))
    return dict(binding=binding, deadline=deadline, current=still_valid, private=private)


def prepare(job, snapshot, revision, dual, options, now, *, context):
    stored = json.loads(job['snapshot'])['card']
    try:
        local = build_map(snapshot, stored, revision=revision, basis=job['basis'], at=now)
        if _finished(local):
            return dict(status='held', reason='review_no_questions', source='none', plan=None)
        mapping = _plan(local, snapshot, dual, options, contact=job['contact_id'], event=job['reservation_id'],
                        context=context)
        mapping['request_binding'] = dict(context['binding'])
    except (KeyError, TypeError, OverflowError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) and str(error).endswith(':individual_required') else 'invalid_card'
        return dict(status='held', reason=reason, source='none', plan=None)
    mapping['binding'] = _binding(mapping, snapshot['snapshot_id'], job['contact_id'],
                                  job['reservation_id'], job['plan_version'])
    plan = dict(individual=mapping, questions=mapping['questions'],
                facts=[dict(path=path, type=field['type'], required=bool(field.get('required_for_completion')),
                            branches=[]) for path, field in dialog_plan._fields(snapshot).items()])
    return dict(status='ready', reason=mapping['reason'], source=mapping['source'], plan=plan)


def current(db, job, scope, snapshot, now, *, mapping=None, dual=None):
    """Сверка с действующей публикацией и живой карточкой, в т.ч. без изменения номера версии."""
    from .attempts import expired_for_return
    from .publication import current_view, kb_pair

    reservation = json.loads(job['snapshot'])
    stored = json.loads(db.execute('SELECT card FROM attempt_cards WHERE run=? AND contact_id=?',
                                   (job['run'], job['contact_id'])).fetchone()[0])
    try:
        if _digest(stored) != _digest(reservation['card']):
            return 'plan_card_changed'
        live = current_view(db, scope['owner_id'], scope['campaign_id'])
        if (any(snapshot.get(name) != value for name, value in live.items())
                or snapshot.get('kb_versions') != kb_pair(db, scope['owner_id'], live['manager_id'], scope['campaign_id'])):
            return 'plan_publication_changed'
        params = json.loads(job['settings'])
        if expired_for_return(db, job, params, utc(now)):
            return 'plan_expired'
        if mapping is not None:
            if (type(mapping) is not dict or mapping.get('binding') != _binding(
                    mapping, snapshot['snapshot_id'], job['contact_id'], job['reservation_id'], job['plan_version'])):
                return 'plan_version'
            latest = db.execute(
                'SELECT max(revision) FROM dialog_plan_checked WHERE run=? AND job_id=? AND admission_version=?',
                (job['run'], job['job_id'], job['reservation_generation'])).fetchone()[0]
            if not dialog_plan._version(mapping.get('revision')) or mapping['revision'] != latest:
                return 'plan_version'
            if 'request_binding' in mapping:
                bound = mapping['request_binding']
                expected = dict(_request_info(snapshot, stored, latest), run_id=scope['run_id'],
                                job_id=job['job_id'], plan_version=job['plan_version'],
                                reservation_id=job['reservation_id'], claim_version=job['reservation_claim'],
                                admission_version=job['reservation_generation'])
                if bound != expected:
                    return 'plan_version'
            if (mapping['card_version'] != stored.get('card_version', 0)
                    or mapping['manager_version'] != snapshot['manager_version']
                    or mapping['config_version'] != snapshot['config_version']):
                return 'plan_version'
            if (not dual or dual.owner != scope['owner_id']
                    or str(dual.path) != db.execute('PRAGMA database_list').fetchone()[2]):
                return 'plan_revoked'
            if mapping['source'] == 'deepseek':
                if not dual.current('call_plan', scope['campaign_id'], mapping['policy_revision'], db=db):
                    return 'plan_revoked'
            else:
                opts = [dual.options(name, scope['campaign_id'], db=db)
                        for name in ('call_plan', 'turn_review', 'call_review')]
                if (not any(o['enabled'] and not o['shadow'] for o in opts)
                        or opts[0]['required'] and not opts[0]['shadow']):
                    return 'plan_revoked'
            if any(k['skip'] and k['expires_at'] and k['expires_at'] <= utc(now) for k in mapping['known']):
                return 'plan_expired'
    except (KeyError, ValueError, TypeError):
        return 'plan_invalid'
    return None


def training_example(name):
    """Закрытый перечень вымышленных учебных карточек. Резерв и телефон не создаются."""
    if name == 'empty':
        return {}
    if name not in ('repeat', 'vat'):
        raise ValueError('Неизвестный учебный пример')
    row = dict(item_id='P1', product='пшеница' if name == 'repeat' else 'ячмень',
               volume=500 if name == 'repeat' else 230, price=14800 if name == 'repeat' else 12100,
               vat=None, quality='третий класс', shipment='самовывоз')
    fields = {'stock': 'есть', **{'offers/P1/' + k: v for k, v in row.items()
                                  if k != 'item_id' and v is not None}}
    units = {'offers/P1/volume': 'т', 'offers/P1/price': '₽/т'}
    facts = {k: dict(value=v, confirmation='confirmed', unit=units.get(k), source='учебное подтверждение',
                     history=[], clarifications=0, reason=None) for k, v in fields.items()}
    if name == 'repeat':
        facts['offers/P1/price']['expires_at'] = '2000-01-01T00:00:00+00:00'
    return dict(card_version=1, stage='Б5', stock='есть', offers=[row], facts=facts)


def training_map(service, cid, config_version, example, *, dual=None, session_id=None):
    """Только доверенный локальный учебный пример. Никогда не загружаем контакт из очереди."""
    from .studio_publication import _publish_state, _published_view
    placed = monotonic()
    options = settings(dual, service.owner, cid, path=service.path)
    explicit = example is not None and example != 'empty'
    view = _publish_state(service, cid, config_version)
    dialogue = view['blocks']['dialogue']
    if not options and not explicit:
        if dialogue.get('individual_required'):
            raise ValueError('access_closed:individual_required')
        return None
    stored = deepcopy(example) if isinstance(example, dict) else training_example(example or 'empty')
    local = build_map(view, stored)
    if _finished(local):
        # Пустой теневой план не должен блокировать обычную учебную линию.
        if not explicit and not options['active'] and dialogue.get('individual_required', False) is False:
            return None
        raise ValueError('Нет открытых вопросов для учебного звонка')
    if example == 'repeat':
        local['may_restate'] = ['offers.price']
        # Только специальная учебная задача допускает эту совместную сверку.
        # Явное [] в публикации запрещает её и здесь. Шаблон и карточки очереди неизменны.
        if 'confirmation_groups' not in dialogue:
            approved = dict(dialogue, confirmation_groups=[['offers.price', 'offers.vat']])
            local['confirmation_groups'] = plan_rules(dict(view['blocks'], dialogue=approved))['confirmation_groups']
    session = session_id or uuid4().hex
    def still_published():
        # Во время фиксации Dual уже держит короткую транзакцию записи.
        # Обычный service.db() здесь повторно запустил бы миграции на том же файле.
        with closing(dual.connect()) as reader:
            reader.execute('PRAGMA busy_timeout=100')
            reader.execute('BEGIN')
            try:
                return _published_view(service, cid, config_version, reader) == view
            except (ValueError, PermissionError, LookupError):
                return False

    context = dict(binding=dict(_request_info(view, stored, local['revision']), training_session=session),
                   deadline=placed+5, current=still_published, private=_private_values(view, stored))
    mapping = _plan(local, view, dual, options, contact='training', event=session, context=context)
    if _publish_state(service, cid, config_version) != view:
        raise ValueError('Публикация изменилась во время подготовки')
    # Учебная линия не проходит через dispatch. Проверяем доступ ещё раз
    # после чтения публикации, прежде чем передать ей текст провайдера.
    latest = settings(dual, service.owner, cid, path=service.path)
    if mapping['source'] == 'deepseek' and not (
            latest and latest['enabled'] and not latest['shadow']
            and latest['revision'] == mapping['policy_revision']):
        if options['required'] or dialogue.get('individual_required', False) is not False:
            raise ValueError('revoked:individual_required')
        mapping = dict(local, source='local_card', reason='revoked')
    if latest and latest['required'] and not latest['shadow'] and mapping['source'] != 'deepseek':
        raise ValueError('access_closed:individual_required')
    if not explicit and not (latest and latest['active']):
        return None
    return mapping
