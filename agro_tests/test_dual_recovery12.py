"""N3/F1. Parallel workers over the same immutable packet and separate SQLite connections."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from threading import Barrier
import sys
import unittest

from agrobot import post_call, storage
from agrobot.dual import Dual
from test_dual_final import existing, work


def concurrent_result(test, key=None):
    original = existing.Finalize()
    test.addCleanup(original.doCleanups)
    ctrl,scope,snapshot,packet = work(original,key=key,required=True)
    before = deepcopy(packet)
    barrier = Barrier(2,timeout=10)
    def handle():
        instance = Dual(original.path,ctrl.owner,config=dict(ctrl._config,api_key=key))
        with closing(storage.connect(original.path)) as conn:
            barrier.wait()
            return post_call.finalize(conn,existing.ACTOR,deepcopy(packet),dual=instance)
    with ThreadPoolExecutor(2) as pool:
        a,b = [pool.submit(handle) for _ in range(2)]
        one,two = a.result(timeout=23),b.result(timeout=23)
    test.assertEqual(one,two)
    test.assertEqual(before,packet)
    test.assertEqual(len(original.jobs(original.cid)),1)
    original.db.close()
    original.reopen()
    test.assertEqual(post_call.finalize(original.db,existing.ACTOR,packet,dual=ctrl),one)
    test.assertEqual(original.db.execute('SELECT count(*) FROM dual_outcomes').fetchone()[0],1)
    card = original.card(original.cid)
    test.assertEqual(card['offers'][0]['shipment'],'самовывоз')
    test.assertIsNone(card['offers'][0]['price'])
    state = original.db.execute("SELECT json_extract(report,'$.verification.state') FROM dual_outcomes").fetchone()[0]
    sent = original.db.execute('SELECT coalesce(sum(sent),0) FROM dual_audit').fetchone()[0]
    test.assertEqual(sent,1 if key else 0)
    if key:
        print('concurrent result',state,'calls',sent,'same single receipt',flush=True)
        test.assertEqual(state,'checked')


class Recovery(unittest.TestCase):
    def test_two_workers_and_reopen(self):
        concurrent_result(self)


if __name__ == '__main__' and sys.argv[1:]==['--live']:
    key = sys.stdin.read().strip()
    if not key:
        raise SystemExit('Нет испытательного ключа')
    check = unittest.TestCase()
    try:
        concurrent_result(check,key)
    finally:
        check.doCleanups()
