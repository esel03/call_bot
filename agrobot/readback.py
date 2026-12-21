"""Recognize a single spoken replacement in an already addressed question."""
import re

from .reference_facts import _NUMBER, _VALUES
from .field_values import canonical, field_spec, normalize_quote, render_readback, readback_parts


def correction_body(field, item, old, new, statement, *, card=None, table=None,
                    schema=None, at=None, timezone=None):
    if schema is not None:
        try:
            spec = field_spec(schema, table, field)
            if table is None:
                if item is not None:
                    return None
                row = card or {}
            else:
                if not item or not card:
                    return None
                row, = [r for r in card[table] if r.get('item_id') == item]
            quote = re.sub(r'^нет(?:,|\s)\s*', '', statement.strip(), flags=re.IGNORECASE)
            value = normalize_quote(spec, quote, at=at, timezone=timezone)
            if value is None or canonical(new) != canonical(render_readback(spec, value, row)):
                return None
            if not old or canonical(old) == canonical(new):
                return None
            before, after = readback_parts(spec, row)
            normalized = canonical(old)
            if not normalized.startswith(before) or not normalized.endswith(after):
                return None
            old_value = normalized[len(before):len(normalized)-len(after) if after else None].strip()
            if not old_value or any(c in old_value for c in '?{}'):
                return None
            if spec['type'] == 'number' and normalize_quote({'type': 'number'}, old_value) is None:
                return None
            return f"{value} {spec.get('unit', '')}".strip()
        except (ValueError, KeyError, TypeError):
            return None

    def normalize(text):
        return ' '.join(text.casefold().replace('ё', 'е').split())

    def split(text):
        text = ' '.join(text.split())
        prefix = re.escape(item) + ': |[а-яА-ЯёЁ -]+, ' if item else ''
        return re.fullmatch(rf'({prefix})(.+?)(, верно|, правильно)?\?', text)

    before, after = split(old), split(new)
    if not before or not after or before[1] != after[1]:
        return None
    if table is not None and not item:
        return None
    if item and card is not None:
        rows = card.get(table) if isinstance(card, dict) else None
        if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
                or sum(row.get('item_id') == item for row in rows) != 1):
            return None
    if item and after[1] != f'{item}: ' and card is not None:
        label = normalize(after[1].removesuffix(', '))
        matches = [row.get('item_id') for row in rows if not row.get('product')
                   or normalize(str(row['product'])) == label]
        if matches != [item] or len(rows) > 1 and any(not row.get('product') for row in rows):
            return None
    previous, body = normalize(before[2]), normalize(after[2])
    value = normalize(statement)
    if field == 'vat':
        allowed = ('с ндс', 'без ндс', 'включен', 'ндс включен')
        if previous in allowed and body in allowed and value.removeprefix('нет, ') == body:
            return body
        return None
    number = r'(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?'
    quantity = rf'(?:{number}|{_NUMBER})'
    unit = r' ₽/(?:т|кг)' if field == 'price' else r' (?:т|тонна|тонны|тонн|кг)'
    prefix = rf'{quantity}(?:{unit})?'
    value = re.sub(rf'^(?:{prefix}\s*(?:…|\.\.\.|,|—)\s*)?нет\s*[,.:]?\s+', '', value)
    if field == 'price':
        if (all(re.fullmatch(number + unit, part) for part in (previous, body, value))
                and body.replace(' ', '') == value.replace(' ', '')):
            return body
    elif field in ('amount', 'volume'):
        if not all(re.fullmatch(quantity + unit, part) for part in (previous, body)):
            return None
        amount, base = body.rsplit(' ', 1)
        if value != body and (value != amount or previous.endswith(' кг') != (base == 'кг')):
            return None
        if not amount[0].isdigit():
            amount = str(sum(_VALUES[w] for w in amount.split()))
        return f'{amount} {base}'
    return None
