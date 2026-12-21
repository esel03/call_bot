"""Д1. Shipped PhoneDialogue rendering with real Qwen, Whisper and Piper.

Default: replay only the timing and protocol of a prepared request locally.
With --deepseek and a test key on stdin: one synthetic live turn_review.
No outbound calls, saved credentials, campaigns or audio.
"""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4
import json
import os
import sys

from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.dual_dialogue import _specs
from agrobot.local_dialogue import LocalLLM
from agrobot.qwen import load_qwen
from cloud.studio.phone_api import narrow
from cloud.studio.phone_dialogue import PhoneDialogue
from cloud.studio.phone_stream import samples
from dual_support import synthetic
from test_dual_dialogue_v12 import EventOrder, LATER, QUESTION, provider, publish_optional


def studio_models():
    from faster_whisper import WhisperModel
    qwen = load_qwen(Path(os.environ['DUAL_QWEN']),gpu_layers=0)
    qwen._llama._ctx.set_n_threads(3,3)
    studio = LocalStudio(voices={'Дмитрий':Path(os.environ['DUAL_VOICE'])})
    studio._llm = LocalLLM(qwen)
    whisper = WhisperModel(os.environ['DUAL_ASR'],device='cpu', compute_type='int8',
                           cpu_threads=3,local_files_only=True)
    studio._recognition.put((0,whisper))
    studio._workers=1
    return studio


def publish(home):
    q=Reports(Path(home)/'exercise.db')
    q.voices=('Дмитрий',)
    mid=q.create_manager('Илья','agro')['id']
    cid=q.create_campaign(mid,'Логистика','agro')['id']
    q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
    mapping=publish_optional(q,cid)
    assert [v['path'] for v in mapping['questions']]==['offers.container']
    assert [v['path'] for v in mapping['optional_questions']]==['offers.next_load']
    return q,mid,cid,mapping


def check(studio,home,*,key=None,mode='isolated'):
    q,mid,cid,mapping=publish(home)
    if mode=='deepseek':
        cfg=synthetic(q.owner,cid,key,purposes=['turn_review'],extra=dict(_specs(mapping['schema'])))
        q.dual=Dual(q.path,q.owner,config=cfg)
    elif mode=='none':
        q.dual=Dual(q.path,q.owner)
    else:
        order=EventOrder(duplicate=True)
        q.dual=provider(q,cid,mapping,order)
    phone=PhoneDialogue(studio,q,cid,q.campaign(cid)['published_version'],manager_version=1,dual_example='vat')
    start=monotonic()
    wav,done=phone.reviewed_turn(LATER)
    elapsed=round((monotonic()-start)*1000)
    pcm=samples(narrow(wav))
    assert not done and any(pcm)
    phone.bind_audio(pcm,generation=11)
    proof=phone._playback
    assert proof is not None
    for at in range(0,len(pcm),320):
        for marker in proof.observe(pcm[at:at+320].ljust(320,b'\0')):
            assert not proof.ack(dict(marker,generation=10))
            assert proof.ack(marker)
    assert proof.acks==2
    # This is an independent decode of the actual rendered PCM, never the TTS input.
    import base64
    recognized=studio.transcribe(q,cid,base64.b64encode(narrow(wav)).decode('ascii'))['raw_text']
    snapshot=phone.individual.snapshot()
    with closing(q.dual.connect()) as db:
        rows=[tuple(r) for r in db.execute('SELECT state,sent FROM dual_audit')]
    print(json.dumps(dict(mode=mode,wall_ms=elapsed,pcm_bytes=len(pcm),heard=recognized,
                          decisions=snapshot['responses'],late=snapshot['late'],audit=rows,
                          delivered=[(d['kind'],d['path'],d['generation']) for d in snapshot['deliveries']]),
                     ensure_ascii=False),flush=True)
    assert [d['kind'] for d in snapshot['deliveries']]==['playback_started','playback_done']
    assert len(snapshot['turns'])==1 and sum(r[1] for r in rows)==int(mode!='none')
    if mode!='none':
        assert 'queued' in snapshot['responses'].get('1',[])
        assert QUESTION.lower() in phone._said.lower() and 'отгруз' in recognized.casefold()
        assert 'когда' in recognized.casefold()
    else:
        assert 'тар' in recognized.casefold()
    phone.close()


def main():
    key=None
    if sys.argv[1:]==['--deepseek']:
        key=sys.stdin.read().strip()
        if not key:
            raise SystemExit('Для внешнего испытания необходим тестовый ключ через stdin')
    elif sys.argv[1:]:
        raise SystemExit('Ожидается --deepseek или отсутствие аргументов')
    studio=studio_models()
    for mode in (('deepseek',) if key else ('isolated','none')):
        with TemporaryDirectory() as home:
            check(studio,home,key=key,mode=mode)


if __name__=='__main__':
    main()
