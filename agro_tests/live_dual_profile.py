from agrobot.qwen import load_qwen
from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.local_dialogue import LocalLLM
from agrobot.dual import Dual
from agrobot.web import create_app
from dual_support import synthetic
from pathlib import Path
from uuid import uuid4
from tempfile import TemporaryDirectory
import json, sys, os

def main():
    key = sys.stdin.read().strip()
    if not key:
        raise SystemExit('Pass the approved test key on stdin')
    with TemporaryDirectory() as home:
        path = Path(home)/'sandbox.db'
        editor=Reports(path)
        mid=editor.create_manager('Илья','agro')['id']
        cid=editor.create_campaign(mid,'Закупки','agro')['id']
        second=editor.create_campaign(mid,'Другая','agro')['id']
        for c in (cid, second):
            campaign=editor.campaign(c)
            token=editor.preview(c,campaign['version'],campaign['manager_version'])['token']
            editor.publish(c,token,uuid4().hex)
        d=Dual(path, 'local', config=synthetic('local',cid,key,purposes=['profile_draft']))
        studio=LocalStudio()
        app=create_app(path,studio=studio,dual=d)
        endpoints={r.path.rsplit('/',1)[1]:r.endpoint for r in app.routes if '/assistant' in r.path}
        def submit(action, state, **body):
            return endpoints[action](mid,dict(version=state['version'],revision=state['revision'],**body))
        state=endpoints['assistant'](mid)
        state=submit('description',state,description='На вы, коротко, без давления')
        fields=dict(selection=[0],choices=[])
        consent=submit('inspect',state,**fields)
        assert consent['payload']['description']=='На вы, коротко, без давления'
        try:
            state=submit('generate',state,**fields,consent=consent,event=uuid4().hex)
        except ValueError as exc:
            with editor.db() as db:
                print([tuple(r) for r in db.execute('select state, duration_ms, usage from dual_audit')])
            print(type(exc).__name__,type(exc.__cause__).__name__,str(exc.__cause__)[:100])
            raise SystemExit(2)
        print('proposal',json.dumps(state['proposal']['result'],ensure_ascii=False),flush=True)
        result=state['proposal']['result']
        update={field:result[field] for field in ('role','style','instructions')}
        if os.environ.get('PROFILE_CPU'):
            b=load_qwen(os.environ['PROFILE_CPU'],gpu_layers=0)
            b._llama._ctx.set_n_threads(4,4)
            studio._llm=LocalLLM(b)
            comparison=submit('compare',state,fields=update)
            print('comparison',json.dumps(comparison,ensure_ascii=False),flush=True)
            assert all(row['after'] and row['before'] for row in comparison['rows'])
        else:
            assert not submit('compare',state,fields=update)['available']
        before=editor.manager(mid)['profile']
        new=submit('accept',state,fields=update,event=state['proposal']['event'])
        assert new['profile']==dict(before,**update)
        c=editor.campaign(cid)
        preview=editor.preview(cid,c['version'],c['manager_version'])
        assert set(preview['affected'])=={cid,second}
        editor.publish(cid,preview['token'],uuid4().hex)
        state=endpoints['assistant'](mid)
        assert state['active']['version']==2
        old=submit('restore',state,publication=1)
        assert old['profile']==before
        c=editor.campaign(cid)
        preview=editor.preview(cid,c['version'],c['manager_version'])
        editor.publish(cid,preview['token'],uuid4().hex)
        assert endpoints['assistant'](mid)['active']['version']==3
        with editor.db() as db:
            rows=[tuple(r) for r in db.execute('select state, duration_ms, usage from dual_audit')]
            assert sum(1 for r in rows if r[0]=='sent')==1
            print('M3',rows)
if __name__=='__main__':
    main()
