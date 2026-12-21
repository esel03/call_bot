"""Декларации и локальный допуск без разрешения секретов и отправки запросов."""

import json
import re
from copy import deepcopy
from ipaddress import ip_address
from urllib.parse import parse_qsl, urlsplit

from .source_lookup import lookup_binding, validate_lookup


_FIELDS = ('id', 'skill', 'kind', 'mode', 'method', 'url', 'secret_ref', 'inputs',
           'params', 'result_paths', 'success_status', 'consent_required',
           'retry_policy', 'idempotency_header', 'conflict_policy')
_METHODS = {'read': ('GET', 'HEAD', 'POST'), 'write': ('POST', 'PUT', 'PATCH', 'DELETE')}
_SECRET_SUFFIXES = ('apikey', 'accesskey', 'secretkey', 'privatekey',
                    'token', 'secret', 'password', 'passwd',
                    'authorization', 'signature', 'credential', 'sessionid')
_RESERVED_HEADERS = {
    'accept', 'accept-encoding', 'authorization', 'cache-control', 'connection', 'content-encoding',
    'content-length', 'content-type', 'cookie', 'expect', 'forwarded', 'host',
    'keep-alive', 'origin', 'proxy-authorization', 'proxy-connection', 'referer',
    'set-cookie', 'te', 'trailer', 'transfer-encoding', 'upgrade', 'user-agent',
    'via', 'x-api-key', 'x-auth-token', 'x-http-method-override',
}


def _name(value):
    return isinstance(value, str) and re.fullmatch(r'[\w-]+', value)


def _validate_url(url):
    if (not isinstance(url, str) or not url.isprintable() or
            re.search(r'[\s\\#<>"{}|^`]|%(?![\da-fA-F]{2})', url)):
        raise ValueError('url')
    try:
        parts = urlsplit(url)
        for name, _ in parse_qsl(parts.query, keep_blank_values=True, errors='strict'):
            key = re.sub('[^a-z0-9]', '', name.casefold())
            if key in {'auth', 'key', 'pwd', 'sig', 'bearer', 'session'} or key.endswith(_SECRET_SUFFIXES):
                raise ValueError('url')
        host = parts.hostname
        if (parts.scheme not in ('http', 'https') or not host or parts.username is not None
                or parts.port == 0 or parts.netloc.endswith(':')):
            raise ValueError('url')
        if '[' in parts.netloc:
            ip_address(host)
            if not re.fullmatch(r'\[[^]]+\](:[0-9]+)?', parts.netloc):
                raise ValueError('url')
        elif re.fullmatch(r'[0-9.]+', host):
            ip_address(host)
        else:
            domain = host.removesuffix('.').encode('idna').decode('ascii')
            if len(domain) > 253 or not all(re.fullmatch(r'(?!-)[a-zA-Z0-9-]+(?<!-)', label)
                                            for label in domain.split('.')):
                raise ValueError('url')
    except ValueError as exc:
        raise ValueError('url') from exc


def validate_key_header(header):
    if (not isinstance(header, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', header)
            or header.lower().replace('_', '-') in _RESERVED_HEADERS):
        raise ValueError('idempotency_header')


def _verification(policy):
    # The guarantee belongs to the provider contract, not the retry preference.
    required = {'status_tool_id', 'key_input', 'excluded_status'}
    if (type(policy) is not dict or not required <= policy.keys()
            or policy.keys() - required - {'options_tool_id', 'deduplication_seconds'}):
        raise ValueError('verification')
    for key in policy.keys() - {'deduplication_seconds'}:
        value = policy[key]
        if type(value) is not str or not value.strip() or value != value.strip():
            raise ValueError('verification.' + key)
    if 'deduplication_seconds' in policy:
        seconds = policy['deduplication_seconds']
        if type(seconds) is not int or seconds <= 0:
            raise ValueError('verification.deduplication_seconds')


def validate_tool(tool):
    if not isinstance(tool, dict):
        raise ValueError('actions.tools')
    description = tool.get('description', '')
    if not isinstance(description, str) or len(description) > 1000 or '\0' in description:
        raise ValueError('actions.tools.description: описание инструмента')
    label = tool.get('label', '')
    if not isinstance(label, str) or len(label) > 128 or (label and not label.isprintable()):
        raise ValueError('actions.tools.label: название для диалога')
    if tool.get('kind') == 'knowledge':
        if (tool.keys() - {'description', 'label'} != {'id', 'skill', 'kind', 'mode', 'inputs', 'lookup'}
                or not all(_name(tool[key]) for key in ('id', 'skill'))):
            raise ValueError('actions.tools.knowledge')
        validate_lookup(tool)
        return
    for field in _FIELDS:
        if field not in tool:
            raise ValueError(f'actions.tools.{field}')
    if tool.keys() - set(_FIELDS) - {'verification', 'lookup', 'description', 'label'}:
        raise ValueError('actions.tools: неизвестное поле')
    for field in ('id', 'skill', 'success_status'):
        value = tool[field]
        if not isinstance(value, str) or not value.isprintable() or not value.strip() or value != value.strip():
            raise ValueError(field)
    if not _name(tool['secret_ref']):
        raise ValueError('secret_ref')
    if tool['kind'] not in ('rest', 'webhook'):
        raise ValueError('kind')
    mode = tool['mode']
    if mode not in ('read', 'write'):
        raise ValueError('mode')
    if tool['method'] not in _METHODS[mode]:
        raise ValueError('method')
    _validate_url(tool['url'])

    inputs = tool['inputs']
    if not isinstance(inputs, list) or not all(map(_name, inputs)) or len(set(inputs)) != len(inputs):
        raise ValueError('inputs')
    params = tool['params']
    if not isinstance(params, dict) or not all(_name(k) and v in inputs for k, v in params.items()):
        raise ValueError('params')
    paths = tool['result_paths']
    if not isinstance(paths, dict) or 'status' not in paths:
        raise ValueError('result_paths.status')
    for name, path in paths.items():
        if not _name(name) or not isinstance(path, str) or not all(map(_name, path.split('.'))):
            raise ValueError('result_paths')
    write = mode == 'write'
    if 'verification' in tool:
        if not write:
            raise ValueError('verification')
        _verification(tool['verification'])
    if write and ('external_id' not in paths or paths['external_id'] == paths['status']):
        raise ValueError('result_paths.external_id')
    consent = tool['consent_required']
    if not isinstance(consent, bool) or (write and not consent):
        raise ValueError('consent_required')
    header = tool['idempotency_header']
    if write or header is not None:
        validate_key_header(header)
    retries = ('none', 'same_key') if write else ('none', 'bounded')
    if tool['retry_policy'] not in retries:
        raise ValueError('retry_policy')
    if tool['conflict_policy'] not in ('stop', 'reconfirm'):
        raise ValueError('conflict_policy')
    if 'lookup' in tool:
        validate_lookup(tool)


def validate_tools(tools):
    if not isinstance(tools, list):
        raise ValueError('actions.tools')
    seen = set()
    for tool in tools:
        if isinstance(tool, dict) and tool.keys() == {'skill'}:
            if not isinstance(tool['skill'], str) or not tool['skill'].strip():
                raise ValueError('actions.tools.skill')
            continue
        validate_tool(tool)
        if tool['id'] in seen:
            raise ValueError('actions.tools.id: повтор')
        seen.add(tool['id'])
    declared = {tool['id']: tool for tool in tools if 'id' in tool}
    for tool in declared.values():
        policy = tool.get('verification')
        if not policy:
            continue
        for purpose in ('status', 'options'):
            field = purpose + '_tool_id'
            if field not in policy:
                continue
            route = declared.get(policy[field])
            if (not route or 'lookup' in route or route['mode'] != 'read'
                    or route['consent_required'] or route['method'] == 'HEAD'):
                raise ValueError('verification.' + field)
            paths = route['result_paths']
            key = policy['key_input']
            if (set(route['inputs']) - set(tool['inputs']) - {key}
                    or len(set(paths.values())) != len(paths)):
                raise ValueError('verification.inputs')
            if purpose == 'status':
                if (key not in route['params'].values() or key in tool['inputs']
                        or policy['excluded_status'] == route['success_status']
                        or not {'resource', 'input_fingerprint', 'external_id'} <= paths.keys()):
                    raise ValueError('verification.status')
            elif 'options' not in paths or route['id'] == policy['status_tool_id']:
                raise ValueError('verification.options')


def available_tools(skills, tools):
    if not isinstance(skills, (list, tuple, set, frozenset)):
        raise ValueError('skills')
    validate_tools(tools)
    return [deepcopy(tool) for tool in tools if 'id' in tool and tool['skill'] in skills]


def _request(tool, inputs):
    if not isinstance(inputs, dict) or inputs.keys() != set(tool['inputs']):
        raise ValueError('inputs')
    if 'lookup' in tool:
        lookup_binding(tool, inputs)
        if tool['kind'] == 'knowledge':
            return dict(kind='knowledge', source_id=tool['lookup']['source_id'], inputs=deepcopy(inputs))
    try:
        if json.loads(json.dumps(inputs, allow_nan=False)) != inputs:
            raise ValueError('inputs')
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError('inputs: ожидаются данные JSON') from exc
    params = {name: inputs[source] for name, source in tool['params'].items()}
    return {'method': tool['method'], 'url': tool['url'], 'params': deepcopy(params)}


def preview_tool(tool, inputs):
    validate_tool(tool)
    return _request(tool, inputs)


def authorize_tool(tool, skills, tools, inputs, *, consent=False, idempotency_key=None):
    validate_tool(tool)
    if tool not in available_tools(skills, tools):
        raise ValueError('tool: нет актуальной декларации или права skill')
    if tool.get('consent_required') and consent is not True:
        raise ValueError('consent')
    request = _request(tool, inputs)
    if tool['mode'] == 'write':
        if not isinstance(idempotency_key, str) or not re.fullmatch(r'[!-~]+', idempotency_key):
            raise ValueError('idempotency_key')
        request['headers'] = {tool['idempotency_header']: idempotency_key}
    return request
