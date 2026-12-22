"""Temporarily start the isolated two-line acceptance runtime and restore the primary.

Run only during an authorized idle window on the dedicated Call Bot host.
No source checkout, primary environment, or primary state file is modified.
"""

import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

import requests

import sip_parallel_smoke


PRIMARY='call-bot-web'
TEMPORARY='call-bot-concurrent'


def docker(*args,timeout=45):
    return subprocess.run(['docker',*args],check=True,capture_output=True,text=True,timeout=timeout).stdout


def healthy(timeout=30):
    limit=time.monotonic()+timeout
    while time.monotonic()<limit:
        try:
            if requests.get('http://127.0.0.1:8002/health',timeout=2).status_code==200:
                return True
        except requests.RequestException:
            pass
        time.sleep(.5)
    return False


def main(args):
    if not args.authorize_capacity2:
        raise ValueError('Explicit authorization for the dedicated capacity-2 window is required')
    primary=json.loads(docker('inspect',PRIMARY))[0]
    config=dict(line.split('=',1) for line in primary['Config']['Env'] if '=' in line)
    state_mount=next(mount for mount in primary['Mounts'] if mount['Destination']=='/state')
    state=Path(state_mount['Source']).resolve()
    assert state_mount['Type']=='bind' and config.get('CALL_BOT_DB')=='/state/live.sqlite'
    assert config.get('CALL_BOT_MODE')=='live' and int(config.get('CALL_BOT_LINE_CAPACITY','1'))==1
    assert primary['HostConfig']['NetworkMode']=='host' and primary['State']['Running'] and healthy(5)
    assert sip_parallel_smoke.pbx_counts()['active calls']==0
    assert not (state/'live-concurrency-test.sqlite').exists() and not (state/'browser-concurrency-test.sqlite').exists()
    if subprocess.run(['docker','inspect',TEMPORARY],capture_output=True,timeout=10).returncode==0:
        raise ValueError('Retain the previous test container; choose a fresh authorized test window')
    # Credentials remain in a private temporary env-file. No inspect payload
    # or secret is printed, and the original container keeps its own config.
    config.update(CALL_BOT_LINE_CAPACITY='2',CALL_BOT_DB='/state/live-concurrency-test.sqlite',
                  CALL_BOT_TEST_DB='/state/browser-concurrency-test.sqlite',CALL_BOT_SEED_AGRO='false',
                  CALL_BOT_ALLOWED_TARGETS=','.join(sip_parallel_smoke.FIXTURES))
    assert all('\n' not in value and '\r' not in value for value in config.values())
    stopped=False; launched=False; restored=False
    try:
        docker('stop','--time','15',PRIMARY); stopped=True
        with TemporaryDirectory(prefix='callbot-capacity2-') as tmp:
            env=Path(tmp)/'runtime.env'
            env.write_text(''.join(f'{key}={value}\n' for key,value in config.items()))
            env.chmod(0o600)
            docker('run','-d','--name',TEMPORARY,'--network','host','-v',f'{state}:/state',
                   '--env-file',str(env),primary['Image'],'uvicorn','app.main:app','--host','127.0.0.1',
                   '--port','8002','--no-proxy-headers','--ws-max-size','2000000')
            launched=True
        if not healthy():
            raise ConnectionError('Isolated capacity-2 runtime failed its health check')
        sip_parallel_smoke.main(argparse.Namespace(container=TEMPORARY,state_dir=state,output=args.output))
    finally:
        # Restore the primary on success or any recoverable test failure. The
        # disposable DB and stopped temporary container retain all evidence.
        try:
            if launched:
                try:
                    docker('stop','--time','15',TEMPORARY)
                except (subprocess.CalledProcessError,subprocess.TimeoutExpired):
                    # The temporary process belongs to this test. If its normal
                    # shutdown failed, free its ports before restoring primary.
                    if json.loads(docker('inspect',TEMPORARY))[0]['State']['Running']:
                        docker('kill',TEMPORARY)
        finally:
            if stopped:
                docker('start',PRIMARY)
                restored=healthy() and json.loads(docker('inspect',PRIMARY))[0]['State']['Running']
                if not restored:
                    raise ConnectionError('Primary runtime did not recover after the authorized test window')
            evidence=json.loads(args.output.read_text()) if args.output.is_file() else {'passed':False}
            evidence['primary_restored']=restored
            current=json.loads(docker('inspect',PRIMARY))[0]
            evidence['primary_state_preserved']=state_mount['Source']==next(mount['Source'] for mount in
                current['Mounts'] if mount['Destination']=='/state')
            evidence['primary_config_preserved']=primary['Config']['Env']==current['Config']['Env']
            args.output.write_text(json.dumps(evidence,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps({'primary_restored':restored,'isolated_runtime_stopped':launched}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--authorize-capacity2',action='store_true')
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-sip-parallel.json'))
    main(parser.parse_args())
