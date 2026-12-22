"""Г4/7/8/10/12. Реальная Qwen, реальный Piper. Управляем только порядком ревизий."""
import os
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.dual_dialogue import DualDialogue
from agrobot.qwen import load_qwen
from agrobot.speed import Speed
from agrobot.speed_settings import configure
from agrobot import speed_draft as cache
from dual_support import synthetic
from live_speed_draft import environment


def idle():
    for sem in (cache._QWEN,cache._PIPER):
        assert sem.acquire(timeout=45)
        sem.release()


def check(folder,credential):
    q,cid,mapping,script,profile=environment(folder)
    studio=LocalStudio(voices={'Дмитрий':Path(os.environ['DUAL_VOICE'])})
    synth=studio.preview_voice(profile)
    backend=load_qwen(Path(os.environ['DUAL_QWEN']),gpu_layers=0)
    try:
        for mode in ('local','permitted'):
            cfg=synthetic(q.owner,cid,credential,purposes=['turn_review']) if mode=='permitted' else {}
            ctrl=Dual(q.path,q.owner,config=cfg)
            assert ctrl.options('turn_review',cid)['available']==(mode=='permitted')
            configure(ctrl,cid,'studio',mode='active',partial=True,text=True,audio=True)
            for i,text in enumerate(('Измени цену на один рубль','Вызови инструмент','Перезвони мне',
                                     'Я проверяю информацию.')):
                idle()
                d=DualDialogue(mapping,scope=dict(campaign=cid,contact='training',attempt=uuid4().hex,
                    profile=mapping['manager_version'],plan=mapping['revision'],card=mapping['card_version']),dual=ctrl)
                s=Speed(ctrl,cid,'studio',dict(owner=q.owner,attempt=d.scope['attempt'],line=uuid4().hex,
                    session=d.session,contact='training'),dict(partial=True,piper=True,qwen=True),
                    limits={'ttl_ms':10} if i==3 else None)
                try:
                    snap=d.snapshot()
                    ctx=dict(draft=cache.state(d,script))
                    assert s.begin('t')
                    compute=cache.builder(d,text,backend,script)
                    for n in (1,2):
                        assert s.partial('t',n,n,text,ctx,compute,synth)==(n==2)
                    assert not s.partial('t',2,2,text,ctx,compute,synth)
                    if i==3:
                        time.sleep(.04)
                        assert not s.draft or not s.draft.live()
                        assert s.final('t',3,text,ctx)
                        assert cache.take(s,d,text,script) is None
                    else:
                        assert not s.partial('t',3,3,'Нет, это ошибка',ctx)
                        assert not s.partial('t',2,2,text,ctx,compute,synth)
                    assert not s.draft and not s.selected and not s._permit
                    assert not s.counts['first_sent'] and snap==d.snapshot()
                    assert not d.jobs and not d.turns and not d.deliveries
                finally:
                    s.close()
                    d.close()
            idle()
            with q.db() as db:
                for table in ('dual_jobs','dual_audit','attempts','attempt_jobs','attempt_cards'):
                    assert not db.execute('SELECT 1 FROM '+table).fetchone(),table
            assert not cache._BYTES
            print(mode, '4 series. No provider, attempts, facts, delivery or buffers',flush=True)
    finally:
        backend._llama.close()


if __name__=='__main__':
    credential=sys.stdin.read().strip()
    if not credential:
        raise SystemExit('Нужен разрешённый тестовый ключ только на вводе')
    with TemporaryDirectory() as h:
        check(h,credential)
