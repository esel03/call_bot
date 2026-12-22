"""Exercise the live queue and real loopback SIP/ARI fixture from deployment/pbx.

Run inside Call Bot's live host-network container. The approved local fixture
numbers cannot route externally. Each run creates a separate campaign through
management API, preserving previous attempts and any DNC/review holds.
"""
import argparse
import datetime as dt
import json
import io
from hashlib import sha256
import os
from pathlib import Path
import time
import wave
from uuid import uuid4

import httpx


ANSWER_FIXTURES = ('+12025550199', '+12025550197')
BUSY_FIXTURE = '+12025550198'
BASE = 'http://127.0.0.1:8002'


def command_id():
    return uuid4().hex


def request(client, method, url, data=None):
    response = client.request(method, BASE + url, json=data)
    response.raise_for_status()
    return response.json()


def start_campaign(client, numbers, *, manager_name=None):
    mark = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    manager = request(client, 'POST', '/api/managers', dict(name=manager_name or 'Локальный оператор ARI ' + mark,
                                                           template='agro', command_id=command_id()))
    campaign = request(client, 'POST', '/api/managers/' + manager['id'] + '/campaigns',
                       dict(name='Локальная приёмка SIP ' + mark, template='agro', command_id=command_id()))
    cid = campaign['id']
    path = '/api/campaigns/' + cid
    blocks = campaign['blocks']
    blocks['delivery'].update(days=list(range(1,8)), timezone='UTC', window_start='00:00', window_end='23:59',
                              evening_start='18:00', busy_minutes=1, no_answer_minutes=1, attempt_limit=2)
    campaign = request(client, 'PUT', path, dict(version=campaign['version'], name=campaign['name'], blocks=blocks))
    preview = request(client, 'POST', path+'/preview', dict(version=campaign['version'], manager_version=manager['version']))
    request(client, 'POST', path+'/publish', dict(token=preview['token'], command_id=command_id()))
    lines = ['Телефон,Название,Зона'] + [f'{number},Локальный тест {i},UTC' for i,number in enumerate(numbers,1)]
    preview = request(client, 'POST', path+'/import/preview', dict(source='csv', text='\n'.join(lines),
                                                                  mapping=dict(phone='Телефон', enterprise='Название', timezone='Зона')))
    if preview['accepted'] != len(numbers):
        raise RuntimeError('Test numbers import failed')
    ids = request(client, 'POST', path+'/import', dict(import_id=preview['import_id']))['contact_ids']
    queue = request(client, 'GET', path+'/queue')
    if any(c['blocked'] for c in queue['contacts']):
        raise RuntimeError('Test fixture is blocked; use an unused authorized local fixture')
    receipt = request(client, 'POST', path+'/commands', dict(kind='start', version=0, command_id=command_id(), contact_ids=ids))
    print(json.dumps({'campaign_id': cid, 'run_id': receipt['run_id'], 'numbers': numbers}), flush=True)
    return cid,receipt['run_id']


def result_summary(client, cid, run_id):
    path = '/api/campaigns/' + cid
    queue = request(client, 'GET', path+'/queue?run_id='+run_id)
    attempts = request(client, 'GET', path+'/attempts?run_id='+run_id)['rows']
    facts = []
    for row in attempts:
        item = {k: row[k] for k in ('attempt_id','phone_e164','status','ended_at','recording_state','has_refusal')}
        item.update({k: row.get(k) for k in ('started_at', 'ringing_at', 'answered_at')})
        if row['ended_at']:
            detail = request(client, 'GET', path+'/attempts/'+row['attempt_id'])
            item['tracks'] = []
            for track in detail['tracks']:
                audio = client.get(BASE + path + '/attempts/' + row['attempt_id'] + '/audio/' + track['track_id'])
                audio.raise_for_status()
                with wave.open(io.BytesIO(audio.content)) as source:
                    item['tracks'].append(dict(track_id=track['track_id'], sample_rate=source.getframerate(),
                                               frames=source.getnframes(), sha256=sha256(audio.content).hexdigest(),
                                               digest_matches=sha256(audio.content).hexdigest()==track['sha256']))
            item['transcript'] = [dict(speaker=u['speaker'],text=u['text']) for u in detail['utterances']]
            item['result_axes'] = (detail.get('result') or {}).get('axes')
            item['refusal'] = detail.get('refusal')
        facts.append(item)
    jobs = [{k: row[k] for k in ('job_id','contact_id','state','basis','attempt_id','line_status','next_action')} for row in queue['jobs']]
    return {'campaign_id':cid,'run_id':run_id,'jobs':jobs,'attempts':facts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--answer', choices=ANSWER_FIXTURES, default='+12025550197')
    parser.add_argument('--include-busy', action='store_true')
    parser.add_argument('--timeout', type=int, default=235)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    numbers = [args.answer] + ([BUSY_FIXTURE] if args.include_busy else [])
    allowed = set(os.environ.get('CALL_BOT_ALLOWED_TARGETS','').split(','))
    if os.environ.get('CALL_BOT_MODE') != 'live' or not set(numbers) <= allowed:
        raise RuntimeError('Enable live mode and explicitly allow only the local test fixtures')
    with httpx.Client(auth=(os.environ.get('CALL_BOT_ADMIN_USER','admin'), os.environ['CALL_BOT_ADMIN_PASSWORD']), timeout=10) as client:
        tree = request(client,'GET','/api/tree')
        if not tree['studio']['dial']:
            raise RuntimeError('Live dialer is unavailable')
        client.headers.update({'x-csrf-token':tree['csrf'],'content-type':'application/json'})
        cid,run_id = start_campaign(client,numbers)
        until = time.monotonic()+args.timeout
        while time.monotonic() < until:
            report = result_summary(client,cid,run_id)
            answered = [a for a in report['attempts'] if a['phone_e164']==args.answer and a.get('result_axes')]
            busy_done = [a for a in report['attempts'] if a['phone_e164']==BUSY_FIXTURE and a.get('result_axes')]
            if answered and (not args.include_busy or len(busy_done)>=2):
                break
            time.sleep(2)
        else:
            report = result_summary(client,cid,run_id)
        encoded=json.dumps(report,ensure_ascii=False,indent=2)
        print(encoded,flush=True)
        if args.output:
            args.output.write_text(encoded+'\n')
        answer = next((a for a in report['attempts'] if a['phone_e164']==args.answer and a.get('result_axes')),None)
        if not answer or len(answer.get('tracks',[]))!=2 or not answer.get('transcript') or not answer.get('refusal') or answer['result_axes']['refusal_status']!='refused_do_not_call':
            raise SystemExit('Answered DNC acceptance not demonstrated')
        if args.include_busy:
            attempted = [a for a in report['attempts'] if a['phone_e164']==BUSY_FIXTURE]
            assert len(attempted)==2 and all(a['status']=='busy' for a in attempted), 'Bounded busy retry not demonstrated'


if __name__ == '__main__':
    main()
