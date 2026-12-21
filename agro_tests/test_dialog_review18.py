"""18C–E: регрессии первого ревью, только синтетика и loopback."""
import json
import unittest
from contextlib import closing, contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread
from time import monotonic

import test_dialog_plan as fx
from agrobot.deepseek import DeepSeekClient


@contextmanager
def streaming_reply(interval):
    stop = Event()
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            payload = json.loads(body['messages'][-1]['content'])
            hits.append(self.path)
            reply = dict(fx.plan(), scope=payload['scope'])
            message = dict(role='assistant', content=fx.encoded(reply))
            raw = fx.encoded(dict(choices=[dict(message=message)])).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            try:
                # Общий график отправки не накапливает запаздывание таймера после каждого байта.
                start = monotonic()
                for i in range(12):
                    self.wfile.write(raw[i:i + 1])
                    due = start + (i + 1) * interval
                    if stop.wait(max(0, due - monotonic())):
                        return
                self.wfile.write(raw[12:])
            except (BrokenPipeError, ConnectionResetError):
                pass  # Клиент закрыл соединение по дедлайну.

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/chat/completions', hits
        finally:
            stop.set()
            server.shutdown()
            worker.join()


class DialogReviewTests(unittest.TestCase):
    def job(self):
        case = fx.DialogTests()
        self.addCleanup(case.doCleanups)
        case.setup_job()
        return case

    def publish(self, case):
        with closing(case.f.connect(case.f.path)) as db, db:
            db.execute('UPDATE config_snapshots SET body=? WHERE snapshot_id=?',
                       (fx.encoded(case.snapshot), case.snapshot['snapshot_id']))

    def test_fragment_transcript(self):
        turns = ('— Цена за тонну', '— Цена включает НДС')
        for texts, allowed in [((fx.HELP,), True), ((' '.join(turns),), False), (turns, False)]:
            with self.subTest(texts=texts):
                case = self.job()
                case.snapshot['references'] = [dict(ref=f'local://{i}', text=text,
                                                     allowed=True, available=True)
                                               for i, text in enumerate(texts)]
                self.publish(case)
                result = case.prepare()
                case.outcome(result)
                self.assertEqual(case.client.request_plan.call_count, int(allowed))
                if allowed:
                    refs = case.client.request_plan.call_args.args[0]['references']
                    self.assertEqual([r['text'] for r in refs], [fx.HELP])
                    self.assertEqual(result['source'], 'deepseek')
                else:
                    self.assertEqual((result['source'], result['reason']),
                                     ('local_template', 'not_whitelisted'))
                case.trace(result, allowed, *turns)

    def test_schema_flags(self):
        for cloud in (True, False):
            for key in ('control', 'shipment', 'vat'):
                with self.subTest(cloud=cloud, key=key):
                    case = self.job()
                    fields = case.snapshot['blocks']['schema']['fields'][0]['fields']
                    by_key = {field['key']: field for field in fields}
                    if key == 'shipment':
                        by_key[key]['required_for_completion'] = False
                    elif key == 'vat':
                        by_key[key]['ask_in_call'] = False
                    required = ['offers.' + f['key'] for f in fields if f['required_for_completion']]
                    asked = ['offers.' + f['key'] for f in fields if f['ask_in_call']]
                    reply = fx.plan()
                    reply['facts'] = [f for f in reply['facts'] if f['path'] in required]
                    case.client.request_plan.return_value = deepcopy(reply)
                    case.policy.update(mode=fx.CLOUD if cloud else 'LOCAL_ONLY', template=reply)
                    self.publish(case)
                    result = case.prepare()
                    self.assertEqual((result['status'], result['source']),
                                     ('ready', 'deepseek' if cloud else 'local_template'))
                    case.trace(result, cloud)
                    if cloud:
                        case.client.request_plan.assert_called_once()
                        sent = case.client.request_plan.call_args.args[0]['fields']
                        self.assertCountEqual([f['path'] for f in sent], required)
                    else:
                        case.client.request_plan.assert_not_called()
                    plan = result['plan']
                    self.assertCountEqual([f['path'] for f in plan['facts'] if f['required']], required)
                    self.assertCountEqual([q['path'] for q in plan['questions']], asked)

    def test_http_deadline(self):
        budget = 0.4
        for interval, individual, expected in [
                (0.005, False, ('ready', 'deepseek', 'validated')),
                (0.1, False, ('ready', 'local_template', 'provider_error')),
                (0.1, True, ('held', 'none', 'provider_error:individual_required'))]:
            with self.subTest(interval=interval, individual=individual):
                case = self.job()
                case.policy['individual_required'] = individual
                with streaming_reply(interval) as (url, hits):
                    client = DeepSeekClient(url, fx.KEY, timeout=budget)
                    start = monotonic()
                    result = case.prepare(client=client)
                    elapsed = monotonic() - start
                self.assertEqual(hits, ['/chat/completions'])
                case.trace(result, True)
                actual = result['status'], result['source'], result['reason']
                self.assertEqual(actual, expected, f'{actual} за {elapsed:.3f} с при бюджете {budget} с')
                # Запас на локальные транзакции, но не на дочитывание всего потока.
                self.assertLess(elapsed, budget + 0.4)
                case.outcome(result, held=individual)
