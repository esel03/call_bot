"""30/01–04,06–07. Реальный loopback, снимок допуска, журнал до первого байта.

Соглашения адаптера: live(cid) -> skills/tools, resolve_secret(cid, ref),
allowed_url(url), current(final, topic_id, address) -> bool, journal(event).
REST reference: resource, price, unit, period, tool_call_id, link.
"""
import asyncio
import json
import time
import unittest
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from importlib.util import find_spec
from urllib.parse import urlsplit, parse_qs

from agrobot import local_dialogue
from agrobot.knowledge import KnowledgeStore
from agrobot.publication import PublicationStore
from agrobot.tools import authorize_tool, preview_tool
from test_drafts import PROFILE
from test_local_dialogue import line
from test_publication import campaign, changes, manager
from test_tools import rest, hook


INPUT = {'sku': 'K-7'}
DATA = dict(resource='K-7', price=15000, unit='руб/т', period='июнь')
ADDRESS = dict(campaign_id='C1', contact_id='P1', table_key='lots', item_id='lot7', field='price')
TOKENS = ('qaMarkerOne30', 'qaMarkerTwo30')


def quote(url, **edits):
    paths = {k: 'data.' + k for k in DATA}
    return rest() | dict(url=url, result_paths=dict(paths, status='state')) | edits


def published(case, url):
    live = dict(dids=PROFILE['dids'], skills=PROFILE['skills'], blocked=False, attempts={},
                jobs={}, kb_versions={'M1': 1, 'C1': 1})
    with closing(PublicationStore(':memory:')) as db:
        def apply(n, tool):
            c = campaign(n)
            c['blocks']['schema']['fields'].append(dict(key='sku', type='string'))
            c['blocks']['actions']['tools'] = [tool]
            delta = changes(None if n else manager(0), c)
            preview = db.preview('A', delta, live)
            if not preview['errors']:
                case.assertEqual(db.publish('A', str(n), preview['token'], live)['status'], 'config_published')
            return preview['errors']

        case.assertFalse(apply(0, quote(url + '/A')))
        stale = db.reserve('A', 'C1', live=live)
        old = db.confirm(db.reserve('A', 'C1', live=live), live)
        case.assertFalse(apply(1, quote(url + '/B', method='POST', params={'code': 'sku'})))
        case.assertEqual(db.confirm(stale, live), {'status': 'recheck_required'})
        before = db.current('A', 'C1')
        case.assertTrue(apply(2, quote('http://')))
        case.assertEqual(db.current('A', 'C1'), before)
        new = db.confirm(db.reserve('A', 'C1', live=live), live)
        case.assertEqual((old['config_version'], new['config_version']), (1, 2))
        case.assertEqual(db.snapshot('A', old['snapshot_id']), old)
        return old, new


class Controls(unittest.TestCase):
    def test_publication(self):
        url = 'http://127.0.0.1:8081'
        for snapshot, path, method, param in zip(published(self, url), ('/A', '/B'), ('GET', 'POST'), ('article', 'code')):
            tool, = snapshot['blocks']['actions']['tools']
            self.assertEqual(preview_tool(tool, INPUT), dict(url=url + path, method=method, params={param: 'K-7'}))

    def test_live_declaration(self):
        tool = quote('http://127.0.0.1:8081/A', consent_required=True)
        expected = dict(method='GET', url=tool['url'], params={'article': 'K-7'})
        for skills, declarations in (([], [tool]), (['price'], []), (['price'], [dict(skill='price')]),
                                     (['price'], [dict(tool, secret_ref='C2_API')]),
                                     (['price'], [dict(tool, url=tool['url'] + 'B')])):
            with self.subTest(skills=skills, declarations=declarations):
                with self.assertRaisesRegex(ValueError, 'tool'):
                    authorize_tool(tool, skills, declarations, INPUT, consent=True)
                self.assertEqual(authorize_tool(tool, ['price'], [tool], INPUT, consent=True), expected)


class Server:
    def __init__(self):
        self.log, self.requests, self.errors, self.handlers = [], [], [], set()
        self.queue = asyncio.Queue()

    async def accept(self, reader, writer):
        self.handlers.add(asyncio.current_task())
        try:
            first = await reader.readexactly(1)
            seen = deepcopy(self.log)
            method, path, _ = (first + await reader.readline()).decode().split()
            headers = {}
            while (row := await reader.readline()).strip():
                key, value = row.decode().split(':', 1)
                headers[key.lower()] = value.strip()
            body = await reader.readexactly(int(headers.get('content-length', 0)))
            self.requests.append((method, path, headers, body, seen))
            gate, code, payload, partial, ready = await self.queue.get()
            if payload is not None:
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                head = (f'HTTP/1.1 {code} QA\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n'
                        f'Location: {self.url}/redirect\r\nConnection: close\r\n\r\n').encode()
                if partial:
                    writer.write(head + data[:-1])
                    await writer.drain()
                ready.set()
                await gate.wait()
                writer.write(data[-1:] if partial else head + (b'' if method == 'HEAD' else data))
                await writer.drain()
            else:
                ready.set()
                await gate.wait()  # Потеря соединения до заголовков.
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            writer.close()
            self.handlers.discard(asyncio.current_task())

    def reply(self, payload, code=200, *, hold=False, partial=False):
        gate, ready = asyncio.Event(), asyncio.Event()
        if not hold:
            gate.set()
        self.queue.put_nowait((gate, code, payload, partial, ready))
        return gate, ready

    def ok(self, price=15000, **flags):
        return self.reply(dict(state='ready', data=dict(DATA, price=price), price=99999), **flags)


class WireControl(unittest.IsolatedAsyncioTestCase):
    async def test_last_byte(self):
        web = Server()
        async with await asyncio.start_server(web.accept, '127.0.0.1', 0) as server:
            host, port = server.sockets[0].getsockname()
            web.url = f'http://{host}:{port}'
            gate, ready = web.reply(b'{}', hold=True, partial=True)
            async with asyncio.timeout(2):
                reader, writer = await asyncio.open_connection(host, port)
                try:
                    web.log.append({'kind': 'tool_started'})
                    writer.write(b'GET /A HTTP/1.1\r\nHost: localhost\r\n\r\n')
                    await ready.wait()
                    await reader.readuntil(b'\r\n\r\n')
                    self.assertEqual(await reader.readexactly(1), b'{')
                    self.assertEqual(web.requests[0][-1], web.log)
                    gate.set()
                    self.assertEqual(await reader.read(), b'}')
                    self.assertEqual(web.errors, [])
                finally:
                    gate.set()
                    writer.close()
                    await writer.wait_closed()


class Bench:
    async def asyncSetUp(self):
        self.web = Server()
        server = await asyncio.start_server(self.web.accept, '127.0.0.1', 0)
        self.web.url = 'http://127.0.0.1:%s' % server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.stop_server, server)
        self.kb = KnowledgeStore(':memory:')
        self.addCleanup(self.kb.close)
        self.assertIsNotNone(find_spec('agrobot.read_tools'), 'Нет agrobot.read_tools')
        from agrobot.read_tools import ReadSession
        self.session = ReadSession

    async def stop_server(self, server):
        server.close()
        for task in list(self.web.handlers):
            task.cancel()
        await asyncio.gather(*self.web.handlers, return_exceptions=True)
        await server.wait_closed()
        self.assertEqual(self.web.errors, [])

    @asynccontextmanager
    async def rig(self, name='A', cid='C1', *, tool=None, snapshot=None, wall=False, source='price', profile=True):
        async with asyncio.timeout(7), line(name) as (r, _):
            r.connect(local_dialogue)
            r.final['text'] = 'Какая справочная цена K-7 за июнь в рублях за тонну?'
            r.address = dict(ADDRESS, campaign_id=cid, contact_id='P1' if cid == 'C1' else 'P3')
            if snapshot is None:
                snapshot = dict(campaign_id=cid, manager_id='M1', manager_version=2, config_version=4,
                                snapshot_id='s' + name, kb_versions={'M1': 1, cid: 1}, profile=deepcopy(PROFILE),
                                blocks=campaign(0)['blocks'])
                snapshot['blocks']['actions']['tools'] = [tool or quote(self.web.url + '/' + cid, secret_ref=cid + '_API')]
                snapshot['blocks']['schema']['fields'].append(dict(key='sku', type='string'))
            if not profile:
                snapshot['profile']['skills'].clear()
            snapshot = dict(snapshot, source_id=source)
            r.snapshot = snapshot
            r.live = dict(skills=['price', 'stock'], tools=deepcopy(snapshot['blocks']['actions']['tools']))
            r.token, r.allowed, r.valid = TOKENS[0], True, True
            r.secrets, r.scopes = [], []
            r.on_start = r.on_secret = None
            r.offer = dict(price=14200, volume=35, vat='без НДС', status='confirmed', version=4)
            r.state['offer'] = deepcopy(r.offer)

            def live(campaign_id):
                r.scopes.append(campaign_id)
                return deepcopy(r.live)

            def secret(campaign_id, ref):
                r.secrets.append((campaign_id, ref))
                if r.on_secret:
                    r.on_secret()
                return r.token

            def journal(event):
                if event['kind'] == 'tool_started' and r.on_start:
                    r.on_start()
                self.web.log.append(deepcopy(event))
                return True

            def current(final, topic_id, address):
                return (r.valid and r.state['active'] and address == r.address and topic_id not in ('old', '')
                        and all(final.get(k) == r.state[k] for k in (*r.addr, 'revision', 'turn_id', 'playback_epoch')))

            start = time.monotonic()
            now = (lambda: int((time.monotonic() - start) * 1000)) if wall else (lambda: r.clock.now)
            r.reads = self.session(snapshot, self.kb, live=live, resolve_secret=secret,
                                   allowed_url=lambda url: r.allowed and url.startswith(self.web.url + '/'),
                                   journal=journal, current=current, clock_ms=now, dialogue=r.dialog, speech=r.session)
            try:
                yield r
            finally:
                r.tts.release.set()
                await r.reads.close()
                self.assertEqual(r.state['offer'], r.offer)
                self.assertEqual(r.state['card_version'], 4)
                for token in TOKENS:
                    self.assertNotIn(token, repr((self.web.log, r.dialog.trace, r.llm.calls, r.tts.calls)))

    def read(self, r, topic='price', **opts):
        args = dict(topic_id=topic, address=deepcopy(r.address), tool_id='quote', inputs=deepcopy(INPUT))
        return r.reads.read(opts.pop('final', deepcopy(r.final)), **(args | opts))

    def denied(self, out):
        self.assertIsNone(out['reference'], out)
        self.assertTrue(out['reason'], out)
        self.assertTrue(out['status'])
        self.assertIn('tool_call_id', out)

    def checked(self, out, price=15000):
        ref = out['reference']
        self.assertTrue(ref, out)
        self.assertTrue(out['tool_call_id'])
        for key, value in dict(DATA, price=price, tool_call_id=out['tool_call_id']).items():
            self.assertEqual(ref[key], value)
        self.assertTrue(ref['link'])
        self.assertNotIn('?', ref['link'])
        self.assertNotIn('99999', repr(ref))
        return out['tool_call_id']

    def starts(self, log=None):
        return [e for e in (self.web.log if log is None else log) if e['kind'] == 'tool_started']

    async def begin(self, r, topic='price', payload=True, **flags):
        gate, ready = self.web.reply(dict(state='ready', data=DATA) if payload else None, hold=True, **flags)
        task = asyncio.create_task(self.read(r, topic))
        self.addAsyncCleanup(self.drain, task, gate)
        await asyncio.wait_for(ready.wait(), 1)
        return task, gate

    async def drain(self, task, gate):
        gate.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class Transport(Bench, unittest.IsolatedAsyncioTestCase):
    async def test_pinned_wire(self):
        old, new = published(self, self.web.url)
        async with self.rig(snapshot=old) as a, self.rig('B', snapshot=new) as b:
            self.assertEqual((self.web.requests, a.secrets, b.secrets), ([], [], []))
            for r, value in ((a, 15000), (b, 13500)):
                self.web.ok(value)
                self.checked(await self.read(r), value)
                self.assertEqual(r.secrets, [('C1', 'C1_API')])
                self.assertEqual(set(r.scopes), {'C1'})
            get, post = self.web.requests
            self.assertEqual((get[:2], get[3]), (('GET', '/A?article=K-7'), b''))
            self.assertEqual((post[:2], json.loads(post[3])), (('POST', '/B'), {'code': 'K-7'}))
            self.assertTrue(post[2]['content-type'].startswith('application/json'))
            for req in (get, post):
                self.assertEqual(req[2]['authorization'], 'Bearer ' + TOKENS[0])
        async with self.rig('H', tool=quote(self.web.url + '/H', method='HEAD')) as r:
            self.web.ok()
            self.denied(await self.read(r))  # Нет тела — нет источника.
            self.assertEqual(self.web.requests[-1][:2], ('HEAD', '/H?article=K-7'))

    async def test_denials(self):
        for cause in ('profile', 'skill', 'missing', 'stub', 'url', 'secret_ref', 'blocked', 'secret',
                      'extra', 'absent', 'nan', 'consent', 'write', 'revoke', 'obsolete', 'journal'):
            with self.subTest(cause=cause):
                tool = quote(self.web.url + '/A', consent_required=True)
                if cause == 'write':
                    tool = dict(hook(), id='quote', url=tool['url'], inputs=['sku'], params={'article': 'sku'})
                async with self.rig(cause, tool=tool, profile=cause != 'profile') as r:
                    opts = dict(consent=True)
                    if cause == 'skill':
                        r.live['skills'].clear()
                    elif cause in ('missing', 'stub'):
                        r.live['tools'] = [] if cause == 'missing' else [dict(skill='price')]
                    elif cause in ('url', 'secret_ref'):
                        r.live['tools'][0][cause] += 'X'
                    elif cause == 'blocked':
                        r.allowed = False
                    elif cause == 'secret':
                        r.token = None
                    elif cause in ('extra', 'absent', 'nan'):
                        opts['inputs'] = {'extra': dict(INPUT, extra=5), 'absent': {}, 'nan': {'sku': float('nan')}}[cause]
                    elif cause == 'consent':
                        opts['consent'] = 1
                    elif cause == 'revoke':
                        r.on_secret = r.live['skills'].clear
                    elif cause == 'obsolete':
                        r.on_start = lambda: setattr(r, 'valid', False)
                    elif cause == 'journal':
                        def fail():
                            raise OSError('journal unavailable')
                        r.on_start = fail
                    before = deepcopy(r.snapshot)
                    self.denied(await self.read(r, **opts))
                    self.assertEqual(r.snapshot, before)
                    self.assertEqual((self.web.requests, r.tts.calls, r.wire.sent), ([], [], []))

    async def test_before_wire(self):
        async with self.rig() as r:
            for change in (dict(kind='partial'), dict(revision=2), dict(attempt_id='other')):
                self.denied(await self.read(r, final=r.final | change))
            self.denied(await self.read(r, address=dict(r.address, item_id='foreign')))
            self.assertEqual((self.starts(), self.web.requests), ([], []))
            task, gate = await self.begin(r)
            event, = self.starts(self.web.requests[0][-1])
            for k, v in dict(attempt_id='aA', campaign_id='C1', topic_id='price', turn_id='t1', revision=3,
                             address=r.address, config_version=4, manager_version=2, tool_id='quote', inputs=INPUT).items():
                self.assertEqual(event[k], v)
            duplicate = asyncio.create_task(self.read(r))
            gate.set()
            result, again = await asyncio.gather(task, duplicate)
            self.assertEqual(self.checked(result), event['tool_call_id'])
            self.assertIn(again['tool_call_id'], (None, event['tool_call_id']))
            self.assertEqual(self.starts(), [event])
            self.assertEqual(len(self.web.requests), 1)

    async def test_reverse_cancel(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                async with self.rig('X' + str(cancel)) as a, self.rig('Y' + str(cancel), 'C2') as b:
                    first, gate = await self.begin(a)
                    if cancel:
                        await a.reads.cancel('price')
                        await a.reads.cancel('price')
                    self.web.ok(13500)
                    second = self.checked(await self.read(b), 13500)
                    gate.set()
                    result = await first
                    if cancel:
                        self.denied(result)
                        self.assertFalse(a.tts.calls or a.wire.sent)
                    else:
                        self.checked(result)
                    self.assertNotEqual(result['tool_call_id'], second)
                    self.assertEqual(b.secrets, [('C2', 'C2_API')])
                    self.assertNotIn('15000', repr(b.tts.calls))
                    self.assertNotIn('13500', repr(a.tts.calls))

    async def test_retry(self):
        for cause in ('none', 'bounded', 'twice', 'revoked', 'obsolete'):
            with self.subTest(cause=cause):
                tool = quote(self.web.url + '/A', retry_policy='none' if cause == 'none' else 'bounded')
                async with self.rig(cause, tool=tool) as r:
                    base = len(self.web.requests)
                    start = len(self.starts())
                    task, gate = await self.begin(r, payload=False)
                    r.token = TOKENS[1]
                    if cause == 'revoked':
                        r.live['skills'].clear()
                    if cause == 'obsolete':
                        r.valid = False
                    if cause == 'bounded':
                        self.web.ok()
                    if cause == 'twice':
                        self.web.reply(None)
                    gate.set()
                    out = await task
                    count = 2 if cause in ('bounded', 'twice') else 1
                    ids = [e['tool_call_id'] for e in self.starts()[start:]]
                    self.assertEqual(len(ids), count)
                    self.assertEqual(len(set(ids)), count)
                    self.assertEqual([x[2]['authorization'] for x in self.web.requests[base:]],
                                     ['Bearer ' + t for t in TOKENS[:count]])
                    if cause == 'bounded':
                        self.assertEqual(self.checked(out), ids[-1])
                    else:
                        self.denied(out)
                    if cause == 'revoked':
                        r.live['skills'].append('price')
                        self.web.ok(15100)
                        self.checked(await self.read(r, 'new'), 15100)

    async def test_fresh(self):
        async with self.rig() as r:
            ids = []
            for num, price in enumerate((15000, 15270)):
                r.final['turn_id'] = r.state['turn_id'] = f't{num + 1}'
                r.token = TOKENS[num]
                self.web.ok(price)
                ids.append(self.checked(await self.read(r, f'price{num}'), price))
            self.assertNotEqual(*ids)
            self.assertEqual([x[2]['authorization'] for x in self.web.requests], ['Bearer ' + t for t in TOKENS])
            self.assertEqual([parse_qs(urlsplit(x[1]).query) for x in self.web.requests], [{'article': ['K-7']}] * 2)

    async def test_fail_closed(self):
        good = dict(data=DATA, state='ready')
        for i, (code, payload) in enumerate(((302, good), (503, good), (200, b'{'), (200, {}),
                (200, dict(good, state='failed')), (200, dict(good, data={}, price=15000)),
                (200, dict(good, data=dict(DATA, price=None))), (200, dict(good, data=dict(DATA, price=' '))),
                (200, dict(good, data=dict(DATA, resource='K-8'))), (200, dict(good, data=dict(DATA, period='май'))),
                (200, dict(good, data=dict(DATA, price=TOKENS[0]))), (500, dict(error=TOKENS[0])))):
            with self.subTest(index=i):
                async with self.rig(str(i), tool=quote(self.web.url + '/A', retry_policy='bounded')) as r:
                    self.web.reply(payload, code)
                    out = await self.read(r)
                    self.denied(out)
                    self.assertNotIn(TOKENS[0], repr(out))
                    self.assertEqual(len(self.web.requests), i + 1)
                    self.assertFalse(r.tts.calls or r.wire.sent)

    async def test_incomplete(self):
        for partial in (True, False):
            with self.subTest(partial=partial):
                async with self.rig(str(partial), wall=True) as r:
                    gate, ready = self.web.ok(hold=True, partial=partial)
                    start = time.monotonic()
                    task = asyncio.create_task(self.read(r, timeout_ms=180))
                    try:
                        await asyncio.wait_for(ready.wait(), 1)
                        out = await asyncio.wait_for(task, .7)
                        self.assertGreaterEqual(time.monotonic() - start, .17)
                        self.denied(out)
                        self.assertIn('timeout', (out['status'], out['reason']))
                    finally:
                        gate.set()
                    await asyncio.sleep(.02)
                    self.assertFalse(r.tts.calls or r.wire.sent)
                    self.assertIsNone(out['reference'])
