"""Real Unix boundary, API, model and training SQLite. Never touches the installed Studio."""
from tempfile import TemporaryDirectory
from pathlib import Path
from contextlib import closing
from uuid import uuid4
import sys
import json

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.dual_broker import broker
from agrobot.dual_plan import training_map
from agrobot.dual_profile import _PROMPT
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_final import training_report
from dual_support import synthetic
from test_dual_dialogue import DIALOGUE


def check(home, key):
    db = home/'lab.db'
    path = home/'bridge'
    q = Reports(db,'local')
    mid = q.create_manager('Илья','agro')['id']
    cid = q.create_campaign(mid,'Учебная','agro')['id']
    q.publish(cid, q.preview(cid,1,1)['token'],uuid4().hex)
    policy = synthetic('local', cid, extra=['stock'])
    policy.pop('api_key')
    with broker(path, db, policy, key):
        d = Dual(db,'local',config=policy,broker=path)
        assert not d._key
        try:
            draft = d.request('profile_draft',scope={'manager':mid,'profile':1},
                payload=dict(description='На вы, коротко, без давления',role='Менеджер',style='Спокойно',language='ru'),
                event=uuid4().hex, version='1',instruction=_PROMPT, validate=dict)
            assert draft['instructions'] and draft['rules']
            session = uuid4().hex
            plan = training_map(q,cid,1,'repeat',dual=d,session_id=session)
            assert plan['source'] == 'deepseek', plan['reason']
            scope = dict(campaign=cid,contact='training',attempt=session,profile=1,card=1,plan=1)
            dialogue=DualDialogue(plan,scope=scope,dual=d)
            for index,text in enumerate(DIALOGUE):
                question=dialogue.final(text,turn_id=str(index),revision=0)
                if not question:
                    continue
                rid=uuid4().hex
                if dialogue.before_audio():
                    question=dialogue.selected
                assert dialogue.sent(question['id'],rid)
                for kind in ('playback_started','playback_done'):
                    assert dialogue.playback(kind,question['id'],rid)
            result=training_report(d,scope,dialogue.close())
            assert result['verification']['state']=='checked',result['verification']['state']
            assert result['card']['offers'][0]['price']==15200 and not result['automatic_callback']
        finally:
            with closing(d.connect()) as conn:
                audit=[dict(row) for row in conn.execute('select purpose,state,usage,duration_ms from dual_audit')]
                print(json.dumps(audit,ensure_ascii=False),flush=True)
        assert {r['purpose'] for r in audit if r['state']=='done'}==set(policy['operations'])
    assert not path.exists()


if __name__ == '__main__':
    with TemporaryDirectory() as home:
        check(Path(home),sys.stdin.read().strip())
