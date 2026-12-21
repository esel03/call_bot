"""30/03–04,06 · R-012, R-038: адрес позиции, границы артикула и месяц."""
import asyncio
import unittest
from contextlib import closing
from itertools import product
from urllib.parse import parse_qs, urlsplit

import test_read_projection30 as projection
from agrobot.knowledge import KnowledgeStore
from test_read_dialogue30 import doc, raw
from test_read_tools30 import ADDRESS, Bench, DATA, quote


class Address(Bench, unittest.IsolatedAsyncioTestCase):
    output_observed = projection.Projection.output_observed

    async def test_address_deduplication(self):
        rows = {'K-7': 15000, 'K-8': 13500}
        addresses = {sku: dict(ADDRESS, item_id='lot' + sku[-1]) for sku in rows}
        fragments = {sku: f'{sku} июнь {price} руб/т' for sku, price in rows.items()}
        self.kb.publish('campaign', 'C1', 0, [doc('\n\n'.join(fragments.values()))])
        session = self.session

        def two_positions(*args, current, **kwargs):
            # У владельца хода актуальны обе позиции одной карточки.
            def valid(final, topic, address):
                return address in addresses.values() and current(final, topic, ADDRESS)
            return session(*args, current=valid, **kwargs)

        self.session = two_positions
        orders = (tuple(rows), tuple(reversed(rows)))
        for source, order, other_topic in product(('rest', 'kb'), orders, ('compare', 'price')):
            with self.subTest(source=source, order=order, other_topic=other_topic):
                self.web.queue = asyncio.Queue()
                start, log = len(self.web.requests), len(self.web.log)
                async with self.rig() as r:
                    r.final['text'] = 'Сравните цены K-7 и K-8'
                    r.state['can_speak'] = False
                    results = []
                    for sku, topic in zip((*order, order[0]), ('price', other_topic, 'price')):
                        address = addresses[sku].copy()
                        if source == 'rest':
                            self.web.reply(dict(state='ready', data=dict(DATA, resource=sku, price=rows[sku])))
                            result = await self.read(r, topic, address=address, inputs={'sku': sku})
                        else:
                            result = await r.reads.lookup(r.final, topic_id=topic, address=address,
                                                          query=sku, commercial=True)
                        results.append(result)
                    first, second, duplicate = results
                    self.denied(duplicate)
                    self.assertEqual(duplicate['reason'], 'duplicate_or_stale')
                    self.assertTrue(first['reference'], first)
                    self.assertTrue(second['reference'], second)
                    events = self.web.log[log:]
                    requests = self.web.requests[start:]
                    refs = [first['reference'], second['reference']]
                    for sku, ref in zip(order, refs):
                        self.assertEqual((ref['resource'], int(ref['price'])), (sku, rows[sku]))
                    if source == 'rest':
                        self.assertEqual([parse_qs(urlsplit(req[1]).query) for req in requests],
                                         [{'article': [sku]} for sku in order])
                        ids = [first['tool_call_id'], second['tool_call_id']]
                        self.assertTrue(all(ids))
                        self.assertNotEqual(*ids)
                        self.assertNotEqual(refs[0]['link'], refs[1]['link'])
                        self.assertEqual([ref['tool_call_id'] for ref in refs], ids)
                        self.assertEqual([(e['kind'], e['address'], e['tool_call_id']) for e in events],
                                         [(kind, addresses[sku], call) for sku, call in zip(order, ids)
                                          for kind in ('tool_started', 'tool_sent', 'tool_finished')])
                        events = events[2::3]
                    else:
                        self.assertFalse(requests)
                        self.assertEqual([ref['fragment'] for ref in refs], [fragments[k] for k in order])
                        self.assertNotEqual(refs[0]['locator'], refs[1]['locator'])
                        self.assertEqual([e['kind'] for e in events], ['knowledge_found'] * 2)
                    self.assertEqual([(e['address'], e['reference']) for e in events],
                                     [(addresses[k], ref) for k, ref in zip(order, refs)])
                    await self.output_observed(r)
                    self.assertEqual(len(r.tts.calls), 2)
                    for sku in order:
                        self.assertEqual(sum(sku in text and str(rows[sku]) in text.replace(' ', '')
                                             for text in r.tts.calls), 1)
                    self.assertEqual([pcm for _, pcm in r.wire.sent], [raw(31), raw(32)] * 2)

    async def check_answer(self, source, question, sku, month, allowed):
        row = dict(DATA, resource=sku, period=month)
        if source == 'stock':
            del row['price']
            row['stock'] = 5
        paths = {key: 'data.' + key for key in row}
        tool = quote(self.web.url + '/prices', result_paths=dict(paths, status='state'))
        fragment = f'{sku} {month} 15000 руб/т'
        start, log = len(self.web.requests), len(self.web.log)
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc(fragment)])
            async with self.rig(tool=tool) as r:
                r.final['text'] = question
                r.state['can_speak'] = False
                if source == 'kb':
                    out = await r.reads.lookup(r.final, topic_id='price', address=r.address,
                                               query=sku, commercial=True)
                    self.assertEqual(len(self.web.requests), start)
                else:
                    self.web.reply(dict(state='ready', data=row))
                    out = await self.read(r, inputs={'sku': sku})
                    request, = self.web.requests[start:]
                    self.assertEqual(parse_qs(urlsplit(request[1]).query), {'article': [sku]})
                await self.output_observed(r)
                events = self.web.log[log:]
                ref = out['reference']
                if source != 'kb':
                    self.assertEqual([e['kind'] for e in events], ['tool_started', 'tool_sent', 'tool_finished'])
                    self.assertEqual(events[-1]['tool_call_id'], out['tool_call_id'])
                    self.assertEqual(events[-1]['reference'], ref)
                pcm = [frame for _, frame in r.wire.sent]
                if not allowed:
                    self.assertEqual((ref, [e['reference'] for e in events if e.get('reference') is not None],
                                      r.tts.calls, len(pcm)), (None, [], [], 0))
                    self.denied(out)
                    if source != 'kb':
                        self.assertEqual(events[-1]['reason'], out['reason'])
                    return
                self.assertTrue(ref, out)
                self.assertEqual((ref['resource'], ref['period']), (sku, month))
                if source == 'kb':
                    self.assertEqual((ref['fragment'], ref['owner_id'], ref['document_id']),
                                     (fragment, 'C1', 'price'))
                    self.assertEqual([(e['kind'], e['reference']) for e in events], [('knowledge_found', ref)])
                else:
                    self.assertTrue(ref['link'])
                    self.assertEqual({key: ref[key] for key in row}, row)
                self.assertEqual(pcm, [raw(31), raw(32)])
                self.assertEqual(len(r.tts.calls), 1)
                for token in (sku, month, '5' if source == 'stock' else '15000'):
                    self.assertIn(token, r.tts.calls[0].replace(' ', ''))

    async def test_resource_token_boundary(self):
        cases = [('K-7', 'K-7', True), ('K-7.', 'K-7', True), ('K-7.1', 'K-7.1', True),
                 ('K-7.1.', 'K-7.1', True), ('K-7.1', 'K-7', False), ('A.K-7', 'K-7', False)]
        for source, (mention, sku, allowed) in product(('rest', 'kb'), cases):
            with self.subTest(source=source, mention=mention, sku=sku):
                question = f'Какая цена {mention} за июнь?'
                await self.check_answer(source, question, sku, 'июнь', allowed)

    async def test_period_inflection(self):
        forms = {'май': 'в мае', 'июнь': 'в июне'}
        for source, month in product(('rest', 'stock', 'kb'), forms):
            for requested in (None, 'май', 'июнь'):
                for phrase in (('',) if not requested else ('за ' + requested, forms[requested])):
                    with self.subTest(source=source, phrase=phrase, returned=month):
                        subject = 'Какое наличие' if source == 'stock' else 'Какая цена'
                        question = f'{subject} K-7 {phrase}'.rstrip() + '?'
                        await self.check_answer(source, question, 'K-7', month, requested in (None, month))
