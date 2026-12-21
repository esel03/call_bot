"""Configure a second industry entirely through the deployed manager UI API."""
import asyncio
import json
from uuid import uuid4
import httpx
import websockets
from browser_integration_smoke import BASE, WS_BASE, authorization, turn, wait_result


async def main():
    async with httpx.AsyncClient(headers={'Authorization':authorization()}, timeout=15) as client:
        async def api(method, path, body=None):
            response=await client.request(method, BASE+path, json=body) if body is not None else await client.request(method, BASE+path)
            response.raise_for_status()
            return response.json()
        tree=await api('GET','/api/tree')
        assert tree['studio']['mode']=='observation', 'Run mock acceptance only in a dedicated observation instance'
        client.headers['x-csrf-token']=tree['csrf']
        m=await api('POST','/api/managers',dict(name='Диспетчер сервиса · синтетический тест',template='blank',command_id=uuid4().hex))
        m['profile']['skills']=['external']
        m=await api('PUT',f"/api/managers/{m['id']}",dict(version=m['version'],profile=m['profile']))
        c=await api('POST',f"/api/managers/{m['id']}/campaigns",dict(name='Обслуживание оборудования · тест',template='blank',command_id=uuid4().hex))
        cid=c['id']; prefix=f'/api/campaigns/{cid}'
        blocks=c['blocks']
        blocks['dialogue']=dict(role='Диспетчер оборудования',goal='Собрать заявки на обслуживание',script='Уточните состояние и список оборудования.',knowledge_base='',branches={},objections={},collect=True)
        blocks['schema']={'fields':[{'key':'priority','type':'enum','options':['плановое','срочное'],'label':'приоритет обслуживания','question':'Какой приоритет обслуживания?','ask_in_call':True,'required_for_completion':True},
            {'key':'requests','type':'array<object>','fields':[{'key':'machine','type':'string','label':'оборудование','ask_in_call':True,'required_for_completion':True},
            {'key':'duration','type':'number','label':'длительность','unit':'ч','unit_aliases':['часов','часа'],'ask_in_call':True,'required_for_completion':True,'confirmation':'spoken'}]}]}
        blocks['funnel']={'stages':['Новая','Проверить','Принята'],'rules':[
            {'rule_id':'missing-duration','when':{'field':'requests.duration','op':'any_null'},'stage':'Проверить'},
            {'rule_id':'scheduled','when':{'field':'priority','op':'eq','value':'плановое'},'stage':'Принята'}]}
        blocks['actions']={'tools':[dict(id='reserve',skill='external',kind='rest',mode='write',method='POST',url='https://example.invalid/reservations',
            secret_ref='fixture',inputs=['priority'],params={'priority':'priority'},result_paths={'status':'status','external_id':'id'},success_status='ok',consent_required=True,retry_policy='same_key',idempotency_header='Idempotency-Key',conflict_policy='reconfirm')]}
        c=await api('PUT',prefix,dict(version=c['version'],name=c['name'],blocks=blocks))
        kb=await api('GET',prefix+'/knowledge')
        await api('POST',prefix+'/knowledge',dict(version=kb['version'], documents=[
            dict(id='hours',format='csv',commercial=True,content='machine,hours\nтрактор,5\nкомбайн,2'),
            dict(id='json-reference',format='json',commercial=False,content='{"service":"Плановый осмотр"}'),
            dict(id='md-reference',format='markdown',commercial=False,content='Регламент технического обслуживания')]))
        # Knowledge uses the existing versioned index and search API.
        found=await api('POST',prefix+'/knowledge/search',dict(query='Регламент',commercial=False))
        assert found['rows'], found
        preview=await api('POST',prefix+'/preview',dict(version=c['version'],manager_version=m['version']))
        assert preview.get('token') and not preview.get('blocked'), preview
        pub=await api('POST',prefix+'/publish',dict(token=preview['token'],command_id=uuid4().hex))
        imported=await api('POST',prefix+'/import/preview',dict(source='csv',text='Телефон,Организация\n+12025550196,Тест\n+12025550196,Тест',mapping={'phone':'Телефон','enterprise':'Организация'}))
        assert imported['accepted']==1 and imported['duplicates']==1, imported
        await api('POST',prefix+'/import',dict(import_id=imported['import_id']))
        q=await api('GET',prefix+'/queue')
        assert len(q['contacts'])==1 and not q['runs'], 'Import must not initiate dialing'
        assert (await api('POST',prefix+'/simulate',dict(card={'priority':'плановое','requests':[{'item_id':'x','machine':'трактор','duration':None}]})))
        headers={'Authorization':authorization()}
        async with websockets.connect(f'{WS_BASE}/ws/campaign/{cid}',additional_headers=headers,origin=BASE) as socket:
            started=json.loads(await socket.recv()); aid=started['attempt_id']; assert json.loads(await socket.recv())['type']=='ready'
            await turn(socket)
            for text in ['плановое','Подскажите регламент','трактор','5 часов','да','да','комбайн','2 часа','да','нет','Исправьте длительность первой позиции на 7 часов','да']:
                await socket.send(json.dumps(dict(type='question',text=text),ensure_ascii=False))
                result=await turn(socket)
                print(json.dumps({'input':text,'answer':result['answer']},ensure_ascii=False),flush=True)
            await socket.send(json.dumps(dict(type='question',text='Забронируйте обслуживание'),ensure_ascii=False))
            proposal=await turn(socket)
            print(json.dumps({'input':'Забронируйте обслуживание','answer':proposal['answer']},ensure_ascii=False),flush=True)
            wait_phrase=False
            if 'подтверждаете' in proposal['answer'].casefold():
                await socket.send(json.dumps(dict(type='question',text='да'),ensure_ascii=False)); confirmed=await turn(socket)
                print(json.dumps({'input':'да','answer':confirmed['answer']},ensure_ascii=False),flush=True)
                wait_phrase='Секунду, уточню информацию' in confirmed['answer']
            await socket.send(json.dumps(dict(type='question',text='готово'),ensure_ascii=False)); await turn(socket)
        item=await wait_result(client,cid,aid); fields=item['result']['card']['fields']
        assert [x['duration'] for x in fields['requests']]==[7,2],fields
        assert item['result']['axes']['stage']=='Принята',item['result']['axes']
        captures=item['materials']['capture']; receipts=captures.get('tool_receipts',[])
        verified_kb=any(r['mode']=='read' and r['outcome']=='succeeded' and (r.get('result') or {}).get('rows') for r in receipts)
        verified_mock=any(r['mode']=='write' and r['outcome']=='succeeded' and (r.get('external_id') or '').startswith('test-') for r in receipts)
        print(json.dumps({'profile':'zero-code-equipment','campaign_id':cid,'attempt_id':aid,'published':pub['published_version'],'import_accepted':imported['accepted'],'import_duplicates':imported['duplicates'],'kb_formats':3,'kb_search_hits':len(found['rows']),'requests':len(fields['requests']),'durations':[r['duration'] for r in fields['requests']],'axes':item['result']['axes'],'kb_voice_verified':verified_kb,'mock_write_verified':verified_mock,'wait_phrase':wait_phrase,'tool_receipts':len(receipts),'provider_valid':item['materials'].get('proposal') is not None},ensure_ascii=False),flush=True)
        if not verified_mock or not verified_kb:
            raise AssertionError('Expected live knowledge read and mock transactional action; other profile results verified')

if __name__=='__main__': asyncio.run(main())
