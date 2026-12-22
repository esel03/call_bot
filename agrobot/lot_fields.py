"""Адресное резервирование упоминаний и независимое представление фактов."""
from copy import deepcopy
from math import isfinite

from .facts import _natural, _same_fragment, _speech, _text, turn_bindings
from .schema import _valid_scalar, validate_schema, validate_card
from .legacy_fields import OFFER_FIELDS as _FIELDS
from .field_values import field_spec, needs_spoken


_DETAILS = {'volume': ('unit',), 'price': ('unit', 'currency')}
_VAT = ('включён', 'без НДС')


def agro_schema() -> dict:
    fields = [dict(key=key, type=kind, ask_in_call=True, required_for_completion=True)
              for key, kind in _FIELDS.items()]
    for field in fields:
        if field['key'] in ('price', 'volume', 'vat'):
            field['confirmation'] = 'spoken'
        if field['key'] == 'vat':
            field['options'] = list(_VAT)
    return dict(fields=[dict(key='offers', type='array<object>', fields=fields)])


def _require_text(value, name):
    if not _text(value):
        raise ValueError(f'{name}: нужна непустая строка')


def bind_lot(state, *, table_key, source, fragment_id, origin_fragment_id=None):
    """Reserve before extraction. A revision can add an alias, never move one."""
    _speech(source)
    _require_text(table_key, 'table_key')
    _require_text(fragment_id, 'fragment_id')
    if origin_fragment_id is not None:
        _require_text(origin_fragment_id, 'origin_fragment_id')
    scope = {k: state.get(k) for k in ('campaign_id', 'contact_id', 'attempt_id')}
    if not all(map(_text, scope.values())) or not _natural(state.get('version')):
        raise ValueError('Invalid reservation scope')
    schema = state.get('schema')
    columns = None
    if schema is not None:
        validate_schema(schema)
        columns = next((t['fields'] for t in schema['fields']
                        if t['key'] == table_key and t['type'] == 'array<object>'), None)
        if columns is None:
            raise ValueError('Unknown table')
    if '/' in table_key or (not isinstance(state['card'].get(table_key), list)
                            and (columns is None or state['card'].get(table_key) is not None)):
        raise ValueError('Unknown table')
    result = deepcopy(state)
    if result['card'].get(table_key) is None:
        result['card'][table_key] = []
    rows = result['card'][table_key]
    bindings = turn_bindings(state, table_key, source)
    revision = source['revision']
    aliases = {b['fragment_id']: b['item_id'] for b in bindings}
    item = aliases.get(fragment_id)
    if origin_fragment_id is not None:
        origin = aliases.get(origin_fragment_id)
        if origin is None or item is not None and item != origin:
            return result, None
        item = origin
    for binding in bindings:
        if binding['revision'] == revision and binding['fragment_id'] == fragment_id:
            return result, item if _same_fragment(binding, source) else None
    if bindings:
        first = min(b['revision'] for b in bindings)
        if revision < max(b['revision'] for b in bindings):
            return result, None
        if revision > first and item is None:
            owners = set(aliases.values())
            if len(owners) != 1:
                return result, None
            item, = owners
        if any(b['item_id'] == item and b['revision'] == revision for b in bindings):
            return result, None
    if item is None:
        used = {row['item_id'] for row in rows}
        used.update(b['item_id'] for b in state.get('lot_bindings', []) if b['table_key'] == table_key)
        serial = 1
        while f'P{serial}' in used:
            serial += 1
        item = f'P{serial}'
        row = dict(item_id=item)
        if columns is not None:
            row.update(dict.fromkeys(f['key'] for f in columns))
        elif table_key == 'offers':
            row.update(dict.fromkeys(_FIELDS))
        rows.append(row)
    evidence = {k: source[k] for k in ('turn_id', 'revision', 'time_ms', 'quote')}
    result.setdefault('lot_bindings', []).append(dict(**scope, table_key=table_key, **evidence,
                                                       fragment_id=fragment_id, item_id=item))
    result['version'] += 1
    return result, item


def _validate_state(field, state):
    if not isinstance(state, dict) or 'history' in state or not {'value', 'status', 'source'} <= state.keys():
        raise ValueError(f'{field}: неполное состояние или вложенная история')
    status, value, source = state['status'], state['value'], state['source']
    for key in _DETAILS.get(field, ()):
        if status == 'confirmed' or key in state:
            _require_text(state.get(key), key)
    if status == 'unknown':
        if value is not None or source is not None:
            raise ValueError(f'{field}: у неизвестного значения нет значения и источника')
        _require_text(state.get('reason'), 'reason')
        return
    if status != 'confirmed':
        raise ValueError(f'{field}: недопустимый статус')
    if isinstance(source, dict):
        if field in ('volume', 'price', 'vat') or 'statement' in source or 'answer' in source:
            _speech(source.get('statement'))
            _speech(source.get('answer'))
        else:
            _speech(source)
    else:
        _require_text(source, 'source')
    if field in _DETAILS:
        if type(value) is not int and not (type(value) is float and isfinite(value)):
            raise ValueError(f'{field}: нужно конечное число')
    elif field == 'vat':
        if value not in _VAT:
            raise ValueError('Недопустимое значение НДС')
    else:
        _require_text(value, field)


def _typed_state(spec, state):
    key = spec['key']
    if (not isinstance(state, dict) or 'history' in state
            or not {'value', 'status', 'source'} <= state.keys()):
        raise ValueError(f'{key}: неполное состояние')
    if state['status'] == 'unknown':
        if state['value'] is not None or state['source'] is not None or not _text(state.get('reason')):
            raise ValueError(f'{key}: некорректное неизвестное значение')
        return
    if (state['status'] != 'confirmed' or not _valid_scalar(spec, state['value'])
            or isinstance(state['value'], str) and not state['value'].strip()
            or spec.get('unit') and state.get('unit') != spec['unit']):
        raise ValueError(f'{key}: неверный тип, единица или статус')
    source = state['source']
    if needs_spoken(spec):
        if not isinstance(source, dict):
            raise ValueError(f'{key}: отсутствует устная сверка')
        _speech(source.get('statement'))
        _speech(source.get('answer'))
    elif isinstance(source, dict):
        _speech(source)
    else:
        _require_text(source, 'source')


def validate_lots(tables: dict, *, schema=None) -> None:
    if not isinstance(tables, dict):
        raise ValueError('Ожидается словарь таблиц')
    if schema is not None:
        validate_schema(schema)
        declared = {t['key']: {f['key']: f for f in t['fields']}
                    for t in schema['fields'] if t['type'] == 'array<object>'}
        if tables.keys() - declared.keys():
            raise ValueError('Неизвестная таблица')
    for table_key, rows in tables.items():
        _require_text(table_key, 'table_key')
        if not isinstance(rows, list):
            raise ValueError('Ожидается список партий')
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('Партия должна быть словарём')
            item_id = row.get('item_id')
            _require_text(item_id, 'item_id')
            if item_id in seen:
                raise ValueError('Повтор item_id внутри таблицы')
            seen.add(item_id)
            if schema is not None:
                fields = declared[table_key]
                if row.keys() - fields.keys() - {'item_id'} or '/' in item_id:
                    raise ValueError('Неизвестная колонка или неверный адрес позиции')
            else:
                fields = _FIELDS if table_key == 'offers' else row.keys() & _FIELDS.keys()
            for field in fields:
                current = row.get(field)
                if not isinstance(current, dict) or not isinstance(current.get('history'), list):
                    raise ValueError(f'{field}: нужно поле со списком истории')
                state = current.copy()
                history = state.pop('history')
                for version in (state, *history):
                    if schema is None:
                        _validate_state(field, version)
                    else:
                        _typed_state(fields[field], version)


def _present(field, fact, *, typed=False):
    if not fact or fact['confirmation'] == 'unknown':
        return dict(value=None, status='unknown', source=None, reason=fact['reason'] if fact else 'not_asked')
    result = dict(value=fact['value'], status=fact['confirmation'], source=deepcopy(fact['source']))
    if typed:
        if fact.get('unit') is not None:
            result['unit'] = fact['unit']
    elif field == 'price':
        result['currency'], _, result['unit'] = fact['unit'].partition('/')
    elif field == 'volume':
        result['unit'] = fact['unit']
    return result


def lot_snapshot(state, *, schema=None) -> dict:
    """Project current and historical units independently; never store a second card."""
    tables = {}
    schema = schema if schema is not None else state.get('schema')
    if schema is not None:
        validate_card(schema, state['card'])
        groups = {t['key']: [f['key'] for f in t['fields']]
                  for t in schema['fields'] if t['type'] == 'array<object>'}
    else:
        groups = {k: v for k, v in (('offers', _FIELDS), ('delivery_rates', ('price',))) if k in state['card']}
    for table, columns in groups.items():
        tables[table] = []
        for row in state['card'].get(table) or ():
            item = row['item_id']
            projected = dict(item_id=item)
            for field in columns:
                fact = state['facts'].get(f'{table}/{item}/{field}')
                current = _present(field, fact, typed=schema is not None)
                if current['value'] != row.get(field) or type(current['value']) is not type(row.get(field)):
                    raise ValueError('Card and lot evidence disagree')
                current['history'] = [_present(field, old, typed=schema is not None) for old in fact['history']] if fact else []
                projected[field] = current
            tables[table].append(projected)
    validate_lots(tables, schema=schema)
    return tables


def correct_lot_field(tables: dict, *, table_key, item_id, field, replacement, schema=None) -> dict:
    validate_lots(tables, schema=schema)
    _require_text(table_key, 'table_key')
    _require_text(item_id, 'item_id')
    _require_text(field, 'field')
    if schema is not None:
        _typed_state(field_spec(schema, table_key, field), replacement)
    else:
        if field not in _FIELDS:
            raise ValueError('Недопустимое поле партии')
        _validate_state(field, replacement)
    rows = tables.get(table_key, [])
    for index, row in enumerate(rows):
        if row['item_id'] == item_id and field in row:
            break
    else:
        raise ValueError('Поле по указанному адресу не найдено')
    # Отделяем путь к полю: две таблицы могут ссылаться на один список.
    old = row[field].copy()
    history = old.pop('history')
    if old != replacement:
        history = [*history, old]
    updated = rows.copy()
    updated[index] = {**row, field: {**replacement, 'history': history}}
    return deepcopy({**tables, table_key: updated})
