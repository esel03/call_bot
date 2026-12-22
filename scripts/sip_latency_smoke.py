"""Run the 30-turn real PJSIP benchmark on the isolated Call Bot host.

This test is intentionally scoped to the synthetic local latency fixture endpoints.
Host MixMonitor measures actual digital RTP-side speech at the subscriber.
"""
import argparse
import datetime as dt
from hashlib import sha256
import io
import json
from math import ceil, sqrt
from pathlib import Path
import struct
import time
from uuid import uuid4
import wave

import requests

PHONES = ('+12025550195', '+12025550194', '+12025550192')
BASE = 'http://127.0.0.1:8002'


def api(client, method, path, body=None):
    response = client.request(method, BASE + path, json=body, timeout=10)
    response.raise_for_status()
    return response.json()


def start(client,phone):
    mark = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    manager = api(client, 'POST', '/api/managers', dict(name='Тест', template='blank', command_id=uuid4().hex))
    campaign = api(client,'POST','/api/managers/'+manager['id']+'/campaigns',dict(name='SIP 30 '+mark,template='blank',command_id=uuid4().hex))
    cid=campaign['id'];path='/api/campaigns/'+cid
    blocks=campaign['blocks']
    blocks['dialogue'].update(role='Диспетчер',goal='Собрать 30 тестовых значений',script='Задавать вопросы последовательно.')
    blocks['schema']={'fields':[dict(key=f'value_{i:02}', type='string', label=f'Образец {i}', question='Назовите образец.', confirmation='none', ask_in_call=True, required_for_completion=True) for i in range(1,31)]}
    blocks['delivery'].update(days=list(range(1,8)),timezone='UTC',window_start='00:00',window_end='23:59',evening_start='18:00',attempt_limit=1)
    campaign=api(client,'PUT',path,dict(version=campaign['version'],name=campaign['name'],blocks=blocks))
    preview=api(client,'POST',path+'/preview',dict(version=campaign['version'],manager_version=manager['version']))
    api(client,'POST',path+'/publish',dict(token=preview['token'],command_id=uuid4().hex))
    batch=api(client,'POST',path+'/import/preview', dict(source='csv',text=f'Телефон,Название,Зона\n{phone},Синтетический SIP fixture,UTC',mapping=dict(phone='Телефон',enterprise='Название',timezone='Зона')))
    contacts=api(client,'POST',path+'/import',dict(import_id=batch['import_id']))['contact_ids']
    receipt=api(client,'POST',path+'/commands',dict(kind='start',version=0,command_id=uuid4().hex,contact_ids=contacts))
    return cid,receipt['run_id']


def read_rms(path):
    with wave.open(str(path)) as stream:
        rate=stream.getframerate()
        if stream.getnchannels()!=1 or stream.getsampwidth()!=2 or rate%50:
            raise ValueError('Expected mono PCM16 track with integral 20 ms frames')
        n=rate//50; data=stream.readframes(stream.getnframes())
    pcm=struct.unpack('<%dh'%(len(data)//2),data)
    windows=[round(sqrt(sum(v*v for v in pcm[offset:offset+n])/len(pcm[offset:offset+n]))) for offset in range(0,len(pcm),n)]
    return windows,{'rate':rate,'frames':len(pcm),'sha256':sha256(path.read_bytes()).hexdigest()}


def intervals(frames, threshold, max_gap=20):
    groups=[]
    for i,value in enumerate(frames):
        if value<threshold: continue
        if groups and i-groups[-1][-1] <= max_gap:
            groups[-1].append(i)
        else: groups.append([i])
    return [(g[0],g[-1]+1) for g in groups if len(g)>=2]


def measure(rx,tx,threshold=200):
    speech=intervals(tx,threshold,max_gap=35)
    replies=intervals(rx,threshold,max_gap=8)
    samples=[];excluded=[]
    for i,(start,end) in enumerate(speech):
        next_start=speech[i+1][0] if i+1<len(speech) else len(rx)
        # Do not silently turn an overlapping response or unanswered question
        # into a favorable latency. Require a distinct received-audio onset.
        if any(a<end and b>start for a,b in replies):
            excluded.append({'utterance':i+1,'reason':'old_response_overlapped','speech_range_ms':[start*20,end*20]});continue
        onset=next((a for a,b in replies if end<=a<next_start),None)
        if onset is None:
            excluded.append({'utterance':i+1,'reason':'no_received_response','speech_range_ms':[start*20,end*20]});continue
        samples.append({'utterance':i+1,'speech_end_ms':end*20,'reply_onset_ms':onset*20,'latency_ms':(onset-end)*20})
    ordered=sorted(x['latency_ms'] for x in samples);p90=ordered[ceil(.9*len(ordered))-1] if ordered else None
    return {'threshold_rms_pcm16':threshold,'detected_utterances':len(speech),'eligible':len(samples),'excluded':excluded,'samples':samples,
            'p90_ms':p90,'all_30_measured':len(samples)==30 and len(speech)==30,'target_2s_met':len(samples)==30 and p90<=2000}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', choices=PHONES, default=PHONES[0])
    parser.add_argument('--env',type=Path,default=Path('/opt/call_bot-state/runtime.env'))
    parser.add_argument('--monitor',type=Path,default=Path('/opt/call-bot-pbx/var/spool/asterisk/monitor/stand-record'))
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-sip-latency.json'))
    parser.add_argument('--timeout',type=int,default=240)
    args=parser.parse_args()
    phone=args.fixture
    env=dict(line.split('=',1) for line in args.env.read_text().splitlines() if '=' in line and not line.startswith('#'))
    if env.get('CALL_BOT_MODE')!='live' or phone not in env.get('CALL_BOT_ALLOWED_TARGETS','').split(','):
        raise RuntimeError('Dedicated local SIP latency fixture is not authorized')
    started=time.time();known_files=set(args.monitor.glob('*-received.wav'))
    with requests.Session() as client:
        client.auth=(env.get('CALL_BOT_ADMIN_USER','admin'),env['CALL_BOT_ADMIN_PASSWORD'].strip('"').strip("'"))
        tree=api(client,'GET','/api/tree');client.headers.update({'x-csrf-token':tree['csrf'],'content-type':'application/json'})
        cid,run_id=start(client,phone);print(json.dumps({'campaign_id':cid,'run_id':run_id,'fixture':phone}),flush=True)
        deadline=time.monotonic()+args.timeout;attempt=None;detail=None
        while time.monotonic()<deadline:
            rows=api(client,'GET','/api/campaigns/'+cid+'/attempts?run_id='+run_id)['rows']
            if rows:
                attempt=rows[0]
                if attempt.get('ended_at'):
                    detail=api(client,'GET','/api/campaigns/'+cid+'/attempts/'+attempt['attempt_id'])
                    if detail.get('result'):break
            time.sleep(2)
        candidates=[p for p in args.monitor.glob('*-received.wav') if p not in known_files and p.stat().st_mtime>=started-1]
        if not candidates or not attempt or not attempt.get('ended_at'):
            partial={'campaign_id':cid,'run_id':run_id,'fixture':phone,'status':attempt.get('status') if attempt else 'no_attempt',
                     'ended_at':attempt.get('ended_at') if attempt else None,'eligible':0,'reason':'No completed synchronized receiver capture; SLA unverified'}
            args.output.write_text(json.dumps(partial,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps(partial,ensure_ascii=False),flush=True)
            raise SystemExit(2)
        receiver=max(candidates,key=lambda p:p.stat().st_mtime);transmitter=receiver.with_name(receiver.name.replace('-received.wav','-transmitted.wav'))
        rx,rx_meta=read_rms(receiver);tx,tx_meta=read_rms(transmitter)
        fields=((detail or {}).get('result') or {}).get('fields',{})
        tracks=[]
        for track in (detail or {}).get('tracks', []):
            audio=client.get(BASE+'/api/campaigns/'+cid+'/attempts/'+attempt['attempt_id']+'/audio/'+track['track_id'],timeout=20)
            audio.raise_for_status()
            actual_hash=sha256(audio.content).hexdigest()
            with wave.open(io.BytesIO(audio.content)) as stream:
                tracks.append(dict(track_id=track['track_id'],sample_rate=stream.getframerate(),frames=stream.getnframes(),
                                   start_ms=track['start_ms'],end_ms=track['end_ms'],sha256=actual_hash,
                                   digest_matches=actual_hash==track['sha256']))
        result={'campaign_id':cid,'run_id':run_id,'attempt_id':attempt['attempt_id'],'fixture':phone,'status':attempt['status'],
                'ended_at':attempt['ended_at'],'recording_state':attempt['recording_state'],'transcripts':len([u for u in (detail or {}).get('utterances',[]) if u['speaker']=='customer']),
                'field_value_count':sum(v.get('value') is not None for k,v in fields.items() if k.startswith('value_')),
                'confirmed_field_count':sum(v.get('status')=='confirmed' for k,v in fields.items() if k.startswith('value_')),
                'pending_evidence_field_count':sum(v.get('status')=='pending_evidence' for k,v in fields.items() if k.startswith('value_')),
                'app_tracks': tracks,
                'measurement':'Actual synchronized MixMonitor digital SIP receiver/transmitter. 20 ms frames; primary RMS threshold 200, additional thresholds sensitivity. Overlaps/missing audio excluded.',
                'receiver':rx_meta,'transmitter':tx_meta,'primary':measure(rx,tx,200),'sensitivity':[measure(rx,tx,t) for t in (100,300)]}
        args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps({k:v for k,v in result.items() if k not in ('primary','sensitivity')}),flush=True)
        print(json.dumps({k:v for k,v in result['primary'].items() if k!='samples'},ensure_ascii=False),flush=True)


if __name__=='__main__':main()
