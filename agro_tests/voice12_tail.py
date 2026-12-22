"""Measure the independent end-of-voice annotation against two energy gates.

Supply one or more local folders from voice12_pack / voice12_g2 as arguments.
This is a signal-level bound. It is not a measurement of ASR or playback speed.
"""
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter_ns
import wave

import numpy as np
from agrobot.voice_tail import weak_voice


def measure(folder, rate):
    rows = json.loads((folder/'manifest.json').read_text())['records']
    old_early = guarded_early = long_noise = internal_pause = 0
    elapsed = []
    differences = []
    for row in rows:
        path = folder / row['record']
        if path.name != row['id'] + '.wav' or path.parent != folder:
            raise ValueError('record name')
        if sha256(path.read_bytes()).hexdigest() != row['sha256']:
            raise ValueError('changed record')
        with wave.open(str(path),'rb') as wav:
            if wav.getparams()[:3] != (1,2,16000):
                raise ValueError('PCM16 mono 16 kHz expected')
            x = np.frombuffer(wav.readframes(wav.getnframes()),dtype='<i2')
        end = row['physical_ms']
        last = weak = gap = 0
        # Both safety gates see exactly the same 20 ms frames, also at 8 kHz.
        for i,chunk in enumerate(x[::16000//rate].reshape(-1,rate//50)):
            ms = (i+1)*20
            if chunk.astype('float64')@chunk >= len(chunk)*300**2:
                last = weak = ms
            elif last:
                pcm = chunk.tobytes()
                start = perf_counter_ns()
                keep = weak_voice(pcm, rate)
                elapsed.append(perf_counter_ns()-start)
                if keep:
                    weak = ms
            if last and end > ms:
                gap = max(gap,ms-weak)
        old_early += end-last > 400
        guarded_early += end-weak > 400
        internal_pause += gap >= 400
        long_noise += weak-end > 100
        if end-last > 400 or weak-end > 100:
            differences.append(dict(id=row['id'],end=end,old=last,guard=weak))
    return dict(corpus=folder.name,rate=rate,count=len(rows),old_early=old_early,
                guarded_early=guarded_early,overhang_100ms=long_noise,
                internal_pause_ge400=internal_pause,p95_us=round(np.percentile(elapsed,95)/1000,1),
                differences=differences)


if __name__ == '__main__':
    if len(sys.argv)<2:
        raise SystemExit('Specify folders containing manifest.json')
    for folder in map(Path,sys.argv[1:]):
        for rate in (8000,16000):
            print(json.dumps(measure(folder,rate),ensure_ascii=False))
