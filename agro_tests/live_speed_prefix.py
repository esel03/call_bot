"""Проверка ПГ-01. Настоящие префиксы, окончательный Whisper, никаких выходов в сеть."""
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4
import base64
import sys

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.speed_settings import configure
from cloud.studio.phone_api import narrow, Conversation
from cloud.studio.phone_dialogue import PhoneDialogue
from cloud.studio.phone_stream import Duplex,samples
from voice12_models import studio


def exercise(models, folder, path):
    q = Reports(path)
    q.voices=('Дмитрий',)
    mid = q.create_manager('Илья','agro')['id']
    cid = q.create_campaign(mid,'Учебная','agro')['id']
    q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
    q.dual=Dual(q.path,q.owner)
    for mode in ('observe','off'):
        configure(q.dual,cid,'studio',mode=mode,partial=mode=='observe')
        dialog=PhoneDialogue(models,q,cid,1,dual_example='repeat')
        call=Conversation(cid,dialog)
        stream=Duplex(call,narrow,False)
        x=samples(narrow((folder/'v01-2.wav').read_bytes()))
        start=monotonic()
        for i in range(0,len(x),320):
            sleep(max(0,start+i/16000-monotonic()))
            stream.speech(x[i:i+320].ljust(320,b'\0'))
            if stream.waiting:
                break
        (_,wav),=stream.waiting
        final=models.transcribe(q,cid,base64.b64encode(wav).decode('ascii'))['raw_text']
        assert 'остат' in final.lower()
        speed=dialog.speed
        if mode=='observe':
            assert speed.final(dialog._stream_turn,stream._block+1,final,dialog.speed_context())
            assert not speed.partial(dialog._stream_turn,stream._block+2,stream._block+2,final,dialog.speed_context())
        print(mode,dict(speed.counts),final,flush=True)
        assert speed.counts['partial']>=2 if mode=='observe' else not speed.counts
        assert not dialog.individual.turns
        dialog.close()
    with q.db() as db:
        assert not db.execute('select 1 from dual_audit where sent=1').fetchone()


if __name__=='__main__':
    with TemporaryDirectory() as home, studio(SimpleNamespace(gpu_layers=int(sys.argv[2]))) as models:
        exercise(models,Path(sys.argv[1]),Path(home)/'pilot.sqlite')
