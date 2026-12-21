"""29.01,07 — реальный фильтр и сериализация, вместо HTTPS только локальный перехват."""
from copy import deepcopy
import json
import ssl
import unittest
from unittest.mock import patch

from agrobot import deepseek
from agrobot.data_policy import filter_outbound


PAYLOAD = dict(fragment='Цена 14800 рублей.', lot='A', revision=1)
PURPOSES = ('dialog_check', 'dialog_clarify')
PRICE = dict(field='price', value=14800, quote='14800', source_start=5, source_end=10)
QUESTION = dict(field='unit', text='Цена за тонну или за партию?')
RESULT = dict(proposals=[PRICE], question=QUESTION)


def policy():
    return dict(mode='CLOUD_SYNTHETIC', permissions=dict(provider=True, fields=True),
                provenance=dict(synthetic=True, actual_input=True))


def envelope(text, finish='stop', **extra):
    message = dict(role='assistant', content=text, **extra)
    return json.dumps(dict(choices=[dict(message=message, finish_reason=finish)])).encode()


class Outbound(unittest.TestCase):
    def test_allowed(self):
        for purpose in PURPOSES:
            with self.subTest(purpose=purpose):
                data = deepcopy(PAYLOAD)
                result = filter_outbound(purpose=purpose, payload=data, **policy())
                data['lot'] = 'P2'
                self.assertEqual((result['allowed'], result['payload']), (True, PAYLOAD), result)
                self.assertTrue(result['filter_version'])

    def test_fail_closed(self):
        for purpose in PURPOSES:
            for change, reason in ((dict(mode=None), 'local_only'), (dict(mode='LOCAL_ONLY'), 'local_only'),
                                   (dict(mode='CLOUD_FILTERED'), 'export_closed'),
                                   (dict(permissions=dict(provider=1, fields=True)), 'permission_denied'),
                                   (dict(permissions=dict(provider=True)), 'permission_denied'),
                                   (dict(provenance=dict(actual_input=True)), 'unverified_input'),
                                   (dict(provenance=dict(synthetic=True, actual_input=1)), 'unverified_input')):
                with self.subTest(purpose=purpose, change=change):
                    out = filter_outbound(purpose=purpose, payload=PAYLOAD.copy(), **(policy() | change))
                    self.assertEqual((out['allowed'], out['payload'], out['reason']), (False, {}, reason))
                    self.assertTrue(out['filter_version'])

    def test_whitelist(self):
        for purpose in PURPOSES:
            for change in (dict(audio=b'pcm'), dict(transcript='весь разговор'), dict(item_id='P2'),
                           dict(lot='ИНН 0000000000'), dict(lot='C1/K1'), dict(revision=True),
                           dict(revision=-1), dict(fragment=''), dict(fragment='Пример Клиента +79990000000'),
                           dict(fragment='ИНН 12345', lot='67890'), dict(fragment='р/с 00000000000000000000'),
                           dict(fragment='Поставщик: привет\nРобот: привет')):
                with self.subTest(purpose=purpose, change=change):
                    out = filter_outbound(purpose=purpose, payload=PAYLOAD | change, **policy())
                    self.assertEqual((out['allowed'], out['payload']), (False, {}))
                    self.assertNotIn('12345', repr(out))


class Transport(unittest.TestCase):
    def method(self, purpose):
        client = deepseek.DeepSeekClient('https://example.invalid/chat/completions', 'dummy', timeout=1)
        method = getattr(client, purpose.replace('dialog_', 'request_'), None)
        self.assertTrue(callable(method), purpose)
        return method

    def test_single_https(self):
        for purpose in PURPOSES:
            with self.subTest(purpose=purpose), patch.object(deepseek, '_post', return_value=envelope(
                    json.dumps(RESULT))) as post:
                self.assertEqual(self.method(purpose)(PAYLOAD.copy()), RESULT)
                post.assert_called_once()
                conn, path, body, _, deadline = post.call_args.args
                self.assertIsInstance(conn, deepseek.HTTPSConnection)
                self.assertEqual((conn._context.verify_mode, conn._context.check_hostname), (ssl.CERT_REQUIRED, True))
                self.assertEqual((path, conn.timeout), ('/chat/completions', 1))
                self.assertLessEqual(deadline, deepseek.monotonic() + 1)
                packet = json.loads(body)
                self.assertEqual(packet['model'], 'deepseek-flash')
                self.assertNotIn('tools', packet)
                self.assertEqual([json.loads(m['content']) for m in packet['messages'] if m['role'] == 'user'],
                                 [PAYLOAD])

    def test_no_partial_or_tool(self):
        text = json.dumps(RESULT)
        for purpose in PURPOSES:
            method = self.method(purpose)
            for bad in (envelope(text)[:-1], envelope(text[:-1]), envelope(text + '{}'),
                        envelope(text, 'length'), envelope(text, tool_calls=[{}]),
                        envelope('{"proposals":[],' + text[1:]), envelope(json.dumps(RESULT | {'dial': True})),
                        envelope(json.dumps(dict(proposals=[PRICE, dict(PRICE, value=True)])))):
                with self.subTest(purpose=purpose, end=bad[-55:]), patch.object(deepseek, '_post', return_value=bad) as post:
                    with self.assertRaises(ValueError):
                        method(PAYLOAD.copy())
                    post.assert_called_once()
