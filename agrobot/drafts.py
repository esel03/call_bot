"""Черновики профилей и кампаний без публикации и исполнения."""

import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .funnel import validate_funnel
from .storage import connect
from .tools import validate_tools


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _ids(*values):
    if not all(map(_text, values)):
        raise ValueError('Ожидаются непустые строковые идентификаторы')
    return values


def _encode(data):
    try:
        encoded = json.dumps(data, allow_nan=False)
        if json.loads(encoded) != data:
            raise ValueError('Данные меняются при сохранении в JSON')
        return encoded
    except (TypeError, RecursionError) as exc:
        raise ValueError('Ожидаются данные JSON') from exc


def _positive(value, field):
    if type(value) is not int or value < 1:
        raise ValueError(f'{field}: ожидается положительное целое')


def _validate_profile(profile):
    if not isinstance(profile, dict) or not isinstance(profile.get('identity'), dict):
        raise ValueError('profile.identity')
    for key in ('name', 'organization', 'position'):
        if not _text(profile['identity'].get(key)):
            raise ValueError(f'identity.{key}')
    for key in ('role', 'voice', 'language', 'timezone'):
        if not _text(profile.get(key)):
            raise ValueError(f'profile.{key}')
    try:
        ZoneInfo(profile['timezone'])
    except ZoneInfoNotFoundError as exc:
        raise ValueError('profile.timezone') from exc
    if not isinstance(profile.get('knowledge_base'), str):
        raise ValueError('profile.knowledge_base')
    for key in ('skills', 'dids'):
        values = profile.get(key)
        if not isinstance(values, list) or not all(map(_text, values)):
            raise ValueError(f'profile.{key}')
    _positive(profile.get('limit'), 'profile.limit')


def _validate_blocks(blocks, profile):
    if not isinstance(blocks, dict) or set(blocks) != {'dialogue', 'schema', 'funnel', 'actions', 'delivery'}:
        raise ValueError('Ожидаются пять блоков кампании')
    for key, block in blocks.items():
        if not isinstance(block, dict) or {'identity', 'voice', 'skills', 'dids'} & block.keys():
            raise ValueError(f'Недопустимый блок {key}')
    dialogue = blocks['dialogue']
    if 'collect' in dialogue and type(dialogue['collect']) is not bool:
        raise ValueError('dialogue.collect')
    for key in ('role', 'goal', 'script'):
        if not _text(dialogue.get(key)):
            raise ValueError(f'dialogue.{key}')
    if not isinstance(dialogue.get('knowledge_base'), str):
        raise ValueError('dialogue.knowledge_base')
    for key in ('branches', 'objections'):
        rules = dialogue.get(key)
        if not isinstance(rules, dict) or not all(_text(k) and _text(v) for k, v in rules.items()):
            raise ValueError(f'dialogue.{key}')
    try:
        validate_funnel(blocks['schema'], blocks['funnel'])
    except ValueError as exc:
        raise ValueError(f'funnel: {exc}') from exc
    from .collection import collection_routes
    collection_routes(blocks)
    if any(k in dialogue for k in ('plan_purpose', 'confirmation_groups', 'optional_questions')):
        from .plan_rules import plan_rules
        rules = plan_rules(blocks)
        # A new item needs its identifying question before any required
        # column can be addressed. Enforce this on edits, not on old reads.
        conditional = {q['path'] for q in rules['optional_questions']}
        for table in blocks['schema']['fields']:
            if table['type'] != 'array<object>' or not conditional:
                continue
            columns = [f for f in table['fields'] if f.get('ask_in_call')]
            label = next((f for f in columns if f['type'] == 'string'), None)
            if (label and table['key'] + '.' + label['key'] in conditional
                    and any(f.get('required_for_completion') for f in columns)):
                raise ValueError('dialogue.optional_questions: оставьте название позиции в основном плане')
    tools = blocks['actions'].get('tools')
    validate_tools(tools)
    for tool in tools:
        if tool['skill'] not in profile['skills']:
            raise ValueError('actions.tools.skill: навык не разрешён профилем')
    delivery = blocks['delivery']
    if 'did' in delivery and delivery['did'] not in profile['dids']:
        raise ValueError('delivery.did: выберите доступный номер')
    for key in ('weight', 'limit'):
        if key in delivery:
            _positive(delivery[key], f'delivery.{key}')
    if delivery.get('limit', profile['limit']) > profile['limit']:
        raise ValueError('delivery.limit: превышен предел профиля')


class DraftStore:
    def __init__(self, path):
        self._db = connect(path)

    def close(self):
        self._db.close()

    def create_manager(self, owner_id, manager_id, profile):
        ids = _ids(owner_id, manager_id)
        _validate_profile(profile)
        data = _encode(profile)
        with self._db:
            result = self._db.execute('''INSERT INTO manager_drafts(owner_id, manager_id, profile)
                VALUES (?, ?, ?) ON CONFLICT(owner_id, manager_id) DO NOTHING''', (*ids, data))
            if not result.rowcount:
                raise ValueError('Профиль уже существует')
            return self.get_manager(owner_id, manager_id)

    def get_manager(self, owner_id, manager_id):
        row = self._db.execute('''SELECT owner_id, manager_id, version, profile FROM manager_drafts
            WHERE owner_id=? AND manager_id=?''', _ids(owner_id, manager_id)).fetchone()
        if row is None:
            raise KeyError(manager_id)
        return dict(row, profile=json.loads(row['profile']))

    def create_campaign(self, owner_id, campaign_id, manager_id, blocks):
        ids = _ids(owner_id, campaign_id, manager_id)
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            manager = self.get_manager(owner_id, manager_id)
            _validate_blocks(blocks, manager['profile'])
            data = _encode(blocks)
            result = self._db.execute('''INSERT INTO campaign_drafts(owner_id, campaign_id, manager_id, blocks)
                VALUES (?, ?, ?, ?) ON CONFLICT(owner_id, campaign_id) DO NOTHING''', (*ids, data))
            if not result.rowcount:
                raise ValueError('Кампания уже существует')
            return self.get_campaign(owner_id, campaign_id)

    def get_campaign(self, owner_id, campaign_id):
        row = self._db.execute('''SELECT c.owner_id, c.campaign_id, c.manager_id, c.version, c.blocks,
                   m.version AS manager_version, m.profile AS inherited
            FROM campaign_drafts c JOIN manager_drafts m USING(owner_id, manager_id)
            WHERE c.owner_id=? AND c.campaign_id=?''', _ids(owner_id, campaign_id)).fetchone()
        if row is None:
            raise KeyError(campaign_id)
        return dict(row, blocks=json.loads(row['blocks']), inherited=json.loads(row['inherited']))
