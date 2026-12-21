"""QA fixture for a new SQLite in this handoff only. The HTTP executor is never enabled."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json, sqlite3, sys
root=Path.cwd()
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from agrobot.api_reports import Reports
from agrobot.refusals import RefusalStore
new=root/'queue-stress.sqlite'
seed=json.loads((root/'seed.json').read_text())
person=seed['campaign']; peer=seed['rental']
mode=sys.argv[1]
if mode=='prepare':
    if new.exists():raise SystemExit('Existing QA copy refused')
    with closing(sqlite3.connect((root/'rich2.sqlite').as_uri()+'?mode=ro', uri=True)) as src, closing(sqlite3.connect(new)) as dst:
        src.backup(dst)
assert new.exists()
svc=Reports(new)
with svc.db() as db:
    assert not db.execute("SELECT COUNT(*) FROM attempts WHERE ended_at IS NULL").fetchone()[0]
    rows=list(db.execute("""SELECT a.attempt_id, a.contact_id, r.run_id, c.enterprise, p.phone_e164
        FROM attempts a JOIN attempt_runs r ON r.id=a.run JOIN campaign_contacts c USING(contact_id)
        JOIN recipients p USING(recipient_id) WHERE r.campaign_id=? AND a.status='answered'
        AND a.ended_at IS NOT NULL AND a.attempt_id IN ('at-01-0','at-01-1') ORDER BY a.attempt_id""",(person,)))
assert len(rows)==2
if mode=='prepare':
    text='Телефон,Предприятие\n'+'\n'.join(r['phone_e164']+','+r['enterprise'] for r in rows)
    preview=svc.preview_import(peer,'csv',text,dict(phone='Телефон',enterprise='Предприятие'))
    assert preview['accepted']==2
    assert len(svc.commit_import(peer,preview['import_id'])['contact_ids'])==2
    print('QA copy ready with two shared contacts')
elif mode=='refuse':
    now=lambda:datetime.now(timezone.utc)
    with closing(RefusalStore(new,now)) as store:
        for i,r in enumerate(rows):
            actor=svc.actor(person)
            event=dict(scope=dict(actor,run_id=r['run_id']),contact_id=r['contact_id'],attempt_id=r['attempt_id'],
                event_id='queue-qa-refusal-'+str(i),reason=('do_not_call','non_target')[i],quote=('Больше не звоните','Не занимаемся этим')[i],
                occurred_at=now().isoformat())
            receipt=store.apply_refusal(actor,event)
            assert receipt['outcome']=='applied' and not receipt['stop_required']
            assert store.apply_refusal(actor,event)==receipt
            assert store.apply_refusal(actor,dict(event,quote='Иное основание'))['outcome']=='conflict'
            assert store.apply_refusal(svc.actor(peer),event)['outcome']!='applied'
    a=svc.queue(person)['contacts'];b=svc.queue(peer)['contacts']
    assert [next(c['blocked'] for c in a if c['phone']==r['phone_e164']) for r in rows]==[True,True]
    assert [next(c['blocked'] for c in b if c['phone']==r['phone_e164']) for r in rows]==[True,False]
    print('Two scoped refusals, replay and mismatched versions verified')
elif mode=='audit':
    with svc.db() as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]==seed['attempts']
        assert not db.execute('SELECT COUNT(*) FROM attempts WHERE dispatched_at IS NOT NULL').fetchone()[0]
        print('SQLite integrity OK, no new attempts or dialling')
else:raise SystemExit('Unknown mode')
