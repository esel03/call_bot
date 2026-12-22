"""Real network cancellation with approved synthetic inputs only. No call dispatch."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import sys

from agrobot.dual import Dual, DualError, TIMEOUT
from agrobot.dual_broker import broker, _instruction
from dual_support import synthetic
from test_dual_control12 import inputs


def run(key):
    with TemporaryDirectory() as home:
        path = Path(home)/'test.sqlite'
        policy = synthetic('local','hidden_campaign')
        del policy['api_key']
        sock = Path(home)/'private.sock'
        with broker(sock,path,policy,key), ThreadPoolExecutor(1) as pool:
            d = Dual(path,'local',config=policy,broker=sock)
            for name in TIMEOUT:
                args = inputs(name)
                args['instruction'] = _instruction(name,args['payload'])
                task = pool.submit(d.request,name,**args)
                until = monotonic()+4
                with closing(d.connect()) as conn:
                    while not conn.execute('SELECT 1 FROM dual_audit WHERE purpose=? AND sent=1',(name,)).fetchone():
                        if task.done():
                            task.result()
                        assert monotonic() < until, name
                        sleep(.002)
                    cid = '' if name=='profile_draft' else 'hidden_campaign'
                    d.restrict(name,cid,revision=d.options(name,cid)['revision'],enabled=False)
                    try:
                        task.result(3)
                    except DualError as err:
                        assert str(err)=='revoked',str(err)
                    else:
                        raise AssertionError('late result accepted')
                    try:
                        d.request(name,**args)
                    except DualError as err:
                        assert str(err)=='access_closed'
                    else:
                        raise AssertionError('retry accepted')
                    sent, = conn.execute('SELECT sum(sent) FROM dual_audit WHERE purpose=?',(name,)).fetchone()
                    assert sent == 1
                    state,result=conn.execute('SELECT state,result FROM dual_jobs WHERE purpose=?',(name,)).fetchone()
                    assert (state,result)==('revoked',None)
                    print(name,'revoked, no result or retry',flush=True)


if __name__ == '__main__':
    run(sys.stdin.read().strip())
