"""Локальная справка о прокате. Включается только доверенным процессом."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from threading import RLock
import time

from . import read_http, read_references, stock, stock_http, stock_tools
from .api_campaigns import Conflict, key, now, version as check_version
from .api_studio import _publish_state, _studio_session
from .tools import authorize_tool


@dataclass(frozen=True)
class _Catalog:
    warehouse: stock.Stock
    listener: asyncio.Server
    port: int
    credential: str
    tool: dict


def _check_path(folder):
    for path, is_valid in ((folder, stat.S_ISDIR), (folder / 'catalog.sqlite3', stat.S_ISREG)):
        info = path.lstat()
        if (not is_valid(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or (path != folder and info.st_nlink != 1)):
            raise PermissionError


def _items(warehouse):
    with warehouse._transaction(write=False) as (db, paused):
        rows = [dict(row) for row in db.execute('SELECT model,category,stock FROM items ORDER BY rowid')]
    return rows, paused


async def _listen(warehouse, port):
    token = secrets.token_urlsafe(32)
    listener = await stock_http.listen(warehouse, {'read': token}, port=port)
    try:
        host, number = listener.sockets[0].getsockname()
        if host != '127.0.0.1' or port and port != number:
            raise PermissionError
        tool, = stock_tools.stock_tools(number, warehouse.catalog_id, writes=False)
        return _Catalog(warehouse, listener, number, token, tool)
    except BaseException:
        listener.close()
        await listener.wait_closed()
        raise


async def _fetch(server, request):
    host, port, tls, wire = read_http.prepare(request, server.credential)
    if ((host, port, tls) != ('127.0.0.1', server.port, False) or request['method'] != 'GET'
            or request['url'] != server.tool['url'] or not server.listener.is_serving()):
        raise PermissionError
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_connection(host, port, ssl=False)
        try:
            writer.write(wire)
            await writer.drain()
            return await read_http.exchange_result(reader, 'GET')
        finally:
            writer.close()
            await writer.wait_closed()


def _requested(text, decision):
    if decision['kind'] != 'read' or len(decision['items']) != 1:
        return None
    item, = decision['items']
    if item['target'] != 'availability' or item['fields'].keys() != {'model'}:
        return None
    model = item['fields']['model']
    if not isinstance(model, str) or not re.fullmatch(r'[а-яёa-z0-9][а-яёa-z0-9 -]{0,63}', model, re.I):
        return None
    # Одна точная модель на текущий момент. Будущее, количества и намерение
    # брони нельзя выводить из проверки свободного остатка на складе.
    pattern = (r'(?:(?:подскажите|скажите)[, ]+(?:пожалуйста[, ]+)?)?'
               r'(?:есть(?: ли)?(?: у вас)?(?: сейчас)?(?: в наличии)?|'
               r'у вас есть(?: в наличии)?|в наличии есть|в наличии|доступна ли|доступен ли) '
               + re.escape(model) + r'(?: в наличии| сейчас)?[?.!]*')
    if not re.fullmatch(pattern, ' '.join(text.split()), re.I):
        return None
    return model


class StockDesk:
    def __init__(self, service, studio):
        self.service, self.studio = service, studio
        self.directory = Path(service.path).resolve().parent
        self.catalogs, self.pending, self.answers = {}, {}, {}
        self.lock = RLock()
        with service.db(True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS web_stock_catalogs(
                owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL, catalog_id TEXT UNIQUE NOT NULL,
                folder_key TEXT NOT NULL UNIQUE, port INTEGER UNIQUE NOT NULL,
                PRIMARY KEY(owner_id,campaign_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS web_stock_reads(
                tool_call_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
                catalog_id TEXT NOT NULL, config_version INTEGER NOT NULL, manager_version INTEGER NOT NULL,
                turn_id TEXT NOT NULL, purpose TEXT NOT NULL, started_at TEXT NOT NULL,
                finished_at TEXT, status TEXT NOT NULL, request_id TEXT)''')

    async def start(self):
        self.loop = asyncio.get_running_loop()
        with self.service.db() as db:
            rows = db.execute('SELECT * FROM web_stock_catalogs WHERE owner_id=?', (self.service.owner,)).fetchall()
        for row in rows:
            try:
                if not re.fullmatch('[a-f0-9]{32}', row['folder_key']):
                    continue
                folder = self.directory / ('.stock-' + row['folder_key'])
                _check_path(folder)
                warehouse = stock.Stock(folder / 'catalog.sqlite3')
                if (warehouse.owner_id != self.service.owner or warehouse.campaign_id != row['campaign_id']
                        or warehouse.catalog_id != row['catalog_id'] or not 1024 <= row['port'] <= 65535):
                    continue
                self.catalogs[row['campaign_id']] = await _listen(warehouse, row['port'])
            except (OSError, sqlite3.Error, ValueError):
                # Не отправляем токен на ранее сохранённый адрес, если нет
                # собственного слушателя с тем же каталогом на данном порту.
                continue

    async def close(self):
        for server in self.catalogs.values():
            server.listener.close()
            await server.listener.wait_closed()
        self.catalogs.clear()
        self.answers.clear()

    def _wait(self, coroutine):
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result(timeout=3)
        except TimeoutError:
            future.cancel()
            raise Conflict('stock: локальный склад не ответил вовремя') from None
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            raise Conflict('stock: локальный склад недоступен') from None

    def _draft(self, db, cid, version):
        campaign = self.service.campaign(cid, db)
        check_version(campaign['version'], version)
        if (campaign['template'] != 'rental' or 'availability' not in campaign['profile']['skills']
                or 'availability' not in self.service.skills):
            raise PermissionError
        if db.execute('SELECT 1 FROM web_stock_catalogs WHERE owner_id=? AND campaign_id=?',
                      (self.service.owner, cid)).fetchone():
            raise Conflict('stock: справочник уже установлен для этой кампании')
        blocks = campaign['blocks']
        if any(t.get('id') == 'stock_read' for t in blocks['actions']['tools']):
            raise Conflict('stock: имя инструмента stock_read уже используется')
        field = next((f for f in blocks['schema']['fields'] if f['key'] == 'model'), None)
        if field is not None and field['type'] != 'string':
            raise Conflict('schema.model: нужно текстовое поле')
        if field is None:
            blocks['schema']['fields'].append(dict(key='model', label='Модель для проверки наличия', type='string'))
        return campaign

    def preview(self, cid, version, items):
        with self.service.db() as db:
            campaign = self._draft(db, cid, version)
        data = dict(owner_id=self.service.owner, campaign_id=cid, items=items)
        if type(items) is not list or not 1 <= len(items) <= 100:
            raise ValueError('items: укажите от одной до ста моделей')
        list(stock._rows(data))
        for row in items:
            for field in ('category', 'model'):
                if (not re.fullmatch(r'[а-яёa-z0-9][а-яёa-z0-9 -]{0,63}', row[field], re.I)
                        or '  ' in row[field] or row[field].endswith('-')):
                    raise ValueError('items: в названии допустимы буквы, цифры, пробел и дефис')
            if row['stock'] > 1_000_000:
                raise ValueError('items: слишком большой остаток')
        token = key()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v['until'] > time.monotonic()}
            if len(self.pending) >= 64:
                raise Conflict('token: слишком много открытых предложений')
            self.pending[token] = dict(data=data, version=version, manager=campaign['manager_id'],
                                       profile=campaign['manager_version'], until=time.monotonic() + 300)
        return dict(token=token, items=items, version=version, campaign_id=cid,
                    expires_at=(now() + timedelta(minutes=5)).isoformat())

    def confirm(self, cid, token, confirm):
        if confirm is not True:
            raise ValueError('confirm: подтвердите состав каталога и подключение чтения')
        with self.lock:
            proposal = self.pending.get(token)
            if (not proposal or proposal['until'] <= time.monotonic()
                    or proposal['data']['campaign_id'] != cid):
                raise Conflict('token: проверьте каталог заново')
            nonce = key()
            folder = self.directory / ('.stock-' + nonce)
            path = folder / 'catalog.sqlite3'
            server = None
            created = False
            try:
                with self.service.db(True) as db:
                    c = self._draft(db, cid, proposal['version'])
                    if c['manager_id'] != proposal['manager'] or c['manager_version'] != proposal['profile']:
                        raise Conflict('manager_version: изменился профиль')
                    folder.mkdir(mode=0o700)
                    created = True
                    catalog_id = stock.install(path, proposal['data'])
                    _check_path(folder)
                    server = self._wait(_listen(stock.Stock(path), 0))
                    c['blocks']['actions']['tools'].append(server.tool)
                    encoded = self.service._validate(cid, self.service.manager(c['manager_id'], db), c['blocks'])
                    db.execute('INSERT INTO web_stock_catalogs VALUES (?,?,?,?,?)',
                               (self.service.owner, cid, catalog_id, nonce, server.port))
                    db.execute('''UPDATE campaign_drafts SET version=version+1,blocks=?
                                  WHERE owner_id=? AND campaign_id=?''', (encoded, self.service.owner, cid))
                    self.service._invalidate(db, c['manager_id'], cid)
            except BaseException:
                if server:
                    self.loop.call_soon_threadsafe(server.listener.close)
                if created:
                    path.unlink(missing_ok=True)
                    folder.rmdir()
                raise
            self.catalogs[cid] = server
            del self.pending[token]
        return self.describe(self.service.campaign(cid))

    def _current(self, cid, view):
        server = self.catalogs.get(cid)
        if (not server or not server.listener.is_serving() or server.warehouse.owner_id != self.service.owner
                or server.warehouse.campaign_id != cid or view['template'] != 'rental'
                or 'availability' not in self.service.skills or 'availability' not in view['profile']['skills']
                or server.tool not in view['blocks']['actions']['tools']):
            raise Conflict('stock: проверьте склад, публикацию и права менеджера')
        return server

    def describe(self, campaign):
        cid = campaign['id']
        state = dict(campaign, stock_ready=False, stock_catalog_id=None, stock_items=[])
        server = self.catalogs.get(cid)
        if not server:
            return state
        try:
            items, paused = _items(server.warehouse)
            state.update(stock_catalog_id=server.warehouse.catalog_id, stock_items=items)
            if not paused and campaign['published_version']:
                view = _publish_state(self.service, cid, campaign['published_version'])
                self._current(cid, view)
                state['stock_ready'] = True
        except (ValueError, KeyError, OSError, sqlite3.Error):
            pass
        return state

    def journal(self, cid):
        campaign = self.service.campaign(cid)
        view = _publish_state(self.service, cid, campaign['published_version'])
        server = self._current(cid, view)
        journal = server.warehouse.journal()
        with self.service.db() as db:
            reads = {r['request_id']: dict(r) for r in db.execute('''SELECT request_id,tool_call_id,
                      started_at,finished_at,purpose,turn_id FROM web_stock_reads WHERE owner_id=?
                      AND campaign_id=? AND catalog_id=? AND status='ok' ''',
                      (self.service.owner, cid, server.warehouse.catalog_id))}
        for item in journal['requests']:
            item.update(reads.get(item['request_id'], {}))
        return journal

    @staticmethod
    def _slot(cid, studio_session):
        return cid if studio_session is None else (cid, _studio_session(studio_session))

    def begin(self, cid, rid, view, enabled, studio_session=None):
        slot = self._slot(cid, studio_session)
        with self.lock:
            self.answers.pop(slot, None)
            if enabled:
                self._current(cid, view)
                now = time.monotonic()
                self.answers = {k: v for k, v in self.answers.items() if v['until'] > now}
                if studio_session is not None and sum(isinstance(k, tuple) for k in self.answers) >= 128:
                    raise Conflict('studio_session: достигнут лимит одновременных справок склада')
                self.answers[slot] = dict(turn=rid, view=view, until=now + 120)

    def cancel(self, cid, rid, studio_session=None):
        slot = self._slot(cid, studio_session)
        with self.lock:
            if self.answers.get(slot, {}).get('turn') == rid:
                self.answers.pop(slot, None)

    def _read(self, cid, view, rid, model, text, purpose):
        server = self._current(cid, view)
        caps = set(self.service.skills).intersection(view['profile']['skills'])
        inputs = dict(model=model)
        request = authorize_tool(server.tool, caps, view['blocks']['actions']['tools'], inputs)
        call_id = key()
        catalog_id = server.warehouse.catalog_id
        with self.service.db(True) as db:
            db.execute('''INSERT INTO web_stock_reads(tool_call_id,owner_id,campaign_id,catalog_id,
                       config_version,manager_version,turn_id,purpose,started_at,status)
                       VALUES (?,?,?,?,?,?,?,?,?,'started')''',
                       (call_id, self.service.owner, cid, catalog_id, view['config_version'],
                        view['manager_version'], rid, purpose, now().isoformat()))
        status, request_id = 'rejected', None
        try:
            code, raw = self._wait(_fetch(server, request))
            if code != 200:
                return None
            ref, _ = read_references.rest_reference(raw, server.tool, inputs, text, call_id, {server.credential})
            payload = stock.decode(raw)
            request_id = payload.get('request_id')
            if (not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id)
                    or type(ref.get('stock')) is not int or ref['stock'] < 0 or ref['resource'] != model):
                return None
            with server.warehouse._transaction(write=False) as (db, paused):
                evidence = db.execute('''SELECT result,decided_at FROM requests WHERE request_id=?
                        AND route='availability' AND kind='read' AND resource=? AND status=200''',
                        (request_id, model)).fetchone()
                if paused or not evidence or json.loads(evidence['result']) != payload:
                    return None
                verified = evidence['decided_at']
            if _publish_state(self.service, cid, view['config_version']) != view:
                raise Conflict('config_version: изменился опубликованный сценарий')
            status = 'ok'
            return dict(ref, kind='stock', catalog_id=catalog_id, request_id=request_id, checked_at=verified)
        finally:
            with self.service.db(True) as db:
                db.execute('''UPDATE web_stock_reads SET status=?,request_id=?,finished_at=?
                           WHERE tool_call_id=?''', (status, request_id, now().isoformat(), call_id))

    def prepare(self, cid, rid, view, text, decision, stop):
        requested = _requested(text, decision)
        if not requested or stop.is_set():
            return None, []
        server = self._current(cid, view)
        rows, paused = _items(server.warehouse)
        model = next((r['model'] for r in rows if r['model'].casefold() == requested.casefold()), None)
        if paused or not model:
            return None, []
        ref = self._read(cid, view, rid, model, text, 'dialogue')
        if not ref or stop.is_set():
            return None, []
        subject = f'модель «{model}» в наличии' if ref['stock'] else f'модели «{model}» нет в наличии'
        reply = f"По данным склада, {subject}. Свободных единиц — {ref['stock']}."
        return reply, [ref]

    def finish(self, cid, rid, view, text, reply, references, studio_session=None):
        slot = self._slot(cid, studio_session)
        with self.lock:
            item = self.answers.get(slot)
            if (not item or item['turn'] != rid or item['view'] != view or 'reference' in item
                    or item['until'] <= time.monotonic()):
                raise Conflict('request_id: вопрос изменился или отменён')
            if not references:
                self.answers.pop(slot, None)
                return
            item.update(text=text, reply=reply, reference=references[0], until=time.monotonic() + 120)

    def voice(self, cid, request_id, studio_session=None):
        self.service.campaign(cid)
        slot = self._slot(cid, studio_session)
        with self.lock:
            item = self.answers.get(slot)
            if (not item or item['turn'] != request_id or not item.get('reference')
                    or item['until'] <= time.monotonic()):
                raise Conflict('request_id: задайте вопрос о наличии заново')
        view, prior = item['view'], item['reference']
        if _publish_state(self.service, cid, view['config_version']) != view:
            raise Conflict('config_version: изменился опубликованный сценарий')
        self._current(cid, view)
        mid = view['manager_id']
        wav, headers = self.studio.voice_result(self.service, mid, _verified_stock=True,
                    version=self.service.manager(mid)['version'], campaign_id=cid, text=item['reply'],
                    config_version=view['config_version'], manager_version=view['manager_version'])
        fresh = self._read(cid, view, request_id, prior['resource'], item['text'], 'voice')
        with self.lock:
            if (self.answers.get(slot) is not item or item['until'] <= time.monotonic() or not fresh
                    or fresh['catalog_id'] != prior['catalog_id'] or fresh['stock'] != prior['stock']
                    or fresh['request_id'] == prior['request_id']):
                raise Conflict('stock: данные изменились. Запросите актуальную справку')
            return wav, dict(headers, **{'X-Stock-Request-Id': fresh['request_id'],
                                         'X-Stock-Tool-Call-Id': fresh['tool_call_id']})
