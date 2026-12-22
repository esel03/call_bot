"""Verify real overlapping local SIP campaigns on a disposable two-line runtime."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import time

import requests

from sip_queue_restart_smoke import api, attempts, connect_readonly, pause, pinned, publish, queue, start


FIXTURES=('+12025550185','+12025550184')


def container_config(name):
    raw=subprocess.run(['docker','inspect','--format','{{json .Config.Env}}',name],check=True,capture_output=True,
                       text=True,timeout=10).stdout
    return dict(line.split('=',1) for line in json.loads(raw) if '=' in line)


def pbx_counts():
    out=subprocess.run(['/opt/call-bot-pbx/sbin/asterisk','-C','/opt/call-bot-pbx/etc/asterisk/asterisk.conf',
                        '-rx','core show channels count'],check=True,capture_output=True,text=True,timeout=5).stdout
    return {line.split(' ',1)[1]:int(line.split(' ',1)[0]) for line in out.splitlines() if line.strip()}


def main(args):
    env=container_config(args.container)
    if (args.container=='call-bot-web' or env.get('CALL_BOT_MODE')!='live' or env.get('CALL_BOT_LINE_CAPACITY')!='2'
            or env.get('CALL_BOT_DB')!='/state/live-concurrency-test.sqlite'
            or set(env.get('CALL_BOT_ALLOWED_TARGETS','').split(','))!=set(FIXTURES)):
        raise ValueError('Dedicated two-line disposable DB and exact two local fixtures required')
    db_path=args.state_dir/'live-concurrency-test.sqlite'
    with closing(connect_readonly(db_path)) as db:
        assert not db.execute('SELECT 1 FROM attempts LIMIT 1').fetchone(),'Use a fresh disposable database'
    report={'runs':[],'capacity':2,'passed':False,'fixture_scope':list(FIXTURES)}
    with requests.Session() as client:
        client.auth=(env.get('CALL_BOT_ADMIN_USER','admin'),env['CALL_BOT_ADMIN_PASSWORD'])
        tree=api(client,'GET','/api/tree'); assert tree['studio']['dial']
        voices=tree['studio']['voices'];assert len(voices)>=2
        client.headers.update({'x-csrf-token':tree['csrf'],'content-type':'application/json'})
        try:
            a=publish(client,'Параллель Альфа',voices[0],[(FIXTURES[0],'P-ALPHA')],'seed_alpha')
            report['runs'].append(a)
            b=publish(client,'Параллель Бета',voices[1],[(FIXTURES[1],'P-BETA')],'seed_beta')
            report['runs'].append(b)
            due=datetime.now(timezone.utc)+timedelta(seconds=10)
            start(client,a,FIXTURES[0],due); start(client,b,FIXTURES[1],due)
            print(json.dumps({'campaigns':[run['campaign_id'] for run in report['runs']]}),flush=True)
            with closing(connect_readonly(db_path)) as db:
                for run in report['runs']:
                    run['pinned']=pinned(db,run)
            until=time.monotonic()+65
            while time.monotonic()<until:
                x,y=attempts(client,a),attempts(client,b)
                if x and y and x[0]['status']==y[0]['status']=='ringing' and 'overlap_observed' not in report:
                    qa,qb=queue(client,a),queue(client,b)
                    report['overlap_observed']=dict(at=datetime.now(timezone.utc).isoformat(),pbx=pbx_counts(),
                        resources=[qa['resources'],qb['resources']],attempt_ids=[x[0]['attempt_id'],y[0]['attempt_id']])
                if x and y and x[0]['ended_at'] and y[0]['ended_at']:
                    docs=[api(client,'GET','/api/campaigns/'+run['campaign_id']+'/attempts/'+rows[0]['attempt_id'])
                          for run,rows in ((a,x),(b,y))]
                    if all(doc.get('result') for doc in docs):
                        for run,rows,doc in ((a,x,docs[0]),(b,y,docs[1])):
                            assert len(rows)==1 and rows[0]['status']=='no_answer' and not rows[0]['answered_at']
                            run['attempt']=rows[0]; run['axes']=doc['result']['axes']; run['fields']=doc['result']['fields']
                        break
                time.sleep(.25)
            else:
                raise TimeoutError('Two terminal fixtures were not demonstrated')
            overlap=report['overlap_observed']
            assert overlap['pbx']['active calls']>=2 and overlap['pbx']['active channels']>=4
            for resources in overlap['resources']:
                assert any(row['kind']=='platform' and row['limit']==2 and row['used']==2 for row in resources)
            started=max(datetime.fromisoformat(run['attempt']['ringing_at']) for run in report['runs'])
            ended=min(datetime.fromisoformat(run['attempt']['ended_at']) for run in report['runs'])
            report['overlap_ms']=round((ended-started).total_seconds()*1000)
            assert report['overlap_ms']>0
            assert a['pinned']['voice']!=b['pinned']['voice'] and a['pinned']['snapshot_id']!=b['pinned']['snapshot_id']
            for run,other in ((a,b),(b,a)):
                assert run['axes']['next_action']=='retry' and run['fields'][run['field']]['value']==run['marker']
                assert other['field'] not in run['fields'] and other['kb_marker'] not in json.dumps(run['knowledge'],ensure_ascii=False)
                pause(client,run); assert run['paused']
            report['passed']=True
        finally:
            for run in report['runs']:
                if run.get('run_id') and not run.get('paused'):
                    pause(client,run)
            args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps({'passed':report['passed'],'output':str(args.output)},ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container',default='call-bot-concurrent')
    parser.add_argument('--state-dir',type=Path,default=Path('/opt/call_bot-state'))
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-sip-parallel.json'))
    main(parser.parse_args())
