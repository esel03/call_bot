"""Подготовительный ход до контрольной реплики. Не входит в 210 сравниваемых WAV."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from threading import Event
import wave

from voice12_pack import RATE, FRAMES, bounds, encode, piper_tts

TEXT = 'Пятнадцать тысяч рублей за тонну, без НДС.'


def prelude(folder):
    root = Path(folder).with_name(Path(folder).name+'-prelude')
    row = json.loads((root/'amount.json').read_text())
    path = root/'amount.wav'
    manifest = json.loads((Path(folder)/'manifest.json').read_text())
    if (row['kind']!='preparation' or row['parts']!=[TEXT] or row['model']!=manifest['model']
            or row['record']!=path.name or row['sha256']!=sha256(path.read_bytes()).hexdigest()):
        raise ValueError('Изменились условия предыдущего хода')
    return path, row


def build(folder):
    import numpy as np
    manifest = json.loads((folder/'manifest.json').read_text())
    root = folder.with_name(folder.name+'-prelude')
    root.mkdir(mode=0o700,exist_ok=False)
    (root/'expected.txt').write_text(TEXT)
    voice = piper_tts(os.environ['DUAL_VOICE']).backend
    if manifest['model']!=voice.capabilities():
        raise ValueError('Требуется исходный голос')
    data = np.asarray(list(voice.synthesize(TEXT,Event())),dtype='<i2').ravel()
    left,right = bounds(data)
    start = RATE*240//1000
    end = start+right-left
    pcm = np.zeros(end+RATE*1400//1000+(-end)%FRAMES,dtype='<i2')
    pcm[start:end] = data[left:right]
    path = root/'amount.wav'
    with wave.open(str(path),'wb') as out:
        out.setparams((1,2,RATE,0,'NONE',''))
        out.writeframes(encode(pcm))
    row = dict(kind='preparation',case=0,group='prior',version=1,initial='repeat',profile='Илья',
               prior='price',response=True,interrupt=False,mode='survey',gap_ms=0,noise=0,turn=0,
               id='prelude',product=None,second=None,parts=[TEXT],expect='verify_price_tax',
               model=manifest['model'],record=path.name,sha256=sha256(path.read_bytes()).hexdigest(),
               samples=len(pcm),speech_samples=[[start,end]],physical_end=end,physical_ms=end/16)
    (root/'amount.json').write_text(json.dumps(row,ensure_ascii=False,indent=2))
    print(json.dumps(prelude(folder)[1],ensure_ascii=False))


if __name__=='__main__':
    build(Path(sys.argv[1]))
