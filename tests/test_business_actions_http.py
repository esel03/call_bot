"""Local real HTTP fixture for the live action service: no external provider needed."""
import asyncio
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread, Lock
from time import perf_counter, sleep
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs
from datetime import datetime, UTC
from uuid import uuid4

from agro_tests import test_post_call33_06 as legacy
from agrobot import completion
from integration.actions import ActionJournal, CampaignActions, encode, recover_unknown_writes
from integration.contracts import CallScope, CampaignSnapshot, DialogueEffect, ToolIntent

SECRET='local-fixture-credential'


class Provider:
    def __init__(self):
        self.operations={}
        self.calls=[]
        self.lock=Lock()
        fixture=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def reply(self,code,body):
                raw=json.dumps(body).encode()
                try:
                    self.send_response(code)
                    self.send_header('Content-Type','application/json')
                    self.send_header('Content-Length',str(len(raw)))
                    self.end_headers(); self.wfile.write(raw)
                except (BrokenPipeError,ConnectionResetError): pass
            def do_POST(self):
                parameters=json.loads(self.rfile.read(int(self.headers['content-length'])))
                key=self.headers.get('Idempotency-Key')
                with fixture.lock:
                    fixture.calls.append(('POST',self.path,key))
                if self.headers.get('Authorization')!='Bearer '+SECRET:
                    return self.reply(403,{})
                if parameters['sku'].startswith('conflict'):
                    return self.reply(409,{})
                if parameters['sku']=='no-id':
                    return self.reply(200,{'state':'ok'})
                if parameters['sku']=='secret-response':
                    return self.reply(200,{'state':'ok','id':SECRET})
                with fixture.lock:
                    result=fixture.operations.setdefault(key,{'state':'ok','id':'receipt-'+key,'resource':parameters['sku'],
                       'fingerprint':sha256(encode(parameters).encode()).hexdigest(),'key':key})
                if parameters['sku']=='lost-response':sleep(.3)
                if parameters['sku']=='wait-write':sleep(1.15)
                return self.reply(200,result)
            def do_GET(self):
                url=urlsplit(self.path); args={k:v[0] for k,v in parse_qs(url.query).items()}
                with fixture.lock:fixture.calls.append(('GET',url.path,args.get('key')))
                if self.headers.get('Authorization')!='Bearer '+SECRET:
                    return self.reply(403,{})
                if url.path=='/status':
                    result=fixture.operations.get(args['key'])
                    if not result:return self.reply(404,{'state':'absent'})
                    if args.get('sku')=='wrong-proof':result=dict(result,fingerprint='wrong')
                    return self.reply(200,result)
                if url.path=='/options':
                    if args.get('sku')=='conflict-slow':sleep(.3)
                    return self.reply(200,{'state':'ok','choices':[{'sku':'available','rate':42}]})
                if args.get('sku')=='slow':sleep(3.2)
                if args.get('sku')=='wait':sleep(1.15)
                return self.reply(200,{'state':'ok','data':'fixture response'})
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=Thread(target=self.server.serve_forever,daemon=True); self.thread.start()
        self.url=f'http://127.0.0.1:{self.server.server_port}'
    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join()


def tools(url):
    def common(id,mode,path,inputs,params,paths):
        return dict(id=id,skill='order',kind='rest',mode=mode,method='POST' if mode=='write' else 'GET',url=url+path,
            secret_ref='orders',inputs=inputs,params=params,result_paths=paths,success_status='ok',consent_required=mode=='write',
            retry_policy='same_key' if mode=='write' else 'none',idempotency_header='Idempotency-Key' if mode=='write' else None,
            conflict_policy='reconfirm' if mode=='write' else 'stop')
    write=common('order','write','/write',['sku','rate'],{'sku':'sku','rate':'rate'},{'status':'state','external_id':'id'})
    write['verification']={'status_tool_id':'status','key_input':'op_key','excluded_status':'absent','options_tool_id':'options'}
    status=common('status','read','/status',['sku','op_key'],{'sku':'sku','key':'op_key'},
        {'status':'state','external_id':'id','resource':'resource','input_fingerprint':'fingerprint','idempotency_key':'key'})
    options=common('options','read','/options',['sku'],{'sku':'sku'},{'status':'state','options':'choices'})
    read=common('read','read','/read',['sku'],{'sku':'sku'},{'status':'state','result':'data'})
    return [write,status,options,read]


class LiveHTTPActions(IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider=Provider(); self.addCleanup(self.provider.close)
        self.env=patch.dict('os.environ',{'CALL_BOT_SECRET_ORDERS':SECRET});self.env.start();self.addCleanup(self.env.stop)
        self.case=legacy.Finalize();self.case.start(stage=legacy.EMPTY,order=True);self.addCleanup(self.case.doCleanups)
        self.path=self.case.path
        run=completion.AttemptStore(self.case.db,completion._now)._run(legacy.RUN)
        row=completion._load(self.case.db,run,self.case.key); binding=completion._binding(row); key=completion._key(row)
        self.scope=CallScope(**{k:binding[k] for k in ('owner_id','campaign_id','run_id','contact_id','attempt_id','line_id','call_id','session_id','plan_version','snapshot_id','reservation_version')},
            manager_id=row['snapshot']['manager_id'],recipient_id=row['recipient_id'],job_id=key['job_id'],reservation_id=key['reservation_id'],
            admission_version=key['admission_version'],claim_version=key['claim_version'],mode='live',base_card_version=5)
        self.view=deepcopy(self.case.cfg);self.declarations=tools(self.provider.url)
        self.view['blocks']['actions']['tools']=self.declarations
        with self.case.db as db:
            db.execute('UPDATE config_snapshots SET body=? WHERE snapshot_id=?',(json.dumps(self.view),self.scope.snapshot_id))
            db.execute('UPDATE published_campaigns SET blocks=? WHERE owner_id=? AND campaign_id=?',(json.dumps(self.view['blocks']),self.scope.owner_id,self.scope.campaign_id))
        self.snapshot=CampaignSnapshot.from_view(self.view,self.scope)
        self.port=CampaignActions(self.path,self.path,self.snapshot,self.scope,allowed_hosts=('127.0.0.1',))

    def effect(self,sku,*,mode='write',key='stable-key',deadline=3000):
        intent=ToolIntent(tool_call_id=uuid4().hex,scope=self.scope,turn_id='turn1',tool_id='order' if mode=='write' else 'read',mode=mode,
            inputs={'sku':sku,'rate':42} if mode=='write' else {'sku':sku},consent_ref='verified-assent' if mode=='write' else None,
            idempotency_key=key if mode=='write' else None,deadline_ms=deadline)
        return DialogueEffect(kind=mode,scope=self.scope,effect_id=uuid4().hex,turn_id='turn1',state_version=1,intent=intent)

    def end_call(self):
        self.case.send('line',status='line_ended',end_reason='remote_hangup',**legacy.LINE)

    async def recover(self,owner=None):
        return await recover_unknown_writes(self.path,self.path,owner or self.scope.owner_id,('127.0.0.1',))

    def counts(self):
        return sum(m=='POST' for m,_,_ in self.provider.calls),sum(m=='GET' and p=='/status' for m,p,_ in self.provider.calls)

    async def test_real_http_read_and_bounded_timeout(self):
        receipt=await self.port.execute(self.effect('short',mode='read'))
        self.assertEqual(receipt.outcome,'succeeded');self.assertEqual(receipt.result['result'],'fixture response')
        start=perf_counter(); receipt=await self.port.execute(self.effect('slow',mode='read'))
        self.assertEqual(receipt.outcome,'timeout');self.assertLess(perf_counter()-start,3.35)

    async def test_lost_response_restart_after_hangup_reconciles_without_second_post(self):
        effect=self.effect('lost-response',deadline=100)
        receipt=await self.port.execute(effect)
        self.assertEqual(receipt.outcome,'unknown');self.assertEqual(self.counts(),(1,0))
        self.end_call()
        self.assertEqual((await self.port.execute(effect)).outcome,'forbidden')
        recovered=await self.recover()
        self.assertEqual(recovered['reconciled'],1);self.assertEqual(self.counts(),(1,1))
        saved=ActionJournal(self.path).saved(self.scope.model_dump(mode='json'),'stable-key')
        self.assertEqual(saved['outcome'],'succeeded');self.assertEqual(saved['external_id'],'receipt-stable-key')
        self.assertEqual((await self.recover())['claimed'],0);self.assertEqual(self.counts(),(1,1))

    async def test_crash_after_durable_intent_and_provider_commit(self):
        effect=self.effect('available'); intent=effect.intent
        tool,request=self.port._tool(intent)
        identity={'tool_id':intent.tool_id,'mode':intent.mode,'inputs':intent.inputs,'consent_ref':intent.consent_ref,
                  'snapshot_id':self.scope.snapshot_id,'recipient_id':self.scope.recipient_id}
        digest=sha256(encode(identity).encode()).hexdigest()
        journal=ActionJournal(self.path); scope=self.scope.model_dump(mode='json')
        saved=dict(identity,scope=scope,tool_call_id=intent.tool_call_id,turn_id=intent.turn_id)
        self.assertEqual(journal.claim(scope,'stable-key',digest,saved)[0],'claimed')
        self.assertEqual((await self.port._request(tool,request,intent))[0],'succeeded')
        # Simulate lost process before receipt commit, and an expired send budget.
        with closing(journal.connect()) as db,db:db.execute('UPDATE integrated_tool_receipts SET reconcile_due=0')
        self.end_call()
        self.assertEqual((await self.recover('foreign'))['claimed'],0)
        self.assertEqual((await self.recover())['reconciled'],1);self.assertEqual(self.counts(),(1,1))
        self.assertEqual(journal.saved(scope,'stable-key')['outcome'],'succeeded')

    async def test_unknown_status_wrong_fingerprint_and_revoked_route(self):
        effect=self.effect('lost-response',deadline=100)
        self.assertEqual((await self.port.execute(effect)).outcome,'unknown')
        self.end_call()
        # Current publication revoked old write/status declarations. No status call.
        changed=deepcopy(self.view['blocks']);changed['actions']['tools']=[]
        with self.case.db as db:db.execute('UPDATE published_campaigns SET blocks=?',(json.dumps(changed),))
        self.assertEqual((await self.recover())['unresolved'],1)
        self.assertEqual(self.counts(),(1,0))
        self.assertEqual(self.port.journal.saved(self.scope.model_dump(mode='json'),'stable-key')['outcome'],'unknown')

    async def test_wrong_status_fingerprint_keeps_unknown(self):
        effect=self.effect('wrong-proof')
        # Force provider success into durable unknown to mimic response loss.
        first=await self.port.execute(effect);self.assertEqual(first.outcome,'succeeded')
        scope=self.scope.model_dump(mode='json');unknown=first.model_copy(update={'outcome':'unknown','external_id':None,'result':None})
        with closing(self.port.journal.connect()) as db,db:
            db.execute('UPDATE integrated_tool_receipts SET receipt=?,reconcile_due=0',(unknown.model_dump_json(),))
        self.end_call(); self.assertEqual((await self.recover())['unresolved'],1)
        self.assertEqual(self.counts(),(1,1)); self.assertEqual(self.port.journal.saved(scope,'stable-key')['outcome'],'unknown')

    async def test_409_options_reconfirmation_and_budget_preserve_conflict(self):
        result=await self.port.execute(self.effect('conflict'))
        self.assertEqual(result.outcome,'conflict');self.assertEqual(result.result['options'],[{'sku':'available','rate':42}])
        self.assertEqual((await self.port.execute(self.effect('available',key='new-key'))).outcome,'succeeded')
        self.assertEqual(len(self.provider.operations),1)
        start=perf_counter(); result=await self.port.execute(self.effect('conflict-slow',key='slow-key',deadline=100))
        self.assertEqual(result.outcome,'conflict');self.assertLess(perf_counter()-start,.35)

    async def test_payload_credentials_and_external_id(self):
        self.assertEqual((await self.port.execute(self.effect(SECRET,key='secret-input'))).outcome,'forbidden')
        self.assertEqual(self.counts(),(0,0))
        self.assertEqual((await self.port.execute(self.effect('secret-response',key='secret-output'))).outcome,'unknown')
        self.assertEqual((await self.port.execute(self.effect('no-id',key='missing-id'))).outcome,'unknown')
        with closing(self.port.journal.connect()) as db:
            serialized=' '.join(' '.join(str(v) for v in row) for row in db.execute('SELECT intent,receipt FROM integrated_tool_receipts'))
        self.assertNotIn(SECRET,serialized)

    async def test_expired_recovery_generation_cannot_commit(self):
        await self.port.execute(self.effect('lost-response',deadline=100))
        journal=ActionJournal(self.path);old=journal.claim_recovery(self.scope.owner_id)
        with closing(journal.connect()) as db,db:db.execute('UPDATE integrated_tool_receipts SET reconcile_lease_until=0')
        new=journal.claim_recovery(self.scope.owner_id)
        self.assertGreater(new['reconcile_generation'],old['reconcile_generation'])
        self.assertFalse(journal.finish_recovery(old,error='obsolete'))
        self.assertTrue(journal.finish_recovery(new,error='review'))


    async def test_real_wait_phrase_and_late_receipt_after_speech_cancel(self):
        from integration.dialogue import DialogueController
        control=DialogueController(self.snapshot,self.scope,effects=self.port,initial_card={'sku':'wait-write','rate':42})
        await control.on_delivery((await control.start_call()).response_id)
        promise=await control.on_final('Забронируйте обслуживание')
        self.assertIn('Подтверждаете',promise.text)
        self.assertEqual(self.counts(),(0,0))
        await control.on_delivery(promise.response_id)
        wait=asyncio.Event(); filler=[]; start=perf_counter()
        async def announce(response):
            filler.append((response,perf_counter()-start));wait.set()
        task=asyncio.create_task(control.on_final('да',on_wait=announce))
        await asyncio.wait_for(wait.wait(),2)
        self.assertIn('Секунду',filler[0][0].text)
        self.assertGreaterEqual(filler[0][1],.95);self.assertLess(filler[0][1],1.3)
        await control.on_interrupt(filler[0][0].response_id)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        capture=await control.finish()
        self.assertEqual(len(capture.tool_receipts),1)
        self.assertEqual(capture.tool_receipts[0].outcome,'succeeded')
        self.assertFalse(any('Операция подтверждена' in x.text for x in capture.speech))
        self.assertEqual(self.counts(),(1,0))
        self.assertEqual(self.port.journal.saved(self.scope.model_dump(mode='json'),
                        capture.tool_receipts[0].operation_key)['outcome'],'succeeded')

    async def test_revocation_between_claim_and_network_send(self):
        original=self.port._tool; calls=[]
        def authorization(intent,**kwargs):
            calls.append(intent.tool_call_id)
            if len(calls)==2:
                current=deepcopy(self.view['blocks']);current['actions']['tools']=[]
                with self.case.db as db:db.execute('UPDATE published_campaigns SET blocks=?',(json.dumps(current),))
            return original(intent,**kwargs)
        with patch.object(self.port,'_tool',side_effect=authorization):
            result=await self.port.execute(self.effect('available'))
        self.assertEqual(result.outcome,'forbidden')
        self.assertEqual(self.counts(),(0,0))
        self.assertEqual(len(calls),2)

    async def test_report_current_reconciliation_and_authorized_receipt_sources(self):
        from agrobot.api_reports import Reports
        effect=self.effect('lost-response',deadline=100)
        first=await self.port.execute(effect)
        self.assertEqual(first.outcome,'unknown')
        self.case.observe('stock','Пусто',self.case.say('U1','Пусто'))
        packet=self.case.close_line();self.assertEqual(self.case.take(),packet)
        decision=self.case.finalize(packet)
        before=self.case.db.execute('SELECT packet FROM reservation_progress').fetchone()[0]
        self.assertEqual((await self.recover())['reconciled'],1)
        report=Reports(self.path,self.scope.owner_id,dids=['out'],lines=['survey'],skills=['order'])
        with report.db(True) as db:
            # Register the published fixture in the editor's visible tree.
            db.execute('INSERT OR IGNORE INTO manager_drafts VALUES(?,?,?,?)',
                (self.scope.owner_id,self.scope.manager_id,self.view['manager_version'],json.dumps(self.view['profile'])))
            db.execute('INSERT OR IGNORE INTO campaign_drafts VALUES(?,?,?,?,?)',
                (self.scope.owner_id,self.scope.campaign_id,self.scope.manager_id,self.view['config_version'],json.dumps(self.view['blocks'])))
            db.execute('INSERT OR IGNORE INTO web_campaigns VALUES(?,?,?,?)',
                (self.scope.owner_id,self.scope.campaign_id,'Synthetic','blank'))
        aid,cid=self.scope.attempt_id,self.scope.campaign_id
        view=report.detail(cid,aid);history=view['action_receipt_history']
        self.assertEqual([(r['status'],r['current']) for r in history],[('unknown',False),('succeeded',True)])
        self.assertEqual(history[-1]['external_id'],'receipt-stable-key')
        self.assertEqual(report.detail(cid,aid)['action_receipt_history'],history)
        self.assertEqual(view['result']['decision_id'],decision['decision_id'])
        for entry in history:
            source=report.source(cid,aid,entry['source_id'])
            self.assertEqual(source['tool'],entry);self.assertNotIn(SECRET,json.dumps(source))
        with self.assertRaises(PermissionError):report.source(cid,'foreign-attempt',history[-1]['source_id'])
        with self.assertRaises(PermissionError):report.source('foreign-campaign',aid,history[-1]['source_id'])
        foreign=Reports(self.path,'foreign-owner')
        with self.assertRaises(PermissionError):foreign.detail(cid,aid)
        # Even old/foreign provider result bodies in the journal cannot export
        # credentials through the read-only receipt view.
        unsafe=first.model_copy(update={'receipt_id':uuid4().hex,'result':{'payload':SECRET}})
        with closing(self.port.journal.connect()) as db,db:
            db.execute('INSERT INTO integrated_tool_receipt_history VALUES (?,?,?,?,?,?)',
                (unsafe.receipt_id,self.scope.owner_id,cid,aid,'stable-key',unsafe.model_dump_json()))
        redacted=report.source(cid,aid,f'action-receipt:{aid}:{unsafe.receipt_id}')['tool']
        self.assertTrue(redacted['result_redacted']);self.assertNotIn(SECRET,json.dumps(redacted))
        after=self.case.db.execute('SELECT packet FROM reservation_progress').fetchone()[0]
        self.assertEqual(before,after)
