"""Restart the real live queue between durable admission and its scheduled no-answer fixtures.

Run only on the dedicated Call Bot host, with explicit --authorize-restart.
Only synthetic loopback numbers are admitted by this test. All future test
retries and the cross-campaign hold probe are paused before the test exits.
"""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import requests


BASE = 'http://127.0.0.1:8002'
FIXTURES = ('+12025550188', '+12025550187')
DNC_FIXTURE = '+12025550197'


def command_id():
    return uuid4().hex


def api(client, method, path, body=None):
    response = client.request(method, BASE + path, json=body, timeout=10)
    response.raise_for_status()
    return response.json()


def connect_readonly(path):
    db = sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def publish(client, label, voice, contacts, field):
    manager = api(client, 'POST', '/api/managers', dict(name='Тест очереди ' + label,
                  template='blank', command_id=command_id()))
    profile = manager['profile']
    profile['voice'] = voice
    profile['timezone'] = 'UTC'
    manager = api(client, 'PUT', '/api/managers/' + manager['id'],
                  dict(version=manager['version'], profile=profile))
    campaign = api(client, 'POST', '/api/managers/' + manager['id'] + '/campaigns',
                   dict(name='Восстановление ' + label, template='blank', command_id=command_id()))
    path = '/api/campaigns/' + campaign['id']
    blocks = campaign['blocks']
    blocks['dialogue'].update(role='Оператор ' + label, goal='Собрать сведения ' + label,
                              script='Уточните данные по одному.')
    blocks['schema'] = {'fields': [dict(key=field, type='string', label='Маркер ' + label,
                                      ask_in_call=False, required_for_completion=True),
                                  dict(key='answer_' + field, type='string', label='Ответ ' + label,
                                       question='Назовите образец.', ask_in_call=True,
                                       required_for_completion=True, confirmation='none')]}
    blocks['delivery'].update(days=list(range(1, 8)), timezone='UTC', window_start='00:00', window_end='23:59',
                              evening_start='18:00', attempt_limit=2, busy_minutes=1, no_answer_minutes=1)
    campaign = api(client, 'PUT', path, dict(version=campaign['version'], name=campaign['name'], blocks=blocks))
    knowledge = api(client, 'GET', path + '/knowledge')
    marker = 'Регламент ' + label
    api(client, 'POST', path + '/knowledge', dict(version=knowledge['version'], documents=[
        dict(id='recovery-reference', format='markdown', commercial=False, content=marker)]))
    preview = api(client, 'POST', path + '/preview', dict(version=campaign['version'], manager_version=manager['version']))
    api(client, 'POST', path + '/publish', dict(token=preview['token'], command_id=command_id()))
    kb = api(client, 'POST', path + '/knowledge/search', dict(query='Регламент',commercial=False))
    assert kb['rows'] and marker in json.dumps(kb, ensure_ascii=False)
    text = 'Телефон,Название,Зона,Маркер\n' + '\n'.join(f'{phone},Синтетический {label},UTC,{value}' for phone, value in contacts)
    preview = api(client, 'POST', path + '/import/preview', dict(source='csv', text=text,
                  mapping={'phone':'Телефон','enterprise':'Название','timezone':'Зона',field:'Маркер'}))
    assert preview['accepted'] == len(contacts)
    api(client, 'POST', path + '/import', dict(import_id=preview['import_id']))
    queue = api(client, 'GET', path + '/queue')
    ids = {contact['phone']:contact['contact_id'] for contact in queue['contacts']}
    return dict(campaign_id=campaign['id'], manager_id=manager['id'], voice=voice, field=field,
                marker=contacts[0][1], kb_marker=marker, knowledge=kb['rows'], contacts=ids)


def queue(client, run):
    return api(client, 'GET', '/api/campaigns/' + run['campaign_id'] + '/queue?run_id=' + run['run_id'])


def start(client, run, phone, due):
    path = '/api/campaigns/' + run['campaign_id'] + '/commands'
    receipt = api(client, 'POST', path, dict(kind='start', version=0, command_id=command_id(),
                  contact_ids=[run['contacts'][phone]], starts_at=due.isoformat(timespec='milliseconds')))
    run['run_id'] = receipt['run_id']
    initial = queue(client, run)['jobs'][0]
    run['initial_job'] = {key:initial[key] for key in ('job_id','due_at','plan_version','contact_id')}


def attempts(client, run):
    return api(client, 'GET', '/api/campaigns/' + run['campaign_id'] + '/attempts?run_id=' + run['run_id'])['rows']


def pause(client, run):
    if not run.get('run_id'):
        return
    for _ in range(3):
        q=queue(client, run)
        if 'campaign' in q['pauses']:
            break
        try:
            api(client, 'POST', '/api/campaigns/' + run['campaign_id'] + '/commands', dict(kind='pause', level='campaign',
                run_id=run['run_id'], version=q['version'], command_id=command_id()))
            break
        except requests.HTTPError as error:
            if error.response.status_code!=409:
                raise
    q=queue(client, run)
    run['paused'] = q['state']=='paused' and 'campaign' in q['pauses']
    run['jobs_after_pause'] = [{k:job[k] for k in ('job_id','state','basis','attempt_id','due_at','dial_not_before','decision','reason')} for job in q['jobs']]


def pinned(db, run):
    row=db.execute('''SELECT s.snapshot_id,s.body,r.settings FROM attempt_runs r
        JOIN config_snapshots s ON s.snapshot_id=json_extract(r.settings,'$.snapshot_id')
        WHERE r.campaign_id=? AND r.run_id=?''',(run['campaign_id'],run['run_id'])).fetchone()
    body=json.loads(row['body'])
    return dict(snapshot_id=row['snapshot_id'], manager_id=body['manager_id'], voice=body['profile']['voice'],
                schema=[f['key'] for f in body['blocks']['schema']['fields']], kb_versions=body['kb_versions'])


def recipient(db, run, phone):
    row=db.execute('''SELECT r.recipient_id,r.holder,r.hold_until,r.last_ended_at,r.claim_version,r.banned,c.contact_id
        FROM campaign_contacts c JOIN recipients r USING(recipient_id)
        WHERE c.campaign_id=? AND r.phone_e164=?''',(run['campaign_id'],phone)).fetchone()
    return dict(row)


def recovery_checks(db, run):
    rows=db.execute('''SELECT e.request FROM attempt_events e JOIN attempt_runs r ON r.id=e.run
        WHERE r.campaign_id=? AND r.run_id=? AND e.kind='recovery_checked' ORDER BY e.rowid''',
        (run['campaign_id'],run['run_id']))
    result=[]
    for row in rows:
        event=json.loads(row[0])
        result.append(dict(check_id=event['check_id'],occurred_at=event['occurred_at'],
            jobs=[{k:job.get(k) for k in ('job_id','attempt_id','state','held','line_check','holder','hold_until')}
                  for job in event['jobs']]))
    return result


def clone_ringing(db_path, clone, aid):
    with closing(connect_readonly(db_path)) as db, closing(sqlite3.connect(clone)) as target:
        db.backup(target)
        row=target.execute('SELECT status,ended_at FROM attempts WHERE attempt_id=?',(aid,)).fetchone()
    assert row and row[0] in ('dialing','ringing') and row[1] is None


def restart(client, before):
    subprocess.run(['docker','restart','--time','8','call-bot-web'],check=True,capture_output=True,timeout=45)
    deadline=time.monotonic()+35
    while time.monotonic()<deadline:
        try:
            response=client.get(BASE+'/health',timeout=2)
            if response.status_code==200:
                tree=api(client,'GET','/api/tree')
                if tree['started_at'] != before:
                    client.headers['x-csrf-token']=tree['csrf']
                    return tree['started_at']
        except requests.RequestException:
            pass
        time.sleep(.5)
    raise ConnectionError('Integrated runtime failed to recover after authorized restart')


def main(args):
    env=dict(line.split('=',1) for line in (args.state_dir/'runtime.env').read_text().splitlines() if '=' in line and not line.startswith('#'))
    if not args.authorize_restart or env.get('CALL_BOT_MODE')!='live' or not set(FIXTURES)<=set(env.get('CALL_BOT_ALLOWED_TARGETS','').split(',')):
        raise ValueError('Explicit live fixture authorization and restart window required')
    if int(env.get('CALL_BOT_LINE_CAPACITY','1'))!=1:
        raise ValueError('This test must retain the existing line capacity of one')
    db_path=args.state_dir/'live.sqlite'
    report={'runs':[],'capacity':1,'result':'incomplete'}
    with TemporaryDirectory(prefix='acceptance-recovery-', dir=args.state_dir) as tmp, requests.Session() as client:
        clone=Path(tmp)/'clone.sqlite'
        client.auth=(env.get('CALL_BOT_ADMIN_USER','admin'),env['CALL_BOT_ADMIN_PASSWORD'].strip('"').strip("'"))
        tree=api(client,'GET','/api/tree')
        assert tree['studio']['dial']
        client.headers.update({'x-csrf-token':tree['csrf'],'content-type':'application/json'})
        can_write=True
        try:
            voices=tree['studio']['voices']
            assert len(voices)>=2, 'Need independent voice selections'
            first=publish(client,'Альфа',voices[0],[(FIXTURES[0],'ALPHA')],'seed_alpha')
            report['runs'].append(first)
            second=publish(client,'Бета',voices[1],[(FIXTURES[1],'BETA')],'seed_beta')
            report['runs'].append(second)
            hold=publish(client,'Холд',voices[0],[(FIXTURES[0],'HOLD'),(DNC_FIXTURE,'DNC')],'seed_hold')
            report['runs'].append(hold)
            with closing(connect_readonly(db_path)) as db:
                a=recipient(db,first,FIXTURES[0]); c=recipient(db,hold,FIXTURES[0]); banned=recipient(db,hold,DNC_FIXTURE)
            report['recipient_dedup']={'same_recipient':a['recipient_id']==c['recipient_id'],
                                       'distinct_contacts':a['contact_id']!=c['contact_id'],'prior_dnc':bool(banned['banned'])}
            assert all(report['recipient_dedup'].values())
            rejected=client.post(BASE+'/api/campaigns/'+hold['campaign_id']+'/commands',json=dict(kind='start',
                command_id=command_id(),version=0,contact_ids=[hold['contacts'][DNC_FIXTURE]]),timeout=10)
            report['dnc_start_http']=rejected.status_code
            assert rejected.status_code==409
            due=datetime.now(timezone.utc)+timedelta(seconds=75)
            # The first fixture starts alone. While it rings the other two
            # become eligible and must respect both the common place and hold.
            start(client,first,FIXTURES[0],due)
            start(client,second,FIXTURES[1],due+timedelta(seconds=5))
            start(client,hold,FIXTURES[0],due+timedelta(seconds=6))
            with closing(connect_readonly(db_path)) as db:
                for run in report['runs']:
                    run['pinned_before']=pinned(db,run)
            for run in report['runs']:
                assert not attempts(client,run)
            report['restart_before']=tree['started_at']
            can_write=False
            report['restart_after']=restart(client,tree['started_at'])
            can_write=True
            with closing(connect_readonly(db_path)) as db:
                for run in report['runs']:
                    run['pinned_after']=pinned(db,run)
                    assert run['pinned_before']==run['pinned_after']
            for run in report['runs']:
                job=queue(client,run)['jobs'][0]
                run['job_survived_restart']=all(job[k]==v for k,v in run['initial_job'].items())
                assert run['job_survived_restart'] and not attempts(client,run)
            print(json.dumps({k:report[k] for k in ('restart_before','restart_after','recipient_dedup','dnc_start_http')}),flush=True)
            # Capture an actual in-flight line before its terminal event, to
            # demonstrate deterministic terminal/lease replay on a DB copy.
            deadline=time.monotonic()+155
            while time.monotonic()<deadline:
                a_rows=attempts(client,first); b_rows=attempts(client,second)
                if a_rows and a_rows[0]['status']=='ringing' and not clone.exists():
                    clone_ringing(db_path,clone,a_rows[0]['attempt_id'])
                    report['cloned_attempt_id']=a_rows[0]['attempt_id']
                if a_rows and a_rows[0]['status']=='ringing' and 'inflight_hold' not in report:
                    with closing(connect_readonly(db_path)) as db:
                        report['inflight_hold']=recipient(db,hold,FIXTURES[0])
                if a_rows and a_rows[0]['ended_at'] and 'hold_job_before_pause' not in report:
                    with closing(connect_readonly(db_path)) as db:
                        current=recipient(db,hold,FIXTURES[0])
                    q=queue(client,hold)
                    job=q['jobs'][0]
                    expected=datetime.fromisoformat(a_rows[0]['ended_at'])+timedelta(minutes=q['time']['values']['pause_minutes'])
                    if (current['holder']==first['contacts'][FIXTURES[0]] and job['dial_not_before']
                            and datetime.fromisoformat(job['dial_not_before'])>=expected):
                        report['postterminal_hold']=current
                        report['hold_job_before_pause']=job
                        report['expected_hold_end']=expected.isoformat()
                    assert not attempts(client,hold)
                if (a_rows and b_rows and a_rows[0]['ended_at'] and b_rows[0]['ended_at']):
                    details=[]
                    for run,rows in ((first,a_rows),(second,b_rows)):
                        d=api(client,'GET','/api/campaigns/'+run['campaign_id']+'/attempts/'+rows[0]['attempt_id'])
                        details.append(d)
                    if 'hold_job_before_pause' in report and all(d.get('result') for d in details):
                        for run,rows,d in ((first,a_rows,details[0]),(second,b_rows,details[1])):
                            run['attempts']=[{k:rows[0][k] for k in ('attempt_id','status','started_at','ringing_at','answered_at','ended_at','recording_state')}]
                            run['fields']=d['result']['fields']; run['axes']=d['result']['axes']
                            assert len(rows)==1 and rows[0]['status']=='no_answer' and not rows[0]['answered_at']
                            assert run['axes']['next_action']=='retry' and run['fields'][run['field']]['value']==run['marker']
                        break
                time.sleep(.35)
            else:
                raise TimeoutError('Restarted queue did not complete two real test lines')
            assert first['attempts'][0]['ended_at']<=second['attempts'][0]['started_at'], 'Common capacity exceeded'
            assert first['field'] not in second['fields'] and second['field'] not in first['fields']
            assert first['pinned_after']['snapshot_id']!=second['pinned_after']['snapshot_id']
            assert first['pinned_after']['voice']!=second['pinned_after']['voice']
            assert first['kb_marker'] not in json.dumps(second['knowledge'],ensure_ascii=False)
            assert second['kb_marker'] not in json.dumps(first['knowledge'],ensure_ascii=False)
            assert report['inflight_hold']['holder']==first['contacts'][FIXTURES[0]]
            assert report['postterminal_hold']['holder']==first['contacts'][FIXTURES[0]]
            assert datetime.fromisoformat(report['hold_job_before_pause']['dial_not_before'])>=datetime.fromisoformat(report['expected_hold_end'])
            assert clone.exists() and not attempts(client,hold)
            with closing(connect_readonly(db_path)) as db:
                for run in report['runs']:
                    run['recovery_checks']=recovery_checks(db,run)
                    assert run['recovery_checks'],'Expected actual startup recovery check'
            if args.restart_hold:
                # All SIP channels have reached terminal status, but the
                # recipient claims and future retry timers are still live.
                with closing(connect_readonly(db_path)) as db:
                    report['hold_before_second_restart']=recipient(db,hold,FIXTURES[0])
                assert report['hold_before_second_restart']['holder']==first['contacts'][FIXTURES[0]]
                before_jobs={run['run_id']:[job['job_id'] for job in queue(client,run)['jobs']] for run in report['runs']}
                assert datetime.fromisoformat(report['expected_hold_end'])>datetime.now(timezone.utc)+timedelta(seconds=45)
                can_write=False
                report['hold_restart_after']=restart(client,report['restart_after'])
                can_write=True
                for _ in range(16):
                    with closing(connect_readonly(db_path)) as db:
                        checks=[recovery_checks(db,run) for run in report['runs']]
                    if all(len(new)>len(run['recovery_checks']) for new,run in zip(checks,report['runs'])):
                        break
                    time.sleep(.5)
                else:
                    raise TimeoutError('No recovery checks after the second restart')
                with closing(connect_readonly(db_path)) as db:
                    report['hold_after_second_restart']=recipient(db,hold,FIXTURES[0])
                assert report['hold_before_second_restart']==report['hold_after_second_restart']
                for run,new in zip(report['runs'],checks):
                    run['recovery_after_hold_restart']=new[len(run['recovery_checks']):]
                    assert [job['job_id'] for job in queue(client,run)['jobs']]==before_jobs[run['run_id']]
                assert all(len(attempts(client,run))==1 for run in (first,second)) and not attempts(client,hold)
                report['hold_restart_verified']=True
            for run in report['runs']:
                pause(client,run)
                assert run['paused']
            container_clone='/state/'+clone.parent.name+'/clone.sqlite'
            replay=subprocess.run(['docker','exec','call-bot-web','python','-m','scripts.sip_replay_recovery',
                '--clone',container_clone,'--attempt',report['cloned_attempt_id']],check=True,capture_output=True,
                text=True,timeout=45)
            report['terminal_and_lease_replay']=json.loads(replay.stdout)
            report['result']='passed'
        finally:
            if can_write:
                for run in report['runs']:
                    if run.get('run_id') and not run.get('paused'):
                        pause(client,run)
            args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps({'result':report['result'],'output':str(args.output)},ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir',type=Path,default=Path('/opt/call_bot-state'))
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-queue-restart.json'))
    parser.add_argument('--authorize-restart',action='store_true')
    parser.add_argument('--restart-hold',action='store_true',help='Also restart after both terminal facts while the recipient claim is still held')
    main(parser.parse_args())
