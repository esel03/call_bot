"""30/06 · R-038, AC-F-10: происхождение статуса и значений REST."""
import unittest
from urllib.parse import parse_qs, urlsplit

import test_read_projection30 as prior
from test_read_tools30 import Bench, DATA, published


class Rows(Bench, unittest.IsolatedAsyncioTestCase):
    finished = prior.Projection.finished
    output_observed = prior.Projection.output_observed

    async def check_reply(self, paths, payload, sku, expected_price):
        snap, _ = published(self, self.web.url)
        tool, = snap['blocks']['actions']['tools']
        tool['result_paths'] = paths
        if isinstance(sku, int):
            field = next(f for f in snap['blocks']['schema']['fields'] if f['key'] == 'sku')
            field['type'] = 'number'
        async with self.rig(snapshot=snap) as r:
            r.final['text'] = f'Какая цена артикула {sku} за июнь?'
            r.state['can_speak'] = False
            before = len(self.web.requests)
            self.web.reply(payload)
            result = await self.read(r, inputs={'sku': sku})
            request, = self.web.requests[before:]
            self.assertEqual(parse_qs(urlsplit(request[1]).query), {'article': [str(sku)]})
            end = self.finished(result)
            await self.output_observed(r)
            ref = result['reference']
            if expected_price is None:
                self.assertEqual((ref is not None, end['reference'] is not None, r.tts.calls, len(r.wire.sent)),
                                 (False, False, [], 0))
                self.denied(result)
                self.assertEqual(result['reason'], 'invalid_or_stale')
                return
            self.assertEqual(result['status'], 'ok', result)
            self.assertEqual((ref['resource'], ref['price'], ref['period'], ref['unit'], ref['tool_call_id']),
                             (sku, expected_price, 'июнь', 'руб/т', result['tool_call_id']))
            self.assertTrue(ref['link'])
            phrase, = r.tts.calls
            self.assertIn(str(sku), phrase)
            self.assertIn(f'цена{expected_price}', phrase.replace(' ', ''))
            self.assertEqual(len(r.wire.sent), 2)

    async def test_result_row_status(self):
        for target in (0, 1):
            prefix = f'rows.{target}.'
            fields = {key: prefix + key for key in DATA}
            for source, state, accepted in (('same', 'ready', True), ('global', 'ready', True),
                                            ('same', 'failed', False), ('other', 'failed', False)):
                with self.subTest(target=target, source=source, state=state):
                    rows = [dict(DATA, resource='K-8', price=13500, state='ready')]
                    rows.insert(target, dict(DATA, state=state))
                    status = {'global': 'state', 'same': prefix + 'state',
                              'other': f'rows.{1-target}.state'}[source]
                    paths = dict(status=status, **fields) if target else dict(fields, status=status)
                    await self.check_reply(paths, dict(state='ready', rows=rows), 'K-7',
                                           15000 if accepted else None)

    async def test_result_path_alias(self):
        row = dict(value=7, amount=15000, period='июнь', unit='руб/т')
        for kind, resource, price, expected in (
                ('array', '0.value', '0.amount', 15000),
                ('object', '0.value', '00.value', 13500),
                ('array', '0.value', '0.value', None),
                ('array', '0.value', '00.value', None),
                ('array', '00.value', '0.value', None)):
            with self.subTest(kind=kind, resource=resource, price=price):
                rows = [row] if kind == 'array' else {'0': row, '00': {'value': 13500}}
                paths = dict(status='state', resource='rows.' + resource, price='rows.' + price,
                             period='rows.0.period', unit='rows.0.unit')
                await self.check_reply(paths, dict(state='ready', rows=rows), 7, expected)
