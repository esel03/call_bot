"""Декларации для actions.tools. Не выдают навыков и не изменяют allowed_url.

В шаблоне «Прокат» оставьте items.model, items.days и items.pickup на своих
местах. Добавьте на верхнем уровне схемы необязательные служебные входы
model:string, для записи ещё days:number и reservation_key:string. Не ставьте
им ask_in_call. Инструменты в этом снимке принимают только плоские ключи.

Чтение: ReadSession.read(..., address=адрес_позиции, tool_id='stock_read',
inputs={'model': позиция['model']}). В ReadRoute слот называется resource,
inputs={'model':'resource'}. Для предложения адресуйте поле model этой же
позиции. В OperationDialogue.offer передайте tool_id='stock_reserve',
inputs={'model': имя, 'days': срок}, terms={'model': имя, 'days': срок}. Только после
озвучивания и отдельного согласия — writer.send(actor, key). При 409 проверка
и варианты идут через WriteSession.reconcile; новая модель требует нового
предложения с parent_key. Никогда не ставьте available по одному HTTP 200.
"""

import re
from collections import Counter

from .stock import RETRY_SECONDS
from .tools import validate_tools


def stock_tools(port, catalog_id, *, writes=False, retry=False):
    if (type(port) is not int or not 1 <= port <= 65535 or type(catalog_id) is not str
            or not re.fullmatch('[a-f0-9]{32}', catalog_id) or type(writes) is not bool
            or type(retry) is not bool or (retry and not writes)):
        raise ValueError('stock endpoint or policy')
    base = f'http://127.0.0.1:{port}/v1/{catalog_id}/'

    def declaration(name, route, secret, inputs, paths, success, *, write=False):
        skill = {'stock_read': 'availability', 'stock_write': 'stock_reserve', 'stock_verify': 'stock_verify'}
        return dict(id=name, skill=skill[secret], kind='webhook' if write else 'rest',
                    mode='write' if write else 'read', method='GET' if route == 'availability' else 'POST',
                    url=base + route, secret_ref=secret, inputs=inputs, params={k: k for k in inputs},
                    result_paths=paths, success_status=success, consent_required=write,
                    retry_policy='same_key' if write and retry else 'none',
                    idempotency_header='Idempotency-Key' if write else None,
                    conflict_policy='reconfirm' if write else 'stop')

    tools = [declaration('stock_read', 'availability', 'stock_read', ['model'],
                         {'status': 'status', 'resource': 'resource', 'остаток': 'stock'}, 'ok')]
    if writes:
        proof = {k: k for k in ('status', 'external_id', 'request_id', 'resource', 'input_fingerprint',
                                'idempotency_key')}
        write = declaration('stock_reserve', 'reserve', 'stock_write', ['model', 'days'], proof,
                            'confirmed', write=True)
        policy = dict(status_tool_id='stock_status', key_input='reservation_key',
                      excluded_status='excluded', options_tool_id='stock_options')
        if retry:
            policy['deduplication_seconds'] = RETRY_SECONDS
        write['verification'] = policy
        tools += [write, declaration('stock_status', 'status', 'stock_verify',
                                     ['model', 'days', 'reservation_key'], proof.copy(), 'confirmed'),
                  declaration('stock_options', 'options', 'stock_verify', ['model', 'days', 'reservation_key'],
                              dict(status='status', options='options'), 'ok')]
    validate_tools(tools)
    return tools


async def check_availability(session, final, *, topic_id, campaign_id, contact_id, items):
    """ReadSession живой беседы; позиции из текущего финала, не из порядка выдачи.

    Возвращает справки, не меняет карточку. Перенос available допустим только
    при том же снимке, ходе и версии карточки. None означает не подтверждено.
    """
    if type(items) is not list or not items:
        raise ValueError('items')
    targets = {}
    for row in items:
        if (type(row) is not dict or any(type(row.get(k)) is not str or not row[k].strip()
                                        for k in ('item_id', 'model')) or row['item_id'] in targets):
            raise ValueError('item_id/model')
        targets[row['item_id']] = row['model']
    references, stock = {}, {}
    for item_id, model in targets.items():
        address = dict(campaign_id=campaign_id, contact_id=contact_id, table_key='items',
                       item_id=item_id, field='model')
        result = await session.read(final, topic_id=topic_id, address=address,
                                    tool_id='stock_read', inputs={'model': model})
        ref = result.get('reference')
        if (result.get('status') != 'ok' or not ref or ref.get('resource') != model
                or not result.get('tool_call_id') or ref.get('tool_call_id') != result['tool_call_id']
                or type(ref.get('stock')) is not int or ref['stock'] < 0
                or (model in stock and stock[model] != ref['stock'])):
            return dict(available=None, references={})
        references[item_id] = ref
        stock[model] = ref['stock']
    needed = Counter(targets.values())
    return dict(available=all(stock[k] >= n for k, n in needed.items()), references=references)
