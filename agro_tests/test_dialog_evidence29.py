"""V-11, строки 04–05: валюта без базы и буквальный источник НДС."""
import unittest
from copy import deepcopy

import test_dialog_regress29 as prior
from test_facts27 import speech


class Evidence(unittest.IsolatedAsyncioTestCase):
    rig = prior.Review.rig
    until = prior.Review.until
    sent = prior.Review.sent
    complete = prior.Review.complete

    def confirmed(self, field, value, unit=None):
        r = self.rig()
        original = f'P2: {value}' + (f' {unit}' if unit else '')
        link = r.c.play(field, original + ', верно?')
        r.c.confirmed(r.c.event(field, value, unit, speech('U4', original, 42, 2),
                                answer=speech('U5', 'Да', 45), **link))
        r.addr['field'] = field
        fact = r.c.state['facts']['offers/P2/' + field]
        self.assertEqual((fact['confirmation'], fact['value'], fact.get('unit')),
                         ('confirmed', value, unit))
        return r

    async def check_reply(self, r, text, value, quote, expected, *, change=None, patch=None):
        r.final.update(turn_id='U6', at_ms=48000, text=text)
        start = text.index(quote)
        row = dict(field=r.addr['field'], value=value, quote=quote,
                   source_start=start, source_end=start + len(quote))
        row.update(patch or {})
        r.cloud.result = dict(proposals=[row])
        before, questions = deepcopy(r.c.state), r.q.state
        key = await self.sent(r)
        self.assertEqual(r.cloud.calls[0][1], dict(fragment=text, lot='A', revision=before['version']))
        if change == 'foreign':
            r.view['address'] = dict(r.addr, item_id='P1')
        elif change == 'stale':
            r.final['revision'] += 1
        reason = await self.complete(r)
        event, = r.rows('draft_checked')
        self.assertEqual(event['request_id'], key)
        self.assertEqual(r.c.state, before)
        self.assertEqual(r.q.state, questions)
        self.assertNotIn('facts_state', event)
        self.assertEqual((reason, event['review']), (expected, expected == 'conflict'))

    async def test_price_currency_evidence(self):
        for currency in ('₽', 'RUB', 'USD', 'EUR', '$', '€'):
            for basis in ('т', 'кг'):
                unit = f'{currency}/{basis}'
                with self.subTest(unit=unit):
                    expected = 'eligible' if currency in ('₽', 'RUB') else 'conflict'
                    await self.check_reply(self.confirmed('price', 14800, unit),
                                           'Цена 14800 рублей.', 14800, '14800', expected)
        for suffix in ('рубль', 'рубля', 'руб', '₽', 'рублей за тонну'):
            with self.subTest(suffix=suffix):
                await self.check_reply(self.confirmed('price', 14800, 'USD/т'),
                                       f'Цена 14800 {suffix}.', 14800, '14800', 'conflict')
        with self.subTest(change='stale'):
            await self.check_reply(self.confirmed('price', 14800, 'USD/т'),
                                   'Цена 14800 рублей.', 14800, '14800', 'stale', change='stale')
        with self.subTest(unit=None):
            r = self.rig()
            await self.sent(r)
            self.assertEqual(await self.complete(r), 'eligible')
            candidate, = r.c.state['events'].values()
            self.assertIsNone(candidate['unit'])
            key, = r.q.state.queue
            self.assertEqual(r.q.state.questions[key].address, ('offers', 'P2', 'unit'))

    async def test_vat_evidence(self):
        for old in ('включён', 'без НДС'):
            for text, value, quotes in (
                    ('Без НДС.', 'без НДС', ('Без НДС',)),
                    ('БЕЗ НДС.', 'без НДС', ('БЕЗ НДС',)),
                    ('без НДС.', 'без НДС', ('без НДС',)),
                    ('НДС включен.', 'включён', ('НДС включен', 'включен')),
                    ('НДС включён.', 'включён', ('НДС включён', 'включён'))):
                for quote in quotes:
                    with self.subTest(old=old, text=text, quote=quote):
                        await self.check_reply(self.confirmed('vat', old), text, value, quote,
                                               'eligible' if old == value else 'conflict')
        for patch in (dict(value='включён'), dict(quote='без НДС'), dict(source_start=1),
                      dict(source_end=8), dict(source_end=9), dict(source_start=4, quote='НДС')):
            with self.subTest(patch=patch):
                await self.check_reply(self.confirmed('vat', 'включён'), 'Без НДС.',
                                       'без НДС', 'Без НДС', 'invalid', patch=patch)
        with self.subTest(change='foreign'):
            await self.check_reply(self.confirmed('vat', 'включён'), 'без НДС.',
                                   'без НДС', 'без НДС', 'foreign', change='foreign')
