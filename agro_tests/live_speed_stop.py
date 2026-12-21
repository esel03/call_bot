"""Отказ после начала прощания и до него в учебных сессиях Studio и браузера."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep,monotonic
from types import SimpleNamespace
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.speed_settings import configure
from cloud.studio.phone_dialogue import PhoneDialogue
from voice12_models import studio as models
from live_dual_profile_channels import counts


def exercise(home,target):
    q=Reports(Path(home)/'training.sqlite')
    q.stock=None
    q.voices=tuple(target.capabilities()['voices'])
    q.dual=Dual(q.path,q.owner)
    mid=q.create_manager('Илья','agro')['id']
    cid=q.create_campaign(mid,'Учебная','agro')['id']
    q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
    initial=counts(q)
    for channel in ('studio','browser'):
        for mode in ('off','active'):
            configure(q.dual,cid,channel,mode=mode,plan=mode=='active')
            for interrupt in (False,True):
                d=PhoneDialogue(target,q,cid,1,channel=channel,dual_example='repeat')
                def turn(t):
                    if d.speed.enabled:
                        d._guard_turn=uuid4().hex
                        d._stream_rev=1
                        assert d.speed.begin(d._guard_turn)
                        assert d.speed.final(d._guard_turn,1,t,d.speed_context())
                    return d.reviewed_turn(t)
                try:
                    if interrupt:
                        sound,end=turn('Я за рулём, говорить неудобно')
                        assert sound and end and d.individual.stopped=='busy'
                        d.interrupted()
                    assert turn('Больше мне не звоните')==(b'',True)
                    assert d.individual.stopped=='do_not_call'
                    assert d.individual.selected is None and not d.speed.map and not d.speed._permit
                    assert len(d.individual.turns)==1+int(interrupt)
                finally:
                    d.close()
                deadline=monotonic()+5
                while d.dual_pending and monotonic()<deadline:
                    sleep(.02)
                assert not d.dual_pending
                print(channel,mode,'interrupt',interrupt,'no question, no PCM',flush=True)
    after=counts(q)
    assert after==initial,(initial,after)


if __name__=='__main__':
    with TemporaryDirectory() as h,models(SimpleNamespace(gpu_layers=0)) as target:
        exercise(h,target)
