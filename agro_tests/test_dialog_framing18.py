"""18E, V-07: полный JSON не компенсирует нарушение границ HTTP."""
import io
import json
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

import test_dialog_plan as fx
from agrobot.deepseek import DeepSeekClient
from agrobot.dialog_plan import validate_dialog_plan


class Wire:
    """В памяти заменён только сокет; запрос и ответ разбирает http.client."""
    def __init__(self, frame, requests):
        self.frame = frame
        self.sent = bytearray()
        requests.append(self.sent)

    def sendall(self, data):
        self.sent.extend(data)

    def makefile(self, mode):
        body = json.loads(self.sent.split(b'\r\n\r\n', 1)[1])
        payload = json.loads(body['messages'][-1]['content'])
        plan = dict(fx.plan(), scope=payload['scope'])
        message = dict(role='assistant', content=fx.encoded(plan))
        raw = fx.encoded(dict(choices=[dict(message=message)])).encode()
        return io.BytesIO(b'HTTP/1.1 200 OK\r\nConnection: close\r\n' + self.frame(raw))

    def close(self):
        pass


def chunks(raw, *, end=b'0\r\n\r\n', separator=b'\r\n', size=b'11'):
    return (b'Transfer-Encoding: chunked\r\n\r\n' + size + b'\r\n' + raw[:17] + separator
            + b'%x\r\n' % len(raw[17:]) + raw[17:] + b'\r\n' + end)


class FramingTests(unittest.TestCase):
    def check_frames(self, cases):
        for name, valid, frame in cases:
            for required in (True, False):
                with self.subTest(frame=name, required=required):
                    case = fx.DialogTests()
                    self.addCleanup(case.doCleanups)
                    case.setup_job()
                    case.policy['individual_required'] = required
                    requests = []

                    def connect(conn):
                        conn.sock = Wire(frame, requests)

                    client = DeepSeekClient('http://127.0.0.1/chat/completions', fx.KEY, timeout=2)
                    with patch.object(HTTPConnection, 'connect', connect):
                        result = case.prepare(client=client)
                        saved = case.rows()
                        repeat = case.prepare(client=client)
                    self.assertEqual([r.split(b'\r\n', 1)[0] for r in requests],
                                     [b'POST /chat/completions HTTP/1.1'])
                    self.assertEqual(case.rows(), saved)
                    case.trace(result, True)
                    held = required and not valid
                    if valid:
                        expected = ('ready', 'validated', 'deepseek')
                    elif held:
                        expected = ('held', 'provider_error:individual_required', 'none')
                    else:
                        expected = ('ready', 'provider_error', 'local_template')
                    self.assertEqual((result['status'], result['reason'], result['source']), expected)
                    case.outcome(result, held=held)
                    if held:
                        self.assertEqual(case.f.job(case.j)['state'], 'held')
                        self.assertEqual((repeat['status'], repeat['plan']), ('stale', None))
                    else:
                        self.assertEqual(repeat, result)
                        checked = validate_dialog_plan(case.policy['template'], case.snapshot,
                                                       scope=fx.SCOPE, revision=7)
                        self.assertEqual(result['plan'], checked)

    def test_header_defect(self):
        self.check_frames([
            ('exact', True, lambda b: b'Content-Length: %d\r\n\r\n' % len(b) + b),
            ('close', True, lambda b: b'\r\n' + b),
            ('space_before_colon', False, lambda b: b'Content-Length : 9999\r\n\r\n' + b),
            ('folded', False, lambda b: b'X-Test: ok\r\n\tContent-Length: 9999\r\n\r\n' + b),
        ])

    def test_chunk_boundary(self):
        self.check_frames([
            ('complete', True, chunks),
            ('trailer', True, lambda b: chunks(b, end=b'0\r\nX-Test: ok\r\n\r\n')),
            ('after_zero', False, lambda b: chunks(b, end=b'0\r\n')),
            ('after_trailer', False, lambda b: chunks(b, end=b'0\r\nX-Test: ok\r\n')),
            ('separator', False, lambda b: chunks(b, separator=b'XX')),
            ('signed_size', False, lambda b: chunks(b, size=b'+11')),
        ])
