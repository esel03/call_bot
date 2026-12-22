"""30/04–06 · R-038, AC-F-10: проверенная справка для своего упоминания."""
import unittest
from contextlib import closing
from copy import deepcopy
from itertools import product
from urllib.parse import parse_qs, urlsplit

import test_read_qualifiers30 as q
from agrobot.knowledge import KnowledgeStore
from test_read_dialogue30 import doc, raw
from test_read_tools30 import ADDRESS, Bench, DATA, PROFILE, campaign, quote


SOURCES = ('rest', 'kb')
ORDERS = ((0, 1), (1, 0))
ADDRESSES = tuple(q.ADDRESSES.values())
MONTHS = ('май', 'июнь')


class Mentions(Bench, unittest.IsolatedAsyncioTestCase):
    check_rows = q.Qualifiers.check_rows
    output_observed = q.Qualifiers.output_observed

    async def asyncSetUp(self):
        await super().asyncSetUp()
        session = self.session

        def two_items(*args, current, **kwargs):
            def valid(final, topic, address):
                return address in ADDRESSES and current(final, topic, ADDRESS)
            return session(*args, current=valid, **kwargs)

        self.session = two_items

    async def test_comparison_boundaries(self):
        phrases = {'period': ('май', 'июнь'), 'unit': ('тонну', 'килограмм')}
        for source, field, mentions, answers in product(SOURCES, phrases, q.ORDERS, q.ORDERS):
            parts = dict(zip(q.SKUS, phrases[field]))
            for join in (' и ', ' с ценой '):
                question = 'Сравните цену ' + join.join(f'{k} за {parts[k]}' for k in mentions)
                for wrong in (None, *q.SKUS):
                    with self.subTest(source=source, question=question, answers=answers, wrong=wrong):
                        rows = {'K-7': dict(DATA, period='май' if field == 'period' else 'июнь'),
                                'K-8': dict(DATA, resource='K-8', price=13500,
                                            unit='руб/кг' if field == 'unit' else 'руб/т')}
                        if wrong:
                            other, = set(q.SKUS) - {wrong}
                            rows[wrong][field] = rows[other][field]
                        await self.check_rows(source, question, rows, answers, {wrong} if wrong else set())

    async def single(self, source, suffix, row, allowed):
        question = f'Какая цена K-7{suffix}?'
        with self.subTest(source=source, question=question, period=row['period'], unit=row['unit']):
            await self.check_rows(source, question, {'K-7': row}, ('K-7',), set() if allowed else {'K-7'})

    async def test_qualifier_continuation(self):
        for source, gap in product(SOURCES, ('', ', пожалуйста,', ', подскажите,')):
            for month in MONTHS:
                await self.single(source, gap + ' за июнь', dict(DATA, period=month), month == 'июнь')
            for unit in ('руб/кг', 'руб/т'):
                await self.single(source, gap + ' за килограмм', dict(DATA, unit=unit), unit == 'руб/кг')
        for source, unit in product(SOURCES, ('руб/кг', 'руб/т')):
            await self.single(source, ' за июнь, за 1 кг', dict(DATA, unit=unit), unit == 'руб/кг')

    async def test_unit_scale_one(self):
        for source, actual in product(SOURCES, q.UNITS):
            row = dict(DATA, unit='руб/' + actual)
            for suffix in ('', ' за 25 кг', ' за 2 кг', ' за кг', ' за 1 килограмм'):
                await self.single(source, ' за июнь' + suffix, row,
                                  suffix not in (' за кг', ' за 1 килограмм') or actual == 'кг')
            for wanted, comma in product(q.UNITS, ('', ',')):
                await self.single(source, f' за июнь{comma} за 1 {wanted}', row, actual == wanted)

    async def test_configured_tariff_unit(self):
        for currency, measures in (('руб', ('час', 'сутки')), ('EUR', ('метр', 'рулон'))):
            for source, wanted, actual in product(SOURCES, measures, measures):
                row = dict(DATA, unit=f'{currency}/{actual}')
                await self.single(source, f' за июнь за 1 {wanted}', row, wanted == actual)

    def period_snapshot(self):
        blocks = campaign(0)['blocks']
        blocks['schema']['fields'].extend(dict(key=k, type='string') for k in ('resource', 'period'))
        blocks['actions']['tools'] = [quote(self.web.url + '/C1', secret_ref='C1_API',
                                           inputs=['resource', 'period'],
                                           params={'resource': 'resource', 'period': 'period'})]
        return dict(campaign_id='C1', manager_id='M1', manager_version=2, config_version=4,
                    snapshot_id='sA', kb_versions={'M1': 1, 'C1': 1}, profile=deepcopy(PROFILE), blocks=blocks)

    async def pair(self, question, source, queries, rows, answers, missing):
        # Индексы обозначают адреса, а не порядок выдачи или положение в прайсе.
        fragments = {i: '{resource} {period} {price} {unit}'.format(**row) for i, row in rows.items()}
        self.web.log.clear()
        self.web.requests.clear()
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc('\n\n'.join(fragments.values()))])
            async with self.rig(snapshot=self.period_snapshot() if source == 'rest' else None) as r:
                r.final['text'] = question
                r.state['can_speak'] = False
                results = {}
                for i in answers:
                    address = ADDRESSES[i].copy()
                    if source == 'kb':
                        results[i] = await r.reads.lookup(r.final, topic_id='price', address=address,
                                                          query=queries[i], commercial=True)
                    else:
                        self.web.reply(dict(state='ready', data=rows[i]))
                        results[i] = await self.read(r, address=address, inputs=queries[i])
                await self.output_observed(r)
                expected_wire = [{k: [v] for k, v in queries[i].items()} for i in answers] if source == 'rest' else []
                self.assertEqual([parse_qs(urlsplit(req[1]).query) for req in self.web.requests], expected_wire)
                if source == 'rest':
                    ends = [e for e in self.web.log if e['kind'] == 'tool_finished']
                    self.assertEqual([(e['address'], e['tool_call_id'], e['reference']) for e in ends],
                                     [(ADDRESSES[i], results[i]['tool_call_id'], results[i]['reference']) for i in answers])
                    self.assertNotEqual(results[0]['tool_call_id'], results[1]['tool_call_id'])
                allowed = [i for i in answers if i != missing]
                logged = [(e['address'], e['reference']) for e in self.web.log if e.get('reference') is not None]
                pcm = [frame for _, frame in r.wire.sent]
                self.assertEqual(([i for i in answers if results[i]['reference'] is not None],
                                  [a['item_id'] for a, _ in logged], len(r.tts.calls), len(pcm)),
                                 (allowed, [ADDRESSES[i]['item_id'] for i in allowed], len(allowed), 2 * len(allowed)),
                                 r.tts.calls)
                self.assertEqual(logged, [(ADDRESSES[i], results[i]['reference']) for i in allowed])
                self.assertEqual(pcm, [raw(31), raw(32)] * len(allowed))
                if missing is not None:
                    self.denied(results[missing])
                for i in allowed:
                    ref = results[i]['reference']
                    self.assertEqual(results[i]['status'], 'ok')
                    row = rows[i]
                    self.assertEqual((ref['resource'], ref['period'], int(ref['price']), ref['unit']),
                                     (row['resource'], row['period'], row['price'], row['unit']))
                    if source == 'kb':
                        self.assertEqual((ref['fragment'], ref['owner_id'], ref['document_id'], ref['version']),
                                         (fragments[i], 'C1', 'price', 1))
                    else:
                        self.assertTrue(ref['link'])
                        self.assertEqual(ref['tool_call_id'], results[i]['tool_call_id'])
                    texts = [t for t in r.tts.calls if str(row['price']) in t.replace(' ', '')]
                    self.assertEqual(len(texts), 1)
                    text = texts[0]
                    self.assertIn(row['resource'], text.split())
                    self.assertIn(row['period'], text)
                    self.assertIn(row['unit'], text)

    async def test_kb_query_resource(self):
        for other, mentions, answers in product(('K-70', 'K-7.1'), ORDERS, ORDERS):
            queries = ('K-7', other)
            question = 'Сравните цены ' + ' и '.join(queries[i] for i in mentions)
            for published in ((0,), (1,), (0, 1), (1, 0)):
                with self.subTest(question=question, answers=answers, published=published):
                    rows = {i: dict(DATA, resource=queries[i], price=(15000, 13500)[i]) for i in published}
                    missing = next(iter({0, 1} - rows.keys()), None)
                    await self.pair(question, 'kb', queries, rows, answers, missing)

    async def test_repeated_resource_mentions(self):
        # Те же адреса и периоды, но второй артикул различим без месяца.
        for source in SOURCES:
            with self.subTest(source=source, control='distinct'):
                queries = [dict(resource=k, period=m) if source == 'rest' else f'{k} {m}'
                           for k, m in zip(q.SKUS, MONTHS)]
                rows = {i: dict(DATA, resource=k, period=MONTHS[i], price=(15000, 13500)[i])
                        for i, k in enumerate(q.SKUS)}
                await self.pair('Сравните цену K-7 за май и K-8 за июнь', source, queries, rows, (0, 1), None)
        for source, mentions, answers in product(SOURCES, ORDERS, ORDERS):
            question = 'Сравните цену ' + ' и '.join(f'K-7 за {MONTHS[i]}' for i in mentions)
            queries = [dict(resource='K-7', period=m) if source == 'rest' else 'K-7 ' + m for m in MONTHS]
            for wrong in (None, 0, 1):
                with self.subTest(source=source, question=question, answers=answers, wrong=wrong):
                    rows = {i: dict(DATA, period='апрель' if wrong == i else MONTHS[i],
                                    price=(15000, 13500)[i]) for i in ORDERS[0]}
                    await self.pair(question, source, queries, rows, answers, wrong)
