"""30/06–07 · R-038, R-095, R-085: адрес, столбец цены и последний байт."""
import asyncio
import json
import unittest
from contextlib import closing
from itertools import product
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import test_read_qualifiers30 as q
from agrobot.knowledge import KnowledgeStore
from test_read_dialogue30 import doc, raw
from test_read_mentions30 import ADDRESSES, MONTHS, ORDERS, SOURCES
from test_read_tools30 import ADDRESS, Bench, DATA, published


class Edges(Bench, unittest.IsolatedAsyncioTestCase):
    output_observed = q.Qualifiers.output_observed

    async def asyncSetUp(self):
        await super().asyncSetUp()
        session = self.session

        def two_items(*args, current, **kwargs):
            def valid(final, topic, address):
                return address in ADDRESSES and current(final, topic, ADDRESS)
            return session(*args, current=valid, **kwargs)

        self.session = two_items

    async def test_numeric_mention_anchors(self):
        snap, _ = published(self, self.web.url)
        fields = snap['blocks']['schema']['fields']
        next(f for f in fields if f['key'] == 'sku')['type'] = 'number'
        for source, mentions, answers in product(SOURCES, ORDERS, ORDERS):
            for months, suffix, wrong in ((('май', 'май'), '', None), (MONTHS, '', None),
                                          (MONTHS, '', 0), (MONTHS, '', 1),
                                          (MONTHS, ' за 1 т', None), (MONTHS, ' за 25 кг', None)):
                codes = (7, 8) if source == 'rest' else ('7', '8')
                question = 'Сравните цену ' + ' и '.join(
                    f'артикула {codes[i]} за {months[i]}{suffix}' for i in mentions)
                with self.subTest(source=source, question=question, answers=answers, wrong=wrong):
                    rows = [dict(DATA, resource=codes[i], period=months[1-i if i == wrong else i],
                                 price=(15000, 13500)[i]) for i in range(2)]
                    await self.numeric_pair(snap, source, question, rows, answers, wrong)

    async def numeric_pair(self, snap, source, question, rows, answers, wrong):
        fragments = ['{resource} {period} {price} {unit}'.format(**row) for row in rows]
        self.web.log.clear()
        self.web.requests.clear()
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc('\n\n'.join(fragments))])
            async with self.rig(snapshot=snap if source == 'rest' else None) as r:
                r.final['text'] = question
                r.state['can_speak'] = False
                results = {}
                for i in answers:
                    sku = rows[i]['resource']
                    address = ADDRESSES[i].copy()
                    if source == 'rest':
                        self.web.reply(dict(state='ready', data=rows[i]))
                        results[i] = await self.read(r, address=address, inputs={'sku': sku})
                    else:
                        results[i] = await r.reads.lookup(r.final, topic_id='price', address=address,
                                                          query=sku, commercial=True)
                await self.output_observed(r)
                allowed = [i for i in answers if i != wrong]
                self.assertEqual([parse_qs(urlsplit(req[1]).query) for req in self.web.requests],
                                 [{'article': [str(rows[i]['resource'])]} for i in answers]
                                 if source == 'rest' else [])
                logged = [(e['address'], e['reference']) for e in self.web.log if e.get('reference')]
                self.assertEqual(([i for i in answers if results[i]['reference']],
                                  [a for a, _ in logged], len(r.tts.calls), len(r.wire.sent)),
                                 (allowed, [ADDRESSES[i] for i in allowed], len(allowed), 2 * len(allowed)))
                self.assertEqual([ref for _, ref in logged], [results[i]['reference'] for i in allowed])
                self.assertEqual([frame for _, frame in r.wire.sent], [raw(31), raw(32)] * len(allowed))
                if wrong is not None:
                    self.denied(results[wrong])
                for i in allowed:
                    ref = results[i]['reference']
                    row = rows[i]
                    phrases = [text for text in r.tts.calls if str(row['price']) in text.replace(' ', '')]
                    self.assertEqual(len(phrases), 1, r.tts.calls)
                    phrase = phrases[0]
                    self.assertEqual(results[i]['status'], 'ok')
                    self.assertEqual((ref['resource'], ref['period'], int(ref['price']), ref['unit']),
                                     (row['resource'], row['period'], row['price'], row['unit']))
                    if source == 'kb':
                        self.assertEqual((ref['fragment'], ref['owner_id'], phrase),
                                         (fragments[i], 'C1', fragments[i]))
                    else:
                        self.assertEqual(ref['tool_call_id'], results[i]['tool_call_id'])
                        self.assertTrue(ref['link'])
                        self.assertIn(f"{row['resource']} {row['period']}", phrase)
                        self.assertIn(row['unit'], phrase)

    async def test_intra_mention_conjunction(self):
        for source, mentions, answers in product(SOURCES, ORDERS, q.ORDERS):
            for conjunction, wrong in product(('', ' и'), (None, 0, 1)):
                currencies = ('EUR', 'USD')
                question = 'Сравните цену ' + ' с ценой '.join(
                    f"{q.SKUS[i]} за {MONTHS[i]}{conjunction if i == mentions[0] else ''} в {currencies[i]}"
                    for i in mentions)
                with self.subTest(source=source, question=question, answers=answers, wrong=wrong):
                    rows = {k: dict(DATA, resource=k, period=MONTHS[i],
                                    unit=currencies[1-i if i == wrong else i] + '/т')
                            for i, k in enumerate(q.SKUS)}
                    rejected = set() if wrong is None else {q.SKUS[wrong]}
                    await q.Qualifiers.check_rows(self, source, question, rows, answers, rejected)

    async def test_csv_price_column(self):
        for name, price in product(('Колос', '123'), ('', '0', '15000')):
            with self.subTest(name=name, price=price):
                await self.csv_lookup(name, price)
        for api_first, api_price in product((False, True), (15000, 13500)):
            with self.subTest(api_first=api_first, api_price=api_price):
                await self.csv_lookup('123', '15000', api_first, api_price)

    async def csv_lookup(self, name, price, api_first=False, api_price=None):
        fragment = f'K-7,июнь,{name},{price},руб/т'
        content = 'resource,period,name,price,unit\n' + fragment
        self.web.log.clear()
        self.web.requests.clear()
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc(content, 'csv')])
            async with self.rig() as r:
                r.state['can_speak'] = False
                if api_first:
                    self.web.ok(api_price)
                    api = await self.read(r, 'api')
                result = await r.reads.lookup(r.final, topic_id='kb', address=r.address,
                                              query='K-7', commercial=True)
                if api_price is not None and not api_first:
                    self.web.ok(api_price)
                    api = await self.read(r, 'api')
                await self.output_observed(r)
                self.assertEqual(len(self.web.requests), int(api_price is not None))
                logged = [e['reference'] for e in self.web.log if e['kind'] == 'knowledge_found']
                if not price:
                    self.assertEqual((result['reference'], logged, r.tts.calls, r.wire.sent), (None, [], [], []))
                    self.denied(result)
                    return
                if api_price is not None:
                    first, second = (api, result) if api_first else (result, api)
                    self.assertEqual(first['status'], 'ok')
                    if api_price != int(price):
                        self.assertEqual((second['reason'], second['reference'], r.tts.calls, r.wire.sent),
                                         ('conflict_or_stale', None, [], []))
                        return
                    self.checked(api, api_price)
                self.assertEqual(result['status'], 'ok', result)
                ref = result['reference']
                self.assertEqual(logged, [ref])
                self.assertEqual((ref['fragment'], ref['locator'], ref['owner_id'], ref['document_id']),
                                 (fragment, 'row:2', 'C1', 'price'))
                self.assertEqual((ref.get('name'), str(ref['price']), ref['resource'], ref['period'], ref['unit']),
                                 (name, price, 'K-7', 'июнь', 'руб/т'))
                count = 1 if api_price is None else 2
                self.assertEqual((len(r.tts.calls), r.tts.calls.count(fragment)), (count, 1))
                self.assertEqual([frame for _, frame in r.wire.sent], [raw(31), raw(32)] * count)

    async def test_response_completion_time(self):
        for received, wake, cancel in ((2990, 2990, False), (2990, 3000, False), (2990, 3010, False),
                                       (3000, 3000, False), (3010, 3010, False), (2990, 3000, True)):
            with self.subTest(received=received, wake=wake, cancel=cancel):
                await self.timed_body(received, wake, cancel)

    async def timed_body(self, received, wake, cancel):
        self.web.log.clear()
        self.web.requests.clear()
        async with self.rig() as r:
            r.state['can_speak'] = False
            r.clock.now = 500
            body = json.dumps(dict(state='ready', data=DATA)).encode()
            self.web.reply(body)
            original = asyncio.StreamReader.readexactly
            completions = []

            async def observe(reader, size):
                data = await original(reader, size)
                if data == body:
                    # Байты не меняем. До следующего оборота цикла часы видит задача чтения.
                    r.clock.now = 500 + received
                    completions.append(asyncio.current_task())
                    asyncio.get_running_loop().call_soon(setattr, r.clock, 'now', 500 + wake)
                return data

            with patch.object(asyncio.StreamReader, 'readexactly', observe):
                result = await self.read(r)
            self.assertEqual(len(completions), 1)
            self.assertTrue(completions[0].done())
            self.assertEqual(r.clock.now, 500 + wake)
            if cancel:
                await r.reads.cancel('price')
            await self.output_observed(r)
            self.assertEqual(len(self.web.requests), 1)
            self.assertEqual([e['kind'] for e in self.web.log], ['tool_started', 'tool_sent', 'tool_finished'])
            start, sent, end = self.web.log
            self.assertEqual((sent['sent_ms'], sent['deadline_ms']), (500, 3500))
            self.assertEqual({e['tool_call_id'] for e in (start, sent, end)}, {result['tool_call_id']})
            self.assertEqual((end['reference'], end['reason']), (result['reference'], result['reason']))
            if received < 3000:
                self.checked(result)
                if not cancel:
                    self.assertEqual(len(r.tts.calls), 1)
                    self.assertIn('15000', r.tts.calls[0].replace(' ', ''))
                    self.assertEqual([frame for _, frame in r.wire.sent], [raw(31), raw(32)])
                    return
            else:
                self.denied(result)
                self.assertEqual(result['reason'], 'timeout')
            self.assertEqual((r.tts.calls, r.wire.sent), ([], []))
