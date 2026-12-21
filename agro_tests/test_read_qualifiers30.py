"""30/06,04 · R-038, AC-F-10: уточнения принадлежат конкретному упоминанию."""
import asyncio
import unittest
from contextlib import closing
from itertools import product
from urllib.parse import parse_qs, urlsplit

import test_read_projection30 as projection
from agrobot.knowledge import KnowledgeStore
from test_read_dialogue30 import doc, raw
from test_read_tools30 import ADDRESS, Bench, DATA


SKUS = ('K-7', 'K-8')
ORDERS = (SKUS, SKUS[::-1])
ADDRESSES = {k: dict(ADDRESS, item_id='lot' + k[-1]) for k in SKUS}
UNITS = {'т': 'тонну', 'кг': 'килограмм', 'ц': 'центнер'}


class Qualifiers(Bench, unittest.IsolatedAsyncioTestCase):
    output_observed = projection.Projection.output_observed

    async def asyncSetUp(self):
        await super().asyncSetUp()
        session = self.session

        def two_items(*args, current, **kwargs):
            def valid(final, topic, address):
                return address in ADDRESSES.values() and current(final, topic, ADDRESS)
            return session(*args, current=valid, **kwargs)

        self.session = two_items

    async def check_rows(self, source, question, rows, order, rejected):
        fragments = {k: f"{k} {v['period']} {v['price']} {v['unit']}" for k, v in rows.items()}
        self.web.log.clear()
        self.web.requests.clear()
        with closing(KnowledgeStore(':memory:')) as kb:
            self.kb = kb
            kb.publish('campaign', 'C1', 0, [doc('\n\n'.join(fragments.values()))])
            async with self.rig() as r:
                r.final['text'] = question
                r.state['can_speak'] = False

                async def fetch(k):
                    address = ADDRESSES[k].copy()
                    if source == 'kb':
                        return await r.reads.lookup(r.final, topic_id='price', address=address,
                                                    query=k, commercial=True)
                    return await self.read(r, address=address, inputs={'sku': k})

                results = {}
                for k in order:
                    if source == 'rest':
                        self.web.reply(dict(state='ready', data=rows[k]))
                    results[k] = await fetch(k)
                duplicate = await asyncio.wait_for(fetch(order[0]), 1)
                self.denied(duplicate)
                self.assertEqual(duplicate['reason'], 'duplicate_or_stale')
                await self.output_observed(r)
                self.assertEqual([parse_qs(urlsplit(req[1]).query) for req in self.web.requests],
                                 [{'article': [k]} for k in order] if source == 'rest' else [])
                if source == 'rest':
                    ends = [e for e in self.web.log if e['kind'] == 'tool_finished']
                    self.assertEqual(len(ends), len(order))
                    self.assertEqual(len({e['tool_call_id'] for e in ends}), len(order))
                    for k, end in zip(order, ends):
                        out = results[k]
                        self.assertEqual((end['address'], end['reference'], end['tool_call_id']),
                                         (ADDRESSES[k], out['reference'], out['tool_call_id']))
                        if not out['reference']:
                            self.assertEqual(end['reason'], out['reason'])
                allowed = [k for k in order if k not in rejected]
                logged = [(e['address'], e['reference']) for e in self.web.log if e.get('reference') is not None]
                pcm = [frame for _, frame in r.wire.sent]
                self.assertEqual(([k for k in order if results[k]['reference'] is not None],
                                  [a['item_id'] for a, _ in logged], len(r.tts.calls), len(pcm)),
                                 (allowed, [ADDRESSES[k]['item_id'] for k in allowed], len(allowed), 2 * len(allowed)),
                                 (question, r.tts.calls))
                self.assertEqual(logged, [(ADDRESSES[k], results[k]['reference']) for k in allowed])
                self.assertEqual(pcm, [raw(31), raw(32)] * len(allowed))
                for k in rejected:
                    self.denied(results[k])
                    self.assertFalse(any(k in text for text in r.tts.calls))
                for k in allowed:
                    ref = results[k]['reference']
                    self.assertEqual(results[k]['status'], 'ok')
                    self.assertEqual((ref['resource'], ref['period'], ref['unit'], int(ref['price'])),
                                     (k, rows[k]['period'], rows[k]['unit'], rows[k]['price']))
                    if source == 'kb':
                        self.assertEqual((ref['fragment'], ref['owner_id'], ref['document_id']),
                                         (fragments[k], 'C1', 'price'))
                    else:
                        self.assertTrue(ref['link'])
                        self.assertEqual(ref['tool_call_id'], results[k]['tool_call_id'])
                    texts = [text for text in r.tts.calls if k in text]
                    self.assertEqual(len(texts), 1)
                    for token in ('period', 'unit', 'price'):
                        self.assertIn(str(rows[k][token]), texts[0].replace(' ', ''))

    async def test_position_qualifiers(self):
        phrases = {'plain': ('', ''), 'period': (' за май', ' за июнь'),
                   'unit': (' за тонну', ' за килограмм')}
        for source, field, mentions, answers in product(('rest', 'kb'), phrases, ORDERS, ORDERS):
            parts = dict(zip(SKUS, phrases[field]))
            question = 'Сравните цену ' + ' и '.join(k + parts[k] for k in mentions)
            for wrong in ((None,) if field == 'plain' else (None, *SKUS)):
                with self.subTest(source=source, field=field, mentions=mentions, answers=answers, wrong=wrong):
                    rows = {'K-7': dict(DATA, period='май' if field == 'period' else 'июнь'),
                            'K-8': dict(DATA, resource='K-8', price=13500,
                                        unit='руб/кг' if field == 'unit' else 'руб/т')}
                    if wrong:
                        other, = set(SKUS) - {wrong}
                        rows[wrong][field] = rows[other][field]
                    await self.check_rows(source, question, rows, answers, {wrong} if wrong else set())
        for mode in ('cancel', 'revision'):
            with self.subTest(late=mode):
                await self.late(mode)

    async def late(self, mode):
        start, log = len(self.web.requests), len(self.web.log)
        async with self.rig() as r:
            r.state['can_speak'] = False
            r.final['text'] = 'Какая цена K-7 за июнь?'
            gate, ready = self.web.ok(13500, hold=True, partial=True)
            task = asyncio.create_task(self.read(r))
            try:
                await asyncio.wait_for(ready.wait(), 1)
                if mode == 'cancel':
                    await r.reads.cancel('price')
                else:
                    r.state['revision'] += 1
                    self.denied(await self.read(r, 'obsolete'))
                    gate.set()
                    self.denied(await asyncio.wait_for(task, 1))
                    self.assertEqual(len(self.web.requests) - start, 1)
                    # Dialogue фиксирует один final на ход. Восстановление — на следующем.
                    r.state['turn_id'] = 't2'
                    r.final.update(turn_id='t2', revision=r.state['revision'])
                self.web.ok()
                new = await self.read(r, 'again' if mode == 'cancel' else 'price')
            finally:
                gate.set()
                old = await asyncio.wait_for(task, 1)
            self.denied(old)
            self.assertNotEqual(old['tool_call_id'], self.checked(new))
            await self.output_observed(r)
            self.assertEqual(len(self.web.requests) - start, 2)
            self.assertEqual([e['reference'] for e in self.web.log[log:] if e.get('reference')], [new['reference']])
            self.assertEqual(len(r.tts.calls), 1)
            self.assertIn('15000', r.tts.calls[0].replace(' ', ''))
            self.assertEqual([frame for _, frame in r.wire.sent], [raw(31), raw(32)])

    async def test_unit_abbreviation(self):
        for source, returned in product(('rest', 'kb'), UNITS):
            rows = {'K-7': dict(DATA, unit='руб/' + returned)}
            for requested in (None, *UNITS):
                for word in ((UNITS[requested], requested) if requested else ('',)):
                    with self.subTest(source=source, word=word, returned=returned):
                        question = 'Какая цена K-7 за июнь' + (' за ' + word if word else '') + '?'
                        rejected = set() if requested in (None, returned) else {'K-7'}
                        await self.check_rows(source, question, rows, ('K-7',), rejected)
        for source, answers, swap in product(('rest', 'kb'), ORDERS, (False, True)):
            with self.subTest(source=source, answers=answers, swap=swap):
                rows = {'K-7': dict(DATA, unit='руб/т' if swap else 'руб/кг'),
                        'K-8': dict(DATA, resource='K-8', price=13500, unit='руб/кг' if swap else 'руб/т')}
                await self.check_rows(source, 'Сравните цену K-7 за кг и K-8 за т', rows, answers,
                                      set(SKUS) if swap else set())
