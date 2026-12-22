"""Чистый предпросмотр воронки. Допуск слота и повтора рассчитывается снаружи."""

from datetime import date, datetime, timedelta

from .schema import _valid_scalar, validate_card, validate_schema


_CALLBACKS = ('callback_evening', 'schedule_date')
_ACTIONS = ('complete', 'retry', 'manager_review', *_CALLBACKS)
_SCOPES = {'non_target': 'campaign', 'do_not_call': 'owner'}


def _stages(funnel):
    if not isinstance(funnel, dict):
        raise ValueError('funnel')
    stages = funnel.get('stages')
    if (not isinstance(stages, list) or not stages
            or not all(isinstance(s, str) and s.strip() for s in stages)
            or len(set(stages)) != len(stages)):
        raise ValueError('funnel.stages')
    return stages


def initial_stage(funnel):
    """An unqualified contact cannot start in a stage reserved for explicit refusal."""
    first = _stages(funnel)[0]
    non_target = funnel.get('refusal_routes', {}).get('non_target', {}).get('stage')
    return None if first == non_target else first


def _validate_condition(fields, when):
    if not isinstance(when, dict) or not isinstance(when.get('field'), str):
        raise ValueError('when.field')
    op = when.get('op')
    keys = {'op', 'field', 'value'} if op == 'eq' else {'op', 'field'}
    if set(when) != keys:
        raise ValueError('when: неверные параметры')
    path = when['field']
    key, sep, column = path.partition('.')
    field = fields.get(key)
    if field and field['type'] == 'array<object>':
        if op == 'empty_array' and not sep:
            return
        if op == 'any_null' and sep and any(f['key'] == column for f in field['fields']):
            return
    elif field and not sep:
        if op == 'is_null' or (op == 'eq' and _valid_scalar(field, when['value'])
                               and ('branch_values' not in field or when['value'] in field['branch_values'])):
            return
    raise ValueError(f'{path}: неверная ссылка, операция или тип значения')


def validate_funnel(schema, funnel) -> None:
    validate_schema(schema)
    stages = _stages(funnel)
    if funnel.keys() - {'stages', 'rules', 'triggers', 'refusal_routes', 'busy_rule_id', 'positions_field'}:
        raise ValueError('funnel: неизвестное свойство')
    fields = {f['key']: f for f in schema['fields']}
    if 'positions_field' in funnel:
        key = funnel['positions_field']
        if not isinstance(key, str) or fields.get(key, {}).get('type') != 'array<object>':
            raise ValueError('funnel.positions_field')
    seen = set()

    def check_rule(rule, keys):
        if not isinstance(rule, dict) or set(rule) != {'rule_id', *keys}:
            raise ValueError('funnel: неверный состав правила')
        rid = rule['rule_id']
        if not isinstance(rid, str) or not rid.strip() or rid in seen:
            raise ValueError('funnel.rule_id')
        seen.add(rid)

    for section, target, choices in [('rules', 'stage', stages),
                                     ('triggers', 'next_action', _ACTIONS)]:
        rules = funnel.get(section, [])
        if not isinstance(rules, list):
            raise ValueError(f'funnel.{section}')
        for rule in rules:
            check_rule(rule, ('when', target))
            if rule[target] not in choices:
                raise ValueError(f'funnel.{section}.{target}')
            _validate_condition(fields, rule['when'])

    if 'busy_rule_id' in funnel and not any(
            r['rule_id'] == funnel['busy_rule_id'] and r['when']['op'] == 'eq'
            for r in funnel.get('rules', [])):
        raise ValueError('funnel.busy_rule_id')

    routes = funnel.get('refusal_routes', {})
    if not isinstance(routes, dict):
        raise ValueError('funnel.refusal_routes')
    for reason, route in routes.items():
        check_rule(route, ('scope', 'stage'))
        if reason not in _SCOPES or route['scope'] != _SCOPES[reason]:
            raise ValueError('funnel.refusal_routes.scope')
        if reason == 'do_not_call' and route['stage'] is not None:
            raise ValueError('funnel.refusal_routes.stage')
        if reason == 'non_target' and route['stage'] not in stages:
            raise ValueError('funnel.refusal_routes.stage')


def _matches(when, card):
    key, _, column = when['field'].partition('.')
    value = card.get(key)
    match when['op']:
        case 'eq':
            return (isinstance(value, bool) == isinstance(when['value'], bool)
                    and value == when['value'])
        case 'is_null':
            return value is None
        case 'empty_array':
            return value == []
        case 'any_null':
            return any(row.get(column) is None for row in value or [])


def _first(rules, card):
    return next((r for r in rules if _matches(r['when'], card)), {})


def _has_positions(positions):
    return any(key != 'item_id' and value is not None and (not isinstance(value, str) or value.strip())
               for row in positions or [] for key, value in row.items())


def spoken_busy(funnel, card, *, reported, line):
    """A technical indication cannot activate a rule for a spoken answer."""
    if line not in ('answered', 'queued', None):
        return False
    if reported is True:
        return True
    if not funnel or not funnel.get('busy_rule_id'):
        return False
    return any(r['rule_id'] == funnel['busy_rule_id'] and _matches(r['when'], card)
               for r in funnel.get('rules', ()))


def _qualification(funnel, card, context, has_positions):
    rules = funnel.get('rules', [])
    busy_id = funnel.get('busy_rule_id')
    busy = spoken_busy(funnel, card, reported=context.get('busy') or context.get('evening_requested'),
                       line=context.get('technical_status'))
    if busy and not busy_id and context.get('stage') is not None:
        return {}, True
    selected = {}
    prior = context.get('stage')
    protected = False
    for rule in rules:
        if rule['rule_id'] == busy_id and rule['when']['op'] == 'eq':
            # Не понижаем ранее подтверждённый этап с более высоким приоритетом.
            if busy and not selected:
                if protected:
                    return {}, True
                if not has_positions:
                    selected = rule
        else:
            protected |= prior == rule['stage']
            if not selected and _matches(rule['when'], card):
                selected = rule
    return selected, busy


def promise_stage(funnel, stage, *, busy, card=None, positions=None):
    """Повторно применяем только опубликованный переход по реплике человека."""
    if not busy or not funnel or not funnel.get('busy_rule_id'):
        return stage
    if stage is not None and stage not in _stages(funnel):
        raise ValueError('context.stage')
    card = card or {}
    rows = card.get(funnel.get('positions_field')) or positions
    rule, _ = _qualification(funnel, card, dict(stage=stage, busy=True), _has_positions(rows))
    return rule.get('stage', stage)


def _callback(slot):
    if not isinstance(slot, dict) or slot.get('confirmed') is not True or slot.get('allowed') is not True:
        return None
    try:
        agreed = date.fromisoformat(slot['agreed_local_date'])
        day = date.fromisoformat(slot['local_date'])
        utc = slot['callback_at']
        if not _valid_scalar({'type': 'datetime'}, utc) or datetime.fromisoformat(utc).utcoffset() != timedelta(0):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    if day < agreed:
        return None
    return 'callback_evening' if day == agreed else 'schedule_date'


def _action(ctx, requested, busy):
    line = ctx['technical_status']
    slot = ctx.get('slot')
    if ctx.get('mandatory_review') or ctx.get('failures', 0) >= 2 or requested == 'manager_review':
        return 'manager_review', 'mandatory_review', True
    if line in ('failed', 'rejected'):
        return 'manager_review', line, bool(slot)
    callback = _callback(slot)
    if callback:
        return callback, 'agreed_slot', False
    if line == 'answered' and busy:
        return 'manager_review', 'busy_without_agreed_time', True
    if slot is not None or requested in _CALLBACKS:
        return 'manager_review', 'slot_unavailable', True
    if line in ('busy', 'no_answer'):
        if ctx.get('retry_allowed'):
            return 'retry', line, False
        return 'manager_review', 'retry_unavailable', False
    if ctx.get('silence') or ctx.get('hangup') or ctx.get('open_question'):
        return 'manager_review', 'unfinished', False
    if requested == 'retry':
        return 'manager_review', 'retry_unavailable', False
    return 'complete', 'complete', False


def preview(schema, funnel, card, context) -> dict:
    validate_funnel(schema, funnel)
    card = validate_card(schema, card)['card']
    if not isinstance(context, dict) or (context.get('stage') is not None and context['stage'] not in funnel['stages']):
        raise ValueError('context.stage')
    line = context.get('technical_status')
    if line not in ('answered', 'busy', 'no_answer', 'failed', 'rejected'):
        raise ValueError('context.technical_status')
    for key in ('mandatory_review', 'retry_allowed', 'silence', 'hangup', 'busy', 'evening_requested', 'qualify'):
        if key in context and type(context[key]) is not bool:
            raise ValueError(f'context.{key}')
    failures = context.get('failures', 0)
    if type(failures) is not int or failures < 0:
        raise ValueError('context.failures')
    status = context.get('refusal_status', 'active')
    reason = context.get('refusal_reason')
    if status not in ('active', 'refused_non_target', 'refused_do_not_call') or reason not in (None, *_SCOPES):
        raise ValueError('context.refusal')
    if status == 'refused_do_not_call' or (reason is None and status != 'active'):
        reason = status.removeprefix('refused_')

    stage = context.get('stage')
    rule = trigger = {}
    busy = False
    # Молчание не даёт нового основания даже для правил is_null и empty_array.
    if line == 'answered' and context.get('qualify', True):
        positions = card.get(funnel.get('positions_field')) or []
        has_positions = _has_positions(positions)
        rule, busy = _qualification(funnel, card, context, has_positions)
        if not reason or has_positions:
            stage = rule.get('stage', stage)
        if not reason:
            trigger = _first(funnel.get('triggers', []), card)
    if reason:
        route = funnel.get('refusal_routes', {}).get(reason, {})
        if reason == 'non_target':
            stage = route.get('stage', stage)
        return dict(technical_status=line, stage=stage,
                    refusal_status='refused_' + reason, scope=_SCOPES[reason],
                    rule_id=route.get('rule_id'), next_action='manager_review',
                    plan=None, reason=reason, urgent=True)

    action, why, urgent = _action(context, trigger.get('next_action'), busy)
    plan = None
    if action == 'retry':
        plan = dict(next_action=action)
    elif action in _CALLBACKS:
        plan = dict(next_action=action, callback_at=context['slot']['callback_at'])
    return dict(technical_status=line, stage=stage,
                refusal_status='active', scope=None, rule_id=rule.get('rule_id', trigger.get('rule_id')),
                next_action=action, plan=plan, reason=why, urgent=urgent)


def change_stage(funnel, state, stage) -> dict:
    if stage not in _stages(funnel) or not isinstance(state, dict):
        raise ValueError('stage')
    return dict(state, stage=stage)
