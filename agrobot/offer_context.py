"""Выбор темы для уточнения одной предложенной партии. Без моделей, хранилища и операций."""

import re


_CROPS = {
    'wheat': 'пшеница пшеницу пшеницы пшенице пшеницей',
    'barley': 'ячмень ячменя ячменю ячменём ячмене',
    'corn': 'кукуруза кукурузу кукурузы кукурузе кукурузой',
    'sunflower': 'подсолнечник подсолнечника подсолнечнику подсолнечнике',
    'soy': 'соя сою сои сое соей',
    'oats': 'овёс овес овса овсу овсе',
    'rye': 'рожь ржи рожью',
    'peas': 'горох гороха гороху горохе',
    'rapeseed': 'рапс рапса рапсу рапсе',
}
_STOP = re.compile(r'\b(?:отменяю|отмените|не\s+(?:звоните|проверяйте|запрашивайте|надо|нужно)'
                   r'|прекратите|стоп|отказываюсь|отзываю)\b', re.I)

_SELLING = re.compile(r'\b(?:предлага(?:ю|ем)|прода(?:ю|ём|ем)|на продажу|готов[ыа]? продать)\b', re.I)
_REVISION = re.compile(r'\b(?:поправк[ауи]|исправляю|уточняю|точнее|на самом деле|вместо)\b', re.I)
_PRICE_OR_QUESTION = re.compile(r'\?|\b(?:сколько|поч[её]м|стои(?:т|мость|ли)|цен[ауые]|прайс|расценк\w*)\b', re.I)
_AMOUNT = re.compile(
    r'\b(?:\d+(?:[,.]\d+)?|одна|одну|один|дв[ае]|три|четыре|пять|шесть|семь|восемь|девять|'
    r'десять|[а-яё]+надцать|[а-яё]+дцать|сорок|[а-яё]+десят|девяносто|сто|[а-яё]+сот|тысяч[аи]?)'
    r'\s*(?:т|тонн[аыу]?|кг|килограмм(?:а|ов)?|центнер[аы]?|центнеров)\b', re.I)
_LOT_TOPICS = {
    'quality': ('качество или сорт зерна', re.compile(r'\b(?:качеств|сорт|класс|влажност|клейковин|протеин|бел(?:ок|к)|характеристик)\w*', re.I)),
    'shipment': ('способ отгрузки партии', re.compile(r'\b(?:отгру|самовывоз|вывоз|достав|перевоз|транспорт|логистик|погруз|поставк)\w*', re.I)),
    'terms': ('дополнительные условия поставщика', re.compile(r'\b(?:услови|пожелани|требовани|детал|особенност|дополн)\w*', re.I)),
}
_CROP_FORMS = {word: crop for crop, words in _CROPS.items() for word in words.split()}


def _offer_focus(text, history):
    """Только выбор темы уточнения. Значения и связь с позицией здесь не подтверждаются."""
    # Учитываем только буквальное предложение продавца и непрерывную цепочку поправок.
    # Число без ясного предмета, запрос справки и несколько партий не склеиваем.
    said, asked, crops = [], [], set()
    turns = [(row['user'], row['assistant']) for row in history[-3:]] + [(text, '')]
    for phrase, question in reversed(turns):
        if (_STOP.search(phrase) or _PRICE_OR_QUESTION.search(phrase) or
                re.search(r'\b(?:или|либо|кроме|отмен\w*|не прода\w*|не предлага\w*)\b', phrase, re.I)):
            return None
        mentions = [_CROP_FORMS[w] for w in re.findall(r'[\w-]+', phrase.casefold()) if w in _CROP_FORMS]
        amounts = _AMOUNT.findall(phrase)
        if len(mentions) > 1 or len(amounts) > 1:
            return None
        crops.update(mentions)
        said.append(phrase)
        asked.append(question)
        if _SELLING.search(phrase):
            if not mentions or len(crops) != 1 or not any(_AMOUNT.search(v) for v in said):
                return None
            break
        if not _REVISION.search(phrase) or not amounts:
            return None
    else:
        return None
    # Вопрос менеджера не доказывает факт. Его учитываем лишь для защиты от повторов.
    for key, (_, pattern) in _LOT_TOPICS.items():
        if not any(pattern.search(v) for v in said + asked):
            return key
    return 'terms'


def _offer_question_valid(question, focus, history):
    if not _LOT_TOPICS[focus][1].search(question):
        return False
    if re.search(r'\b(?:объ[её]м\w*|количеств\w*|тонн\w*|сколько|вес|массу|неизвестн\w*|назван\w*|называ\w*)\b',
                 question, re.I):
        return False
    normalized = ' '.join(question.casefold().split())
    return all(normalized != ' '.join(turn['assistant'].casefold().split()) for turn in history[-3:])
