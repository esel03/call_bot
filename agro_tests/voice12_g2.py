"""Отдельные речевые пары для диагностики Г2. Не заменяют основную серию из 210 записей."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import wave

import numpy as np
from voice12_pack import RATE, FRAMES, MARK, bounds, encode, piper_tts
from voice12_measure import adjudicate, measure


def samples(extra=False):
    # До синтеза и распознавания фиксируем требования по смыслу, не строку ответа.
    for number,(style,scale,phrases) in enumerate((
        ('normal',1.0,('Я сейчас на складе, могу проверить остатки.',
                       'Я сейчас за рулём, говорить неудобно.')),
        ('slow',1.28,('Сейчас я на складе, остатки проверю.',
                      'Скажите, для чего вам эти сведения?')),
        ('drawn',1.28,('Сейчас я на складе, остатки проверю-у-у.',
                       'Скажите, для чего вам эти сведения-а-а?')),
        ('hesitation',1.0,('Сейчас я на складе, могу проверить остатки, э-э-э.',
                             'Для чего вам эти сведения, э-э-э?')))):
        for i,text in enumerate(phrases):
            intent = 'check_stock' if not i else 'explain_purpose' if number else 'busy_no_callback'
            yield dict(case=1, group=style, product='пшеница', second='ячмень', version=1,
                       initial='repeat',profile='Илья',response=True,prior='',interrupt=False,
                       turn=1,id=f'g2-{style}-{i+1}',parts=[text],expect=intent,mode='free',
                       gap_ms=0,noise=0,scale=scale)

    if extra:
        # Реальный протяжный голос тянется после смысловой части. Это отдельная
        # диагностическая проверка, не репрезентативная оценка естественной речи.
        tails=[('voiced','Ммм.',4.2),('vowel','Ээээ.',4.2)]
        if extra=='distinct':
            # Порядок и длительность выбраны только по энергии синтезируемого
            # звука. Редкий растянутый гласный и несколько секунд раздумья.
            tails.extend([('thinking','Хм-м.',5.25),('long_vowel','У-у.',5.25)])
        for style, ending, pace in tails:
            for n,text in enumerate(('Я сейчас на складе, могу проверить остатки.',
                                     'Скажите, для чего вам эти сведения?')):
                yield dict(case=1, group=style,product='пшеница',second='ячмень',version=1,
                           initial='repeat',profile='Илья',response=True,prior='',interrupt=False,
                           turn=1,id=f'g2-{style}-{n+1}',parts=[text,ending],
                           expect='explain_purpose' if n else 'check_stock',mode='free',
                           gap_ms=0,noise=0,scale=1.0,tail_scale=pace)

    if extra=='distinct':
        for n,text in enumerate(('Больше мне не звоните.', 'Я сейчас за рулём, говорить неудобно.')):
            yield dict(case=1,group='stop',product='пшеница',second='ячмень',version=1,
                       initial='repeat',profile='Илья',response=bool(n),prior='',interrupt=False,
                       turn=1,id=f'g2-stop-{n+1}',parts=[text],
                       expect='busy_no_callback' if n else 'do_not_call',mode='free',
                       gap_ms=0,noise=0,scale=1.0)


def synthesis(tts,text,scale):
    from piper_tts.config import SynthesisConfig
    raw = BytesIO()
    with wave.open(raw,'wb') as out:
        tts.voice.synthesize_wav(text,out,syn_config=SynthesisConfig(
                                 **tts.parameters(),length_scale=scale))
    raw.seek(0)
    with wave.open(raw,'rb') as src:
        if src.getnchannels()!=1 or src.getsampwidth()!=2:
            raise ValueError('Ожидается одноканальный PCM16')
        native = np.frombuffer(src.readframes(src.getnframes()),dtype='<i2')
        rate = src.getframerate()
    x = np.interp(np.arange(0,len(native),rate/RATE),np.arange(len(native)),native).round().astype('<i2')
    x = np.pad(x,(0,(-len(x))%MARK))
    left,right = bounds(x)
    return x[left:right]


def build(root,extra=False):
    root.mkdir(mode=0o700,exist_ok=False)
    expected = list(samples(extra))
    (root/'expected.json').write_text(json.dumps(expected,ensure_ascii=False,indent=2))
    tts = piper_tts(os.environ['DUAL_VOICE']).backend
    result = []
    for row in expected:
        data = synthesis(tts,row['parts'][0],row['scale'])
        start = RATE*240//1000
        spans = [[start,start+len(data)]]
        if len(row['parts'])>1:
            tail = synthesis(tts,row['parts'][1],row['tail_scale'])
            spans.append([start+len(data),start+len(data)+len(tail)])
            data=np.concatenate((data,tail))
        end = start+len(data)
        pcm = np.zeros(end+RATE*1400//1000+(-end)%FRAMES,dtype='<i2')
        pcm[start:end] = data
        wav = root/(row['id']+'.wav')
        with wave.open(str(wav),'wb') as out:
            out.setparams((1,2,RATE,0,'NONE',''))
            out.writeframes(encode(pcm))
        result.append(dict(row,record=wav.name,sha256=sha256(wav.read_bytes()).hexdigest(),
                           samples=len(pcm),speech_samples=spans,physical_end=end,physical_ms=end/16))
    manifest = dict(kind='g2_diagnostic',extra=extra,model=tts.capabilities(),records=result,
                    expected_sha256=sha256((root/'expected.json').read_bytes()).hexdigest())
    (root/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    print(json.dumps({row['id']:row['physical_ms'] for row in rows(root)}))


def rows(root):
    manifest = json.loads((root/'manifest.json').read_text())
    expected_rows=list(samples(manifest.get('extra',False)))
    raw = (root/'expected.json').read_bytes()
    if (manifest['kind']!='g2_diagnostic' or sha256(raw).hexdigest()!=manifest['expected_sha256']
            or json.loads(raw)!=expected_rows):
        raise ValueError('Неверная разметка Г2')
    for row,expected in zip(manifest['records'],expected_rows,strict=True):
        if any(row[k]!=v for k,v in expected.items()) or row['record']!=expected['id']+'.wav':
            raise ValueError('Изменились условия диагностической пары')
        wav = root/row['record']
        if sha256(wav.read_bytes()).hexdigest()!=row['sha256']:
            raise ValueError('Изменился контрольный звук')
        with wave.open(str(wav),'rb') as src:
            if src.getparams()[:3]!=(1,2,RATE):
                raise ValueError('Изменился формат')
            pcm = np.frombuffer(src.readframes(src.getnframes()),dtype='<i2')
        if bounds(pcm)!=(RATE*240//1000,row['physical_end']) or len(pcm)!=row['samples']:
            raise ValueError('Изменилась физическая граница')
        yield row


def run(options):
    from voice12_run import batch
    from voice12_engine import engine
    options.channel,options.load,options.archive='engine',1,None
    selected=[r for r in rows(options.manifest) if r['group'] in options.groups]
    if not selected or len(selected)!=len(options.groups)*2 or not 1<=options.deadline<=60:
        raise ValueError('Выберите целые пары для различения намерений')
    with options.journal.open('x') as out,engine(options) as runner:
        for index,row in enumerate(selected):
            with batch([row],options.variant,options,runner.environment,cold=not index) as work:
                runner(work)
                result=work[0].result()
                out.write(json.dumps(result,ensure_ascii=False,allow_nan=False)+'\n')
                out.flush()


def compare(options):
    known = {r['id']:r for r in rows(options.manifest)}
    lines=[json.loads(line) for line in options.journal.read_text().splitlines()]
    reports=[]
    for shot in adjudicate(lines,options.verdict):
        ref=known[shot['id']]
        reports.append(measure(shot,ref))
    return dict(purpose='Только диагностика, не расчёт целевого p95',trials=reports)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    action=parser.add_subparsers(dest='action',required=True)
    for mode in ('build','run','compare'):
        cmd=action.add_parser(mode)
        cmd.add_argument('manifest',type=Path)
        if mode=='build':
            cmd.add_argument('--voiced-endings',action='store_true')
            cmd.add_argument('--distinct-endings',action='store_true')
        if mode!='build':
            cmd.add_argument('journal',type=Path)
        if mode=='run':
            cmd.add_argument('--groups',nargs='+',default=['normal','slow','drawn','hesitation'])
            cmd.add_argument('--variant',choices='БВГДЕ',default='В')
            cmd.add_argument('--gpu-layers',type=int,default=0)
            cmd.add_argument('--deadline',type=float,default=25)
        if mode=='compare':
            cmd.add_argument('--verdict',type=Path)
    options=parser.parse_args()
    if options.action=='build':
        build(options.manifest,'distinct' if options.distinct_endings else options.voiced_endings)
    elif options.action=='run':
        run(options)
    else:
        print(json.dumps(compare(options),ensure_ascii=False,allow_nan=False))


if __name__=='__main__':
    main()
