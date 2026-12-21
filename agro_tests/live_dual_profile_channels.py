"""ПР-05 и М3. По сто стартов каждого владельца в двух режимах. Без медиа и отправок."""
from agrobot.api_reports import Reports
from agrobot.api_campaigns import Conflict
from agrobot.dual import Dual
from agrobot.web import create_app
from agrobot.dual_line import LineQuestions
from agrobot.line_session_policy import LineIdentity
from agrobot.speed_settings import configure
from agrobot.dual_plan import training_map
from agrobot.dual_profile import manager_context
from cloud.studio.phone_dialogue import PhoneDialogue
from voice12_models import studio as models
from types import SimpleNamespace
from pathlib import Path
from uuid import uuid4
from tempfile import TemporaryDirectory

def counts(q):
    with q.db() as db:
        return {k:db.execute('SELECT count(*) FROM '+k).fetchone()[0] for k in (
            'campaign_contacts','refusals','refusal_events','refusal_holds','attempts','attempt_jobs','attempt_cards',
            'dual_jobs','dual_audit')}

def run(home,target):
    path=Path(home)/'profile.sqlite'
    q=Reports(path)
    q.stock=None
    q.voices=tuple(target.capabilities()['voices'])
    q.dual=d=Dual(path,'local')
    app=create_app(path,studio=target,dual=d)
    mid=q.create_manager('Илья','agro')['id']
    cids=[q.create_campaign(mid,n,'agro')['id'] for n in ('Поле','Склад')]
    def publish(cid):
        c=q.campaign(cid)
        form=q.preview(cid,c['version'],c['manager_version'])
        q.publish(cid,form['token'],uuid4().hex)
        return form
    for cid in cids:
        publish(cid)
    endpoints={r.path.rsplit('/',1)[1]:r.endpoint for r in app.routes if '/assistant' in r.path}
    def submit(action, state, **body):
        return endpoints[action](mid,dict(version=state['version'],revision=state['revision'],**body))
    form=endpoints['assistant'](mid)
    description='На вы, коротко, без давления'
    form=submit('description',form,description=description)
    saved=q.manager(mid)
    q.edit_manager(mid,saved['version'],dict(saved['profile'],instructions=description))
    assert set(publish(cids[0])['affected'])==set(cids)
    before=counts(q)
    print('before',before,flush=True)
    cid=cids[0]
    version=q.campaign(cid)['published_version']
    assert all(q.campaign(k)['published_manager_version']==2 for k in cids)
    def line():
        plan=training_map(q,cid,version,'repeat',dual=d)
        sid=uuid4().hex
        who=LineIdentity(q.owner,cid,uuid4().hex,'training',uuid4().hex,'test-'+sid,'pcm-'+sid,sid,
            'rx-'+sid,'media-'+sid,uuid4().hex,uuid4().hex,mid,2,version,1,plan['revision'],uuid4().hex,1,1)
        return LineQuestions(who,plan,d)
    def phone(channel):
        return PhoneDialogue(target,q,cid,version,manager_version=2,dual_example='repeat',channel=channel)
    def assert_profile(obj):
        assert obj.plan['manager_version']==2 and manager_context(obj.plan['profile'])['preferences']==description
    for mode in ('off','active'):
        for channel in ('engine','studio','browser'):
            configure(d,cid,channel,mode=mode,partial=mode=='active',text=mode=='active')
            for n in range(100):
                if channel=='engine':
                    arm=line()
                    assert_profile(arm.dialogue)
                    arm.capture([])
                else:
                    call=phone(channel)
                    assert call.speed.mode==mode
                    assert_profile(call.individual)
                    call.close()
            assert counts(q)==before
            print('100 session owners',channel,mode,'kept v2, 0 provider events',flush=True)
    owners=[phone(k) for k in ('studio','browser')]
    arm=line()
    form=endpoints['assistant'](mid)
    submit('restore',form,publication=1)
    assert q.campaign(cid)['published_manager_version']==2
    publish(cid)
    assert all(q.campaign(k)['published_manager_version']==3 for k in cids)
    assert_profile(arm.dialogue)
    arm.capture([])
    for call in owners:
        assert_profile(call.individual)
        try:
            call._current()
        except Conflict:
            print('Manager revision changed during',call._channel,'old profile intact; current() stops',flush=True)
        else:
            assert call.view['manager_version']==2
            print('Current profile pinned',call._channel,flush=True)
        call.close()
    assert counts(q)==before
    print('after',counts(q),flush=True)
    print('Session owners only. No calls, no media processing. Engine has no media binding.')

if __name__=='__main__':
    with TemporaryDirectory() as home, models(SimpleNamespace(gpu_layers=0)) as target:
        run(home,target)
