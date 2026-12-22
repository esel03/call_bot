"""30/06 · R-038, R-095, AC-F-10: адреса двух упоминаний и двух источников."""
import unittest
from contextlib import closing
from itertools import product

import test_read_edges30 as edges
from agrobot.knowledge import KnowledgeStore
from test_read_dialogue30 import doc, raw
from test_read_mentions30 import ADDRESSES, MONTHS, ORDERS, SOURCES
from test_read_tools30 import ADDRESS, Bench, DATA, quote


class Pairs(Bench, unittest.IsolatedAsyncioTestCase):
    output_observed = edges.Edges.output_observed

    async def asyncSetUp(self):
        await super().asyncSetUp()
        session = self.session

        def two_items(*args, current, **kwargs):
            def valid(final, topic, address):
                return address in ADDRESSES and current(final, topic, ADDRESS)
            return session(*args, current=valid, **kwargs)

        self.session = two_items

    async def test_alphabetic_mention_anchors(self):
        for source in SOURCES:
            with self.subTest(source=source, control='same period'):
                rows = [dict(DATA, resource='ABC'), dict(DATA, resource='XYZ', price=13500)]
                await edges.Edges.numeric_pair(self, None, source,
                    'Сравните цену артикула ABC за июнь и артикула XYZ за июнь', rows, ORDERS[0], None)
        for other, prefix, mentions in product(('XYZ', 'ABCD'), (False, True), ORDERS):
            codes = ('ABC', other)
            question = 'Сравните цену ' + ' и '.join(
                f'за {MONTHS[i]} для артикула {codes[i]}' if prefix else
                f'артикула {codes[i]} за {MONTHS[i]}' for i in mentions)
            await self.positions(question, codes, ('руб', 'руб'), (None, 'period'))

    async def test_right_prefix_period_loss(self):
        codes, currencies = ('K-7', 'K-8'), ('EUR', 'USD')
        for mentions in ORDERS:
            question = 'Сравните цену ' + ' и '.join(
                f'за {MONTHS[i]} и в {currencies[i]} для {codes[i]}' for i in mentions)
            await self.positions(question, codes, currencies, (None, 'period', 'currency'))

    async def positions(self, question, codes, currencies, changes):
        for source, answers, change in product(SOURCES, ORDERS, changes):
            for wrong in (None,) if change is None else (0, 1):
                with self.subTest(question=question, source=source, answers=answers,
                                  change=change, wrong=wrong):
                    rows = []
                    for i, code in enumerate(codes):
                        month = MONTHS[1-i if change == 'period' and wrong == i else i]
                        currency = currencies[1-i if change == 'currency' and wrong == i else i]
                        rows.append(dict(resource=code, period=month, unit=currency + '/т',
                                         price=(15000, 13500)[i]))
                    # Общая проверка двух item_id, HTTP, журнала, фраз и кадров.
                    await edges.Edges.numeric_pair(self, None, source, question, rows, answers, wrong)

    async def test_csv_stock_projection(self):
        for api_first, (stock, actual, sku) in product((False, True), (
                (0, 0, 'K-7'), (5, 5, 'K-7'), (None, 5, 'K-7'), (0, 5, 'K-8'),
                (0, 5, 'K-7'), (5, 0, 'K-7'))):
            conflict = stock is not None and stock != actual and sku == 'K-7'
            for cancel in (False, True) if conflict else (False,):
                with self.subTest(api_first=api_first, stock=stock, actual=actual, sku=sku, cancel=cancel):
                    await self.compare(api_first, dict(DATA, resource=sku, stock=actual),
                                       conflict, cancel, stock=stock)

    async def test_tariff_address_normalization(self):
        for api_first, (unit, api_unit, price, explicit, conflict) in product((False, True), (
                ('руб/т', 'руб/т', 13500, False, True),
                ('руб / т', 'руб/т', 13500, False, True),
                ('руб/т', 'руб / т', 13500, False, True),
                ('руб / т', 'руб/кг', 13500, False, False),
                ('руб / т', 'руб/т', 15000, False, False),
                ('руб / т', 'руб/т', 15000, True, False),
                ('руб/т', 'руб / т', 15000, True, False))):
            for cancel in (False, True) if conflict else (False,):
                with self.subTest(api_first=api_first, unit=unit, api_unit=api_unit,
                                  price=price, explicit=explicit, cancel=cancel):
                    await self.compare(api_first, dict(DATA, unit=api_unit, price=price),
                                       conflict, cancel, unit=unit, explicit=explicit)

    async def compare(self, api_first, row, conflict, cancel, *, stock=None, unit='руб/т', explicit=False):
        header = 'resource,period,price,unit'
        fragment = f'K-7,июнь,15000,{unit}'
        if stock is not None:
            header += ',stock'
            fragment += f',{stock}'
        tool = quote(self.web.url + '/C1')
        if 'stock' in row:
            tool['result_paths']['stock'] = 'data.stock'
        self.web.log.clear()
        self.web.requests.clear()
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc(header + '\n' + fragment, 'csv')])
            async with self.rig(tool=tool) as r:
                neighbor = row['resource'] != 'K-7'
                items = 'K-7 и K-8' if neighbor else 'K-7'
                r.final['text'] = f'Какая цена {items} за июнь' + (' за т?' if explicit else '?')
                r.state['can_speak'] = False
                order = ('api', 'kb') if api_first else ('kb', 'api')
                results = {}
                for topic in order:
                    if topic == 'api':
                        self.web.reply(dict(state='ready', data=row))
                        results[topic] = await self.read(r, topic, inputs={'sku': row['resource']},
                                                         address=ADDRESSES[int(neighbor)].copy())
                    else:
                        results[topic] = await r.reads.lookup(r.final, topic_id=topic, address=r.address,
                                                              query='K-7', commercial=True)
                    if cancel and topic == order[0]:
                        await r.reads.cancel(topic)
                        await r.reads.cancel(topic)
                await self.output_observed(r)
                self.assertEqual(len(self.web.requests), 1)
                first, second = (results[t] for t in order)
                self.assertEqual(first['status'], 'ok', first)
                api = results['api']['reference']
                self.assertEqual([e['reference'] for e in self.web.log if e['kind'] == 'tool_finished'], [api])
                blocked = conflict and not cancel
                if blocked:
                    self.assertEqual((second['reason'], second['reference'] is None,
                                      len(r.tts.calls), len(r.wire.sent)), ('conflict_or_stale', True, 0, 0))
                    self.denied(second)
                else:
                    self.assertEqual(second['status'], 'ok', second)
                visible = () if blocked else order[1:] if cancel else order
                for topic in order:
                    if topic == order[0] or not blocked:
                        self.assertTrue(results[topic]['reference'], topic)
                self.assertEqual(len(r.tts.calls), len(visible))
                self.assertEqual([frame for _, frame in r.wire.sent], [raw(31), raw(32)] * len(visible))
                self.assertEqual(r.tts.calls.count(fragment), int('kb' in visible))
                if 'api' in visible:
                    phrase, = [s for s in r.tts.calls if s != fragment]
                    self.assertIn(row['resource'], phrase)
                    self.assertIn(str(row['price']), phrase.replace(' ', ''))
                    self.assertIn(row['unit'].replace(' ', ''), phrase.replace(' ', ''))
                if api is not None:
                    self.assertTrue(api['link'])
                    self.assertEqual(api['tool_call_id'], results['api']['tool_call_id'])
                    for key in row.keys() - {'unit'}:
                        self.assertEqual(api.get(key), row[key])
                ref = results['kb']['reference']
                if ref is not None:
                    self.assertEqual((ref['fragment'], ref['owner_id'], ref['locator'], ref['document_id']),
                                     (fragment, 'C1', 'row:2', 'price'))
                    if stock is not None:
                        self.assertEqual(str(ref.get('stock')), str(stock))
                    else:
                        self.assertNotIn('stock', ref)
