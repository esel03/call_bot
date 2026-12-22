"""Read-only selection from one declared source using the complete request key.

A result path is relative to one row. No expression language, array subscripts,
default data, guesses, or projections of an entire upstream document.
"""
import json
import math
import re
from copy import deepcopy
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .field_values import render_readback
from .schema import _valid_scalar, validate_card
from .understanding import _spans

_PATH = re.compile(r'[\w-]+(?:\.[\w-]+){0,7}')
_PRIVATE = re.compile(r'(?:token|secret|password|passwd|authorization|signature|credential|'
                      r'privatekey|accesskey|apikey|sessionid|cookie|пароль|токен|секрет)$')
_TYPES = ('string', 'number', 'boolean', 'datetime')


def _text(value, limit=256):
    return (type(value) is str and 0 < len(value) <= limit and value.isprintable()
            and value == value.strip())


def _path(key):
    return (_text(key) and _PATH.fullmatch(key) and all(
        not _PRIVATE.search(re.sub(r'[-_]', '', part).casefold())
        and part not in ('__proto__', 'constructor', 'prototype')
        for part in key.split('.')))


def validate_lookup(tool):
    lookup = tool['lookup']
    if (tool['mode'] != 'read' or type(lookup) is not dict
            or not {'match', 'speak', 'types'} <= lookup.keys()
            or lookup.keys() - {'match', 'speak', 'types', 'source_id', 'option_id', 'time',
                                'table', 'columns'}):
        raise ValueError('lookup: требуется явное описание чтения')
    fields, match, speak, kinds = tool['inputs'], lookup['match'], lookup['speak'], lookup['types']
    if (type(fields) is not list or not 1 <= len(fields) <= 12
            or not all(_path(k) and '.' not in k for k in fields) or len(set(fields)) != len(fields)
            or type(match) is not dict or set(fields) != match.keys()
            or not all(_path(k) for k in match.values()) or len(set(match.values())) != len(fields)):
        raise ValueError('lookup.match: каждому входу нужен отдельный ключ ответа')
    if 'table' in lookup or 'columns' in lookup:
        table, columns = lookup.get('table'), lookup.get('columns')
        if (not _path(table) or '.' in table or type(columns) is not list or not columns
                or not all(_text(k) and k in fields and k != 'item_id' for k in columns)
                or len(columns) != len(set(columns)) or table in set(fields) - set(columns)):
            raise ValueError('lookup.table: укажите таблицу и входные колонки одной позиции')
    if (type(speak) is not dict or not 1 <= len(speak) <= 12 or type(kinds) is not dict
            or speak.keys() != kinds.keys() or not all(_path(k) for k in speak)
            or not all(_text(v, 96) for v in speak.values())
            or len({v.casefold() for v in speak.values()}) != len(speak)
            or not all(v in _TYPES for v in kinds.values())):
        raise ValueError('lookup.speak: укажите путь, подпись и тип каждого ответа')
    if 'option_id' in lookup and (not _path(lookup['option_id']) or
                                  lookup['option_id'] in speak or lookup['option_id'] in match.values()):
        raise ValueError('lookup.option_id: нужен отдельный ключ варианта')
    if 'time' in lookup:
        t = lookup['time']
        if (type(t) is not dict or t.keys() != {'date', 'timezone', 'start'}
                or not all(_path(v) for v in t.values())
                or t['date'] == t['timezone'] or not {t['date'], t['timezone']} <= match.keys()
                or kinds.get(t['start']) != 'datetime' or 'option_id' not in lookup):
            raise ValueError('lookup.time: нужны дата, часовой пояс, время начала и идентификатор')
    if tool['kind'] == 'knowledge':
        if not _text(lookup.get('source_id')):
            raise ValueError('lookup.source_id')
    else:
        paths = tool['result_paths']
        if ('source_id' in lookup or tool['method'] == 'HEAD'
                or set(tool['params'].values()) != set(fields) or len(tool['params']) != len(fields)
                or paths.keys() not in ({'status'}, {'status', 'rows'})
                or not all(_path(path) for path in paths.values())
                or len(set(paths.values())) != len(paths)):
            raise ValueError('lookup: проверьте параметры, путь к статусу и строкам')


def _calendar(lookup, inputs):
    fields = lookup['time']
    day, zone = inputs[fields['date']], inputs[fields['timezone']]
    try:
        if not _text(day) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) or not _text(zone):
            raise ValueError
        return date.fromisoformat(day), ZoneInfo(zone)
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        raise ValueError('lookup.time: некорректная дата или часовой пояс') from exc


def lookup_binding(tool, inputs):
    """Hashable, typed request. A number, a string with leading zeros and a bool stay distinct."""
    validate_lookup(tool)
    if type(inputs) is not dict or set(tool['inputs']) != inputs.keys():
        raise ValueError('lookup.inputs')
    key = []
    for name in sorted(inputs):
        value = inputs[name]
        if not (_text(value) or type(value) in (bool, int) or type(value) is float and math.isfinite(value)):
            raise ValueError('lookup.inputs: пропуск или неверное значение')
        key.append((name, json.dumps(value, ensure_ascii=False)))
    if 'time' in tool['lookup']:
        _calendar(tool['lookup'], inputs)
    return ('lookup', tool['id'], tuple(key))


def input_path(tool, key):
    """Local names remain API inputs. Resolve a column only inside its declared table."""
    spec = tool.get('lookup', {})
    return spec['table'] + '/' + key if key in spec.get('columns', ()) else key


def iter_lookup_inputs(tool, card):
    """Yield (item_id, inputs) without a cross product, retaining missing values as None."""
    validate_lookup(tool)
    if type(card) is not dict:
        raise ValueError('lookup: нет карточки')
    spec = tool['lookup']
    if 'table' not in spec:
        yield None, {k: card.get(k) for k in tool['inputs']}
        return
    table = card.get(spec['table'])
    if table is None:
        return
    if type(table) is not list:
        raise ValueError('lookup.table: требуется таблица')
    seen = set()
    for row in table:
        if type(row) is not dict or not _text(row.get('item_id')) or row['item_id'] in seen:
            raise ValueError('lookup.table: пропущен или повторён item_id')
        seen.add(row['item_id'])
    for row in table:
        yield row['item_id'], {k: (row if k in spec['columns'] else card).get(k) for k in tool['inputs']}


def validate_request(schema, tool, inputs, *, item_id=None, table_key=None, card=None):
    """Check inputs in their native level of the published schema, never by key alone."""
    spec = tool.get('lookup', {})
    if 'table' not in spec:
        validate_card(schema, inputs)
        if 'lookup' in tool and card is not None:
            expected = next(iter_lookup_inputs(tool, card))[1]
            if lookup_binding(tool, expected) != lookup_binding(tool, inputs):
                raise ValueError('lookup: изменились поля карточки')
        return
    if table_key != spec['table'] or not _text(item_id):
        raise ValueError('lookup.table: укажите адрес позиции')
    values = {k: v for k, v in inputs.items() if k not in spec['columns']}
    row = {k: inputs[k] for k in spec['columns']}
    values[table_key] = [dict(row, item_id=item_id)]
    validate_card(schema, values)
    if card is not None:
        expected, = (data for iid, data in iter_lookup_inputs(tool, card) if iid == item_id)
        if lookup_binding(tool, expected) != lookup_binding(tool, inputs):
            raise ValueError('lookup.table: изменились поля позиции')


def bind_position(reference, tool, item_id):
    if 'table' in tool.get('lookup', {}):
        if not _text(item_id):
            raise ValueError('lookup.table: нет идентификатора позиции')
        reference.update(table_key=tool['lookup']['table'], item_id=item_id)
    return reference


def validate_published_lookups(db, owner, view, live):
    """Run inside preview AND publish. Pin the CSV version in the preview basis."""
    cid = view['campaign_id']
    fields = view['blocks']['schema']['fields']
    types = {f['key']: f['type'] for f in fields}
    types.update({table['key'] + '/' + f['key']: f['type']
                  for table in fields for f in table.get('fields', ())})
    pinned = None
    for tool in view['blocks']['actions']['tools']:
        if 'lookup' not in tool:
            continue
        mapping = tool['lookup']
        if any(types.get(input_path(tool, k)) in (None, 'array<object>') for k in tool['inputs']):
            raise ValueError('lookup.inputs: нужны скалярные поля карточки')
        if 'time' in mapping and any(types[input_path(tool, mapping['time'][key])] not in ('string', 'enum')
                                     for key in ('date', 'timezone')):
            raise ValueError('lookup.time: дата и часовой пояс должны быть строками')
        if tool['kind'] != 'knowledge':
            continue
        doc = mapping['source_id']
        if view.get('source_id') not in (None, doc):
            raise ValueError('lookup.source_id: другой источник кампании')
        # A profile change can revalidate another campaign with no new KB version.
        versions = live.get('kb_versions')
        version = versions.get(cid) if isinstance(versions, dict) else None
        old = db.execute('''SELECT version FROM publication_kb_versions
                            WHERE owner_id=? AND resource_id=?''', (owner, cid)).fetchone()
        if version is None and old:
            version = old[0]
        if type(version) is not int or not 0 < version < 2**63 or (old and version < old[0]):
            raise ValueError('lookup.source_id: неверная версия справочника')
        row = db.execute('''SELECT columns_json FROM knowledge_csv_headers
            JOIN knowledge_fragments USING(scope,owner_id,version,document_id)
            WHERE scope='campaign' AND owner_id=? AND version=? AND document_id=? AND commercial=1
            LIMIT 1''', (cid, version, doc)).fetchone()
        if not row:
            raise ValueError('lookup.source_id: назначьте коммерческий CSV этой кампании')
        expected = set(mapping['match'].values()) | mapping['speak'].keys()
        if 'option_id' in mapping:
            expected.add(mapping['option_id'])
        missing = expected - set(json.loads(row[0]))
        if missing:
            raise ValueError('lookup: нет колонок ' + ', '.join(sorted(missing)))
        pinned = version
    return pinned


def literal_binding(tool, inputs, text):
    """For direct reads without trusted interpreted slots, require non-overlapping literal citations."""
    binding = lookup_binding(tool, inputs)
    if type(text) is not str:
        raise ValueError('lookup: отсутствует реплика')
    spans = []
    for value in inputs.values():
        span, = _spans(text, str(value))
        if any(span[0] < end and start < span[1] for start, end in spans):
            raise ValueError('lookup: неоднозначная цитата')
        spans.append(span)
    return binding


def _get(row, path, *, csv=False):
    for part in [path] if csv else path.split('.'):
        if type(row) is not dict or part not in row:
            raise ValueError('lookup: нет объявленного поля')
        row = row[part]
    return row


def _typed(value, kind, csv):
    if csv and type(value) is str:
        value = value.strip()
        if kind == 'boolean' and value.casefold() in ('true', 'false'):
            value = value.casefold() == 'true'
        elif kind == 'number' and re.fullmatch(r'-?\d+(?:[.,]\d+)?', value):
            value = float(value.replace(',', '.')) if '.' in value or ',' in value else int(value)
    if not _valid_scalar({'type': kind}, value) or (isinstance(value, str) and not _text(value)):
        raise ValueError('lookup: отсутствует или неверно типизирован ответ')
    return value


def _matches(data, match, inputs, csv):
    for key, path in match.items():
        value = _get(data, path, csv=csv)
        expected = inputs[key]
        if csv:
            kind = {str: 'string', int: 'number', float: 'number', bool: 'boolean'}[type(expected)]
            value = _typed(value, kind, True)
        if type(value) is not type(expected) or value != expected:
            return False
    return True


def _format(value, kind):
    if kind == 'boolean':
        return 'да' if value else 'нет'
    if kind == 'datetime':
        return render_readback({'key': 'stamp', 'type': kind, 'readback': '{value}'}, value)
    return str(value)


def _select(tool, inputs, entries, *, csv=False):
    lookup = tool['lookup']
    chosen, options, phrases = [], set(), []
    timeline = _calendar(lookup, inputs) if 'time' in lookup else None
    for data, locator in entries:
        if not _matches(data, lookup['match'], inputs, csv):
            continue
        if chosen and 'option_id' not in lookup:
            raise ValueError('lookup: несколько совпадений, требуется уточнение')
        if len(chosen) >= 24:
            raise ValueError('lookup: слишком много вариантов, требуется уточнение')
        values = {key: _typed(_get(data, key, csv=csv), kind, csv)
                  for key, kind in lookup['types'].items()}
        row = dict(values=values)
        if locator is not None:
            row['locator'] = locator
        if 'option_id' in lookup:
            option = _get(data, lookup['option_id'], csv=csv)
            if not (_text(option, 128) or type(option) is int) or str(option) in options:
                raise ValueError('lookup: неопределённый или повторный вариант')
            options.add(str(option))
            row['option_id'] = option
        if timeline:
            day, zone = timeline
            stamp = datetime.fromisoformat(values[lookup['time']['start']])
            local = stamp.astimezone(zone)
            if local.date() != day or local.utcoffset() != stamp.utcoffset():
                raise ValueError('lookup: интервал относится к другой дате или зоне')
        phrase = ', '.join(f'{label} {_format(values[k], lookup["types"][k])}'
                           for k, label in lookup['speak'].items())
        if phrase in phrases:
            raise ValueError('lookup: варианты неразличимы при озвучивании')
        if 'option_id' in row:
            row['spoken'] = phrase
        chosen.append(row)
        phrases.append(phrase)
    if not chosen or sum(map(len, phrases)) > 2048:
        raise ValueError('lookup: требуется уточнение')
    if 'option_id' in lookup:
        phrases = [f'Вариант {i}. {phrase}' for i, phrase in enumerate(phrases, 1)]
    return dict(tool_id=tool['id'], lookup_key=deepcopy(inputs), rows=chosen), '. '.join(phrases) + '.'


def knowledge_lookup(hits, tool, inputs):
    """Hits must already be scoped by the caller to the pinned campaign and version."""
    lookup_binding(tool, inputs)
    if tool['kind'] != 'knowledge':
        raise ValueError('lookup: источник не назначен')
    entries, origin = [], None
    for hit in hits:
        if (hit.get('scope') != 'campaign' or hit.get('commercial') is not True
                or hit.get('document_id') != tool['lookup']['source_id']
                or not _text(hit.get('locator')) or type(hit.get('csv_fields')) is not dict):
            raise ValueError('lookup: недоступный источник')
        meta = {k: hit[k] for k in ('scope', 'owner_id', 'version', 'document_id', 'commercial')}
        if origin is not None and meta != origin:
            raise ValueError('lookup: разные публикации')
        origin = meta
        entries.append((hit['csv_fields'], hit['locator']))
    ref, phrase = _select(tool, inputs, entries, csv=True)
    ref.update(origin, locator=ref['rows'][0]['locator'])
    return ref, phrase


def published_lookup(knowledge, view, tool, inputs):
    """The search key is only a prefilter. _select checks all dimensions exactly."""
    lookup_binding(tool, inputs)
    cid, mid = view['campaign_id'], view['manager_id']
    versions = view['kb_versions']
    source = tool['lookup']['source_id']
    if view.get('source_id') not in (None, '', source):
        raise ValueError('lookup: другой коммерческий источник кампании')
    term = next((v for v in inputs.values() if type(v) is str), None)
    if term is None:
        term = str(next(iter(inputs.values())))
    hits = knowledge.search(term, manager_id=mid, manager_version=versions[mid],
                            campaign_id=cid, campaign_version=versions[cid],
                            commercial=True, source_id=source)
    return knowledge_lookup(hits, tool, inputs)


def http_lookup(payload, tool, inputs, text, call_id, secrets, binding):
    if (tool['kind'] == 'knowledge' or not _text(call_id)
            or (binding if binding is not None else literal_binding(tool, inputs, text))
            != lookup_binding(tool, inputs)):
        raise ValueError('lookup: другое обращение')
    paths = tool['result_paths']
    if _get(payload, paths['status']) != tool['success_status']:
        raise ValueError('lookup: источник не подтвердил успех')
    rows = _get(payload, paths['rows']) if 'rows' in paths else [payload]
    if type(rows) is not list:
        raise ValueError('lookup: требуется список')
    ref, phrase = _select(tool, inputs, ((row, None) for row in rows))
    ref.update(tool_call_id=call_id, link=tool['id'] + ':' + call_id)
    evidence = json.dumps([ref, phrase], ensure_ascii=False)
    if any(secret in evidence for secret in secrets):
        raise ValueError('lookup: закрытые данные')
    return ref, phrase


def chosen_option(reference, utterance, option_id):
    """Only an unambiguous spoken ordinal can select a returned HTTP option."""
    if ('lookup_key' not in reference or not reference.get('tool_call_id')
            or 'selection' in reference or type(utterance) is not str):
        raise ValueError('lookup: нужен прочитанный список вариантов')
    normal = ' '.join(utterance.casefold().replace('ё', 'е').split()).rstrip('.!')
    ordinal = ('первый', 'второй', 'третий', 'четвертый', 'пятый', 'шестой',
               'седьмой', 'восьмой', 'девятый', 'десятый')
    for index, row in enumerate(reference['rows']):
        choices = {str(index + 1), f'вариант {index + 1}', f'вариант номер {index + 1}'}
        if index < len(ordinal):
            choices.update((ordinal[index], ordinal[index] + ' вариант'))
        if (normal in choices and 'spoken' in row and type(option_id) in (str, int)
                and type(row.get('option_id')) is type(option_id) and row['option_id'] == option_id):
            return dict(deepcopy(reference), resource=option_id, selection=index)
    raise ValueError('lookup: номер варианта не совпал с ответом')


def compatible_lookup(row, references):
    """Detect contradictory projections even when a provider reorders the rows."""
    def typed(data):
        return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)

    def values(reference):
        return sorted(typed({k: v for k, v in item.items() if k not in ('locator', 'spoken')})
                      for item in reference['rows'])

    for other in references:
        if type(other) is not dict:
            return False
        if 'lookup_key' not in other or typed(other['lookup_key']) != typed(row['lookup_key']):
            continue
        if row['tool_id'] == other['tool_id'] and values(row) != values(other):
            return False
        for right in other['rows']:
            for left in row['rows']:
                if left.get('option_id') != right.get('option_id'):
                    continue
                a, b = left['values'], right['values']
                if any(typed(a[k]) != typed(b[k]) for k in a.keys() & b.keys()):
                    return False
    return True
