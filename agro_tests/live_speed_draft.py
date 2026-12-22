"""Г2/4/7/8: реальная генерация. Моменты поступления текста задаёт тест.
Скорость этой пробы не является измерением задержки разговора.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic,sleep
from uuid import uuid4
import os
import sys
import json

from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.dual_free import prepare,validate
from agrobot.dual_plan import training_map,training_example
from agrobot.qwen import load_qwen
from agrobot.speed import Speed
from agrobot.speed_settings import configure
from agrobot.speed_draft import state,builder,take,capture
from test_dual_dialogue import dialogue
from voice12_models import resource_guard

PHRASES=('Я сейчас на складе, могу проверить остатки.',
         'Для чего вам нужна информация по пшенице?',
         'Подождите минуту, я сверю остатки по пшенице с документами.')


def environment(folder):
    q=Reports(Path(folder)/'training.sqlite')
    q.voices=('Дмитрий',)
    mid=q.create_manager('Илья','agro')['id']
    cid=q.create_campaign(mid,'Учебная','agro')['id']
    c=q.campaign(cid)
    script=c['blocks']['dialogue']
    script.update(plan_purpose='free')
    q.edit_campaign(cid,c['version'],c['name'],c['blocks'])
    c=q.campaign(cid)
    q.publish(cid,q.preview(cid,c['version'],c['manager_version'])['token'],uuid4().hex)
    mapping=training_map(q,cid,q.campaign(cid)['published_version'],training_example('repeat'))
    q.dual=Dual(q.path,q.owner)
    return q,cid,mapping,script,q.manager(mid)['profile']


def exercise(folder,layers,*,audio=False):
    q,cid,mapping,script,profile=environment(folder)
    studio=LocalStudio(voices={'Дмитрий':Path(os.environ['DUAL_VOICE'])})
    backend=load_qwen(Path(os.environ['DUAL_QWEN']),gpu_layers=layers)
    caps=dict(partial=True,piper=True,qwen=True)
    synth=studio.preview_voice(profile)
    outputs=[]
    try:
        for i in (2,0,1):
            line=PHRASES[i]
            mode='active' if i<2 else 'observe'
            configure(q.dual,cid,'studio',mode=mode,partial=True,text=True,audio=audio)
            d=dialogue(mapping,cid)
            s=Speed(q.dual,cid,'studio',dict(owner=q.owner,line=d.session,attempt=d.scope['attempt'],
                    session=d.session,contact='training'),caps)
            try:
                turn=uuid4().hex
                s.begin(turn)
                initial=d.snapshot()
                ctx=dict(draft=state(d,script))
                build=builder(d,line,backend,script)
                assert not s.partial(turn,1,1,line,ctx,build,synth)
                assert s.partial(turn,2,2,line,ctx,build,synth)
                assert not s.partial(turn,2,2,line,ctx,build,synth)
                deadline=monotonic()+5.98
                while monotonic()<deadline and s.draft and not (s.draft.audio if audio else s.draft.answer):
                    if s.counts['miss']:
                        break
                    sleep(.005)
                assert initial==d.snapshot()
                capture(s,d,script)
                assert s.final(turn,3,line,ctx)
                d.final(line,turn_id=turn,revision=3)
                result=take(s,d,line,script)
                print(json.dumps(dict(mode=mode,counts=s.counts,answer=result.text if result else None,
                            source=result.source if result else None),ensure_ascii=False),flush=True)
                if mode=='observe':
                    assert result is None and s.counts['first_sent']==0 and s.counts['qwen_end']==1
                else:
                    assert result and result.source==('semantic_audio' if audio else 'early_text')
                    assert validate(result.text,prepare(d,line,script))
                    assert result.text not in outputs
                    outputs.append(result.text)
                    assert s.counts['qwen_start']==1
                    if audio:
                        assert result.audio and any(result.audio)
                    d.stage_free(result.text)
                    assert s.authorize(turn,'first',1,choice=result)
                    assert not s.authorize(turn,'second',2,choice=result)
            finally:
                s.close()
                d.close()
        with q.db() as db:
            assert not db.execute('select 1 from dual_audit where sent=1').fetchone()
    finally:
        backend._llama.close()


if __name__=='__main__':
    layers=int(sys.argv[1])
    with TemporaryDirectory() as home,resource_guard(layers,single_line=True):
        exercise(home,layers,audio='--audio' in sys.argv)
