"""Bind read evidence to the requested resource before offering it to speech."""

import json
import math
import re
from decimal import Decimal
from urllib.parse import quote

from .knowledge import _invalid_number, _unique_object
from .reference_facts import answers_request, claims
from .source_lookup import compatible_lookup, http_lookup


_MONTHS = {
    form: forms[0]
    for forms in (
        ('январь', 'января', 'январю', 'январём', 'январем', 'январе'),
        ('февраль', 'февраля', 'февралю', 'февралём', 'февралем', 'феврале'),
        ('март', 'марта', 'марту', 'мартом', 'марте'),
        ('апрель', 'апреля', 'апрелю', 'апрелем', 'апреле'),
        ('май', 'мая', 'маю', 'маем', 'мае'),
        ('июнь', 'июня', 'июню', 'июнем', 'июне'),
        ('июль', 'июля', 'июлю', 'июлем', 'июле'),
        ('август', 'августа', 'августу', 'августом', 'августе'),
        ('сентябрь', 'сентября', 'сентябрю', 'сентябрём', 'сентябрем', 'сентябре'),
        ('октябрь', 'октября', 'октябрю', 'октябрём', 'октябрем', 'октябре'),
        ('ноябрь', 'ноября', 'ноябрю', 'ноябрём', 'ноябрем', 'ноябре'),
        ('декабрь', 'декабря', 'декабрю', 'декабрём', 'декабрем', 'декабре'),
    ) for form in forms
}
_UNITS = {'тонну': 'т', 'килограмм': 'кг', 'центнер': 'ц'}
_TOKEN = re.compile(r'[\w-]+(?:\.+[\w-]+)*')
_RATE = re.compile(r'(?<![\w.-])(?:за|на) (?:1 )?([^\W\d][\w-]*)(?!\.?[\w-])')
_TARIFF = re.compile(r'(?<![\w.-])([\w₽]+)\.? */ *([\w-]+)(?!\.?[\w-])')
_COMPARISON = re.compile(r'\b(?:и|или|а|либо|с)\s+')
_QUANTITY = re.compile(r'\b(?:за|на) (\d+(?:[.,]\d+)?)(?![\w-])')
_NUMBER_ADDRESS = re.compile(r'(?:\bартикул\w* |№ *|\bдля |\bцен\w* |\b(?:и|или|либо|с) )$')
_ARTICLE_LABEL = re.compile(r'(?:\bартикул\w* |№ *|\bдля )$')
_PREFIX = re.compile(r'\bдля (?:артикул\w* |№ *)?$')
_CURRENCY = re.compile(r'\bв (рублях|[a-z]{3}|₽)(?![\w-])')
_PRICE = re.compile(r'(?P<resource>[\w.-]+) (?P<period>[\w.-]+) '
                    r'(?:(?P<name>[^\W\d][\w«»-]*) )?(?P<price>\d+(?: \d{3})*(?:[.,]\d+)?) '
                    r'(?P<unit>[\w₽]+\.? */ *[\w-]+)')


def _normalize(value):
    return ' '.join(str(value).casefold().split())


def _unit(value):
    value = _normalize(value)
    tariff = _TARIFF.fullmatch(value)
    if tariff:
        currency, measure = tariff.groups()
        return ('руб' if currency == '₽' else currency) + '/' + measure
    return value


def _articles(text, resource=None):
    # Distinguish codes from quantities and the scale of a tariff.
    measures = {m.start(1) for m in _RATE.finditer(text)}
    measures.update(m.start(2) for m in _TARIFF.finditer(text))
    measures.update(m.start(1) for m in _QUANTITY.finditer(text))
    for token in _TOKEN.finditer(text):
        value = token.group()
        if token.start() in measures:
            continue
        if not any(c.isdigit() for c in value):
            if _ARTICLE_LABEL.search(text, 0, token.start()) and not value.startswith('артикул'):
                yield token
            continue
        if (value == resource or any(c.isalpha() for c in value) or not token.start()
                or _NUMBER_ADDRESS.search(text, 0, token.start())):
            yield token


def _period(value):
    value = _normalize(value)
    return _MONTHS.get(value, value)


def _qualifiers(part):
    periods = {_MONTHS[w] for w in _TOKEN.findall(part) if w in _MONTHS}
    measures = {_UNITS.get(w, w) for w in _RATE.findall(part) if w not in _MONTHS}
    currencies = {'руб' if c in ('рублях', '₽') else c for c in _CURRENCY.findall(part)}
    for match in _TARIFF.finditer(part):
        currency, measure = _unit(match.group()).split('/')
        currencies.add(currency)
        measures.add(measure)
    return periods, currencies, measures


def _prefix_start(text, separators, right):
    # Walk back from the right address through complementary qualifiers. A repeated
    # dimension starts another group (left suffix followed by a right prefix).
    seen = set()
    cut = right
    for separator in reversed(separators):
        group = _qualifiers(text[separator.end():cut])
        dimensions = {i for i, values in enumerate(group) if values}
        if seen & dimensions or not dimensions:
            return separator.start() if cut == right else cut
        seen.update(dimensions)
        cut = separator.start()
    return cut


def _mentions(resource, text):
    # A dot inside an article is significant. Commas do not end a mention.
    pattern = r'(?<![\w-])(?<![\w-]\.)' + re.escape(resource) + r'(?!\.?[\w-])'
    anchors = {m.start(): m.end() for m in _articles(text, resource)}
    positions = [m for m in re.finditer(pattern, text)
                 if not resource.isdecimal() or m.start() in anchors]
    anchors.update((m.start(), m.end()) for m in positions)
    starts = sorted(anchors)
    # Split only between two addresses. The right clause can start before its code.
    cuts = [0]
    for left, right in zip(starts, starts[1:]):
        # A conjunction inside the left qualifiers does not introduce the next address.
        separators = list(_COMPARISON.finditer(text, anchors[left], right))
        comparison = next((m for m in separators if m.group().strip() == 'с'), None)
        if comparison:
            cuts.append(comparison.start())
        elif separators and _PREFIX.search(text, anchors[left], right):
            cuts.append(_prefix_start(text, separators, right))
        else:
            cuts.append(separators[-1].start() if separators else right)
    cuts.append(len(text))
    selected = {m.start() for m in positions}
    for i, start in enumerate(starts):
        if start in selected:
            yield text[cuts[i]:start] + ', ' + text[anchors[start]:cuts[i + 1]]


def _expected(request, text):
    """Resolve one address from the request, never from a candidate answer."""
    text = _normalize(text)
    if 'resource' not in request:
        article, = _articles(text)
        request = dict(request, resource=article.group())
    resource = _normalize(request['resource'])
    if not resource:
        raise ValueError('empty resource')
    choices = set()
    for part in _mentions(resource, text):
        periods, currencies, measures = _qualifiers(part)
        if 'period' in request:
            periods.add(_period(request['period']))
        if 'unit' in request:
            currency, _, measure = _unit(request['unit']).rpartition('/')
            if currency:
                currencies.add(currency)
            measures.add(measure)
        if len(periods) > 1 or len(currencies) > 1 or len(measures) > 1:
            continue
        choices.add((next(iter(periods), None), next(iter(currencies), None), next(iter(measures), None)))
    if len(choices) != 1:
        raise ValueError('missing or ambiguous mention')
    return resource, *choices.pop()


def _matches(row, expected):
    resource, period, currency, measure = expected
    if _normalize(row['resource']) != resource:
        return False
    if period is not None and _period(row.get('period')) != period:
        return False
    actual_currency, _, actual_measure = _unit(row.get('unit', '')).rpartition('/')
    if currency is not None and actual_currency != currency:
        return False
    if measure is not None and actual_measure != measure:
        return False
    if 'stock' in row and not re.fullmatch(r'[+-]?\d+(?: \d{3})*(?:[.,]\d+)?', str(row['stock'])):
        return False
    return 'price' not in row or bool(re.fullmatch(r'\d+(?:[.,]\d+)?', str(row['price'])))


def _price_row(hit):
    if 'csv_fields' in hit:
        fields = hit['csv_fields']
        row = {key: value.strip() for key, value in fields.items()
               if value.strip() and key not in _KB_METADATA | _PROVENANCE | {'csv_fields', 'status'}}
        if not all(row.get(key) for key in ('resource', 'period', 'price', 'unit')):
            return None
        if (not re.fullmatch(r'\d+(?: \d{3})*(?:[.,]\d+)?', row['price'])
                or not _TARIFF.fullmatch(_normalize(row['unit']))):
            return None
        row['price'] = row['price'].replace(' ', '')
        return row
    match = _PRICE.fullmatch(' '.join(hit.get('fragment', '').split()))
    if match:
        row = {key: value for key, value in match.groupdict().items() if value is not None}
        row['price'] = row['price'].replace(' ', '')
        return row


_ADDRESS = ('resource', 'period', 'unit')
_KB_METADATA = {'scope', 'owner_id', 'document_id', 'version', 'locator', 'fragment', 'commercial'}


def _address(item):
    return _normalize(item.get('resource')), _period(item.get('period')), _unit(item.get('unit'))


def _fact(name, value):
    if name in ('price', 'stock'):
        return Decimal(_normalize(value).replace(' ', '').replace(',', '.'))
    return _normalize(value) if isinstance(value, str) else value


def compatible(row, references):
    if 'lookup_key' in row:
        return compatible_lookup(row, references)
    if 'resource' not in row:
        facts = claims(row['fragment'])
        for other in references:
            known = claims(other.get('fragment', ''))
            if any(facts[key] != known[key] for key in facts.keys() & known.keys()):
                return False
        return bool(facts)
    facts = row.keys() - {'link', 'tool_call_id'} - set(_ADDRESS)
    for other in references:
        if not isinstance(other, dict):
            return False
        if 'resource' not in other:
            other = _price_row(other)
        if not other or _address(row) != _address(other):
            continue
        common = facts.intersection(other)
        if 'fragment' in row or 'fragment' in other:
            common -= _KB_METADATA
        for name in common:
            left, right = _fact(name, row[name]), _fact(name, other[name])
            if (type(left) is bool) != (type(right) is bool) or left != right:
                return False
    return True


def commercial_request(query):
    if not isinstance(query, str):
        raise ValueError('invalid commercial query')
    fields = _normalize(query).replace(',', ' ').split()
    if not 1 <= len(fields) <= 2:
        raise ValueError('invalid commercial address')
    return dict(zip(('resource', 'period'), fields))


def bound_address(fields):
    """Адрес из независимо проверенных слотов, не из полученного ответа."""
    if (not fields.keys() <= set(_ADDRESS) | {'currency'} or 'resource' not in fields
            or any(type(v) not in (str, int, float) or not str(v).strip() for v in fields.values())):
        raise ValueError('invalid binding')
    unit = _unit(fields.get('unit', ''))
    money, _, measure = unit.rpartition('/')
    currency = _unit(fields.get('currency', '')).replace('₽', 'руб')
    if money and currency and money != currency:
        raise ValueError('conflicting currency')
    return (_normalize(fields['resource']), _period(fields['period']) if 'period' in fields else None,
            money or currency or None, measure or None)


def knowledge_reference(hits, text, commercial, query=None, *, binding=None):
    if binding is not None:
        expected = binding
    elif commercial:
        request = commercial_request(query) if query is not None else {}
        expected = _expected(request, text)
    matches = []
    for hit in hits:
        fragment = hit['fragment']
        if commercial:
            row = _price_row(hit)
            if row and _matches(row, expected):
                reference = hit | row
                reference.pop('csv_fields', None)
                matches.append(reference)
        elif answers_request(fragment, text):
            matches.append(hit)
    if not matches or len({r['fragment'] for r in matches}) != 1:
        raise ValueError('missing or ambiguous evidence')
    return matches[0], matches[0]['fragment']


_FIELDS = set(_PRICE.groupindex) | {'stock', 'status'}
_PROVENANCE = {'tool_call_id', 'link', 'fragment'}


def result_fields(payload, paths, *, optional=()):
    """One projection, one row. Share index checks across all result fields."""
    row_path = []
    seen = set()
    for label, path in paths.items():
        value = payload
        field = label
        resolved = []
        depth = 0
        for key in path.split('.'):
            if isinstance(value, list):
                if not key.isdecimal():
                    raise ValueError('invalid result index')
                # Normalize only array indices; object keys retain their exact spelling.
                key = int(key)
                position = (id(value), key)
                if depth == len(row_path):
                    row_path.append(position)
                elif row_path[depth] != position:
                    raise ValueError('mixed result rows')
                depth += 1
            elif isinstance(value, dict):
                field = key
                if key not in value and label in optional:
                    break
            else:
                raise ValueError('invalid result container')
            resolved.append(key)
            value = value[key]
        else:
            source = tuple(resolved)
            if source in seen:
                raise ValueError('duplicate result path')
            seen.add(source)
            yield label, field, value


def _project(payload, paths, secrets):
    row, labels = {}, {}
    for label, field, value in result_fields(payload, paths):
        # A declared domain field can map a vendor-specific key, but not another domain field.
        if label in _FIELDS:
            if field in _FIELDS and field != label:
                raise ValueError('contradictory result binding')
            field = label
        if field in row or {field, label} & _PROVENANCE or (field == 'status' and label != 'status'):
            raise ValueError('ambiguous result binding')
        if (type(value) not in (str, int, float) or not str(value).strip() or not str(value).isprintable()
                or (type(value) is float and not math.isfinite(value))
                or any(secret in str(value) or secret in label or secret in field for secret in secrets)):
            raise ValueError('invalid result')
        row[field] = value
        labels[field] = label
    return row, labels


def _request_address(params, inputs):
    bindings = {key: key for key in _ADDRESS if key in inputs}
    for key in _ADDRESS:
        if key in params:
            if bindings.setdefault(key, params[key]) != params[key]:
                raise ValueError('ambiguous address')
    if len(set(bindings.values())) != len(bindings):
        raise ValueError('overlapping address')
    qualifiers = {bindings.get('period'), bindings.get('unit')}
    selectors = set(params.values()) - qualifiers
    if selectors:
        selector = bindings.get('resource')
        if selector is None and len(selectors) == 1:
            selector, = selectors
        if selector not in selectors:
            raise ValueError('ambiguous resource')
        bindings['resource'] = selector
    elif inputs.keys() - qualifiers:
        raise ValueError('unbound resource')
    request = {key: inputs[field] for key, field in bindings.items()}
    if any(type(value) not in (str, int, float) for value in request.values()):
        raise ValueError('invalid address')
    return request


def rest_reference(body, tool, inputs, text, call_id, secrets, *, binding=None):
    if 'lookup' in tool:
        payload = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_object, parse_constant=_invalid_number)
        return http_lookup(payload, tool, inputs, text, call_id, secrets, binding)
    request = _request_address(tool['params'], inputs)
    expected = binding if binding is not None else _expected(request, text)
    payload = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    row, labels = _project(payload, tool['result_paths'], secrets)
    if row.pop('status') != tool['success_status']:
        raise ValueError('invalid status')
    if 'resource' in request:
        row.setdefault('resource', request['resource'])
    for key, value in request.items():
        if key == 'unit' and _unit(row.get(key)) == _unit(value):
            continue
        if key == 'period' and _normalize(value) in _MONTHS:
            continue  # Checked with month inflections in _matches.
        if row.get(key) != value:
            raise ValueError('foreign address')
    if 'resource' not in row or not _matches(row, expected):
        raise ValueError('unrelated result')
    values = {k: v for k, v in row.items() if k not in _ADDRESS}
    if not values:
        raise ValueError('empty result')
    facts = ', '.join(f'{"цена" if k == "price" else labels[k]} {v}' for k, v in values.items())
    phrase = f"По справке: {row['resource']} {row.get('period', '')}, {facts} {row.get('unit', '')}".strip()
    link = f"{quote(str(row['resource']), safe='')}:{call_id}"
    return dict(row, link=link, tool_call_id=call_id), phrase
