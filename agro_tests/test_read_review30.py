"""Этап 30, первое ревью: публикация → чтение → фактическая речь."""
import asyncio
import json
import time
import unittest
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

from agrobot import local_dialogue
from agrobot.publication import PublicationStore
from test_local_dialogue import line
from test_read_tools30 import ADDRESS, DATA, PROFILE, Bench, campaign, changes, manager, published, quote
from test_read_dialogue30 import C1, C2, WAIT, doc, frames, raw, until


class ReadReview(Bench, unittest.IsolatedAsyncioTestCase):
    async def test_published_source(self):
        live = dict(dids=PROFILE['dids'], skills=PROFILE['skills'], blocked=False,
                    attempts={}, jobs={}, kb_versions={'M1': 1, 'C1': 1, 'C2': 1})
        later = 'K-7 июнь Лён 16200 руб/т'
        self.kb.publish('manager', 'M1', 0, [doc('K-7 июнь Общий 99999 руб/т')])
        self.kb.publish('campaign', 'C1', 0, [doc(C1), doc(later, key='next')])
        self.kb.publish('campaign', 'C2', 0, [doc(C2), doc(C1, key='next')])

        def assigned(version, key, second=False):
            c = campaign(version, second=second)
            c['blocks']['dialogue'].update(knowledge_base=key, source_id=key)
            return c

        with closing(PublicationStore(':memory:')) as db:
            def apply(delta, key):
                preview = db.preview('A', delta, live)
                self.assertFalse(preview['errors'])
                self.assertEqual(db.publish('A', key, preview['token'], live)['status'], 'config_published')

            def admit(cid):
                return db.confirm(db.reserve('A', cid, live=live), live)

            initial = changes(manager(0), assigned(0, 'price'))
            initial['campaigns']['C2'] = assigned(0, 'price', True)
            apply(initial, 'first')
            old, peer = admit('C1'), admit('C2')
            apply(changes(c=assigned(1, 'next')), 'move')
            new = admit('C1')
            self.assertEqual(db.snapshot('A', old['snapshot_id']), old)
            self.assertEqual((old['config_version'], new['config_version']), (1, 2))

        # Bench.rig обогащает снимок вручную; здесь передаём ровно результат confirm.
        for snap, cid, key, text in ((old, 'C1', 'price', C1), (peer, 'C2', 'price', C2),
                                     (new, 'C1', 'next', later)):
            with self.subTest(cid=cid, key=key):
                address = dict(ADDRESS, campaign_id=cid, contact_id='P1' if cid == 'C1' else 'P3')
                async with line(cid) as (r, _):
                    r.connect(local_dialogue)
                    r.final['text'] = 'Какая цена K-7 за июнь в рублях за тонну?'
                    reads = self.session(snap, self.kb, live=lambda _: {}, resolve_secret=lambda *_: None,
                                         allowed_url=lambda _: False, journal=lambda _: True,
                                         current=lambda f, t, a: f == r.final and t == 'price' and a == address,
                                         clock_ms=lambda: r.clock.now, dialogue=r.dialog, speech=r.session)
                    try:
                        out = await reads.lookup(r.final, topic_id='price', address=address,
                                                 query='K-7', commercial=True)
                        ref = out['reference']
                        self.assertTrue(ref, out)
                        self.assertEqual((ref['owner_id'], ref['document_id'], ref['version'], ref['fragment']),
                                         (cid, key, 1, text))
                        self.assertEqual(await frames(r), [raw(31), raw(32)])
                        self.assertIn(text, r.tts.calls[0])
                    finally:
                        await reads.close()

    async def test_input_shape(self):
        for snap, method, param in zip(published(self, self.web.url), ('GET', 'POST'), ('article', 'code')):
            for value in ('K-7', [], ['K-7', 'K-8'], '  ', 7):
                with self.subTest(method=method, sku=value):
                    async with self.rig(snapshot=snap) as r:
                        before = len(self.starts()), len(self.web.requests)
                        self.web.ok()
                        out = await self.read(r, inputs={'sku': value})
                        if not self.web.queue.empty():
                            self.web.queue.get_nowait()  # Неиспользованный ответ при отказе.
                        if value == 'K-7':
                            self.checked(out)
                            verb, path, _, body, _ = self.web.requests[-1]
                            self.assertEqual(verb, method)
                            if verb == 'GET':
                                self.assertEqual(parse_qs(urlsplit(path).query), {param: [value]})
                            else:
                                self.assertEqual(json.loads(body), {param: value})
                        else:
                            self.assertEqual((len(self.starts()), len(self.web.requests)), before,
                                             [(x[1], x[3]) for x in self.web.requests[before[1]:]])
                            self.denied(out)
                            self.assertFalse(r.tts.calls or r.wire.sent)

    async def test_resource_binding(self):
        snap, _ = published(self, self.web.url)
        tool, = snap['blocks']['actions']['tools']
        tool.update(inputs=['model'], params={'article': 'model'})
        snap['blocks']['schema']['fields'].append(dict(key='model', type='string'))
        for requested in ('K-7', 'K-8'):
            for returned in ('K-7', 'K-8'):
                with self.subTest(requested=requested, returned=returned):
                    async with self.rig(snapshot=snap) as r:
                        r.final['text'] = 'Сравните K-7 и K-8'
                        self.web.reply(dict(state='ready', data=dict(DATA, resource=returned)))
                        out = await self.read(r, inputs={'model': requested})
                        self.assertEqual(parse_qs(urlsplit(self.web.requests[-1][1]).query), {'article': [requested]})
                        if requested == returned:
                            self.assertEqual(out['reference']['resource'], requested)
                            await frames(r)
                            self.assertIn(requested, r.tts.calls[0])
                        else:
                            self.denied(out)
                            self.assertIsNone(self.web.log[-1]['reference'])
                            self.assertFalse(r.tts.calls or r.wire.sent)

    async def test_reference_conflicts(self):
        for priced in (False, True):
            tool = quote(self.web.url + '/stock')
            tool['result_paths']['stock'] = 'data.stock'
            base = DATA.copy()
            if not priced:
                del base['price'], tool['result_paths']['price']
            for stock, prior, resource in ((5, 5, 'K-7'), (5, 0, 'K-8'), (5, 0, 'K-7'), (0, 5, 'K-7')):
                with self.subTest(price=priced, stock=stock, prior=prior, resource=resource):
                    async with self.rig(tool=tool) as r:
                        r.final['text'] = 'Какое наличие K-7 за июнь?'
                        r.state['references'] = [dict(base, resource=resource, stock=prior,
                                                      link=resource + ':prior', tool_call_id='prior')]
                        self.web.reply(dict(state='ready', data=dict(base, stock=stock)))
                        out = await self.read(r)
                        if stock != prior and resource == 'K-7':
                            self.denied(out)
                            self.assertIsNone(self.web.log[-1]['reference'])
                            self.assertFalse(r.tts.calls or r.wire.sent)
                        else:
                            self.assertEqual(out['reference']['stock'], stock)
                            await frames(r)
                            self.assertRegex(r.tts.calls[0], rf'\b{stock}\b')

    async def test_secret_rotation(self):
        tool = quote(self.web.url + '/A')
        tool['result_paths']['note'] = 'data.note'
        async with self.rig(tool=tool) as r:
            old, new = 'syntheticOld30', 'syntheticNew30'
            r.token = old
            self.web.reply(dict(state='ready', data=dict(DATA, note='склад')))
            self.checked(await self.read(r))
            await frames(r)
            self.assertIn('склад', r.tts.calls[0])
            r.final['turn_id'] = r.state['turn_id'] = 't2'
            r.token = new
            self.web.reply(dict(state='ready', data=dict(DATA, note='склад ' + old)))
            out = await self.read(r)
            self.assertEqual([x[2]['authorization'] for x in self.web.requests], ['Bearer ' + old, 'Bearer ' + new])
            await r.clock.advance(100)
            await asyncio.sleep(.05)
            sinks = dict(result=out, journal=self.web.log, speech=r.tts.calls, model=r.llm.calls, trace=r.dialog.trace)
            self.assertEqual([k for k, v in sinks.items() if old in repr(v) or new in repr(v)], [])

    async def test_prompt_contention(self):
        for outcome in ('cancel', 'reply', 'pending'):
            with self.subTest(outcome=outcome):
                async with self.rig() as r:
                    first, one = await self.begin(r, 'first')
                    second, two = await self.begin(r, 'second')
                    # Оба пробуждения 10 мс должны попасть в один оборот цикла.
                    r.clock.now = 1001
                    time.sleep(.025)
                    await until(lambda: bool(r.wire.sent))
                    self.assertEqual(r.tts.calls, [WAIT])
                    if outcome == 'cancel':
                        await r.reads.cancel('second')
                        self.denied(await second)
                    elif outcome == 'reply':
                        two.set()
                        self.checked(await second)
                    await r.clock.advance(20)
                    await until(lambda: len(r.wire.sent) >= 2)
                    for _ in range(10):
                        await r.clock.advance(30)
                        await asyncio.sleep(.015)
                    self.assertFalse(first.done())
                    self.assertEqual(second.done(), outcome != 'pending')
                    count = 2 if outcome == 'pending' else 1
                    self.assertEqual(r.tts.calls.count(WAIT), count)
                    if outcome == 'reply':
                        self.assertIn('15000', r.tts.calls[-1].replace(' ', ''))
                    expected = 1 if outcome == 'cancel' else 2
                    self.assertEqual([data for _, data in r.wire.sent], [raw(31), raw(32)] * expected)
                    commits = [e.response_id for e in r.pipe.stats().trace if e.kind == 'commit']
                    self.assertEqual(len(set(commits)), expected)
                    if expected == 2:
                        self.assertLess(r.wire.sent[1][0], r.wire.sent[2][0])
                    one.set()
                    two.set()
                    await asyncio.gather(first, second)
