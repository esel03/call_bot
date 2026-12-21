"""Read the pre-41 measurement protocol without imposing it on newly configured fields."""
import re
from decimal import Decimal
from .readback import correction_body

OFFER_FIELDS = dict(product='string', volume='number', price='number', vat='enum',
                    quality='string', shipment='string')
SPOKEN = ('price', 'volume', 'amount', 'vat')


def legacy_measurement(schema, table, key, spec):
    if schema is None:
        return key in SPOKEN
    if key not in SPOKEN or table not in ('offers', 'delivery_rates'):
        return False
    if set(spec) & {'unit_aliases', 'readback', 'branch_values', 'question'}:
        return False
    if spec.get('confirmation') == 'none':
        return False
    # Match the actual pre-migration structure, not the campaign title.
    offers = next((f for f in schema['fields'] if f['key'] == 'offers'), {})
    columns = {f['key']: f['type'] for f in offers.get('fields', ())}
    return (columns.get('price') == columns.get('volume') == 'number'
            and columns.get('vat') == 'enum' and spec['type'] == ('enum' if key == 'vat' else 'number'))


def _text(value):
    return type(value) is str and bool(value.strip())


def _unit_key(value):
    return ' '.join(value.casefold().replace('ё', 'е').split())


def _measure(field, value, unit):
    if field == 'vat':
        if value not in ('включён', 'без НДС'):
            raise ValueError('Invalid VAT')
        return r'(?:ндс )?включен|с ндс' if value == 'включён' else 'без ндс'
    if (type(value) not in (int, float) or value < 0 or not _text(unit)):
        raise ValueError('Missing quantity or unit')
    units = {'т': r'(?:т|тонн(?:а|ы|у)?)', 'кг': r'(?:кг|килограмм(?:а|ов)?)'}
    base = _unit_key(unit)
    currency = ''
    if field == 'price':
        money, _, base = base.partition('/')
        currencies = {'₽': r'(?:₽|руб\.?|рубль|рубля|рублей)', 'rub': 'rub',
                      'usd': 'usd', 'eur': 'eur', '$': r'\$', '€': '€'}
        if money not in currencies:
            raise ValueError('Missing currency')
        currency = currencies[money] + r'(?: */ *| за )'
    if base not in units:
        raise ValueError('Invalid base unit')
    return rf'(?P<number>[0-9]+(?: [0-9]{{3}})*(?:[.,][0-9]+)?) *{currency}{units[base]}'


def verify_legacy_readback(event, question, index, queue, state):
    text = queue.history[index].text
    statement = event['source']
    field = question.field
    measure = _measure(field, event['value'], event['unit'])
    label = {'price': 'цена', 'volume': 'объем|доступно', 'amount': 'количество|доступно',
             'vat': 'ндс'}[field]
    address = f'(?-i:{re.escape(question.item_id or "")})'
    prefix = rf'(?:(?:по партии|партия) )?{address}(?:[:,] *| )' if question.item_id else ''
    body = rf'(?:(?:{label})[: ]+)?(?:{measure})'
    # Match the entire assertion: neither a substring of a different number,
    # nor a second value, negation, or question about another field is evidence.
    readback = rf'{prefix}{body}(?:, (?:верно|правильно))?\?'
    claim = rf'(?:{prefix})?(?:нет, )?{body}(?: по {address})?[.!]?'
    checks = ((readback, text), (claim, statement['quote']))
    if question.question_id in queue.correction_texts:
        prior = next((a for a in reversed(queue.history[:index]) if not a.is_recap
                      and a.status in ('aborted', 'delivery_unknown')
                      and queue.questions[a.question_id].address == question.address), None)
        if prior and prior.text:
            corrected = correction_body(field, question.item_id, prior.text, text, statement['quote'],
                                        card=state['card'], table=question.table_id)
            if not corrected:
                raise ValueError('Unverified replacement')
            checks = ((body, corrected),)
    for pattern, phrase in checks:
        normalized = ' '.join(phrase.replace('ё', 'е').replace('Ё', 'Е').split())
        match = re.fullmatch(pattern, normalized, re.IGNORECASE)
        if not match:
            raise ValueError('Unverified value or address')
        if field != 'vat':
            number = match['number'].replace(' ', '').replace(',', '.')
            if Decimal(number) != Decimal(str(event['value'])):
                raise ValueError('Different quantity')
