"""Optional live-only webhook delivery. Real localhost HTTP, synthetic decision."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from agro_tests import test_post_call33_06 as legacy
from integration.webhook import PostCallWebhook, WebhookConfig

SECRET='opaque-fixture-93852'


class HTTPWebhookFixture:
    def __init__(self):
        self.calls=[];self.deliveries={}
        fixture=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def do_POST(self):
                payload=self.rfile.read(int(self.headers['content-length']))
                key=self.headers.get('Idempotency-Key')
                if self.headers.get('Authorization')!='Bearer '+SECRET or not key:
                    self.send_response(403);self.end_headers();return
                fixture.calls.append((key,payload))
                original=fixture.deliveries.setdefault(key,payload)
                if original!=payload:
                    self.send_response(409);self.end_headers();return
                # First send is persistently accepted, but response is ambiguous.
                self.send_response(503 if len(fixture.calls)==1 else 200);self.end_headers()
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url=f'http://127.0.0.1:{self.server.server_port}/webhook'
    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join()


class WebhookTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider=HTTPWebhookFixture();self.addCleanup(self.provider.close)
        self.env=patch.dict('os.environ',{'CALL_BOT_SECRET_WEBHOOK':SECRET});self.env.start();self.addCleanup(self.env.stop)
        self.case=legacy.Finalize();self.case.start(stage=legacy.EMPTY);self.addCleanup(self.case.doCleanups)
        self.path=self.case.path;self.clock=[100.0]

    def config(self,*,idempotent=True,fields=('stock',)):
        return WebhookConfig(self.provider.url,'webhook',('127.0.0.1',),fields=fields,idempotent=idempotent)

    def consumer(self,config=None):
        return PostCallWebhook(self.path,legacy.ACTOR['owner_id'],config or self.config(),clock=lambda:self.clock[0])

    def publish(self,stock='Пусто'):
        proof=self.case.say('U1',stock)
        self.case.observe('stock',stock,proof)
        packet=self.case.close_line();self.assertEqual(self.case.take(),packet)
        return self.case.finalize(packet)

    def journal(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory=sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM integrated_webhook_outbox')]

    async def test_real_http_ambiguous_retry_restart_same_key_payload(self):
        consumer=self.consumer();result=self.publish()
        self.assertEqual(await consumer.process_one(),'pending')
        self.assertEqual(len(self.provider.calls),1);self.assertEqual(len(self.provider.deliveries),1)
        self.clock[0]+=30
        restarted=self.consumer()
        self.assertEqual(await restarted.process_one(),'sent')
        self.assertEqual(len(self.provider.calls),2);self.assertEqual(len(self.provider.deliveries),1)
        self.assertEqual(self.provider.calls[0],self.provider.calls[1])
        sent=json.loads(self.provider.calls[0][1]);self.assertEqual(sent['decision_id'],result['decision_id'])
        self.assertEqual(sent['fields'],{'stock':'Пусто'});self.assertEqual(sent['axes'],result['axes'])
        self.assertNotIn(SECRET,self.journal()[0]['payload'])
        self.assertIsNone(await restarted.process_one());self.assertEqual(len(self.journal()),1)

    async def test_no_idempotency_guarantee_never_repeats_uncertain_send(self):
        config=self.config(idempotent=False);consumer=self.consumer(config);self.publish()
        self.assertEqual(await consumer.process_one(),'unknown')
        self.clock[0]+=30
        self.assertIsNone(await self.consumer(config).process_one())
        self.assertEqual(len(self.provider.calls),1);self.assertEqual(self.journal()[0]['state'],'unknown')

    async def test_expired_generation_reclaim_and_fence(self):
        consumer=self.consumer();self.publish();self.assertEqual(consumer.discover(),1)
        old=consumer.claim();self.assertIsNotNone(old);self.clock[0]+=13
        new=self.consumer().claim();self.assertGreater(new['generation'],old['generation'])
        self.assertEqual(old['operation_key'],new['operation_key']);self.assertEqual(old['payload'],new['payload'])
        self.assertFalse(consumer.finish(old,'sent'));self.assertTrue(consumer.finish(new,'sent'))

    async def test_disabled_default_no_browser_side_effect_and_no_historical_delivery(self):
        with patch.dict('os.environ',{'CALL_BOT_POSTCALL_WEBHOOK_ENABLED':'false'}):
            self.assertIsNone(PostCallWebhook.from_env(self.path,legacy.ACTOR['owner_id'],('127.0.0.1',)))
        with TemporaryDirectory() as work:
            test_db=Path(work)/'browser.sqlite'
            with closing(sqlite3.connect(test_db)) as db:db.execute('CREATE TABLE callbot_finish(attempt_id TEXT)')
            with self.assertRaisesRegex(ValueError,'live registry'):
                PostCallWebhook(test_db,legacy.ACTOR['owner_id'],self.config())
        self.publish();consumer=self.consumer()
        self.assertEqual(consumer.discover(),0);self.assertEqual(len(self.provider.calls),0)

    async def test_selected_payload_cannot_include_credential(self):
        consumer=self.consumer();self.publish(stock=SECRET)
        self.assertIsNone(await consumer.process_one());self.assertEqual(len(self.provider.calls),0)
        row=self.journal()[0];self.assertEqual(row['state'],'failed');self.assertEqual(row['payload'],'{}')

    async def test_allowed_host_and_secret_field_validation(self):
        with self.assertRaisesRegex(ValueError,'destination'):
            WebhookConfig(self.provider.url,'webhook',('other.example',))
        with self.assertRaisesRegex(ValueError,'field selection'):
            WebhookConfig(self.provider.url,'webhook',('127.0.0.1',),fields=('password',))
