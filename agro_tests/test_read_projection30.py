"""30/06 · R-038, R-095 · Имя выхода не меняет смысл объявленного пути."""
import asyncio
import unittest
from itertools import product
from urllib.parse import parse_qs, urlsplit

import test_read_regress30 as prior
from test_read_dialogue30 import doc
from test_read_tools30 import Bench, DATA, published, quote


class Projection(Bench, unittest.IsolatedAsyncioTestCase):
    output = prior.ReadRegress.output

    def finished(self, result):
        event = self.web.log[-1]
        self.assertEqual((event['kind'], event['tool_call_id']), ('tool_finished', result['tool_call_id']))
        self.assertEqual(event['reference'], result['reference'])
        if result['reference'] is None:
            self.assertEqual(event['reason'], result['reason'])
        return event

    async def test_output_resource_identity(self):
        for selector, label in product(('sku', 'model'), ('resource', 'model', 'product_code')):
            snap, _ = published(self, self.web.url)
            tool, = snap['blocks']['actions']['tools']
            if selector != 'sku':
                snap['blocks']['schema']['fields'].append(dict(key=selector, type='string'))
                tool.update(inputs=[selector], params={'article': selector})
            paths = tool['result_paths']
            paths[label] = paths.pop('resource')
            for requested, returned in product(('K-7', 'K-8'), repeat=2):
                with self.subTest(selector=selector, label=label, requested=requested, returned=returned):
                    async with self.rig(snapshot=snap) as r:
                        r.final['text'] = 'Сравните цены K-7 и K-8 за июнь.'
                        r.state['can_speak'] = False
                        self.web.reply(dict(state='ready', data=dict(DATA, resource=returned)))
                        result = await self.read(r, inputs={selector: requested})
                        self.assertEqual(parse_qs(urlsplit(self.web.requests[-1][1]).query), {'article': [requested]})
                        end = self.finished(result)
                        await self.output_observed(r)
                        if requested != returned:
                            self.assertEqual((result['reference'], end['reference'], r.tts.calls, len(r.wire.sent)),
                                             (None, None, [], 0))
                            self.denied(result)
                        else:
                            ref = result['reference']
                            self.assertEqual((ref['resource'], ref['price'], ref['tool_call_id']),
                                             (requested, 15000, result['tool_call_id']))
                            self.assertTrue(ref['link'])
                            self.assertIn(requested, r.tts.calls[0])
                            self.assertIn('15000', r.tts.calls[0].replace(' ', ''))
                            self.assertEqual(len(r.wire.sent), 2)

    async def output_observed(self, r):
        self.assertFalse(r.tts.calls or r.wire.sent)
        r.state['can_speak'] = True
        for _ in range(8):
            await asyncio.sleep(.015)
            await r.clock.advance(30)

    async def test_output_fact_projection(self):
        text = 'K-7 июнь 15000 руб/т'
        self.kb.publish('campaign', 'C1', 0, [doc(text)])
        cases = {'equal': dict(price=15000), 'resource': dict(resource='K-8'),
                 'period': dict(period='май'), 'unit': dict(unit='руб/кг'),
                 'cancel': {}, 'revision': {}, 'sessions': {}, 'conflict': {}}
        for label in ('price', 'цена', 'tariff'):
            tool = quote(self.web.url + '/prices')
            paths = tool['result_paths']
            paths[label] = paths.pop('price')
            paths['stock'] = 'data.stock'
            for mode, api_first in product(cases, (True, False)):
                with self.subTest(label=label, mode=mode, api_first=api_first):
                    row = dict(DATA, price=13500, stock=0) | cases[mode]
                    async with self.rig(tool=tool) as r, self.rig('B', tool=tool) as peer:
                        dest = peer if mode == 'sessions' else r
                        for line in (r, dest):
                            line.final['text'] = 'Сравните цены K-7 и K-8.'
                            line.state['can_speak'] = False

                        async def request(line, api):
                            if api:
                                self.web.reply(dict(state='ready', data=row, price=15000))
                                result = await self.read(line, 'api', inputs={'sku': row['resource']})
                                self.finished(result)
                                return result
                            return await line.reads.lookup(line.final, topic_id='kb', address=line.address,
                                                           query='K-7', commercial=True)

                        first = await request(r, api_first)
                        self.assertEqual(first['status'], 'ok', first)
                        if mode == 'cancel':
                            await r.reads.cancel('api' if api_first else 'kb')
                        if mode == 'revision':
                            r.state['revision'] += 1
                            self.denied(await self.read(r, 'obsolete'))
                            await self.output(r, 0)
                            r.state.update(turn_id='t2', can_speak=False)
                            r.final.update(turn_id='t2', revision=r.state['revision'])
                        second = await request(dest, not api_first)
                        if mode == 'conflict':
                            await self.output_observed(r)
                            self.assertEqual((second['reason'], second['reference'], r.tts.calls, len(r.wire.sent)),
                                             ('conflict_or_stale', None, [], 0))
                            continue
                        self.assertEqual(second['status'], 'ok', second)
                        api, kb = (first, second) if api_first else (second, first)
                        self.assertEqual(kb['reference']['fragment'], text)
                        self.assertNotIn('name', kb['reference'])
                        ref = api['reference']
                        for key in ('resource', 'period', 'unit', 'stock'):
                            self.assertEqual(ref[key], row[key])
                        self.assertEqual(ref.get(label, ref.get('price')), row['price'])
                        self.assertEqual(ref['tool_call_id'], api['tool_call_id'])
                        if mode == 'sessions':
                            await self.output(r, 1)
                            self.assertIn('13500' if api_first else '15000', r.tts.calls[0].replace(' ', ''))
                        if mode in ('cancel', 'revision', 'sessions'):
                            await self.output(dest, 1)
                            self.assertIn('15000' if api_first else '13500', dest.tts.calls[0].replace(' ', ''))
                        else:
                            await self.output(dest, 2)
                            self.assertIn(text, ' '.join(dest.tts.calls))
                            self.assertCountEqual([str(row['price']), '15000'],
                                                  [p for s in dest.tts.calls for p in ('15000', '13500')
                                                   if p in s.replace(' ', '')])
            with self.subTest(label=label, mode='late'):
                async with self.rig(tool=tool) as r:
                    payload = dict(state='ready', data=dict(DATA, price=13500, stock=0))
                    gate, ready = self.web.reply(payload, hold=True, partial=True)
                    task = asyncio.create_task(self.read(r, 'late'))
                    try:
                        await asyncio.wait_for(ready.wait(), 1)
                        await r.reads.cancel('late')
                    finally:
                        gate.set()
                    late = await task
                    self.denied(late)
                    self.assertEqual(late['reason'], 'cancelled')
                    self.finished(late)
                    fresh = await r.reads.lookup(r.final, topic_id='fresh', address=r.address,
                                                 query='K-7', commercial=True)
                    self.assertEqual(fresh['reference']['fragment'], text)
                    await self.output(r, 1)
                    self.assertIn(text, r.tts.calls[0])
