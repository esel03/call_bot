"""Synthetic real-provider acceptance. No live telephone access. Credential via stdin."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sys

from agrobot import dual_final, post_call
from test_dual_final import training, work, existing


def audit(db):
    print(json.dumps([dict(row) for row in db.execute(
        'SELECT purpose,state,duration_ms,usage FROM dual_audit ORDER BY id')], ensure_ascii=False), flush=True)


def check(key, args):
    if 'training' in args or 'shadow' in args:
        with TemporaryDirectory() as home:
            dual, scope, snap = training(Path(home)/'temp.sqlite',key,active='all' in args,shadow='shadow' in args)
            result=dual_final.training_report(dual,scope,snap)
            check=result['verification']
            with closing(dual.connect()) as db:
                audit(db)
                assert db.execute('SELECT count(*) FROM dual_outcomes').fetchone()[0]==0
            print('Studio', check['state'],check['partial'], len(check['decisions']),
                  result['stage'], result['card']['offers'], result['automatic_callback'], flush=True)
            assert result['card']['offers'][0]['price']==15200
            assert check['state']==('shadow' if 'shadow' in args else 'checked')
    if 'line' in args:
        case = existing.Finalize()
        try:
            dual, scope, snap, packet = work(case,key,required=True)
            # Restart before applying the receipt. The response is re-used from its exact job.
            reviewed=dual_final.prepare(case.db,existing.ACTOR,packet,dual)
            audit(case.db)
            assert reviewed['review']['state']=='checked',reviewed['review']['state']
            case.db.close()
            case.reopen()
            event=post_call.finalize(case.db,existing.ACTOR,packet,dual=dual)
            case.db.close()
            case.reopen()
            assert event==post_call.finalize(case.db,existing.ACTOR,packet,dual=dual)
            audit(case.db)
            assert case.db.execute('SELECT sum(sent) FROM dual_audit').fetchone()[0]==1
            assert len(case.jobs(case.cid))==1
            card=case.card(case.cid)
            assert card['offers'][0]['price'] is None and card['offers'][0]['shipment']=='самовывоз'
            print('Final',event['reason'],event['axes'],card['offers'][0])
        finally:
            case.doCleanups()


if __name__ == '__main__':
    check(sys.stdin.read().strip(), sys.argv[1:] or ['training','all','line'])
