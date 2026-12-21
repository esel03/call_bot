"""Стартовые блоки «Агро-закупок». Профиль, права и версия задаются при публикации."""

from copy import deepcopy
import re

from .agro_funnel_template import build_agro_funnel
from .lot_fields import agro_schema


# Локальные пары для выбора в профиле. У кампании ровно одна линия и один DID.
LOCAL_LINES = (('local-1', '+12025550101'), ('local-2', '+12025550102'))


def _schema() -> dict:
    offers, = agro_schema()['fields']
    offers['label'] = 'Партии по культурам'
    labels = dict(product='культуру', volume='объём партии', price='цену за единицу',
                  vat='условия НДС', quality='качество и сорт', shipment='условия отгрузки')
    for field in offers['fields']:
        field['label'] = labels[field['key']]
        field['question'] = f"Уточните, пожалуйста, {field['label']}?"
        if field['key'] == 'product':
            field['branch_values'] = ['пшеница', 'ячмень', 'кукуруза', 'рожь', 'овёс', 'соя', 'подсолнечник',
                                      'зерно', 'масло', 'сахар', 'картофель', 'горох', 'гречиха', 'рапс', 'мука']
        elif field['key'] == 'volume':
            field['unit'] = 'т'
            field['unit_aliases'] = ['тонна', 'тонны', 'тонн', 'тонну']
        elif field['key'] == 'price':
            field['unit'] = '₽/т'
            field['unit_aliases'] = ['рублей за тонну', 'рубля за тонну', 'рубль за тонну', 'руб/т']
    return {'fields': [
        dict(key='enterprise', label='Предприятие', type='string', required_before_call=True),
        dict(key='contact', label='Контактное лицо', type='string'),
        dict(key='phone', label='Телефон', type='string'),
        dict(key='timezone', label='Часовой пояс контакта', type='string'),
        dict(key='stock', label='наличие продукции для продажи', type='enum', question='Что есть в продаже сейчас?',
             options=['есть', 'нет', 'позже'], ask_in_call=True, required_for_completion=True),
        dict(key='busy_reported', label='ЛПР сообщил о занятости', type='boolean'),
        dict(key='harvest_date', label='Срок уборки (не перезвон)', type='string'),
        dict(key='contact_at', label='Согласованное время следующего контакта', type='datetime'),
        offers,
    ]}


def _dialogue() -> dict:
    return dict(
        role='Агро-закупки: менеджер по закупкам сельхозпродукции',
        subject='Зерно',
        goal='Уточнить условия закупки',
        script=('Представьтесь. Уточните предприятие и кто отвечает за продажи. '
                'Вы производите или продаёте сельхозпродукцию? Что есть в продаже сейчас? '
                'Если ничего нет, планируете ли продавать позже?'),
        branches={
            'Б1': 'Нецелевой. Только если не производят и не продают: отказ non_target в этой кампании.',
            'Б2': 'Целевой без товара. Продукции нет и срок продажи не назван: завершить без партий.',
            'Б3': ('Будет продавать позже. Запишите срок уборки отдельно. Когда именно перезвонить? '
                   'Уточните год, день, время и зону. Повторите их и получите согласие.'),
            'Б4': ('Перезвонить вечером. Занятость не означает просьбу о звонке. Предложите допустимый '
                   'час. После каждой поправки повторите дату, время и зону, дождитесь согласия. '
                   'Без него — срочно менеджеру. Если товар подтверждён, сохраните Б5.'),
            'Б5': ('Есть товар — узнаём цены. На каждую партию отдельная строка. Уточните культуру, '
                   'объём, цену, валюту, единицы, НДС, качество и отгрузку. Назовите партию, '
                   'повторите цифры с единицами и НДС, подтвердите. При поправке сверьте заново. '
                   'Неясное оставьте неизвестным. После двух неудачных уточнений поля — менеджеру.'),
        },
        objections={
            'Не звоните': 'Остановить разговор. Запрет do_not_call у владельца, даже после согласия.',
            'Не сейчас': 'Уточнить намерение, не продолжать продажу и не назначать звонок без согласия.',
            'В августе': 'В каком году, в какой день, во сколько и по какому часовому поясу перезвонить?',
            'Какая у вас цена?': 'Сверить культуру и период с прайсом кампании. Без источника не называть цену.',
        },
        knowledge_base=('Культуры и цены — только из опубликованного справочника кампании. '
                        'Справочная цена не заменяет предложение хозяйства. '
                        'Самовывоз и доставка — разные условия отгрузки.'),
        collection_routes=[
            dict(when=dict(field='stock', op='eq', value='нет'), skip_tables=['offers']),
            dict(when=dict(field='stock', op='eq', value='позже'), skip_tables=['offers'], request_callback=True),
        ],
        source_id='prices',
        mode='LOCAL_ONLY',
        individual_required=False,
    )


def upgrade_agro_blocks(blocks):
    """Explicit draft migration. Never mutate a stored snapshot or change field keys."""
    from .funnel import validate_funnel
    upgraded = deepcopy(blocks)
    roots = {f['key']: f for f in upgraded['schema']['fields']}
    columns = {f['key']: f for f in roots.get('offers', {}).get('fields', [])}
    if any(columns.get(k, {}).get('type') != t for k, t in (
            ('product', 'string'), ('volume', 'number'), ('price', 'number'), ('vat', 'enum'))):
        raise ValueError('Не найдена исходная таблица агрокампании')

    def extend(actual, defaults):
        if actual is None or actual['type'] != defaults['type']:
            return
        for key in ('question', 'branch_values', 'confirmation', 'unit_aliases'):
            if key not in defaults or key in actual:
                continue
            if key == 'unit_aliases' and actual.get('unit') != defaults.get('unit'):
                continue
            if key == 'question' and actual.get('label', defaults['label']) != defaults['label']:
                continue
            actual[key] = defaults[key]

    for spec in _schema()['fields']:
        if spec['key'] == 'offers':
            for child in spec['fields']:
                extend(columns.get(child['key']), child)
        else:
            extend(roots.get(spec['key']), spec)
    validate_funnel(upgraded['schema'], upgraded['funnel'])
    return upgraded


# Изолированный адаптер вопросов и разрешённых синтетических примеров до миграции.
# Эти данные не используются для выбора отрасли и не расширяют data_policy.
_LEGACY_OPEN = {
    'vat': re.compile(r'(?:уточните )?ндс|с ндс или без'),
    'amount': re.compile(r'(?:какой объ[её]м|какое количество|сколько(?: тонн| килограммов)?)'),
    'price': re.compile(r'(?:какая цена|какова цена|сколько стоит|поч[её]м)(?: за (?:тонну|килограмм|партию))?'),
}
_LEGACY_OPEN['volume'] = _LEGACY_OPEN['amount']


def legacy_readback(field, text):
    pattern = _LEGACY_OPEN.get(field)
    return pattern is not None and not pattern.fullmatch(text)


def synthetic_contract(fragment):
    """Static vocabulary of the approved external demo, never campaign-provided text."""
    text = fragment.casefold().replace('ё', 'е')
    if text.startswith('цена '):
        return dict(key='price', type='number', clarification='unit',
                    questions=('Цена за тонну или за партию?', 'Цена за тонну или партию?',
                               'Стоимость за тонну или за партию?', 'Стоимость за тонну или партию?'))
    if text.startswith('объем '):
        return dict(key='volume', type='number')
    if text.startswith(('ндс ', 'без ндс')):
        return dict(key='vat', type='enum', options=['включён', 'без НДС'])
    raise ValueError('Фрагмент вне области демонстрации')


def build_agro_blocks() -> dict:
    """Каждый вызов создаёт новый черновик без профиля и сетевых подключений."""
    line_id, did = LOCAL_LINES[0]
    return dict(
        dialogue=_dialogue(),
        schema=_schema(),
        funnel=build_agro_funnel(),
        # Только требуемый навык, без исполнимого инструмента REST/Webhook.
        actions=dict(tools=[dict(skill='prices')]),
        delivery=dict(line_id=line_id, did=did, timezone='Europe/Moscow',
                      days=[1, 2, 3, 4, 5, 6, 7], window_start='09:00', window_end='19:00',
                      evening_start='18:00', busy_policy='require_confirmation',
                      busy_minutes=15, no_answer_minutes=30, attempt_limit=3, weight=1, limit=1),
    )
