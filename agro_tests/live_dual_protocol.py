"""Run with the test credential on stdin, only against synthetic cases."""
from contextlib import closing
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from time import sleep, monotonic
import sys
import json

from agrobot.dual import Dual, DualError
from dual_support import synthetic


def check(key, path):
    d = Dual(path, 'local', config=synthetic('local', 'training', key, timeout=6))
    scope = dict(campaign='training', contact=1, attempt='synthetic', card=1, plan=1, profile=1)
    args = dict(scope=scope, event='first', version='v1',
                payload=dict(plan_revision=1, turn_revision=1, turn_alias='t2', text='Сейчас некогда',
                             open=[], known=[], previous=[]),
                instruction='В result только actions: пустой массив, если в text не назван товар. Иначе массив с названием товара.',
                validate=lambda x: x if x == {'actions': []} else None)
    for _ in range(2):
        assert d.request('turn_review', **args) == {'actions': []}
    with closing(d.connect()) as db, ThreadPoolExecutor(1) as pool:
        assert db.execute('SELECT sum(sent) FROM dual_audit').fetchone()[0] == 1
        args.update(event='second')
        future = pool.submit(d.request, 'turn_review', **args)
        deadline = monotonic()+6
        while db.execute('SELECT sum(sent) FROM dual_audit').fetchone()[0] < 2:
            assert monotonic() < deadline and not future.done()
            sleep(.002)
        d.rollback()
        try:
            future.result()
        except DualError as exc:
            assert str(exc) == 'revoked', str(exc)
        else:
            raise AssertionError('late result accepted')
        assert db.execute('SELECT count(*) FROM dual_jobs WHERE result IS NOT NULL').fetchone()[0] == 0
        print(json.dumps([dict(r) for r in db.execute('SELECT state,duration_ms,usage FROM dual_audit')]))


if __name__ == '__main__':
    with TemporaryDirectory() as tmp:
        check(sys.stdin.read().strip(), Path(tmp)/'synthetic.sqlite')
