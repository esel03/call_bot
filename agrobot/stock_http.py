"""Локальный REST проката, один запрос на соединение, без маршрута администрирования.

python -m agrobot.stock_http install FILE < catalog.json
python -m agrobot.stock_http serve FILE --port PORT [--writes [--allow-retry]]
python -m agrobot.stock_http pause FILE     # инвентаризация, сверка остаётся доступной
python -m agrobot.stock_http resume FILE
python -m agrobot.stock_http journal FILE

catalog.json: {"owner_id":str,"campaign_id":str,"items":[{"model":str,
"category":str,"stock":int}, ...]}. Категория ограничивает возможные замены.
Bearer из STOCK_READ, при записи дополнительно STOCK_WRITE и STOCK_VERIFY;
для каждого назначения и каталога отдельный случайный токен URL-safe.
Имя файла и переменные задаёт оператор, не HTTP-клиент. Хранить файл в
закрытом каталоге. При смене поставки создать новый файл и опубликовать
новые URL. Не удалять старый журнал и маршрут до конца сверок.
"""

import argparse
import asyncio
import json
import os
import re
import secrets
import sqlite3
import sys
from http import HTTPStatus
from urllib.parse import parse_qsl

from .stock import ROLES, Stock, decode, install
from .stock_tools import stock_tools


class _Reject(Exception):
    pass


def _credentials(tokens, retry):
    if (type(tokens) is not dict or tokens.keys() not in ({'read'}, {'read', 'write', 'verify'})
            or type(retry) is not bool or (retry and 'write' not in tokens)
            or any(type(t) is not str or not re.fullmatch(r'[A-Za-z0-9_~-]{32,128}', t)
                   for t in tokens.values()) or len(set(tokens.values())) != len(tokens)):
        raise ValueError('Нужны разные случайные Bearer-токены по ролям (32–128 символов)')
    return tokens.copy()


def _head(raw, port):
    # Deliberately narrow HTTP/1.1 subset used by agrobot.read_http.
    start, *lines = raw[:-4].decode('ascii').split('\r\n')
    method, target, version = start.split(' ')
    if (version != 'HTTP/1.1' or not re.fullmatch('[!-~]{1,2048}', target) or '#' in target
            or not target.startswith('/v1/') or len(lines) > 32):
        raise _Reject(400)
    headers = {}
    for line in lines:
        name, sep, value = line.partition(':')
        name = name.lower()
        if (not sep or not re.fullmatch('[a-z0-9-]+', name) or name in headers
                or not value.isprintable()):
            raise _Reject(400)
        headers[name] = value.strip(' ')
    if (headers.get('host') != f'127.0.0.1:{port}' or headers.keys() & {
            'transfer-encoding', 'content-encoding', 'expect', 'upgrade', 'origin', 'proxy-authorization'}):
        raise _Reject(400)
    return method, target, headers


async def _params(reader, route, method, query, headers):
    length = headers.get('content-length', '0')
    if not re.fullmatch('0|[1-9][0-9]{0,4}', length) or int(length) > 4096:
        raise _Reject(400)
    if route == 'availability':
        if method != 'GET':
            raise _Reject(405)
        if int(length) or re.search(r'%(?![a-fA-F0-9]{2})', query):
            raise _Reject(400)
        pairs = parse_qsl(query, strict_parsing=True, errors='strict', keep_blank_values=True, max_num_fields=1)
        return dict(pairs), None
    if method != 'POST':
        raise _Reject(405)
    if query or not int(length):
        raise _Reject(400)
    if headers.get('content-type', '').lower() != 'application/json':
        raise _Reject(415)
    body = await reader.readexactly(int(length))
    return decode(body), body


async def _receive(reader, port, stock, tokens, retry):
    route = None
    try:
        async with asyncio.timeout(3):
            # WriteSession may open a connection, then lose permission before claim.
            # No HTTP bytes means no request, not a rejected write.
            first = await reader.read(1)
            if not first:
                return None
            method, target, headers = _head(first + await reader.readuntil(b'\r\n\r\n'), port)
            path, _, query = target.partition('?')
            prefix = '/v1/' + stock.catalog_id + '/'
            if not path.startswith(prefix) or path[len(prefix):] not in ROLES:
                raise _Reject(404)
            route = path[len(prefix):]
            auth = headers.get('authorization', '')
            role = next((name for name, token in tokens.items()
                         if secrets.compare_digest(auth, 'Bearer ' + token)), None)
            if role is None:
                raise _Reject(401)
            if role != ROLES[route]:
                raise _Reject(403)
            params, body = await _params(reader, route, method, query, headers)
            key = headers.get('idempotency-key')
            # Even a misplaced credential must never reach the provider journal.
            values = json.dumps([key, params], ensure_ascii=False)
            if any(token in values for token in tokens.values()):
                raise _Reject(400)
    except _Reject as error:
        return await asyncio.to_thread(stock.reject, error.args[0], route)
    except TimeoutError:
        return await asyncio.to_thread(stock.reject, 408, route)
    except (ValueError, RecursionError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
        return await asyncio.to_thread(stock.reject, 400, route)
    # The transaction, not the TCP connection, owns a submitted request.
    return await asyncio.to_thread(stock.request, route, params, role=role, key=key, allow_retry=retry, body=body)


async def listen(stock, tokens, *, port=0, allow_retry=False):
    """Return a serving asyncio.Server. No configurable host, proxy or DNS."""
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError('port')
    credentials = _credentials(tokens, allow_retry)

    async def handle(reader, writer):
        try:
            local, bound = writer.get_extra_info('sockname')
            if local != '127.0.0.1' or writer.get_extra_info('peername')[0] != '127.0.0.1':
                return
            try:
                response = await _receive(reader, bound, stock, credentials, allow_retry)
                if response is None:
                    return
                code, payload = response
            except (sqlite3.Error, OSError, ValueError):
                code, payload = 503, {'status': 'unavailable'}
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            head = (f'HTTP/1.1 {code} {HTTPStatus(code).phrase}\r\n'
                    'Content-Type: application/json; charset=utf-8\r\n'
                    'Cache-Control: no-store\r\nConnection: close\r\n'
                    f'Content-Length: {len(body)}\r\n\r\n')
            writer.write(head.encode('ascii') + body)
            async with asyncio.timeout(3):
                await writer.drain()
        except (ConnectionError, TimeoutError):
            pass  # The client may reconcile a committed effect after disconnect.
        finally:
            writer.close()

    return await asyncio.start_server(handle, '127.0.0.1', port, limit=8192)


async def _serve(stock, args):
    roles = ('read', 'write', 'verify') if args.writes else ('read',)
    tokens = {name: os.environ.get('STOCK_' + name.upper()) for name in roles}
    async with await listen(stock, tokens, port=args.port, allow_retry=args.allow_retry) as server:
        port = server.sockets[0].getsockname()[1]
        print(json.dumps(dict(owner_id=stock.owner_id, campaign_id=stock.campaign_id,
                              tools=stock_tools(port, stock.catalog_id, writes=args.writes,
                                                retry=args.allow_retry)), ensure_ascii=False), flush=True)
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('install', 'pause', 'resume', 'journal', 'serve'):
        command = commands.add_parser(name)
        command.add_argument('file')
        if name == 'serve':
            command.add_argument('--port', type=int, required=True)
            command.add_argument('--writes', action='store_true')
            command.add_argument('--allow-retry', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'install':
            raw = sys.stdin.buffer.read(4_194_305)
            if len(raw) > 4_194_304:
                parser.error('Каталог больше 4 МиБ')
            print(install(args.file, decode(raw)))
            return
        stock = Stock(args.file)
        if args.command == 'journal':
            print(json.dumps(stock.journal(), ensure_ascii=False))
        elif args.command == 'serve':
            asyncio.run(_serve(stock, args))
        else:
            stock.pause(args.command == 'pause')
    except (ValueError, OSError, sqlite3.Error, RecursionError):
        parser.error('Проверьте файл склада, входные данные, порт и права доступа')
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
