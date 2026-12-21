"""Сигнальная проверка до изменений. Без сетевых подключений и без замены распознавателя."""
from dataclasses import fields
from hashlib import sha256
import json
from io import BytesIO
from pathlib import Path
from statistics import median
import math
import sys
import time
import wave
from collections import Counter

from agrobot.speech import LocalVAD
from agrobot.line_session_policy import LinePolicy
from cloud.studio.phone_api import narrow
from cloud.studio.phone_stream import Listening,samples


def read(root,r):
    wav=(root/r['record']).read_bytes()
    assert sha256(wav).hexdigest()==r['sha256']
    with wave.open(BytesIO(wav)) as src:
        assert (src.getframerate(),src.getnchannels(),src.getsampwidth(),src.getnframes())==(16000,1,2,r['samples'])
        return src.readframes(src.getnframes()),samples(narrow(wav))


def chain(raw,pause):
    gate=LocalVAD()
    quiet=0
    started=False
    marks=[]
    for start in range(0,len(raw),640):
        if gate.detect(raw[start:start+640]):
            started=True
            quiet=0
        elif started:
            quiet+=20
            if quiet>=pause:
                marks.append(start//32+20)
                started=False
    return marks


def phone(raw):
    vad=Listening()
    ends=[]
    for i in range(0,len(raw),320):
        for result in vad.push(raw[i:i+320]):
            if result!='START':
                assert len(samples(result))>0
                ends.append(i//16+20)
    return ends


def summary(rows,key):
    pairs=[(r['id'],r[key],r['physical']) for r in rows]
    valid=sorted(times[0]-physical for _,times,physical in pairs if times and times[0]>=physical)
    return dict(count=len(rows),observed=len(valid),median_ms=median(valid),p95_ms=valid[math.ceil(.95*len(valid))-1],
                earliest_ms=min(valid),largest_ms=max(valid),missing=[k for k,t,p in pairs if not t],
                early=[k for k,t,p in pairs if t and t[0]<p],multiple=[k for k,t,p in pairs if len(t)>1])


def main(root,file):
    manifest=root/'manifest.json'
    meta=json.loads(manifest.read_text())
    assert sha256((root/'expected.json').read_bytes()).hexdigest()==meta['expected_sha256']
    expected=json.loads((root/'expected.json').read_text())
    pause=next(f.default for f in fields(LinePolicy) if f.name=='pause_ms')
    assert all(r[k]==value for r,e in zip(meta['records'],expected,strict=True) for k,value in e.items())
    t=time.monotonic()
    rows=[]
    for r in meta['records']:
        wide,narrowed=read(root,r)
        rows.append(dict(id=r['id'],physical=r['physical_ms'],phone_end=phone(narrowed),
                         engine_gate_eligible=chain(wide,pause)))
    result=dict(kind='detector-only',hash=sha256(manifest.read_bytes()).hexdigest(),wall_s=round(time.monotonic()-t,3),
                studio=summary(rows,'phone_end'),engine=summary(rows,'engine_gate_eligible'),pause_ms=pause,rows=rows)
    file.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    result.pop('rows')
    print(json.dumps(result,ensure_ascii=False))
    print('unique PCM', len(set(r['sha256'] for r in meta['records'])), 'groups',Counter(r['group'] for r in meta['records']))
    print('shortest_s',min(r['physical_ms'] for r in meta['records'])/1000)
    print('aggregated file size', sum((root/r['record']).stat().st_size for r in meta['records']))


if __name__=='__main__':
    main(Path(sys.argv[1]),Path(sys.argv[2]))
