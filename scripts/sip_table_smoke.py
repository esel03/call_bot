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


FIXTURES = {
    '+12025550186': ('table', ('Тестовый трактор.', 'Ещё одна позиция.', 'Тестовый комбайн.', 'Больше нет.',
                        'Исправьте оборудование первой позиции на тестовый экскаватор.', 'Готово.'),
                        ('тестовый экскаватор','тестовый комбайн')),
    '+12025550183': ('table-retest', ('Трактор для ремонта.', 'Да, верно.', 'Фрезерный станок.', 'На этом всё.',
                        'Исправьте оборудование первой позиции на токарный станок.', 'На этом всё.'),
                        ('токарный станок','фрезерный станок')),
}
FIXTURES['+12025550182']=FIXTURES['+12025550183']
FIXTURES['+12025550181']=FIXTURES['+12025550183']
FIXTURES['+12025550180']=FIXTURES['+12025550183']
FIXTURES['+12025550179']=FIXTURES['+12025550183']


async def generate_audio(output,fixture,verify_asr=False):
    import numpy as np
    import soxr
    from app.bootstrap import build_detector_factory, build_services
    from app.config import Settings
    from app.contracts import SpeechRequest

    output.mkdir(mode=0o700,parents=True,exist_ok=True)
    prefix,phrases,expected=FIXTURES[fixture]
    checks=[]
    settings=Settings()
    detector_factory=build_detector_factory(settings) if verify_asr else None
    async with httpx.AsyncClient() as client:
        async with build_services(client,settings) as services:
            for idx,text in enumerate(phrases,1):
                result=await services.tts.synthesize(SpeechRequest(text=text))
                with wave.open(io.BytesIO(result.data),'rb') as wav:
                    assert (wav.getnchannels(),wav.getsampwidth(),wav.getframerate())==(1,2,24000)
                    pcm=np.frombuffer(wav.readframes(wav.getnframes()),dtype='<i2')
                data=soxr.resample(pcm,24000,16000).astype('<i2').tobytes()
                path=output/f'{prefix}-{idx}.sln16'
                path.write_bytes(data)
                check=dict(path=path.name,text=text,bytes=len(data),sha256=sha256(data).hexdigest())
                if detector_factory:
                    check.update(await recognize_fixture(data,services.stt,detector_factory()))
                checks.append(check)
                print(json.dumps(check,ensure_ascii=False),flush=True)
    if verify_asr:
        report=dict(fixture=fixture,checks=checks,codec='G.711 μ-law 8 kHz roundtrip',
                    checked_turns=await verify_dialogue([check['asr'] for check in checks],expected))
        (output/'preflight.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')


async def recognize_fixture(data,stt,detector):
    """Use the production VAD and half-second streaming batches after a G.711 pass."""
    import audioop
    import numpy as np
    import soxr
    from app.contracts import PCMInputChunk, UtteranceAudio, UtteranceEnded, UtteranceStarted
    from app.conversation import ASR_BATCH_BYTES

    pcm16=np.frombuffer(data,dtype='<i2')
    pcm8=soxr.resample(pcm16,16000,8000).astype('<i2').tobytes()
    decoded=audioop.ulaw2lin(audioop.lin2ulaw(pcm8,2),2)
    signal=soxr.resample(np.frombuffer(decoded,dtype='<i2'),8000,16000).astype('<i2').tobytes()
    signal=bytes(32000)+signal+bytes(96000)
    signal+=bytes((-len(signal))%640)
    active=None;utterances=[]
    for offset in range(0,len(signal),640):
        for event in detector.feed(PCMInputChunk(signal[offset:offset+640])):
            if isinstance(event,UtteranceStarted):
                active=bytearray(event.audio.data)
            elif isinstance(event,UtteranceAudio) and active is not None:
                active.extend(event.audio.data)
            elif isinstance(event,UtteranceEnded) and active is not None:
                utterances.append(bytes(active));active=None
    if len(utterances)!=1:
        return dict(vad_utterances=len(utterances),asr='')
    stream=await stt.open_stream()
    try:
        pcm=utterances[0]
        for offset in range(0,len(pcm),ASR_BATCH_BYTES):
            await stream.feed(PCMInputChunk(pcm[offset:offset+ASR_BATCH_BYTES]))
        final=await stream.finish()
    finally:
        await stream.close()
    return dict(vad_utterances=1,recognized_pcm_ms=len(pcm)//32,asr=final.text)


async def verify_dialogue(transcripts,expected):
    from integration.contracts import CallScope,CampaignSnapshot
    from integration.dialogue import DialogueController

    scope=CallScope(owner_id='preflight',manager_id='preflight',campaign_id='preflight',snapshot_id='preflight',
        attempt_id='preflight',session_id='preflight',mode='browser_test',manager_version=1,config_version=1)
    blocks={'dialogue':{'role':'Диспетчер','goal':'Собрать заявки','script':'Уточните оборудование.'},
            'schema':{'fields':[dict(key='requests',type='array<object>',fields=[dict(key='machine',type='string',
              label='оборудование',question='Какое оборудование?',ask_in_call=True,required_for_completion=True,
              confirmation='none')])]},'funnel':{'stages':['Новая'],'rules':[]},'actions':{'tools':[]},
            'delivery':{'timezone':'UTC'}}
    snapshot=CampaignSnapshot(owner_id='preflight',manager_id='preflight',campaign_id='preflight',snapshot_id='preflight',
        manager_version=1,config_version=1,profile={'name':'Олег','skills':[]},blocks=blocks)
    controller=DialogueController(snapshot,scope)
    response=await controller.start_call()
    await controller.on_delivery(response.response_id)
    for text in transcripts:
        if not text:
            return False
        response=await controller.on_final(text)
        await controller.on_delivery(response.response_id)
    result=await controller.finish()
    return result.status=='complete' and controller.terminal and tuple(row['machine'].casefold().rstrip('.!')
        for row in result.card['requests'])==expected


def start(client,fixture):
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
        text=f'Телефон,Название,Зона\n{fixture},Синтетическое оборудование,UTC',
        mapping=dict(phone='Телефон',enterprise='Название',timezone='Зона')))
    contacts=request(client,'POST',path+'/import',dict(import_id=preview['import_id']))['contact_ids']
    receipt=request(client,'POST',path+'/commands',dict(kind='start',version=0,command_id=command_id(),contact_ids=contacts))
    return cid,receipt['run_id']


def perform(output,timeout,fixture,campaign_id=None,run_id=None,base_attempt_id=None):
    if (os.environ.get('CALL_BOT_MODE')!='live' or fixture not in os.environ.get('CALL_BOT_ALLOWED_TARGETS','').split(',')):
        raise ValueError('The local table fixture must be explicitly authorized')
    if bool(campaign_id)!=bool(run_id):
        raise ValueError('Monitor-only mode requires both campaign and run ID')
    monitor_only=campaign_id is not None
    if base_attempt_id and not monitor_only:
        raise ValueError('A prior attempt may be checked only in monitor-only mode')
    report={'fixture':fixture,'passed':False,'monitor_only':monitor_only}
    with httpx.Client(auth=(os.environ.get('CALL_BOT_ADMIN_USER','admin'),os.environ['CALL_BOT_ADMIN_PASSWORD']),timeout=15) as client:
        tree=request(client,'GET','/api/tree'); assert tree['studio']['dial']
        client.headers.update({'x-csrf-token':tree['csrf'],'content-type':'application/json'})
        cid,run=(campaign_id,run_id) if monitor_only else start(client,fixture)
        path='/api/campaigns/'+cid
        if monitor_only:
            q=request(client,'GET',path+'/queue?run_id='+run)
            ids={item['contact_id']:item['phone'] for item in q['contacts']}
            if not q['jobs'] or {ids[job['contact_id']] for job in q['jobs']}!={fixture}:
                raise ValueError('The monitored run does not match the authorized local fixture')
        report.update(campaign_id=cid,run_id=run)
        if base_attempt_id:
            base_detail=request(client,'GET',path+'/attempts/'+base_attempt_id)
            report.update(base_attempt_id=base_attempt_id,base_items=base_detail['result']['tables']['requests'])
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
                    source_attempt=source.get('attempt_id',aid)
                    response=client.get(BASE+path+'/attempts/'+source_attempt+'/sources/'+quote(source['source_id'],safe=''))
                    resolved=response.json() if response.is_success else {}
                    full_quote=resolved.get('quote') or ''
                    same=full_quote[source.get('start_char',0):source.get('end_char',len(full_quote))]==source['quote']
                    report['source_checks'].append(dict(item_id=item['item_id'],source_attempt_id=source_attempt,source_id=source['source_id'],
                        status=response.status_code,quote_matches=same,
                        track_id=resolved.get('track_id'),clip_start_ms=resolved.get('audio_start_ms'),clip_end_ms=resolved.get('audio_end_ms')))
            report['exports']=[]
            for fmt in ('json','csv'):
                response=client.get(BASE+path+'/export',params={'run_id':run,'format':fmt})
                report['exports'].append(dict(format=fmt,status=response.status_code,bytes=len(response.content)))
            assert len({item['item_id'] for item in items})==len(items)
            expected=FIXTURES[fixture][2]
            cells=[item['fields']['machine'] for item in items]
            values=tuple(cell['value'].casefold().rstrip('.!') for cell in cells)
            if base_attempt_id:
                # The published campaign and recipient were reused. The
                # pinned base card keeps existing items on an independent run.
                # Correct the original first row and append one new row;
                # preserve all untouched historical rows and their sources.
                base=report['base_items']
                assert len(base)>=2 and len(items)==len(base)+1
                assert [item['item_id'] for item in items[:-1]]==[item['item_id'] for item in base]
                assert all(item==previous for item,previous in zip(items[1:-1],base[1:]))
                assert items[-1]['item_id'] not in {item['item_id'] for item in base}
                assert values[0]==expected[0] and values[-1]==expected[1]
                report['base_rows_preserved']=True
                report['addressed_correction_verified']=items[0]['item_id']==base[0]['item_id']
            else:
                assert len(items)==2 and values==expected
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
            if not monitor_only and 'campaign' not in q['pauses']:
                request(client,'POST',path+'/commands',dict(kind='pause',level='campaign',version=q['version'],
                    run_id=run,command_id=command_id()))
            report['post_test_state']=request(client,'GET',path+'/queue?run_id='+run)['state']
            output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps(report,ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generate-audio',type=Path)
    parser.add_argument('--verify-asr',action='store_true')
    parser.add_argument('--fixture',choices=tuple(FIXTURES),default='+12025550186')
    parser.add_argument('--campaign-id')
    parser.add_argument('--run-id')
    parser.add_argument('--base-attempt-id',help='Verify that a repeated published campaign preserves untouched prior rows')
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-sip-table.json'))
    parser.add_argument('--timeout',type=int,default=105)
    args=parser.parse_args()
    if args.generate_audio:
        import asyncio
        asyncio.run(generate_audio(args.generate_audio,args.fixture,args.verify_asr))
    else:
        perform(args.output,args.timeout,args.fixture,args.campaign_id,args.run_id,args.base_attempt_id)
