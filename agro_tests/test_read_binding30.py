"""30/06 · R-038, AC-F-10: адрес периода, валюта и поиск по составному запросу."""
import unittest
from contextlib import closing
from itertools import product

import test_read_qualifiers30 as q
from agrobot.knowledge import KnowledgeStore
from test_read_dialogue30 import doc, raw
from test_read_mentions30 import ADDRESSES, MONTHS, ORDERS, SOURCES
from test_read_tools30 import ADDRESS, Bench, DATA


class Binding(Bench, unittest.IsolatedAsyncioTestCase):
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

    async def test_mention_prefix(self):
        periods = dict(zip(q.SKUS, MONTHS))
        for source, mentions, answers in product(SOURCES, q.ORDERS, q.ORDERS):
            for template in ('{sku} за {month}', 'за {month} для {sku}'):
                question = 'Сравните цену ' + ' и '.join(
                    template.format(sku=k, month=periods[k]) for k in mentions)
                for wrong in (None, *q.SKUS):
                    with self.subTest(source=source, question=question, answers=answers, wrong=wrong):
                        rows = {'K-7': dict(DATA, period='май'),
                                'K-8': dict(DATA, resource='K-8', price=13500)}
                        if wrong:
                            other, = set(q.SKUS) - {wrong}
                            rows[wrong]['period'] = periods[other]
                        await self.check_rows(source, question, rows, answers, {wrong} if wrong else set())

    async def test_tariff_currency(self):
        for source, unit in product(SOURCES, ('руб/т', 'EUR/т', 'руб/кг', 'EUR/кг')):
            for suffix, allowed in (('', True), (' в рублях за тонну', unit == 'руб/т'),
                                    (' в рублях', unit.startswith('руб/'))):
                question = f'Какая цена K-7 за июнь{suffix}?'
                with self.subTest(source=source, question=question, unit=unit):
                    await self.check_rows(source, question, {'K-7': dict(DATA, unit=unit)},
                                          ('K-7',), set() if allowed else {'K-7'})

    async def test_kb_period_prefilter(self):
        for fmt, published, answers in product(('markdown', 'csv'), ORDERS, ORDERS):
            for case in ('exact', 'prefix_only', 'ambiguous', 'no_period'):
                with self.subTest(fmt=fmt, published=published, answers=answers, case=case):
                    await self.period_lookup(fmt, published, answers, case)

    async def period_lookup(self, fmt, published, answers, case):
        prices = (15000, 13500)
        sep = ',' if fmt == 'csv' else ' '
        rows = [sep.join(('K-7', month, str(price), 'руб/т'))
                for month, price in zip(MONTHS, prices)]
        if case == 'prefix_only':
            rows[0] = rows[0].replace('K-7', 'K-70')
        lines = [rows[i] for i in published]
        if case == 'ambiguous':
            lines.append(rows[0].replace('15000', '16000'))
        content = ('resource,period,price,unit\n' + '\n'.join(lines)
                   if fmt == 'csv' else '\n\n'.join(lines))
        self.web.log.clear()
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc(content, fmt)])
            async with self.rig() as r:
                r.final['text'] = 'Сравните цену K-7 за май и K-7 за июнь'
                r.state['can_speak'] = False
                results = {}
                for i in answers:
                    query = 'K-7' if case == 'no_period' else 'K-7 ' + MONTHS[i]
                    results[i] = await r.reads.lookup(r.final, topic_id='price', commercial=True,
                                                      address=ADDRESSES[i].copy(), query=query)
                await self.output_observed(r)
                allowed = [i for i in answers if case == 'exact' or (i == 1 and case != 'no_period')]
                logged = [(e['address'], e['reference']) for e in self.web.log if e.get('reference') is not None]
                self.assertEqual(self.web.requests, [])
                self.assertEqual(([i for i in answers if results[i]['reference'] is not None],
                                  [a['item_id'] for a, _ in logged], r.tts.calls, len(r.wire.sent)),
                                 (allowed, [ADDRESSES[i]['item_id'] for i in allowed],
                                  [rows[i] for i in allowed], 2 * len(allowed)))
                self.assertEqual([frame for _, frame in r.wire.sent], [raw(31), raw(32)] * len(allowed))
                self.assertEqual(logged, [(ADDRESSES[i], results[i]['reference']) for i in allowed])
                for i in answers:
                    if i not in allowed:
                        self.denied(results[i])
                        continue
                    self.assertEqual(results[i]['status'], 'ok')
                    ref = results[i]['reference']
                    locator = ('row:2', 'row:3') if fmt == 'csv' else ('block:1', 'block:2')
                    self.assertEqual((ref['scope'], ref['owner_id'], ref['version'], ref['document_id'],
                                      ref['locator'], ref['fragment']),
                                     ('campaign', 'C1', 1, 'price', locator[published.index(i)], rows[i]))
                    self.assertEqual((ref['resource'], ref['period'], int(ref['price']), ref['unit']),
                                     ('K-7', MONTHS[i], prices[i], 'руб/т'))
