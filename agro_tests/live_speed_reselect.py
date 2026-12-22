"""Г5. Реальный turn_review. Управляем только моментом применения и изменением состояния."""
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
import os
import sys
from threading import Event
from uuid import uuid4

from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.dual_dialogue import DualDialogue,_specs
from agrobot.dual_playback import PlaybackProof
from cloud.studio.phone_api import narrow
from cloud.studio.phone_stream import samples
from dual_support import synthetic
from live_dual_dialogue12 import publish
from test_dual_dialogue_v12 import LATER


def test(folder,key):
    q,mid,cid,mapping=publish(folder)
    cfg=synthetic(q.owner,cid,key,purposes=['turn_review'],extra=dict(_specs(mapping['schema'])))
    dual=Dual(q.path,q.owner,config=cfg)
    studio=LocalStudio(voices={'Дмитрий':Path(os.environ['DUAL_VOICE'])})
    renderer=studio.preview_voice(q.manager(mid)['profile'])
    for n,option in enumerate(('before','second_change','after'),1):
        d=DualDialogue(mapping,scope=dict(campaign=cid,contact='training',attempt=uuid4().hex,
                       profile=mapping['manager_version'],plan=mapping['revision'],card=mapping['card_version']),
                       dual=dual)
        t=uuid4().hex
        initial=d.final(LATER,turn_id=t,revision=8)
        assert initial['path']=='offers.container'
        assert d.final(LATER,turn_id=t,revision=8) is None
        assert list(d.jobs)==[t]
        ticket,job=d.jobs[t]
        if option=='after':
            data=renderer(initial['text'],Event())
            pcm=samples(narrow(renderer.wav(data)))
            assert any(pcm)
            proof=PlaybackProof(d,initial['id'],pcm,generation=1)
            chunks=[pcm[i:i+320].ljust(320,b'\0') for i in range(0,len(pcm),320)]
            while not proof.acks:
                for m in proof.observe(chunks.pop(0)):
                    assert proof.ack(m)
            assert proof.acks==1
        # The wait is in this observer, outside the application. No clock or model substitution.
        result,arrived=job.result(timeout=3)
        assert arrived<ticket.deadline
        if option=='after':
            assert not d.before_audio() and d.selected['id']==initial['id']
            for chunk in chunks:
                for marker in proof.observe(chunk):
                    assert proof.ack(marker)
            assert proof.acks==2
            d._drain()
            assert d._choose()['path']=='offers.next_load'
        else:
            assert d.before_audio(), (option,d._answers,d.late)
            assert d.selected['path']=='offers.next_load'
            assert not d.before_audio()
            if option=='second_change':
                # Independent event. The owner has withdrawn permission for that question.
                with d.lock:
                    d.deferred.add((d.selected['path'],d.selected['item_id']))
                assert d.before_audio()
                assert d.selected is None and not d.before_audio()
                assert not d.deliveries
        with closing(dual.connect()) as db:
            sent=db.execute("SELECT SUM(sent) FROM dual_audit WHERE purpose='turn_review'").fetchone()[0]
        assert sent==n
        assert len(d.turns)==1
        print(option,'one request, one final, reselections',int(d._reselected),
              'events',[e['kind'] for e in d.deliveries],flush=True)
        d.close()


if __name__=='__main__':
    key=sys.stdin.read().strip()
    if not key:
        raise SystemExit('Нужен тестовый ключ на стандартном вводе')
    with TemporaryDirectory() as h:
        test(h,key)
