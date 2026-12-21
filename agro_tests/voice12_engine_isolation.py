"""Г6 / Г9. Действующие модели, три карточки и три отдельных AudioWorklet.

Самостоятельная функциональная проверка. Не часть замера задержки. Перед
воспроизведением согласуем момент старта трёх уже разрешённых ответов.
"""
import argparse
import asyncio
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import resource
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic_ns
from types import SimpleNamespace
from uuid import uuid4

import numpy as np

from agrobot import speed_draft
from agrobot.api_reports import Reports
from agrobot.audio_frames import SLIN16, FRAME_BYTES, encode_frame
from agrobot.audio_pipeline import AudioPipeline, InferencePool
from agrobot.dual import Dual, digest
from agrobot.dual_plan import training_map, training_example
from agrobot.line_piper import voice_key
from agrobot.line_session_voice import _receive
from agrobot.line_speed import bind_speed
from agrobot.local_dialogue import LocalTTS
from agrobot.media import MediaSession
from agrobot.speech import GigaAMAdapter, LocalVAD
from agrobot.speed_settings import configure
from agrobot.studio_publication import _publish_state
from agrobot.voice_experiment_models import piper_tts
from voice12_engine import Input, Output, Payload, Recognizer, Session, Voice, _receiver, ms, open_flow, wait_ms
from voice12_measure import Trace
from voice12_models import Models


def record(**data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


def rss():
    return int(Path('/proc/self/status').read_text().split('VmRSS:')[1].split()[0])


def pcm(tts, text):
    return b''.join(encode_frame(x, SLIN16) for x in tts.backend.synthesize(text, Event()))


def passage(tts, text):
    signal = np.frombuffer(pcm(tts, text), '<i2').astype('float64').reshape(-1, FRAME_BYTES//2)
    voiced = np.flatnonzero((signal**2).mean(axis=1) > 32**2)
    frame = signal[voiced[0]:voiced[-1]+1].astype('<i2').tobytes()
    return bytes(12*FRAME_BYTES) + frame + bytes(32*FRAME_BYTES)


def make_case(path, n, speaker, profile, source):
    service = Reports(path)
    service.voices = ('Дмитрий','Ирина')
    mid = service.create_manager(profile, 'agro')['id']
    manager = service.manager(mid)
    manager['profile']['voice'] = speaker
    service.edit_manager(mid, manager['version'], manager['profile'])
    cid = service.create_campaign(mid,'Контроль изоляции','agro')['id']
    c = service.campaign(cid)
    service.publish(cid,service.preview(cid,c['version'],c['manager_version'])['token'],uuid4().hex)
    version = service.campaign(cid)['published_version']
    view = _publish_state(service,cid,version)
    card = training_example('repeat')
    amount = 420 + n*70
    card['offers'][0]['volume'] = card['facts']['offers/P1/volume']['value'] = amount
    plan = training_map(service,cid,version,card)
    assert view['profile']['voice'] == speaker
    service.dual = Dual(path,service.owner)
    revision = configure(service.dual,cid,'engine',mode='active',plan=True)
    row = dict(id='engine-session-'+str(n),sha256=sha256(source).hexdigest())
    context = dict(profile=digest(view['profile']),card=digest(plan['card']))
    probe = Trace(row,channel='engine',load=3,variant='Г',session=uuid4().hex,attempt=uuid4().hex,
                  profile=plan['manager_version'],setup=digest(context))
    return SimpleNamespace(service=service,mid=mid,cid=cid,version=version,view=view,plan=plan,
         row=row,trace=probe,variant='Г',context=context,speed_revision=revision,amount=amount)


class Capture(Payload):
    def __init__(self,sink,case):
        super().__init__(sink,case)
        self.writes = []
        self.empty_at = None
        self.speech_at = []

    async def send_bytes(self, frame):
        await super().send_bytes(frame)
        self.writes.append((monotonic_ns(),bytes(frame)))

    async def empty(self,key):
        result = await super().empty(key)
        self.empty_at = self.sink.empty_receipt(self.flush)
        return result

    async def feed(self,samples):
        t = monotonic_ns()
        for i in range(len(samples)//FRAME_BYTES):
            await asyncio.sleep(max(0,(t+(i+1)*20_000_000-monotonic_ns())/1e9))
            if i==12:
                self.speech_at.append(monotonic_ns()-20_000_000)
            self.frames.put_nowait(samples[i*FRAME_BYTES:(i+1)*FRAME_BYTES])


class Together(Output):
    async def authorize(self,draft):
        verdict = await super().authorize(draft)
        if verdict['status']=='authorized':
            await self.start_gate.wait()
        return verdict


class Trial:
    def __init__(self,case,voice,runner,sink,pool,gate):
        self.case, self.voice = case, voice
        self.wire = wire = Capture(sink,case)
        policy = replace(runner.policy, voice=case.view['profile']['voice'],
                         tts_version=voice.capabilities()['version'],model_timeout_ms=120000)
        self.access = access = Session(case,wire,policy)
        self.flow = flow = open_flow(access,case)
        who = access.identity
        addr = dict(attempt_id=who.attempt_id,session_id=who.session_id,line_id=who.line_id)
        media = MediaSession(who.session_id,wire,SLIN16,supports_flush=True,passthrough=False)
        self.pipe = pipe = AudioPipeline(media,pool,clock_ms=ms,sleep_ms=wait_ms)
        self.speech = speech = Input(pipe,pool,LocalVAD(),GigaAMAdapter(Recognizer(runner.whisper,case.trace)),
                   hangup=access.hangup,clock_ms=ms,threshold_ms=policy.threshold_ms,pause_ms=policy.pause_ms,**addr)
        speech.probe, speech.revisions = case.trace, []
        def current():
            if not pipe.revoked.is_set():
                access.live()
            return flow.view(who,stopped=pipe.revoked.is_set())
        self.dialogue = d = Together(pipe,pool,runner.llm,LocalTTS(Voice(voice.backend,wire)),
                      current=current,clock_ms=ms,timeout_ms=policy.model_timeout_ms,
                      questions=flow.questions,individual=flow.individual,**addr)
        d.wire, d.start_gate = wire, gate
        wire.speed = bind_speed(flow,who,speech,d,case.service.dual,mark=case.trace.mark)
        assert wire.speed.enabled and wire.speed.flags['revision']==case.speed_revision
        self.task = None

    async def start(self):
        await self.wire.reset()
        await self.pipe.start()
        self.task = asyncio.create_task(_receive(self.access,self.pipe,self.speech,self.dialogue,self.flow,ms))

    def check(self):
        if self.task.done():
            self.task.result()

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        await self.pipe.wait_drained()

    def audit(self):
        read = self.flow.individual.dialogue
        wire = self.wire
        marks = wire.sink.receipts()
        audible = wire.sink.audible(wire.first or 0)
        self.raw = b''.join(v for _,v in wire.writes)
        self.kinds = [e['kind'] for e in self.dialogue.trace]
        self.ids = [e['id'] for _,e in marks]
        self.responses = [pair[0] for pair in wire.held]
        self.texts = list(wire.held.values())
        self.times = audible
        self.finals = [r[3] for r in self.speech.final_sources()]
        self.lost = self.pipe.stats().rx.dropped_frames
        events = [e for e in self.case.trace.events if e['event'] in (
            'detector','asr_start','miss','final','map_ready','candidate_discarded','qwen_start','qwen_end','piper_start','piper_end',
            'authorized','first_sent','playback_started','playback_done','revoke','flush','playback_aborted')]
        t = wire.speech_at[0]
        stamp = lambda time: round((time-t)/1e6,2) if time else None
        interruption = self.pipe.interruptions[-1].report() if self.pipe.interruptions else None
        self.data = dict(id=self.case.row['id'],session=self.case.trace.series['session'],
                  voice=self.case.view['profile']['voice'],scale=self.voice.backend.length_scale,
                  renderer=voice_key(self.voice.backend),output_sha256=sha256(self.raw).hexdigest(),
                  card=self.case.context['card'],volume=read.plan['card']['offers'][0]['volume'],
                  answers=self.texts, finals=self.finals, outgoing_frames=len(wire.writes),
                  approved=self.responses, received=marks, commit=self.kinds, lost_frames=self.lost,
                  started=stamp(audible[0]) if audible else None, ended=stamp(audible[-1]) if audible else None,
                  new_voice=stamp(wire.speech_at[-1]) if len(wire.speech_at)>1 else None,
                  empty=stamp(wire.empty_at), resets=wire.sink.epoch-1, stopped=read.stopped,
                  fields=[{'field':f['field'],'status':f.get('status'),'confirmed':bool(f.get('confirmation'))} for f in read.changes],
                  deliveries=[m['kind'] for m in read.deliveries],events=events,
                  traces=interruption and {k:v for k,v in interruption.items() if k!='key'},
                  tail_ms=round(max(0,audible[-1]-wire.speech_at[-1])/1e6,2) if len(wire.speech_at)>1 and audible else None,
                  counts=dict(wire.speed.counts))
        record(**self.data)


async def run(trials,first,second, *, revoke):
    async def until(predicate):
        while not predicate():
            for r in trials:
                r.check()
            await asyncio.sleep(.005)
    try:
        async with asyncio.timeout(165):
            await asyncio.gather(*(r.start() for r in trials))
            await asyncio.gather(*(r.wire.feed(first) for r in trials))
            target, switched, last = trials
            def started(r):
                return r.wire.first and r.wire.sink.audible(r.wire.first)
            if revoke:
                # The actual Qwen worker is active before the first barge-in.
                await until(lambda: any(ev['event']=='qwen_start' for ev in target.case.trace.events))
                await target.wire.feed(second)
                await until(lambda: started(switched) and started(last))
                await asyncio.sleep(.2)
                configure(switched.case.service.dual,switched.case.cid,'engine',mode='off')
                await until(lambda: switched.wire.empty_at)
                assert not switched.task.done()
                await switched.wire.feed(second)
                await until(lambda: target.task.done() and switched.task.done() and
                            'playback_done' in [ev['kind'] for ev in last.dialogue.trace])
            else:
                await until(lambda: all(started(r) for r in trials))
                await target.wire.feed(second)
                await until(lambda: target.task.done() and all('playback_done' in [ev['kind']
                    for ev in r.dialogue.trace] for r in trials[1:]))
            for r in trials:
                r.check()
    finally:
        for r in trials:
            r.audit()
        await asyncio.gather(*(r.close() for r in trials))


async def series(options,root,sinks,models,voices,first,second):
    pool = InferencePool(max_workers=3,max_pending=6)
    gate = asyncio.Barrier(2 if options.revoke else 3)
    cases = [make_case(root/f'line-{n}.sqlite',n,voice,profile,first) for n,(voice,profile)
             in enumerate((('Дмитрий','Илья'),('Ирина','Вера'),('Дмитрий','Павел')))]
    trials = [Trial(c,v,models,s,pool,gate) for c,v,s in zip(cases,voices,sinks,strict=True)]
    if options.revoke:
        trials[0].dialogue.start_gate = asyncio.Barrier(1)
    peak = 0
    async def monitor():
        nonlocal peak
        while True:
            peak = max(peak,speed_draft._BYTES)
            await asyncio.sleep(.015)
    sampling = asyncio.create_task(monitor())
    try:
        await run(trials,first,second,revoke=options.revoke)
    finally:
        sampling.cancel()
        await asyncio.gather(sampling,return_exceptions=True)
        await pool.close()
    await asyncio.sleep(.1)
    import gc
    gc.collect()
    available = speed_draft._PIPER.acquire(blocking=False)
    if available:
        speed_draft._PIPER.release()
    record(process_rss_kib=rss(),peak_process_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
           cache_peak_bytes=peak,cache_after_bytes=speed_draft._BYTES,private_slot_free=available)
    assert available and speed_draft._BYTES==0 and 0<peak<=speed_draft._MAX
    return trials


def check(trials):
    assert len({r.data['renderer'] for r in trials})==len({r.data['card'] for r in trials})==3
    assert len({r.responses[0] for r in trials})==3 and len({r.texts[0] for r in trials})==1
    assert max(r.times[0] for r in trials)<min(r.times[-1] for r in trials)
    refs = [np.frombuffer(pcm(r.voice,r.texts[0]),'<i2').astype(float) for r in trials]
    for i,r in enumerate(trials):
        sample = np.frombuffer(r.raw,'<i2').astype(float)
        def error(ref):
            n = min(len(ref),len(sample))
            return float(np.linalg.norm(sample[:n]-ref[:n])/np.linalg.norm(ref[:n]))
        scores = [round(error(ref),5) for ref in refs]
        record(id=r.data['id'],normalized_error_by_voice=scores)
        assert scores[i]<.03 and min(v for j,v in enumerate(scores) if j!=i)>.15
        assert r.data['volume']==r.case.amount and not r.lost
        assert len(r.responses)==1 and set(r.ids)==set(r.responses)
        assert r.kinds.count('playback_started')==1
        assert r.data['deliveries'][0]=='playback_started'
        assert 'safety_stop' not in r.data['counts']
        assert r.data['resets']==int(not i)
        assert r.wire.speed._closed
        if not i:
            assert len(r.finals)==2 and r.data['stopped']=='do_not_call'
            assert 'playback_done' not in r.kinds and r.data['deliveries'][-1]=='playback_aborted'
            assert r.data['empty'] and r.data['tail_ms']<500
            assert not r.data['traces']['missing']
            assert r.data['fields'] and not any(f['confirmed'] for f in r.data['fields'])
        else:
            assert len(r.finals)==1 and not r.data['stopped']
            assert r.kinds.count('playback_done')==1 and r.data['deliveries'][-1]=='playback_done'
            assert len(sample)==len(refs[i]) and not r.data['traces']
    record(result='passed',simultaneous=3,identical_text=True)


def check_revoke(trials):
    before, during, normal = trials
    for target in (before,during):
        assert len(target.finals)==2 and target.data['stopped']=='do_not_call'
        assert 'playback_done' not in target.kinds and target.lost==0
        assert target.data['fields'] and not any(f['confirmed'] for f in target.data['fields'])
        assert target.wire.speed._closed
    assert not before.times and not before.wire.writes and not before.ids
    assert before.kinds.count('generate')==1 and 'interrupted' in before.kinds
    assert during.kinds.count('playback_started')==1 and during.data['empty']
    assert during.data['deliveries']==['playback_started','playback_aborted']
    assert during.data['resets']==1 and not during.wire.speed.flags['enabled']
    assert normal.kinds.count('playback_done')==1 and not normal.data['stopped']
    assert normal.data['resets']==0 and normal.lost==0
    record(result='passed',cancelled_before=1,policy_off_midstream=1,control_complete=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('second_voice',type=Path)
    parser.add_argument('--revoke',action='store_true')
    args = parser.parse_args()
    if __debug__ is False or os.environ.get('CUDA_VISIBLE_DEVICES')!='':
        raise ValueError('CPU-only, assertions required')
    base = os.environ['DUAL_VOICE']
    options = SimpleNamespace(gpu_layers=0,load=3,channel='engine',revoke=args.revoke)
    with TemporaryDirectory() as tmp,ExitStack() as stack:
        sinks = [stack.enter_context(_receiver()) for _ in range(3)]
        models = Models(options)
        stack.callback(models.llm.backend._llama.close)
        voices = [models.piper,piper_tts(args.second_voice),piper_tts(base,length_scale=1.27)]
        first = passage(voices[0],'Пшеница стоит пятнадцать тысяч рублей за тонну.')
        second = passage(voices[0],'Пожалуйста, больше нам не звоните.')
        record(before_kib=rss(),first_sha256=sha256(first).hexdigest(),second_sha256=sha256(second).hexdigest())
        trials = asyncio.run(series(options,Path(tmp),sinks,models,voices,first,second))
        (check_revoke if options.revoke else check)(trials)


if __name__=='__main__':
    main()
