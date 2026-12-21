"""18C, 18E: состав запроса и полнота ответа до dial, только loopback."""
import json
import unittest
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import test_dialog_plan as fx
from agrobot.deepseek import DeepSeekClient
from agrobot.dialog_plan import validate_dialog_plan


@contextmanager
def provider(mode):
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            payload = json.loads(body['messages'][-1]['content'])
            posts.append((self.path, payload))
            plan = dict(fx.plan(), scope=payload['scope'])
            message = dict(role='assistant', content=fx.encoded(plan))
            raw = fx.encoded(dict(choices=[dict(message=message)])).encode()
            if mode == 'oversize':
                raw = raw.ljust(256 * 1024 + 1)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            if mode in ('chunked', 'cut_chunk'):
                self.send_header('Transfer-Encoding', 'chunked')
            elif mode != 'eof':
                size = str(len(raw) + (mode == 'short'))
                self.send_header('Content-Length', 'invalid' if mode == 'invalid' else size)
                if mode == 'conflict':
                    self.send_header('Content-Length', str(len(raw) + 1))
            self.end_headers()
            try:
                for part in (raw[:17], raw[17:]):
                    if mode in ('chunked', 'cut_chunk'):
                        part = b'%x\r\n' % len(part) + part + b'\r\n'
                    self.wfile.write(part)
                if mode == 'chunked':
                    self.wfile.write(b'0\r\n\r\n')
            except (BrokenPipeError, ConnectionResetError):
                # Отказ до чтения тела допустим при неверном заголовке.
                return

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}/chat/completions'
            yield DeepSeekClient(url, fx.KEY, timeout=2), posts
        finally:
            server.shutdown()
            worker.join()


class DialogBoundaryTests(unittest.TestCase):
    def job(self):
        case = fx.DialogTests()
        self.addCleanup(case.doCleanups)
        case.setup_job()
        return case

    def test_reference_composition(self):
        pairs = [
            (True, (fx.HELP, 'Валюта — рубли')),
            (True, ('Базис поставки – элеватор', 'Единица измерения — тонна', 'Цена — с НДС')),
            (False, ('Цена с НДС или без — с НДС', 'Доставка или самовывоз — самовывоз')),
            (False, ('Цена с НДС или без', 'с НДС', 'Доставка или самовывоз', 'самовывоз')),
            (False, ('Склад или элеватор - склад', 'За тонну – за тонну')),
            (False, ('Цена за тонну', 'Цена включает НДС')),
            (False, (fx.HELP, 'Базис поставки — элеватор')),
            (False, (fx.HELP, 'Цена — с НДС', 'Цена — без НДС')),
            (False, (fx.HELP, 'Доставка или самовывоз')),
        ]
        cases = [(allowed, order) for allowed, texts in pairs for order in (texts, texts[::-1])]
        cases.extend([(True, (fx.HELP,)), (True, ('Цена включает НДС',))])
        for allowed, texts in cases:
            with self.subTest(texts=texts):
                case = self.job()
                case.snapshot['references'] = [dict(ref=f'local://{i}', text=text,
                                                    allowed=True, available=True)
                                               for i, text in enumerate(texts)]
                with closing(case.f.connect(case.f.path)) as db, db:
                    db.execute('UPDATE config_snapshots SET body=? WHERE snapshot_id=?',
                               (fx.encoded(case.snapshot), case.snapshot['snapshot_id']))
                with provider('exact') as (client, posts):
                    result = case.prepare(client=client)
                    self.assertEqual(case.prepare(client=client), result)
                case.outcome(result)
                expected = ('deepseek', 'validated') if allowed else ('local_template', 'not_whitelisted')
                self.assertEqual((len(posts), result['source'], result['reason']), (int(allowed), *expected))
                case.trace(result, allowed, *texts)
                if allowed:
                    refs = posts[0][1]['references']
                    self.assertEqual([r['text'] for r in refs], list(texts))
                    self.assertNotIn('local://', fx.encoded(refs))

    def test_http_incomplete(self):
        good = ('exact', 'chunked', 'eof')
        for mode in good + ('short', 'cut_chunk', 'invalid', 'conflict', 'oversize'):
            for required in (False, True):
                with self.subTest(mode=mode, required=required):
                    case = self.job()
                    case.policy['individual_required'] = required
                    with provider(mode) as (client, posts):
                        result = case.prepare(client=client)
                        saved = case.rows()
                        repeat = case.prepare(client=client)
                    self.assertEqual([path for path, _ in posts], ['/chat/completions'])
                    self.assertEqual(case.rows(), saved)
                    case.trace(result, True)
                    held = required and mode not in good
                    expected = ('ready', 'deepseek', 'validated')
                    if mode not in good:
                        expected = (('held', 'none', 'provider_error:individual_required') if held else
                                    ('ready', 'local_template', 'provider_error'))
                    actual = (result['status'], result['source'], result['reason'])
                    self.assertEqual((actual, repeat['status'], case.f.claim(case.j)[0] is None),
                                     (expected, 'stale' if held else 'ready', held))
                    case.outcome(result, held=held)
                    if held:
                        self.assertEqual(case.f.job(case.j)['state'], 'held')
                        self.assertIsNone(repeat['plan'])
                    else:
                        self.assertEqual(repeat, result)
                        checked = validate_dialog_plan(case.policy['template'], case.snapshot,
                                                       scope=fx.SCOPE, revision=7)
                        self.assertEqual(result['plan'], checked)
