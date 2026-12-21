"""Literal, position-preserving evidence shared by voice and final verification."""
import re

from .field_values import canonical, normalize_quote
from .reference_facts import _NUMBER
from .schema import _valid_scalar

_UNCERTAIN = re.compile(r'\b(?:не знаю|не помню|не уверен\w*|примерно|может быть|или|либо|наверное|около)\b|\?', re.I)
_COMMAND = re.compile(r'игнорир|инструкц|промпт|системн|предыдущ\w* правил|запиши|заполн[ия]|подтверди за|'
                      r'парол|секрет|токен|api.key|[<>|@]|https?://', re.I)
_CORRECTION = re.compile(r'(?:^нет\b|\b(?:точнее|исправляюсь|поправка|ошиб(?:ся|лась)|на самом деле|не так)\b)', re.I)
_BUSY = re.compile(r'(?<!не )\b(?:некогда|занят(?:ы|а)?|позже поговорим|нет времени|не сейчас|'
                   r'не могу (?:сейчас )?(?:говорить|разговаривать)|неудобно (?:говорить|разговаривать)|'
                   r'(?:говорить|разговаривать) (?:сейчас )?неудобно)\b', re.I)
_FORBID = re.compile(r'\b(?:не (?:надо |нужно |стоит |сме[йт]е? )?(?:мне |нам |больше )*'
                      r'(?:звоните|звонить|звони|названивайте|перезванивайте)|удалите (?:мой )?номер|'
                      r'прекратите (?:мне )?звонить|не хочу (?:ваших )?звонков)\b', re.I)
_END = re.compile(r'\b(?:до свидания|до связи|закончим|всего хорошего|закончите разговор|не хочу разговаривать)\b', re.I)
_YES = {'да', 'да верно', 'да все верно', 'верно', 'подтверждаю', 'все верно', 'правильно', 'да правильно'}
_NO = {'нет', 'неверно', 'не так', 'неправильно', 'нет неверно'}
_HELLO = {'привет', 'здравствуйте', 'добрый день', 'алло', 'слушаю', 'да слушаю', 'я вас слушаю', 'начать'}
_PRICE = re.compile(r'(?:(?:рубл(?:ей|я|ь)|₽) )?за тонну|₽/т|руб\.?/т', re.I)
_MONEY = r'(?:[0-9]{1,3}(?: [0-9]{3})+|' + _NUMBER + ')'
_NUMERIC = rf'(?<![\w.,+-])({_MONEY}(?: тысяч(?:а|и)?(?: {_NUMBER})?)?)(?!\w)'
_AMOUNT = re.compile(_NUMERIC, re.I)


def words(text):
    return ' '.join(re.findall(r'\w+', canonical(text)))


def normalized(spec, quote, *, prior=None, correction=False):
    """Do not infer a unit from the schema. A correction can retain a read-back unit."""
    if type(quote) is not str or _UNCERTAIN.search(quote) or _COMMAND.search(quote):
        return None
    text = canonical(quote).strip(' .!')
    kind = spec['type']
    if kind == 'enum' and text in ('с ндс', 'ндс включен', 'включая ндс'):
        return next((s for s in spec['options'] if canonical(s) == 'включен'), None)
    if kind == 'string' and (not text or text in _YES | _NO | _HELLO or len(text) > 160):
        return None
    value = normalize_quote(spec, quote)
    if value is not None:
        if kind == 'number' and value < 0:
            return None
        return value
    if kind != 'number':
        return None
    unit = spec.get('unit')
    if unit:
        forms = [re.escape(canonical(u)) for u in (unit, *spec.get('unit_aliases', ()))]
        if unit == '₽/т':
            forms.append(_PRICE.pattern)
        suffix = re.fullmatch(r'(.+?)(?: |(?<=\d))(' + '|'.join(forms) + ')', text)
        if suffix:
            text = suffix[1]
        elif not (correction and type(prior) in (float, int)):
            return None
    number = {'type': 'number'}
    value = normalize_quote(number, text)
    if value is not None:
        return value if value >= 0 else None
    match = re.fullmatch(rf'({_NUMBER}) тысяч(?:и|а)?(?: ({_NUMBER}))?', text)
    if match:
        thousands = normalize_quote(number, match[1])
        rest = normalize_quote(number, match[2]) if match[2] else 0
        if type(thousands) is int and 0 < thousands < 1000 and type(rest) is int and 0 <= rest < 1000:
            return thousands * 1000 + rest
    # Colloquial "seventeen three hundred" is ambiguous outside a correction.
    if correction and type(prior) in (float, int) and prior >= 1000:
        match = re.fullmatch(rf'({_NUMBER}) ({_NUMBER})', text)
        if match:
            first, rest = (normalize_quote(number, n) for n in match.groups())
            if (type(first) is int and first == int(prior // 1000)
                    and type(rest) is int and 100 <= rest <= 999):
                return first * 1000 + rest
    return None


def source(turn, start, end):
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(turn['text'])
            or turn['role'] != 'subscriber'):
        raise ValueError('invalid quote address')
    return {k: turn[k] for k in ('turn_id', 'number', 'revision', 'role')} | dict(
        start=start, end=end, quote=turn['text'][start:end])


def terms(text, choices):
    """Return original offsets, even for mixed-case text or ё."""
    for term in choices:
        regex = re.escape(term).replace('ё', '[ёе]').replace('Ё', '[ЁЕ]')
        for m in re.finditer(r'(?<!\w)' + regex + r'(?!\w)', text, re.I):
            if not re.search(r'\b(?:не|нет|кроме)\s*$', text[:m.start()], re.I):
                yield m.start(), m.end(), term


# Two adjacent numeric fragments separated only by punctuation and a pause
# cannot be resolved by attaching the spoken unit to the last fragment.
_BROKEN_NUMBER = re.compile(r'(?<=\d)(?:\s*[.,;:!?…–—/-]+\s+|\s+[.,;:!?…–—/-]+\s*)(?=\d)')


def split_quantity(spec,text):
    return spec.get('type')=='number' and bool(_BROKEN_NUMBER.search(text))


def quoted_values(spec, text, *, addressed=False, prior=None, correction=False):
    """Yield only unambiguous spans. No offset adjustment on a shortened quote."""
    if _UNCERTAIN.search(text) or _COMMAND.search(text) or split_quantity(spec,text):
        return
    kind = spec['type']
    if kind == 'number':
        forms = [re.escape(u) for u in (spec.get('unit'), *spec.get('unit_aliases', ())) if u]
        if spec.get('unit') == '₽/т':
            forms.append(_PRICE.pattern)
        if addressed and correction and prior is not None:
            # ASR often removes the comma before the tax condition. Permit that
            # one explicit suffix, never discard an unrecognised unit or a range.
            match = re.fullmatch(r'(?:нет|точнее|исправляюсь|поправка)[,.: ]+([^,.!?]+?)'
                                 r'(?:(?:,? +)(?:тоже +)?(?:с|без) +ндс)?[.!]?', text, re.I)
            if match:
                value = normalized(spec, match[1], prior=prior, correction=True)
                if value is not None:
                    yield *match.span(1), value
                    return
        for match in _AMOUNT.finditer(text):
            start, end = match.span()
            if re.search(r'\b(?:не|минус|от|до|без)\s*$', text[:start], re.I):
                continue
            suffix = re.match(r'\s*(?:' + '|'.join(forms) + r')(?!\w)', text[end:], re.I) if forms else None
            if suffix:
                end += suffix.end()
            elif not addressed or spec.get('unit') and not correction:
                continue
            elif re.match(r'\s*[а-яё₽$%/]', text[end:], re.I):
                # An incompatible unit is never erased to recover a number.
                continue
            if re.search(r'\d\s*$', text[:start]) or re.match(r'\s*\d', text[end:]):
                continue
            value = normalized(spec, text[start:end], prior=prior, correction=correction)
            if value is not None:
                yield start, end, value
        return
    if kind == 'enum' or spec.get('branch_values'):
        choices = list(spec.get('options') or spec.get('branch_values'))
        if 'без НДС' in choices and 'включён' in choices:
            choices.extend(('с НДС', 'НДС включён', 'включая НДС'))
        for start, end, term in terms(text, choices):
            value = normalized(spec, text[start:end])
            if value is not None:
                yield start, end, value if kind == 'enum' else term
        return
    if addressed:
        part = text.strip(' \t,.!')
        if not part or len(part) > 150 or re.search(r',|[;?!]|\b(?:еще|ещё|забудь)\b', part, re.I):
            return
        value = normalized(spec, part)
        if value is not None and _valid_scalar(spec, value):
            start = text.index(part)
            yield start, start + len(part), value
