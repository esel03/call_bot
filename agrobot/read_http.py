"""One direct HTTP/1.1 exchange. No redirects, proxies, cookies or implicit retry."""

import json
import re
from ipaddress import ip_address
from urllib.parse import quote, urlencode, urlsplit

from .tools import validate_key_header

_LIMIT = 1024 * 1024


def prepare(request, token):
    url = urlsplit(request['url'])
    tls = url.scheme == 'https'
    if not tls and not ip_address(url.hostname).is_loopback:
        raise ValueError('insecure destination')
    if type(token) is not str or not re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token):
        raise ValueError('secret')
    host = url.hostname.encode('idna').decode('ascii')
    authority = f'[{host}]' if ':' in host else host
    if url.port:
        authority += f':{url.port}'
    method = request['method']
    path = quote(url.path or '/', safe="/%:@!$&'()*+,;=-._~")
    query = quote(url.query, safe="/%?:@!$&'()*+,;=-._~")
    body = b''
    headers = [f'Host: {authority}', 'Connection: close', 'Accept: application/json',
               'Cache-Control: no-cache', 'Authorization: Bearer ' + token]
    if 'headers' in request:
        (name, value), = request['headers'].items()
        validate_key_header(name)
        if method not in ('POST', 'PUT', 'PATCH', 'DELETE') or not re.fullmatch(r'[!-~]+', value):
            raise ValueError('invalid write key')
        headers.append(f'{name}: {value}')
    if method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        body = json.dumps(request['params'], allow_nan=False).encode()
        headers.extend(['Content-Type: application/json', f'Content-Length: {len(body)}'])
    else:
        query = '&'.join(filter(None, (query, urlencode(request['params'], doseq=True))))
    if query:
        path += '?' + query
    headers.insert(0, f'{method} {path} HTTP/1.1')
    return host, url.port or (443 if tls else 80), tls, ('\r\n'.join(headers) + '\r\n\r\n').encode('ascii') + body


async def response(reader, method):
    code, body = await exchange_result(reader, method)
    if not 200 <= code < 300 or not body:
        raise ValueError('http status or no body')
    return body


async def exchange_result(reader, method):
    head = await reader.readuntil(b'\r\n\r\n')
    status, *lines = head[:-4].split(b'\r\n')
    if not re.fullmatch(rb'HTTP/1\.[01] [1-5][0-9]{2}(?: .*)?', status):
        raise ValueError('http status')
    code = int(status[9:12])
    if not 200 <= code < 300 or method == 'HEAD' or code in (204, 205, 206):
        return code, b''
    return code, await _body(reader, lines)


async def _body(reader, lines):
    headers = {}
    for line in lines:
        name, value = line.split(b':', 1)
        name = name.lower()
        if name in (b'content-length', b'transfer-encoding') and name in headers:
            raise ValueError('duplicate framing')
        headers[name] = value.strip()
    size = headers.get(b'content-length')
    if b'transfer-encoding' in headers:
        if size is not None or headers[b'transfer-encoding'].lower() != b'chunked':
            raise ValueError('unsupported framing')
        data = bytearray()
        while True:
            chunk = (await reader.readuntil(b'\r\n'))[:-2].split(b';', 1)[0]
            if not re.fullmatch(rb'[0-9a-fA-F]+', chunk) or len(data) + int(chunk, 16) > _LIMIT:
                raise ValueError('invalid chunk')
            count = int(chunk, 16)
            data.extend(await reader.readexactly(count))
            if await reader.readexactly(2) != b'\r\n':
                raise ValueError('invalid delimiter')
            if not count:
                return bytes(data)
    if size is not None:
        if not size.isdigit() or int(size) > _LIMIT:
            raise ValueError('invalid size')
        return await reader.readexactly(int(size))
    data = bytearray()
    while part := await reader.read(65536):
        data.extend(part)
        if len(data) > _LIMIT:
            raise ValueError('oversize')
    return bytes(data)
