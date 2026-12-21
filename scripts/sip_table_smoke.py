"""Run a real SIP two-row equipment collection with an addressed string correction."""

import argparse
import io
import json
import os
from hashlib import sha256
from pathlib import Path
import sys
import time
from urllib.parse import quote
import wave

import httpx

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

from sip_stand_smoke import BASE, command_id, request


FIXTURE = '+12025550186'
PHRASES = ('Тестовый трактор.', 'Ещё одна позиция.', 'Тестовый комбайн.', 'Больше нет.',
           'Исправьте оборудование первой позиции на тестовый экскаватор.', 'Готово.')


async def generate_audio(output):
    import numpy as np
    import soxr
    from app.bootstrap import build_services
    from app.config import Settings
    from app.contracts import SpeechRequest

    output.mkdir(mode=0o700,parents=True,exist_ok=True)
    async with httpx.AsyncClient() as client:
        async with build_services(client,Settings()) as services:
            for idx,text in enumerate(PHRASES,1):
                result=await services.tts.synthesize(SpeechRequest(text=text))
                with wave.open(io.BytesIO(result.data),'rb') as wav:
                    assert (wav.getnchannels(),wav.getsampwidth(),wav.getframerate())==(1,2,24000)
                    pcm=np.frombuffer(wav.readframes(wav.getnframes()),dtype='<i2')
                data=soxr.resample(pcm,24000,16000).astype('<i2').tobytes()
                path=output/f'table-{idx}.sln16'
                path.write_bytes(data)
                print(json.dumps(dict(path=path.name,bytes=len(data),sha256=sha256(data).hexdigest())),flush=True)


def start(client):
    manager=request(client,'POST','/api/managers',dict(name='Олег',template='blank',command_id=command_id()))
    campaign=request(client,'POST','/api/managers/'+manager['id']+'/campaigns',dict(
        name='Две заявки на оборудование · SIP тест',template='blank',command_id=command_id()))
    cid=campaign['id'];path='/api/campaigns/'+cid
    blocks=campaign['blocks']
    blocks['dialogue'].update(role='Диспетчер оборудования',goal='Собрать заявки на обслуживание',
                              script='Уточните оборудование по каждой позиции.')
    blocks['schema']={'fields':[dict(key='requests',type='array<object>',label='Заявки',fields=[
        dict(key='machine',type='string',label='оборудование',question='Какое оборудование?',
             ask_in_call=True,required_for_completion=True,confirmation='none')])]}
    blocks['delivery'].update(days=list(range(1,8)),timezone='UTC',window_start='00:00',window_end='23:59',
                              evening_start='18:00',attempt_limit=1)
    campaign=request(client,'PUT',path,dict(version=campaign['version'],name=campaign['name'],blocks=blocks))
    preview=request(client,'POST',path+'/preview',dict(version=campaign['version'],manager_version=manager['version']))
    request(client,'POST',path+'/publish',dict(token=preview['token'],command_id=command_id()))
    preview=request(client,'POST',path+'/import/preview',dict(source='csv',
        text=f'Телефон,Название,Зона\n{FIXTURE},Синтетическое оборудование,UTC',
        mapping=dict(phone='Телефон',enterprise='Название',timezone='Зона')))
    contacts=request(client,'POST',path+'/import',dict(import_id=preview['import_id']))['contact_ids']
    receipt=request(client,'POST',path+'/commands',dict(kind='start',version=0,command_id=command_id(),contact_ids=contacts))
    return cid,receipt['run_id']


def perform(output,timeout):
    if (os.environ.get('CALL_BOT_MODE')!='live' or FIXTURE not in os.environ.get('CALL_BOT_ALLOWED_TARGETS','').split(',')):
        raise ValueError('The local table fixture must be explicitly authorized')
    report={'fixture':FIXTURE,'passed':False}
    with httpx.Client(auth=(os.environ.get('CALL_BOT_ADMIN_USER','admin'),os.environ['CALL_BOT_ADMIN_PASSWORD']),timeout=15) as client:
        tree=request(client,'GET','/api/tree'); assert tree['studio']['dial']
        client.headers.update({'x-csrf-token':tree['csrf'],'content-type':'application/json'})
        cid,run=start(client); path='/api/campaigns/'+cid
        report.update(campaign_id=cid,run_id=run)
        print(json.dumps(report),flush=True)
        try:
            deadline=time.monotonic()+timeout
            while time.monotonic()<deadline:
                rows=request(client,'GET',path+'/attempts?run_id='+run)['rows']
                if rows and rows[0]['ended_at']:
                    aid=rows[0]['attempt_id']; detail=request(client,'GET',path+'/attempts/'+aid)
                    if detail.get('result'):
                        break
                time.sleep(2)
            else:
                raise TimeoutError('No completed local SIP table result')
            result=detail['result']; items=result['tables'].get('requests',[])
            report.update(attempt_id=aid, axes=result['axes'],items=items,
                          recording_state=detail['recording_state'],transcripts=detail['utterances'])
            report['audio_tracks']=[]
            for track in detail['tracks']:
                response=client.get(BASE+path+'/attempts/'+aid+'/audio/'+track['track_id']);response.raise_for_status()
                raw=response.content
                with wave.open(io.BytesIO(raw)) as w:
                    report['audio_tracks'].append(dict(track_id=track['track_id'],rate=w.getframerate(),frames=w.getnframes(),
                        sha256=sha256(raw).hexdigest(),digest_matches=sha256(raw).hexdigest()==track['sha256']))
            report['source_checks']=[]
            for item in items:
                field=item['fields']['machine'];sources=field.get('source') or []
                for source in sources if isinstance(sources,list) else [sources]:
                    response=client.get(BASE+path+'/attempts/'+aid+'/sources/'+quote(source['source_id'],safe=''))
                    resolved=response.json() if response.is_success else {}
                    report['source_checks'].append(dict(item_id=item['item_id'],source_id=source['source_id'],
                        status=response.status_code,quote_matches=resolved.get('quote')==source['quote'],
                        track_id=resolved.get('track_id'),clip_start_ms=resolved.get('audio_start_ms'),clip_end_ms=resolved.get('audio_end_ms')))
            report['exports']=[]
            for fmt in ('json','csv'):
                response=client.get(BASE+path+'/export',params={'run_id':run,'format':fmt})
                report['exports'].append(dict(format=fmt,status=response.status_code,bytes=len(response.content)))
            assert len(items)==2 and len({item['item_id'] for item in items})==2
            cells=[item['fields']['machine'] for item in items]
            assert [cell['value'].casefold().rstrip('.!') for cell in cells]==['тестовый экскаватор','тестовый комбайн']
            assert all(cell['status']=='confirmed' for cell in cells)
            assert result['axes']['next_action']=='complete' and result['axes']['technical_status']=='answered'
            assert report['recording_state']=='ready' and len(report['audio_tracks'])==2
            assert all(t['rate']==16000 and t['digest_matches'] for t in report['audio_tracks'])
            assert len(report['source_checks'])>=2 and all(r['status']==200 and r['quote_matches'] and r['track_id']=='in'
                and r['clip_end_ms']>r['clip_start_ms'] for r in report['source_checks'])
            assert all(r['status']==200 for r in report['exports'])
            report['passed']=True
        finally:
            q=request(client,'GET',path+'/queue?run_id='+run)
            if 'campaign' not in q['pauses']:
                request(client,'POST',path+'/commands',dict(kind='pause',level='campaign',version=q['version'],
                    run_id=run,command_id=command_id()))
            report['post_test_state']=request(client,'GET',path+'/queue?run_id='+run)['state']
            output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps(report,ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generate-audio',type=Path)
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-sip-table.json'))
    parser.add_argument('--timeout',type=int,default=105)
    args=parser.parse_args()
    if args.generate_audio:
        import asyncio
        asyncio.run(generate_audio(args.generate_audio))
    else:
        perform(args.output,args.timeout)
