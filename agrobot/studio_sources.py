"""Read-only API/KB client for the studio. The browser never supplies a grant.

The deployment may load an owner-only file with a single "grants" list.
Each entry pins owner, campaign, skill, tool id, URL, method and credential
reference. An empty deployment permits scoped knowledge but no HTTP.
"""
import asyncio
import json
import os
import re
import stat
from copy import deepcopy
from uuid import uuid4

from . import read_http
from .knowledge import _unique_object
from .read_references import rest_reference
from .source_lookup import bind_position, lookup_binding, published_lookup, validate_request
from .tools import _validate_url, authorize_tool

_GRANT = ('owner_id', 'campaign_id', 'skill', 'tool_id', 'method', 'url', 'secret_ref')


async def _fetch(wire, current, method):
    host, port, tls, data = wire
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_connection(host, port, ssl=tls)
        try:
            current()
            writer.write(data)
            await writer.drain()
            return await read_http.response(reader, method)
        finally:
            writer.close()


class StudioSources:
    def __init__(self, grants=()):
        self._grants = {}
        for rule in grants:
            if (type(rule) is not dict or rule.keys() != set(_GRANT) | {'token'}
                    or any(type(v) is not str or v != v.strip() or not v or not v.isprintable()
                           for v in rule.values())
                    or rule['method'] not in ('GET', 'POST')
                    or not re.fullmatch(r'[A-Za-z0-9._~+/-]{16,512}=*', rule['token'])):
                raise ValueError('sources: неверное разрешение')
            _validate_url(rule['url'])
            key = tuple(rule[k] for k in _GRANT)
            if key in self._grants:
                raise ValueError('sources: повтор разрешения')
            self._grants[key] = rule['token']

    @classmethod
    def from_file(cls, path):
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 1 << 20):
                raise ValueError('sources: требуется закрытый файл владельца')
            config = json.load(handle, object_pairs_hook=_unique_object)
        if type(config) is not dict or config.keys() != {'grants'} or type(config['grants']) is not list:
            raise ValueError('sources: неверная конфигурация')
        return cls(config['grants'])

    def read(self, view, tool, inputs, *, owner_id, skills, current, knowledge=None,
             item_id=None, card=None):
        """Synchronous studio worker. inputs must come from verified slots of this publication."""
        view, tool, inputs = deepcopy((view, tool, inputs))
        if (not owner_id or view.get('owner_id', owner_id) != owner_id or view.get('blocked', False)
                or 'lookup' not in tool or tool.get('mode') != 'read' or tool.get('consent_required')):
            raise ValueError('sources: чтение не разрешено')
        binding = lookup_binding(tool, inputs)
        table = tool['lookup'].get('table')
        if table and card is None or not table and item_id is not None:
            raise ValueError('sources: отсутствует карточка или неверный адрес позиции')
        validate_request(view['blocks']['schema'], tool, inputs, table_key=table, item_id=item_id, card=card)

        def authorize():
            if current() != view or tool['skill'] not in skills:
                raise ValueError('sources: изменены права или публикация')
            return authorize_tool(tool, view['profile']['skills'], view['blocks']['actions']['tools'], inputs)

        request = authorize()
        if tool['kind'] == 'knowledge':
            if knowledge is None:
                raise ValueError('sources: нет доступа к справочнику')
            result = published_lookup(knowledge, view, tool, inputs)
        else:
            grant = (owner_id, view['campaign_id'], tool['skill'], tool['id'],
                     tool['method'], tool['url'], tool['secret_ref'])
            token = self._grants.get(grant)
            if token is None:
                raise ValueError('sources: нет разрешения на подключение')
            try:
                wire = read_http.prepare(request, token)
                body = asyncio.run(_fetch(wire, authorize, tool['method']))
                result = rest_reference(body, tool, inputs, '', uuid4().hex,
                                        set(self._grants.values()), binding=binding)
            except (OSError, ValueError, KeyError, TypeError, RecursionError, asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError, OverflowError):
                raise ValueError('sources: источник не подтвердил данные') from None
        authorize()
        reference, phrase = result
        return bind_position(reference, tool, item_id), phrase
