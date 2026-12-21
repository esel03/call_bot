"""Проверка схемы и карточки без изменения исходных данных."""

import math
import re
from copy import deepcopy
from datetime import datetime
from .field_values import validate_metadata


_FLAGS = {
    'required_before_call': 'before_call',
    'ask_in_call': 'ask',
    'required_for_completion': 'missing',
}
_TABLE = 'array<object>'
SCALAR_TYPES = ('string', 'number', 'boolean', 'datetime', 'enum')


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _check_fields(fields, prefix=''):
    if not isinstance(fields, list):
        raise ValueError(f'{prefix}fields: ожидается список')
    seen = set()
    for index, field in enumerate(fields):
        if not isinstance(field, dict) or not _nonblank(field.get('key')):
            raise ValueError(f'{prefix}fields[{index}].key')
        key = field['key']
        path = prefix + key
        if key in seen or '/' in key or (prefix and key == 'item_id'):
            raise ValueError(f'{path}: повтор или недопустимый ключ')
        seen.add(key)
        kind = field.get('type')
        allowed = {'key', 'type', 'label', 'unit', *_FLAGS}
        if kind == _TABLE and not prefix:
            allowed.add('fields')
            _check_fields(field.get('fields'), path + '/')
        elif kind == 'enum':
            allowed.add('options')
            options = field.get('options')
            if (not isinstance(options, list) or not options
                    or not all(map(_nonblank, options)) or len(set(options)) != len(options)):
                raise ValueError(f'{path}: неверные или повторяющиеся options')
        elif kind not in SCALAR_TYPES:
            raise ValueError(f'{path}: недопустимый type')
        if kind in SCALAR_TYPES:
            allowed.update(('confirmation', 'question', 'readback', 'unit_aliases', 'branch_values'))
        for name in field:
            if name not in allowed:
                raise ValueError(f'{path}: неизвестное свойство {name}')
            if name in _FLAGS and type(field[name]) is not bool:
                raise ValueError(f'{path}: {name} должен быть boolean')
            if name in ('unit', 'label') and not isinstance(field[name], str):
                raise ValueError(f'{path}: {name} должен быть строкой')
    # Check references after validating every sibling, including forward references.
    for field in fields:
        if field['type'] in SCALAR_TYPES:
            validate_metadata(field, fields, prefix + field['key'])


def validate_schema(schema: dict) -> None:
    if not isinstance(schema, dict) or set(schema) != {'fields'}:
        raise ValueError('Ожидается схема с ключом fields')
    _check_fields(schema['fields'])


def _valid_scalar(field, value):
    kind = field['type']
    if kind == 'number':
        return type(value) is int or (type(value) is float and math.isfinite(value))
    if kind == 'boolean':
        return type(value) is bool
    if not isinstance(value, str):
        return False
    if kind == 'string':
        return True
    if kind == 'enum':
        return value in field['options']
    # fromisoformat допускает произвольный разделитель и нормализует +03:60.
    if not re.fullmatch(r'\d{4}-?\d{2}-?\d{2}T\d{2}(?::?\d{2}(?::?\d{2})?)?'
                        r'(?:[.,]\d+)?(?:Z|[+-]\d{2}(?::?[0-5]\d)?)', value):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def _check_object(fields, obj, gaps, prefix=''):
    keys = {field['key'] for field in fields}
    if prefix:
        keys.add('item_id')
    for key in obj:
        if key not in keys:
            raise ValueError(f'{prefix}{key}: неизвестное поле')
    for field in fields:
        key = field['key']
        path = prefix + key
        value = obj.get(key)
        if value is not None:
            if field['type'] == _TABLE:
                _check_rows(field['fields'], value, gaps, path)
                if value:
                    continue
            elif not _valid_scalar(field, value):
                raise ValueError(f"{path}: ожидается {field['type']}")
            elif not isinstance(value, str) or value.strip():
                continue
        if field.get('required_for_completion'):
            obj.setdefault(key, None)
        for flag, group in _FLAGS.items():
            if field.get(flag):
                gaps[group].append(path)


def _check_rows(fields, rows, gaps, path):
    if not isinstance(rows, list):
        raise ValueError(f'{path}: ожидается массив объектов')
    seen = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f'{path}[{index}]: ожидается объект')
        item_id = row.get('item_id')
        if not _nonblank(item_id) or '/' in item_id or item_id in seen:
            raise ValueError(f'{path}[{index}]: неверный или повторный item_id')
        seen.add(item_id)
        _check_object(fields, row, gaps, f'{path}/{item_id}/')


def validate_card(schema: dict, card: dict) -> dict:
    validate_schema(schema)
    if not isinstance(card, dict):
        raise ValueError('Карточка должна быть объектом')
    gaps = {group: [] for group in _FLAGS.values()}
    checked = deepcopy(card)
    _check_object(schema['fields'], checked, gaps)
    return dict(card=checked, **gaps, can_call=not gaps['before_call'],
                complete=not gaps['missing'])
