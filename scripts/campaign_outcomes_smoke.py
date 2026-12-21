"""Exercise the other Agro business-stage cases through the real browser-test channel."""
import argparse
import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import websockets
from browser_integration_smoke import BASE, WS_BASE, authorization, turn, wait_result


async def main(selected):
    zone=ZoneInfo('Europe/Moscow')
    now=datetime.now(zone)
    evening=now.replace(hour=18,minute=30,second=0,microsecond=0)
    future=(now+timedelta(days=1)).replace(hour=18,minute=30,second=0,microsecond=0)
    date_future=future.isoformat()
    same_day=evening>now
    cases=[
        ('non_target',['Не занимаемся этим'], 'Б1','manager_review','refused_non_target'),
        ('no_goods',['нет','готово'],'Б2','complete','active'),
        ('later',['позже',f'Перезвоните {date_future}','да'],'Б3','schedule_date','active'),
    ]
    if same_day:
        cases.append(('busy_evening',[f'Я занят, перезвоните {evening.isoformat()}','да'],'Б4','callback_evening','active'))
    if selected != 'all':
        cases=[case for case in cases if case[0]==selected]
    if not cases:
        raise ValueError('Requested callback slot unavailable at current local time')
    headers={'Authorization':authorization()}
    evidence=[]
    async with httpx.AsyncClient(headers=headers,timeout=15) as client:
        tree=(await client.get(BASE+'/api/tree')).json()
        cid=next(c['id'] for m in tree['managers'] for c in m['campaigns'] if c['name']=='Агро-закупки')
        for name,inputs,stage,action,refusal in cases:
            async with websockets.connect(f'{WS_BASE}/ws/campaign/{cid}',additional_headers=headers,origin=BASE) as socket:
                opened=json.loads(await socket.recv()); aid=opened['attempt_id']; assert json.loads(await socket.recv())['type']=='ready'
                await turn(socket)
                for text in inputs:
                    await socket.send(json.dumps(dict(type='question',text=text),ensure_ascii=False))
                    answer=await turn(socket)
                    print(json.dumps({'case':name,'input':text,'answer':answer['answer']},ensure_ascii=False),flush=True)
            item=await wait_result(client,cid,aid); axes=item['result']['axes']
            record={'case':name,'attempt_id':aid,'axes':axes,'job':item['job']['state'],'last_error':item['job'].get('last_error'),
                'next_plan':item['result'].get('next_plan'),'provider_valid':item['materials'].get('proposal') is not None,
                'expected':{'stage':stage,'next_action':action,'refusal_status':refusal}}
            record['passed']=axes['stage']==stage and axes['next_action']==action and axes['refusal_status']==refusal
            print(json.dumps(record,ensure_ascii=False),flush=True); evidence.append(record)
    print(json.dumps({'cases':evidence,'all_passed':all(x['passed'] for x in evidence)},ensure_ascii=False),flush=True)
    assert all(x['passed'] for x in evidence), 'One or more stage outcomes require review'

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--case',choices=('all','non_target','no_goods','later','busy_evening'),default='all')
    asyncio.run(main(parser.parse_args().case))
