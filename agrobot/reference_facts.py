"""Conservative Russian reference forms. A search hit alone is not a speech act."""

import re
from decimal import Decimal


# Match a complete declaration, not keywords anywhere in a fragment. Keep names
# (including model designations) intact when comparing the subject of a request.
_IDENTIFIER = r'«[а-яёa-z0-9]+(?:-[а-яёa-z0-9]+)*»'
_SUBJECT = rf'(?P<subject>[а-яё]+(?: {_IDENTIFIER})?)'
_SOURCE = re.compile(r'^по (?:каталогу|справочнику|инструкции) ')
_GENERAL = re.compile(r'что (?:указано|написано|сказано) в (?:справочнике|каталоге|инструкции)')
_POSITION = r'(?:находится|находятся|расположен[аоы]?|размещ[её]н[аоы]?|стоит|стоят)'
_LOCATION = re.compile(rf'{_SUBJECT} (?P<position>{_POSITION}) (?P<place>.+)')
# Local gazetteer, in the grammatical cases used for placement. A generic
# term only licenses names of its own type, never arbitrary capitalized text.
_CITIES = {'самаре', 'нижнем новгороде', 'ростове-на-дону', 'москве', 'санкт-петербурге',
           'казани', 'краснодаре', 'саратове', 'воронеже', 'оренбурге', 'омске',
           'новосибирске', 'екатеринбурге', 'волгограде', 'тольятти', 'уфе', 'перми'}
_REGIONS = {
    'городе': _CITIES,
    'области': {'самарской', 'московской', 'нижегородской', 'ростовской', 'саратовской',
                'воронежской', 'оренбургской', 'омской', 'новосибирской', 'волгоградской'},
    'крае': {'краснодарском', 'ставропольском', 'алтайском', 'пермском', 'красноярском'},
    'республике': {'татарстан', 'башкортостан', 'адыгея', 'крым', 'дагестан', 'марий эл'},
}
_GEOGRAPHIC = {f'в {phrase}' for kind, names in _REGIONS.items() for name in names
               for phrase in (f'{kind} {name}', f'{name} {kind}')}
_BARE_LOCATIONS = {f'в {name}' for name in _CITIES | {'крыму', 'татарстане', 'башкортостане',
                                                     'адыгее', 'дагестане', 'поволжье', 'сибири'}}
_BANKS = {f'на {bank} {river}' for bank in ('берегу', 'берегах')
          for river in ('волги', 'дона', 'кубани', 'камы', 'оки', 'оби', 'иртыша', 'енисея')}
_SPATIAL = re.compile(
    r'на (?:складе|терминале|заводе|базе|площадке|поле|берегу|берегах)|во дворе|'
    r'в (?:офисе|цехе|поле|помещении|ряду|ряд|'
    r'(?:двух|тр[её]х|четыр[её]х|пяти|шести|семи|восьми|девяти|десяти|[1-9][0-9]*) рядах)')
# A nominal phrase lacks a predicate. Require an exact application binding too.
_NOMINAL = re.compile(r'(?P<subject>вход|выход|въезд|выезд|проезд|проход) '
                      r'(?:со двора|с улицы|с дороги|с площади|из двора|от ворот|от проходной)')
_TIME = (r'(?:(?:[01]?[0-9]|2[0-3])(?::[0-5][0-9])?(?: часов)?|'
         r'(?:двух|тр[её]х|четыр[её]х|пяти|шести|семи|восьми|девяти|десяти|'
         r'(?:один|две|три|четыр|пят|шест|сем|восем|девят)надцати|двадцати) часов|часа)')
_HOURS = re.compile(
    rf'{_SUBJECT} (работа(?:ет|ют)|открыт[аоы]?|принима(?:ет|ют) (?P<cargo>[а-яё-]+)) '
    rf'(с|до) ({_TIME})(?: до ({_TIME}))?')
_FACILITIES = {'склад', 'пункт', 'терминал', 'элеватор', 'центр', 'офис', 'завод', 'база'}
_LOCATABLE = _FACILITIES | {
    'склады', 'станок', 'станки', 'груз', 'грузы', 'изделие', 'изделия', 'оборудование',
    'зерно', 'сырьё', 'сырье', 'урожай', 'товар', 'товары', 'продукция', 'техника',
    'трактор', 'тракторы', 'машина', 'машины', 'контейнер', 'контейнеры', 'ангар', 'цех',
    'вход', 'выход', 'въезд', 'выезд', 'ворота', 'площадка', 'поле', 'ферма',
}
_MEASURABLE = {'груза', 'изделия', 'оборудования', 'станка', 'товара', 'зерна', 'сырья',
               'урожая', 'продукции', 'техники', 'трактора', 'машины', 'контейнера',
               'упаковки', 'мешка', 'ящика', 'поддона', 'детали', 'прицепа'}
_PHYSICAL_CARGO = {'груз', 'грузы', 'товар', 'товары', 'сырьё', 'сырье', 'продукцию',
                   'зерно', 'урожай', 'зерновые', 'масличные', 'технику', 'оборудование'}
_LENGTH = r'(?:милли|санти)?метр(?:а|ов)?|мм|см|м'
_UNITS = {
    'масса': r'(?:килограмм|грамм)(?:а|ов)?|кг|г',
    'длина': _LENGTH, 'ширина': _LENGTH, 'высота': _LENGTH,
}
_ONES = r'(?:один|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять)'
_TENS = r'(?:двадцать|тридцать|сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто)'
_TEENS = r'(?:десять|(?:один|две|три|четыр|пят|шест|сем|восем|девят)надцать)'
_HUNDREDS = r'(?:сто|двести|триста|четыреста|пятьсот|шестьсот|семьсот|восемьсот|девятьсот)'
_SMALL = rf'(?:{_ONES}|{_TEENS}|{_TENS}(?: {_ONES})?)'
_NUMBER = rf'(?:[0-9]+(?:[.,][0-9]+)?|ноль|{_SMALL}|{_HUNDREDS}(?: {_SMALL})?)'
_MEASURE = re.compile(rf'([а-яё]+) {_SUBJECT} составляет ({_NUMBER}) ([а-яё]+)')

_VALUES = {word: n for n, word in enumerate((
    'ноль один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать '
    'тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать').split())}
_VALUES.update(одна=1, две=2)
_VALUES.update({word: n * 10 for n, word in enumerate('двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто'.split(), 2)})
_VALUES.update({word: n * 100 for n, word in enumerate('сто двести триста четыреста пятьсот шестьсот семьсот восемьсот девятьсот'.split(), 1)})
_CLOCK_WORDS = ('часа двух трех четырех пяти шести семи восьми девяти десяти одиннадцати '
                'двенадцати тринадцати четырнадцати пятнадцати шестнадцати семнадцати '
                'восемнадцати девятнадцати двадцати').split()


def _minutes(value):
    hour, _, minute = value.removesuffix(' часов').partition(':')
    number = int(hour) if hour.isdigit() else _CLOCK_WORDS.index(hour.replace('ё', 'е')) + 1
    return number * 60 + int(minute or 0)


def claims(fragment):
    """Comparable properties of a declaration; opening and closing are independent."""
    statement = _SOURCE.sub('', _normalize(fragment).removesuffix('.'))
    if match := _LOCATION.fullmatch(statement):
        place = match['place'].removeprefix('в ').removeprefix('городе ').removesuffix(' городе')
        return {(match['subject'], 'place'): place}
    if match := _HOURS.fullmatch(statement):
        subject, _, cargo, boundary, time, end = match.groups()
        result = {(subject, cargo, boundary): _minutes(time)}
        if end:
            result[subject, cargo, 'до'] = _minutes(end)
        return result
    if match := _MEASURE.fullmatch(statement):
        attribute, subject, value, unit = match.groups()
        amount = (Decimal(value.replace(',', '.')) if value[0].isdigit()
                  else sum(_VALUES[word] for word in value.split()))
        scale = 1000 if unit.startswith(('кг', 'килограмм', 'метр')) or unit == 'м' else 1
        if unit.startswith(('санти', 'см')):
            scale = 10
        return {(subject, attribute): amount * scale}
    return {}


def _normalize(text):
    return ' '.join(text.casefold().split())


def _is_location(match):
    if match['subject'].split()[0] not in _LOCATABLE:
        return False
    place = match['place']
    if _SPATIAL.fullmatch(place) or place in _GEOGRAPHIC or place in _BANKS:
        return True
    # «Стоит» can express cost. A bare name cannot disambiguate it.
    return match['position'] not in ('стоит', 'стоят') and place in _BARE_LOCATIONS


def _matches_hours(match, query):
    subject, action, _, boundary, _, end = match.groups()
    request = re.fullmatch(r'(когда|до скольких|со скольких) (.+)', query)
    if not request:
        return False
    when, remaining = request.groups()
    if when == 'до скольких' and not (boundary == 'до' or end):
        return False
    if when == 'со скольких' and boundary != 'с':
        return False
    return any(remaining in (f'{subject} {verb}', f'{verb} {subject}')
               for verb in (action, 'работает', 'работают'))


def answers_request(fragment, final_text, *, bound=False):
    """Unknown purpose, compound statements and unbound requests fail closed."""
    statement = _SOURCE.sub('', _normalize(fragment).removesuffix('.'))
    clauses = [part.strip() for part in re.split(r'[.!?;]+', _normalize(final_text)) if part.strip()]
    # Only a leading objection is context. Every request constrains the same fact.
    if clauses and re.fullmatch(r'(?:мне|нам) (?:неудобно|не подходит|некогда)'
                                r'(?: утром| дн[её]м| вечером| сейчас)?', clauses[0]):
        clauses.pop(0)
    if not clauses:
        return False
    queries = [q for q in clauses if not _GENERAL.fullmatch(q)]
    match = (_LOCATION.fullmatch(statement) or _HOURS.fullmatch(statement)
             or _MEASURE.fullmatch(statement) or (bound and _NOMINAL.fullmatch(statement)))
    if not match:
        return False
    subject = match['subject']
    if match.re is _HOURS:
        _, _, cargo, boundary, _, end = match.groups()
        if subject.split()[0] not in _FACILITIES:
            return False
        if boundary == 'до' and end:
            return False
        # Receiving physical cargo is distinct from accepting an offer.
        if cargo and cargo not in _PHYSICAL_CARGO:
            return False
        return all(_matches_hours(match, query) for query in queries)
    if match.re is _MEASURE:
        attribute, _, _, unit = match.groups()
        noun, _, identifier = subject.partition(' ')
        if noun not in _MEASURABLE and not (noun == 'модели' and identifier):
            return False
        return (attribute in _UNITS and bool(re.fullmatch(_UNITS[attribute], unit))
                and all(q in (f'какова {attribute} {subject}', f'какая {attribute} {subject}')
                        for q in queries))
    if match.re is _NOMINAL:
        if not queries or not all(q.startswith('где ') for q in queries):
            return False
    elif not _is_location(match):
        return False
    noun = re.escape(subject)
    return all(re.fullmatch(
        rf'(?:где|как) (?:{_POSITION} {noun}|{noun} {_POSITION})|где {noun}', q) for q in queries)
