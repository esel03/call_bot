"""Нормализация международных номеров без подстановки страны."""

import re

import phonenumbers

_SEPARATORS = str.maketrans('', '', ' ()-')


def normalize_phone(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError('Ожидается строка с номером телефона')
    phone = raw.translate(_SEPARATORS)
    if not re.fullmatch(r'\+[1-9][0-9]{1,14}', phone):
        raise ValueError('Ожидается международный номер в формате E.164')
    try:
        number = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException as exc:
        raise ValueError('Неизвестный код страны или неполный номер') from exc
    reason = phonenumbers.is_possible_number_with_reason(number)
    if reason != phonenumbers.ValidationResult.IS_POSSIBLE:
        raise ValueError('Недопустимая длина международного номера')
    if phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164) != phone:
        raise ValueError('Номер нельзя привести к E.164 без изменения цифр')
    return phone
