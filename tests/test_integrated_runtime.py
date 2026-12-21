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
                report = f'/api/campaigns/{cid}'
                rows = client.get(report + '/results?snapshot=true').json()
                self.assertEqual(rows['total'], 1, rows)
                card = rows['rows'][0]
                self.assertEqual(card['attempt_id'], attempt)
                self.assertEqual(card['mode'], 'browser_test')
                self.assertEqual(card['axes'], item['result']['axes'])
                exported = client.get(report + '/export?snapshot_version=' + rows['snapshot_version'])
                self.assertEqual(exported.status_code, 200, exported.text)
                self.assertEqual(exported.json()['cards'], rows['rows'])
                history = client.get(report + '/attempts').json()['rows']
                self.assertEqual([row['attempt_id'] for row in history], [attempt])
                detail = client.get(report + '/attempts/' + attempt).json()
                self.assertEqual(detail['result'], card)
                self.assertEqual(detail['recording_state'], 'ready')
                self.assertIn('Не звоните мне больше', [line['text'] for line in detail['utterances']])
                source = next(s for s in detail['sources'] if 'Не звоните' in s['quote'])
                resolved = client.get(report + '/attempts/' + attempt + '/sources/' + source['source_id']).json()
                self.assertEqual(resolved['quote'], source['quote'])
                audio = client.get(report + '/attempts/' + attempt + '/audio/' + detail['tracks'][0]['track_id'],
                                   headers={'Range': 'bytes=0-43'})
                self.assertEqual(audio.status_code, 206)
                self.assertEqual(audio.content[:4], b'RIFF')
                stats = client.get(report + '/statistics?days=7').json()
                self.assertEqual(stats['current']['totals']['test_calls'], 1, stats)
                self.assertEqual(stats['current']['totals']['calls'], 1)
                self.assertEqual(stats['current']['totals']['refusals'], 1)
                self.assertEqual(stats['recent'][0]['attempt_id'], attempt)
                self.assertEqual(client.get(report + '/results?run_id=other').json()['total'], 0)
                self.assertEqual(client.get(report + '/attempts?run_id=other').json()['rows'], [])
                foreign = app.state.integration.reports.create_campaign(tree['managers'][0]['id'], 'Другой', 'agro')['id']
                self.assertIn(client.get(f'/api/campaigns/{foreign}/attempts/{attempt}').status_code, (403, 404))
                self.assertEqual(client.get(f'/api/campaigns/{cid}/refusals').json(), {'rows': []})
                with closing(connect(Path(work) / 'live.sqlite')) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)

    def test_initial_agro_contact_remains_unqualified_on_technical_busy(self):
        from agrobot.agro_template import build_agro_blocks
        from agrobot.funnel import initial_stage, preview
        blocks=build_agro_blocks()
        first=initial_stage(blocks['funnel'])
        self.assertIsNone(first)
        decision=preview(blocks['schema'], blocks['funnel'], {},
                         {'technical_status':'busy','stage':first,'retry_allowed':True})
        self.assertIsNone(decision['stage'])
        self.assertEqual(decision['next_action'],'retry')
        self.assertEqual(decision['refusal_status'],'active')
        refused=preview(blocks['schema'],blocks['funnel'], {},
                        {'technical_status':'answered','stage':first,'refusal_reason':'non_target'})
        self.assertEqual(refused['stage'],'Б1')
        self.assertEqual(refused['refusal_status'],'refused_non_target')
        from agrobot.api_queue import Queue
        with tempfile.TemporaryDirectory() as work:
            path=Path(work)/'queue.sqlite'
            service=Queue(path)
            manager=service.create_manager('Агро','agro')
            campaign=service.create_campaign(manager['id'],'Тест','agro')
            token=service.preview(campaign['id'],campaign['version'],manager['version'])['token']
            service.publish(campaign['id'],token,'test-publish')
            imported=service.preview_import(campaign['id'],'csv','Phone,Enterprise\n+12025550199,Тест',{'phone':'Phone','enterprise':'Enterprise'})
            ids=service.commit_import(campaign['id'],imported['import_id'])['contact_ids']
            service.command(campaign['id'],{'kind':'start','version':0,'command_id':'test-start','contact_ids':ids})
            with closing(connect(path)) as db:
                self.assertIsNone(db.execute("SELECT json_extract(card,'$.stage') FROM attempt_cards").fetchone()[0])

    def test_browser_campaign_uses_same_initial_stage_as_live_admission(self):
        from agrobot.funnel import initial_stage
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            'CALL_BOT_DB': str(Path(work) / 'live.sqlite'), 'CALL_BOT_TEST_DB': str(Path(work) / 'test.sqlite'),
            'CALL_BOT_SEED_AGRO': 'false', 'CALL_BOT_MODE': 'observation', 'CALL_BOT_ADMIN_HOSTS': '',
            'CALL_BOT_ADMIN_PASSWORD': '', 'DEEPSEEK_API_KEY': '', 'DEEPSEEK_ALLOW_CONTEXT': 'false',
        }):
            services = Services(object(), TestTTS(), SimpleNamespace(llm=None))
            app = create_app(Settings(stream_audio=True, stream_answer=True, server_vad=True), services, QuietDetector)
            with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 40000)) as client:
                reports = app.state.integration.reports
                manager = reports.create_manager('Оборудование', 'blank')
                campaign = reports.create_campaign(manager['id'], 'Тест', 'blank')
                token = reports.preview(campaign['id'], campaign['version'], manager['version'])['token']
                cid = campaign['id']
                reports.publish(cid, token, 'publish-test')
                expected = initial_stage(campaign['blocks']['funnel'])
                self.assertEqual(expected, 'Новая')
                with client.websocket_connect('ws://localhost/ws/campaign/' + cid) as socket:
                    attempt = socket.receive_json()['attempt_id']
                    self.assertEqual(socket.receive_json()['type'], 'ready')
                    self.assertTrue(self.ack_reply(socket))
                    socket.send_json({'type':'question','text':'На этом всё'})
                    self.assertTrue(self.ack_reply(socket))
                for _ in range(60):
                    item = client.get(f'/api/campaigns/{cid}/test-results/{attempt}').json()
                    if item.get('result'):
                        break
                    time.sleep(.05)
                self.assertIsNotNone(item.get('result'), item)
                self.assertEqual(item['result']['axes']['stage'], expected)
                self.assertEqual(reports.queue(cid)['runs'], [])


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

    async def test_unknown_write_reconciles_using_original_key(self):
        from hashlib import sha256
        from integration.actions import encode
        with tempfile.TemporaryDirectory() as directory:
            scope = CallScope(owner_id='owner', manager_id='m', campaign_id='c', snapshot_id='s', attempt_id='test',
                              session_id='session', mode='browser_test')
            write = dict(id='book',skill='booking',kind='rest',mode='write',method='POST',url='https://test.example/book',
                         secret_ref='example',inputs=['date'],params={'date':'date'},result_paths={'status':'state','external_id':'id'},
                         success_status='ok',consent_required=True,retry_policy='same_key',idempotency_header='Idempotency-Key',conflict_policy='reconfirm',
                         verification={'status_tool_id':'status','key_input':'op_key','excluded_status':'absent'})
            status = dict(id='status',skill='booking',kind='rest',mode='read',method='GET',url='https://test.example/status',
                          secret_ref='example',inputs=['date','op_key'],params={'date':'date','key':'op_key'},
                          result_paths={'status':'state','external_id':'id','resource':'resource','input_fingerprint':'fingerprint'},
                          success_status='ok',consent_required=False,retry_policy='none',idempotency_header=None,conflict_policy='stop')
            snapshot = CampaignSnapshot(owner_id='owner', manager_id='m', campaign_id='c', snapshot_id='s', config_version=1,
                manager_version=1, profile={'skills':['booking']}, blocks={'dialogue':{},'schema':{'fields':[{'key':'date','type':'string'},{'key':'op_key','type':'string'}]},
                'funnel':{'stages':['New'],'rules':[]},'actions':{'tools':[write,status]},'delivery':{}})
            path=Path(directory)/'test.sqlite'
            port=CampaignActions(Path(directory)/'knowledge.sqlite',path,snapshot,scope,mock_responses={
                'book':{'outcome':'unknown','reason':'timeout'},
                'status':{'outcome':'succeeded','external_id':'test-confirmed','result':{'resource':'reservation',
                    'input_fingerprint':sha256(encode({'date':'Monday'}).encode()).hexdigest()}}})
            intent=ToolIntent(tool_call_id='t1',scope=scope,turn_id='turn1',tool_id='book',mode='write',inputs={'date':'Monday'},
                              consent_ref='utterance1',idempotency_key='same-key')
            effect=DialogueEffect(kind='write',scope=scope,effect_id='e1',turn_id='turn1',state_version=1,intent=intent)
            self.assertEqual((await port.execute(effect)).outcome,'unknown')
            receipt=await port.execute(effect)
            self.assertEqual(receipt.outcome,'succeeded')
            self.assertEqual(receipt.external_id,'test-confirmed')
            self.assertEqual((await port.execute(effect)).external_id,'test-confirmed')
            with closing(port.journal.connect()) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM integrated_tool_receipts').fetchone()[0],1)
                self.assertEqual(db.execute('SELECT count(*) FROM integrated_tool_receipt_history').fetchone()[0],2)

    async def test_published_knowledge_search_is_versioned_and_excludes_commercial(self):
        from agrobot.knowledge import KnowledgeStore
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'knowledge.sqlite'
            with closing(KnowledgeStore(path)) as store:
                store.publish('manager','m',0,[dict(id='manual',format='markdown',content='Справка: регламент обслуживания.',commercial=False)])
                store.publish('campaign','c',0,[
                    dict(id='prices',format='csv',content='name,price\nсекретный регламент,500',commercial=True),
                    dict(id='guide',format='json',content='{"service":"Плановый регламент"}',commercial=False),
                    dict(id='repair',format='csv',content='name,description\nрегламент,тест',commercial=False)])
                store.publish('campaign','c',1,[dict(id='later',format='markdown',content='Новая версия',commercial=False)])
            scope=CallScope(owner_id='owner',manager_id='m',campaign_id='c',snapshot_id='s',attempt_id='test',session_id='session',mode='browser_test')
            snapshot=CampaignSnapshot(owner_id='owner',manager_id='m',campaign_id='c',snapshot_id='s',config_version=1,
                manager_version=1,kb_versions={'m':1,'c':1},profile={'skills':[]},blocks={'dialogue':{},'schema':{'fields':[]},
                'funnel':{'stages':['New'],'rules':[]},'actions':{'tools':[]},'delivery':{}})
            port=CampaignActions(path,Path(directory)/'test.sqlite',snapshot,scope)
            intent=ToolIntent(tool_call_id='t1',scope=scope,turn_id='turn1',tool_id='published_knowledge_search',mode='read',inputs={'query':'регламент'})
            effect=DialogueEffect(kind='read',scope=scope,effect_id='e1',turn_id='turn1',state_version=1,intent=intent)
            receipt=await port.execute(effect)
            self.assertEqual(receipt.outcome,'succeeded')
            rows=receipt.result['rows']
            self.assertEqual({row['document_id'] for row in rows},{'manual','guide','repair'})
            self.assertTrue(all(row['version']==1 and not row['commercial'] for row in rows))

    async def test_test_only_rest_timeout_is_durable_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            scope=CallScope(owner_id='owner',manager_id='m',campaign_id='c',snapshot_id='s',attempt_id='test',session_id='session',mode='browser_test')
            tool=dict(id='book',skill='booking',kind='rest',mode='write',method='POST',url='https://test.example/book',secret_ref='example',inputs=['date'],params={'date':'date'},result_paths={'status':'state','external_id':'id'},success_status='ok',consent_required=True,retry_policy='same_key',idempotency_header='Idempotency-Key',conflict_policy='reconfirm')
            snapshot=CampaignSnapshot(owner_id='owner',manager_id='m',campaign_id='c',snapshot_id='s',config_version=1,manager_version=1,profile={'skills':['booking']},blocks={'dialogue':{},'schema':{'fields':[{'key':'date','type':'string'}]},'funnel':{'stages':['New'],'rules':[]},'actions':{'tools':[tool]},'delivery':{}})
            actions=CampaignActions(Path(directory)/'knowledge.sqlite',Path(directory)/'test.sqlite',snapshot,scope,mock_responses={'book':{'delay_ms':100}})
            intent=ToolIntent(tool_call_id='t1',scope=scope,turn_id='turn1',tool_id='book',mode='write',inputs={'date':'Monday'},consent_ref='utterance1',idempotency_key='same-key',deadline_ms=20)
            effect=DialogueEffect(kind='write',scope=scope,effect_id='e1',turn_id='turn1',state_version=1,intent=intent)
            first=await actions.execute(effect)
            self.assertEqual(first.outcome,'unknown')
            self.assertEqual((await actions.execute(effect)).receipt_id,first.receipt_id)

    async def test_unresolved_operation_blocks_same_transaction_in_new_attempt(self):
        from integration.actions import ActionJournal
        with tempfile.TemporaryDirectory() as work:
            journal=ActionJournal(Path(work)/'journal.sqlite')
            original={'owner_id':'owner','campaign_id':'c','attempt_id':'first'}
            next_scope=dict(original,attempt_id='next')
            intent={'mode':'write','recipient_id':4,'tool_id':'book','inputs':{'date':'Monday'},'snapshot_id':'snap'}
            self.assertEqual(journal.claim(original,'key1','digest1',intent)[0],'claimed')
            self.assertEqual(journal.claim(next_scope,'key2','digest2',intent)[0],'unresolved')
            self.assertEqual(journal.claim(next_scope,'key3','digest3',dict(intent,recipient_id=5))[0],'claimed')
            self.assertEqual(journal.claim(next_scope,'key4','digest4',dict(intent,inputs={'date':'Tuesday'}))[0],'claimed')
