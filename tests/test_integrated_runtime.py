import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from contextlib import closing

from fastapi.testclient import TestClient
from app.config import Settings
from app.contracts import PCMOutputChunk
from app.main import create_app
from app.session import Services
from agrobot.storage import connect
from integration.actions import CampaignActions
from integration.contracts import CallScope, CampaignSnapshot, DialogueEffect, ToolIntent


class QuietDetector:
    def feed(self, chunk, *, assistant_active=False):
        return ()


class TestTTS:
    async def stream(self, request):
        yield PCMOutputChunk(b'\x00\x00' * 480)

    async def synthesize(self, request):
        raise AssertionError('The business test uses streaming TTS')


class TestRuntime(unittest.TestCase):
    def test_browser_campaign_dnc_and_test_result_are_isolated(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            'CALL_BOT_DB': str(Path(work) / 'live.sqlite'), 'CALL_BOT_TEST_DB': str(Path(work) / 'test.sqlite'),
            'CALL_BOT_SEED_AGRO': 'true', 'CALL_BOT_MODE': 'observation', 'CALL_BOT_ADMIN_HOSTS': '',
            'CALL_BOT_ADMIN_PASSWORD': '', 'DEEPSEEK_API_KEY': '', 'DEEPSEEK_ALLOW_CONTEXT': 'false',
        }):
            services = Services(object(), TestTTS(), SimpleNamespace(llm=None))
            app = create_app(Settings(stream_audio=True, stream_answer=True, server_vad=True), services, QuietDetector)
            with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 40000)) as client:
                self.assertEqual(client.get('/manager').status_code, 200)
                tree = client.get('/api/tree').json()
                cid = tree['managers'][0]['campaigns'][0]['id']
                self.assertEqual(client.get('/campaign-test').status_code, 200)
                self.assertTrue(tree['studio']['campaign_test'])
                with client.websocket_connect('ws://localhost/ws/campaign/' + cid) as socket:
                    opened = socket.receive_json()
                    self.assertEqual(opened['type'], 'test_started')
                    attempt = opened['attempt_id']
                    self.assertEqual(socket.receive_json()['type'], 'ready')
                    self.assertTrue(self.ack_reply(socket))
                    socket.send_json({'type':'question','text':'Не звоните мне больше'})
                    self.assertIn('звон', self.ack_reply(socket).casefold())
                for _ in range(60):
                    item = client.get(f'/api/campaigns/{cid}/test-results/{attempt}').json()
                    if item.get('result'):
                        break
                    time.sleep(.05)
                self.assertIsNotNone(item.get('result'), item)
                self.assertEqual(item['result']['axes']['refusal_status'], 'refused_do_not_call')
                self.assertEqual(client.get(f'/api/campaigns/{cid}/refusals').json(), {'rows': []})
                with closing(connect(Path(work) / 'live.sqlite')) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)

    @staticmethod
    def ack_reply(socket):
        answer = ''
        while True:
            event = socket.receive()
            if event.get('text') is None:
                if event.get('type') == 'websocket.disconnect':
                    raise AssertionError('runtime disconnected')
                continue
            import json
            event = json.loads(event['text'])
            turn = event['turn_id']
            if event['type'] == 'answer':
                answer = event['text']
            elif event['type'] == 'segment_end':
                socket.send_json({'type':'segment_played','turn_id':turn,'index':event['index']})
            elif event['type'] == 'turn_done':
                socket.send_json({'type':'playback_done','turn_id':turn})
                return answer


class TestActions(unittest.IsolatedAsyncioTestCase):
    async def test_idempotent_mock_write_and_conflict(self):
        with tempfile.TemporaryDirectory() as directory:
            scope = CallScope(owner_id='owner', manager_id='m', campaign_id='c', snapshot_id='s', attempt_id='test',
                              session_id='session', mode='browser_test')
            tool = dict(id='book',skill='booking',kind='rest',mode='write',method='POST',url='https://test.example/book',
                        secret_ref='example',inputs=['date'],params={'date':'date'},result_paths={'status':'state','external_id':'id'},
                        success_status='ok',consent_required=True,retry_policy='same_key',idempotency_header='Idempotency-Key',conflict_policy='reconfirm')
            snapshot = CampaignSnapshot(owner_id='owner', manager_id='m', campaign_id='c', snapshot_id='s', config_version=1,
                manager_version=1, profile={'skills':['booking']}, blocks={'dialogue':{},'schema':{'fields':[{'key':'date','type':'string'}]},
                'funnel':{'stages':['New'],'rules':[]},'actions':{'tools':[tool]},'delivery':{}})
            port = CampaignActions(Path(directory)/'knowledge.sqlite', Path(directory)/'test.sqlite', snapshot, scope)
            intent = ToolIntent(tool_call_id='t1', scope=scope, turn_id='turn1', tool_id='book', mode='write', inputs={'date':'Monday'},
                                consent_ref='utterance1', idempotency_key='same-key')
            effect = DialogueEffect(kind='write', scope=scope, effect_id='e1', turn_id='turn1', state_version=1, intent=intent)
            first = await port.execute(effect)
            self.assertEqual(first.outcome, 'succeeded')
            self.assertTrue(first.external_id.startswith('test-'))
            repeat = await port.execute(effect)
            self.assertEqual(repeat.external_id, first.external_id)
            changed = effect.model_copy(update={'intent':intent.model_copy(update={'inputs':{'date':'Tuesday'}})})
            self.assertEqual((await port.execute(changed)).outcome, 'conflict')
            self.assertFalse((Path(directory)/'knowledge.sqlite').exists())
