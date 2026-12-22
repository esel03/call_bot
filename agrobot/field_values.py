"""Conservative conversion of one utterance against one published field."""
import re
from datetime import datetime, timedelta, timezone as tz
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .reference_facts import _NUMBER, _VALUES

_TOKEN = re.compile(r'\{([^{}\[\]!.:\s/]+)\}')
_UNKNOWN = re.compile(r'(?:(?:я|мы) )?(?:пока )?(?:не знаю|не знаем|неизвестно|не помню|'
                      r'затрудняюсь ответить|не могу сказать|нет данных|не уверен[аы]?|не скажу)')
_CLOCK_NUMBER = _NUMBER.replace(' ', r'\s+')
_RELATIVE = re.compile(
    rf'(?<!\w)(?P<day>сегодня|завтра|послезавтра)\s+в\s+(?:'
    rf'(?P<spoken_hour>{_CLOCK_NUMBER})\s+час(?:а|ов)?'
    rf'(?:\s+(?P<spoken_minute>{_CLOCK_NUMBER})\s+минут(?:а|ы)?)?'
    r'|(?P<digit_hour>[0-9]{1,2})(?::(?P<digit_minute>[0-9]{1,2}))?(?:\s+час(?:а|ов)?)?)(?!\w)', re.I)
_ISO_DATETIME = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})')
_MONTHS = ('января февраля марта апреля мая июня июля августа сентября октября ноября декабря').split()


def canonical(text):
    return ' '.join(text.casefold().replace('ё', 'е').split())


def field_spec(schema, table, key):
    """The same key can have unrelated meanings in sibling tables."""
    group = schema['fields']
    if table is not None:
        group = next((t['fields'] for t in group if t['key'] == table and t['type'] == 'array<object>'), ())
    for field in group:
        if field['key'] == key and field['type'] != 'array<object>':
            return field
    raise ValueError(f'{table or ""}/{key}: неизвестный адрес поля')


def needs_spoken(field):
    # Unannotated older snapshots used literal values without a question.
    by_default = field['type'] in ('number', 'datetime') and any(
        field.get(key) for key in ('ask_in_call', 'unit', 'question', 'readback'))
    return field.get('confirmation', 'spoken' if by_default else 'none') == 'spoken'


def validate_metadata(field, siblings, path):
    def invalid(name):
        raise ValueError(f'{path}: неверное свойство {name}')

    if field.get('confirmation', 'none') not in ('spoken', 'none'):
        invalid('confirmation')
    for key in ('question', 'readback'):
        if key in field:
            text = field[key]
            if not isinstance(text, str) or not text.strip() or len(text) > 1024 or not text.isprintable():
                invalid(key)
    for name in ('unit_aliases', 'branch_values'):
        if name not in field:
            continue
        values = field[name]
        if (not isinstance(values, list) or len(values) > 256 or any(
                not isinstance(s, str) or not s.strip() or len(s) > 200 or not s.isprintable()
                for s in values) or len({canonical(s) for s in values}) != len(values)):
            invalid(name)
        if name == 'unit_aliases' and (field['type'] != 'number'
                                      or not str(field.get('unit') or '').strip()):
            invalid(name)
        if name == 'branch_values' and field['type'] != 'string':
            invalid(name)
    if 'readback' in field:
        template = field['readback']
        names = {m[1] for m in _TOKEN.finditer(template)}
        rest = _TOKEN.sub('', template)
        allowed = {f['key'] for f in siblings if f['type'] != 'array<object>' and f is not field}
        if (not needs_spoken(field) or template.count('{value}') != 1 or '{' in rest or '}' in rest
                or names - allowed - {'label', 'value', 'unit'}
                or ('unit' in names and not field.get('unit'))
                or (field.get('unit') and 'unit' not in names and field['unit'] not in rest)):
            invalid('readback')


def _number(field, text):
    # A configured unit is a constraint, never supplied on the speaker's behalf.
    unit = field.get('unit')
    if unit:
        alternatives = {canonical(u).rstrip('.') for u in (unit, *field.get('unit_aliases', ()))}
        forms = '|'.join(re.escape(s) for s in sorted(alternatives, key=len, reverse=True) if s)
        match = re.fullmatch(rf'(.+?)(?: |(?<=\d))({forms})', text)
        if not match:
            return None
        text = match[1]
    if re.fullmatch(r'-?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?', text):
        decimal = Decimal(text.replace(' ', '').replace(',', '.'))
        if decimal == decimal.to_integral_value():
            return int(decimal)
        result = float(decimal)
        return result if Decimal(str(result)) == decimal else None
    if re.fullmatch(_NUMBER, text) and not text[0].isdigit():
        return sum(_VALUES[w] for w in text.split())
    return None


def datetime_quote(text):
    """Return one complete literal time span in spoken or numeric notation.

    Ambiguous alternatives, further time qualifiers and clipped minute/timezone
    expressions require another question. The quote remains in ASR spelling.
    """
    matches = [*(_RELATIVE.finditer(text)), *(_ISO_DATETIME.finditer(text))]
    if len(matches) != 1 or re.search(r'\b(?:или|либо|наверное|примерно|возможно|около|может быть|не уверен\w*|не раньше|не позже)\b', canonical(text)):
        return None
    match = matches[0]
    tail = canonical(text[match.end():]).strip(' ,.!?')
    if tail and tail not in ('пожалуйста', 'спасибо', 'будьте добры'):
        return None
    return match.group()


def _clock_part(value, maximum):
    if value is None:
        return 0
    if re.search(r'[.,]', value):
        return None
    number = _number({}, canonical(value))
    return number if type(number) is int and 0 <= number <= maximum else None


def _instant(original, text, at, timezone):
    # Never use the server clock. A recording replay must yield the same result.
    from .schema import _valid_scalar
    if _valid_scalar({'type': 'datetime'}, original):
        return original
    match = _RELATIVE.fullmatch(text)
    if not match or not at or not timezone:
        return None
    hour = _clock_part(match['spoken_hour'] or match['digit_hour'], 23)
    minute = _clock_part(match['spoken_minute'] or match['digit_minute'], 59)
    if hour is None or minute is None:
        return None
    try:
        zone = ZoneInfo(timezone)
        stamp = datetime.fromisoformat(at) if isinstance(at, str) else at
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            return None
        day = stamp.astimezone(zone).date() + timedelta(days=('сегодня', 'завтра', 'послезавтра').index(match['day']))
        local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
        # Both repeated and non-existent wall times require another question.
        if (local.replace(fold=1).utcoffset() != local.utcoffset()
                or local.astimezone(tz.utc).astimezone(zone) != local):
            return None
        return local.isoformat()
    except (ValueError, TypeError, ZoneInfoNotFoundError, OverflowError):
        return None


def normalize_quote(field, quote, *, at=None, timezone=None):
    """Return one literal scalar, or None when a further question is needed."""
    if type(quote) is not str or len(quote) > 2048:
        return None
    original = ' '.join(quote.split()).rstrip('.!')
    text = canonical(original)
    if not text or _UNKNOWN.fullmatch(text.rstrip(' ?…')):
        return None
    kind = field['type']
    if kind == 'string':
        return original
    if kind == 'boolean':
        return {'да': True, 'нет': False}.get(text)
    if kind == 'enum':
        matches = [s for s in field['options'] if canonical(s) == text]
        return matches[0] if len(matches) == 1 else None
    if kind == 'number':
        return _number(field, text)
    if kind == 'datetime':
        return _instant(original, text, at, timezone)
    return None


def verify_quote(field, value, quote, *, at=None, timezone=None):
    from .schema import _valid_scalar
    parsed = normalize_quote(field, quote, at=at, timezone=timezone)
    if (parsed is None or not _valid_scalar(field, value)
            or (canonical(parsed) != canonical(value) if field['type'] == 'string' else parsed != value)):
        raise ValueError('Цитата не подтверждает значение поля')


def _say(value):
    if type(value) is bool:
        return 'да' if value else 'нет'
    if type(value) not in (int, float, str) or not str(value).strip() or not str(value).isprintable():
        raise ValueError('Неизвестный параметр устной сверки')
    return str(value)


def render_readback(field, value, row=None):
    """No format language, expressions, access to attributes or recursive substitution."""
    from .schema import _valid_scalar
    if not _valid_scalar(field, value):
        raise ValueError('Неверное значение для сверки')
    unit = field.get('unit', '')
    spoken = _say(value)
    if field['type'] == 'datetime':
        stamp = datetime.fromisoformat(value)
        clock = stamp.strftime('%H:%M:%S' if stamp.second or stamp.microsecond else '%H:%M')
        if stamp.microsecond:
            clock += '.' + str(stamp.microsecond).zfill(6).rstrip('0')
        offset = stamp.strftime('%z')
        spoken = (f'{stamp.day} {_MONTHS[stamp.month-1]} {stamp.year} года в {clock} '
                  f'UTC{offset[:3]}:{offset[3:]}')
    values = dict(row or {}, label=field.get('label') or field['key'], value=spoken, unit=unit)
    template = field.get('readback')
    if template is None:
        template = '{label} {value}' + (' {unit}' if unit else '') + ', верно?'
    names = {m[1] for m in _TOKEN.finditer(template)}
    rest = _TOKEN.sub('', template)
    if ('{' in rest or '}' in rest or 'value' not in names or field['key'] in names - {'label', 'value', 'unit'}
            or 'item_id' in names or (unit and 'unit' not in names and unit not in rest)):
        raise ValueError('Недопустимый формат сверки')
    return _TOKEN.sub(lambda m: _say(values.get(m[1])), template)


def readback_parts(field, row):
    """Keep row and unit references outside the editable value."""
    unit = field.get('unit', '')
    values = dict(row or {}, label=field.get('label') or field['key'], unit=unit)
    template = field.get('readback') or ('{label} {value}' + (' {unit}' if unit else '') + ', верно?')
    before, after = template.split('{value}')
    return tuple(canonical(_TOKEN.sub(lambda m: _say(values.get(m[1])), part))
                 for part in (before, after))
