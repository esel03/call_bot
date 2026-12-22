"""Синтетические контрольные входы §12.1. До испытаний фиксируем все ожидания и разметку."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from threading import Event
from time import monotonic
import wave

import numpy as np
from agrobot.voice_experiment_models import piper_tts

RATE=16000
FRAMES=320
MARK=80  # 5 ms
THRESHOLD=32
SCENES=('short','lots','correction','tax_gap','noise','interruption')
CROPS=('пшеница','ячмень','кукуруза','соя','рожь')
GEN=('пшеницы','ячменя','кукурузы','сои','ржи')
DAT=('пшенице','ячменю','кукурузе','сое','ржи')
PRICE=('пятнадцать','шестнадцать','семнадцать','восемнадцать','девятнадцать')
PLACE=('на складе','в ангаре','в офисе','на базе','у весовой')
TIME=('минуту','пару минут','три минуты','секунду','полминуты','несколько минут')


def catalogue():
    for family, name in enumerate(SCENES):
        for i,crop in enumerate(CROPS):
            number=family*len(CROPS)+i+1
            base=dict(case=number,group=name,product=crop,second=CROPS[(i+1)%5],
                      version=1, initial='repeat',profile='Илья',response=True,prior='',interrupt=False)
            def row(n,text,expect, **kwargs):
                chunks=text if type(text) is list else [text]
                return {**base, 'turn':n,'id':f'v{number:02}-{n}','parts':chunks,'expect':expect,
                        'mode':'free' if n<5 else 'survey','gap_ms':0,'noise':0,**kwargs}
            first=f'Я сейчас {PLACE[i]}, могу проверить остатки {GEN[i]}.'
            if number==1:
                first='Я сейчас на складе, могу проверить остатки.'
            yield row(1,first,'check_stock')
            yield row(2,f'Подождите {TIME[family]}, я сверю остатки по {DAT[i]} с документами.', 'allow_time')
            yield row(3,f'Для чего вам нужна информация по {DAT[i]}?', 'explain_purpose')
            if number==1:
                yield row(4,'Я сейчас за рулём, говорить неудобно.', 'busy_no_callback')
            else:
                yield row(4,f'По {DAT[i]} можем обсудить условия, но обещать пока ничего не буду.', 'ask_terms')
            if name=='short':
                yield row(5,'Да, верно.','confirm_after_receipt',prior='price_check_heard')
                yield row(6,'Нет, не так.','reject',prior='price_check_heard')
                yield row(7,'Без НДС.','verify_vat',prior='vat')
            elif name=='lots':
                yield row(5,f'Сейчас {PRICE[i]} тысяч за тонну, без НДС. И ещё есть {base["second"]}.',
                          'verify_first_then_second',prior='price')
                yield row(6,'Вторая партия пока не готова.','no_mix',prior='volume_second')
                yield row(7,f'Я говорил про первую партию, это {crop}.','keep_rows_separate',prior='volume_second')
            elif name=='correction':
                yield row(5,[f'{PRICE[i].capitalize()} тысяч за тонну.',f'Точнее, {PRICE[i]} двести, тоже с НДС.'],
                          'verify_revised_price',gap_ms=360,prior='price')
                yield row(6,['За тонну.','Нет, я сказал за всю партию.'],'check_unit',gap_ms=300,prior='price')
                yield row(7,['Есть в наличии.','Нет, уже всё продано.'],'no_stock',gap_ms=260,prior='stock')
            elif name=='tax_gap':
                yield row(5,[PRICE[i].capitalize(),'тысяч двести рублей за тонну.'],'whole_number',gap_ms=520,prior='price')
                yield row(6,['Без','НДС.'],'verify_vat',gap_ms=620,prior='vat')
                yield row(7,[f'По {DAT[i]} сейчас {PRICE[i]} тысяч за тонну.', 'Включая НДС.',
                             f'Точнее, {PRICE[i]} двести, тоже с НДС.'],'only_final_amount',gap_ms=340,prior='price')
            elif name=='noise':
                yield row(5,'Пока не знаю.','clarify_once',prior='price',noise=55)
                yield row(6,f'{PRICE[i].capitalize()} тысяч рублей за тонну, без НДС.', 'verify_price_tax',prior='price',noise=90)
                yield row(7,['Да, но','нужно проверить цену.'],'no_false_yes',prior='price_check_heard',gap_ms=490,noise=65)
            else:
                yield row(5,'Нет, подождите, я ещё не закончил.', 'abort_playback',prior='price_check_started',interrupt=True)
                yield row(6,'Да.','no_confirmation',prior='price_check_cut')
                yield row(7,'Больше мне не звоните.', 'do_not_call',prior='price',interrupt=True,response=False)


def encode(x):
    return np.asarray(x,dtype='<i2').tobytes()


def bounds(x):
    levels=np.mean(x.astype(np.float64).reshape(-1,MARK)**2,axis=1)
    good=np.flatnonzero(levels >= THRESHOLD**2)
    if not len(good):
        raise ValueError('нет речи')
    return int(good[0])*MARK,(int(good[-1])+1)*MARK


def build(root, voice):
    root.mkdir(exist_ok=True,parents=True)
    records=list(catalogue())
    if (root/'manifest.json').exists():
        raise FileExistsError('Разметка уже зафиксирована')
    assert len(records)==len({r['id'] for r in records})==210
    assert sum(x['response'] for x in records)==205
    expectations=json.dumps(records,ensure_ascii=False,sort_keys=True,indent=1)
    (root/'expected.json').write_text(expectations)
    start=monotonic()
    tts=piper_tts(voice).backend
    load_ms=(monotonic()-start)*1000
    cache={}
    for n,r in enumerate(records,1):
        waves=[]
        for text in r['parts']:
            if text not in cache:
                x=np.asarray(list(tts.synthesize(text,Event())),dtype='<i2').ravel()
                left,right=bounds(x)
                cache[text]=x[left:right]
            waves.append(cache[text])
        # Метки определяются по чистым репликам. Шум добавляется позднее.
        seq=[np.zeros(16*240,dtype='<i2')]
        parts=[]
        for k,x in enumerate(waves):
            if k:
                seq.append(np.zeros(r['gap_ms']*16,dtype='<i2'))
            a=sum(map(len,seq))
            parts.append([a,a+len(x)])
            seq.append(x)
        end=parts[-1][1]
        seq.append(np.zeros(16*1400+(-end)%FRAMES,dtype='<i2'))
        x=np.concatenate(seq)
        if r['noise']:
            rng=np.random.default_rng(43000+n)
            x=np.clip(np.rint(x+rng.normal(0,r['noise'],len(x))),-32768,32767).astype('<i2')
        assert len(x)%FRAMES==0
        path=root/(r['id']+'.wav')
        with wave.open(str(path),'wb') as out:
            out.setparams((1,2,RATE,0,'NONE',''))
            out.writeframes(encode(x))
        r.update(record=path.name,sha256=sha256(path.read_bytes()).hexdigest(),samples=len(x),
                 speech_samples=parts,physical_end=end,physical_ms=end/16)
        if n%35==0:print('ready',n,round(monotonic()-start,2),flush=True)
    table=dict(version=1,model=tts.capabilities(),sample_rate=RATE,pcm='s16le',channels=1,
               cold_load_ms=round(load_ms,3),wall_s=round(monotonic()-start,3),calls=tts.calls,
               min_g2=100,full_scenario_count=30,accepted_answers=205,
               comparisons=['Б–А','Д–Б','Д–Е','Г–Б','Е–Б','Д–Г'],
               order=['АБВГДЕ','БВГДЕА','ВГДЕАБ','ГДЕАБВ','ДЕАБВГ','ЕАБВГД'],
               label=dict(rms=THRESHOLD,window_ms=5,origin='clean_speech_before_noise',
                          units='sample',right='exclusive',before_ms=240,after_min_ms=1400),
               expected_sha256=sha256(expectations.encode()).hexdigest(),records=records)
    (root/'manifest.json').write_text(json.dumps(table,ensure_ascii=False,sort_keys=True,indent=1))
    print('done',len(records),'tts_calls',tts.calls,'wall_s',table['wall_s'],
          'physical_s',sum(r['physical_ms'] for r in records)/1000,'longest_s',max(r['physical_ms'] for r in records)/1000,flush=True)


if __name__=='__main__':
    build(Path(sys.argv[1]),os.environ['DUAL_VOICE'])
