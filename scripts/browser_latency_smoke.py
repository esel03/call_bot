#!/usr/bin/env python3
"""Paced synthetic audio through the deployed Wiki /ws/v3 voice runtime.

Measures the transport proxy from the last transmitted, trimmed 16 kHz speech
frame to the first newly generated 24 kHz PCM payload received by the client.
The client emulates playback acknowledgements. This is not a measurement of
human microphone/speaker acoustics or the campaign/ARI voice-to-audible SLA.
The Wiki path uses selected Silero, STT, LLM and TTS providers, no DeepSeek.
"""
import argparse
import asyncio
from io import BytesIO
import json
from math import ceil
from pathlib import Path
import struct
import sys
from time import perf_counter
from datetime import datetime, UTC
import wave

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

import httpx
import numpy as np
import soxr
import websockets
from app.bootstrap import build_services
from app.config import Settings
from app.contracts import SpeechRequest

FRAME_BYTES=640
FRAME_SECONDS=0.02
PHRASES=('Здравствуйте, рад познакомиться!',
         'Спасибо за помощь!',
         'Приятно с вами познакомиться!')


class ProbeFailure(RuntimeError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code


def _trim(data):
    samples=np.frombuffer(data,dtype='<i2').astype(np.float32)/32768
    if not len(samples):
        raise ProbeFailure('empty_fixture')
    frames=np.pad(samples,(0,(-len(samples))%320)).reshape((-1,320))
    energy=np.sqrt(np.mean(frames**2,axis=1))
    threshold=max(.003,float(energy.max())*.04)
    active=np.nonzero(energy>=threshold)[0]
    if not len(active):
        raise ProbeFailure('silent_fixture')
    # Keep one frame before the speech begins; end at the last frame above the
    # energy threshold. All following zero frames are paced separately.
    start=max(0,int(active[0])-1)
    stop=int(active[-1])+1
    trimmed=np.rint(np.clip(frames[start:stop].flatten(),-1,.999969)*32768).astype('<i2').tobytes()
    return trimmed


async def _fixture_audio(settings):
    samples=[]
    async with httpx.AsyncClient() as client:
        async with build_services(client,settings) as services:
            for i,text in enumerate(PHRASES,1):
                rendered=await services.tts.synthesize(SpeechRequest(text=text))
                with wave.open(BytesIO(rendered.data),'rb') as wav:
                    if (wav.getnchannels()!=1 or wav.getsampwidth()!=2 or wav.getframerate()!=24000):
                        raise ProbeFailure('fixture_audio_format')
                    signal=np.frombuffer(wav.readframes(wav.getnframes()),dtype='<i2')
                asr=soxr.resample(signal,24000,16000).astype('<i2').tobytes()
                pcm=_trim(asr)
                samples.append({'fixture':i,'audio':pcm,'duration_ms':round(len(pcm)/32000*1000)})
    return samples


def ms(value):
    return round(value*1000,2)


async def measure(url,audio,settings,timeout):
    result={'status':'running'}
    times={}
    active=None
    speech_end_sent=asyncio.Event()
    endpoint=asyncio.Event()
    silence=bytes(FRAME_BYTES)
    async with websockets.connect(url,max_size=2_000_000,open_timeout=5,close_timeout=2) as ws:
        ready=await asyncio.wait_for(ws.recv(),5)
        if not isinstance(ready,str) or json.loads(ready).get('type')!='ready':
            raise ProbeFailure('websocket_not_ready')

        async def send_audio():
            start=perf_counter()
            seq=0
            for i in range(0,len(audio),FRAME_BYTES):
                seq+=1
                await asyncio.sleep(max(0,start+seq*FRAME_SECONDS-perf_counter()))
                await ws.send(audio[i:i+FRAME_BYTES])
            times['end_input']=perf_counter()
            speech_end_sent.set()
            max_silence=ceil((settings.vad_end_silence_ms/1000+3)/FRAME_SECONDS)
            for _ in range(max_silence):
                if endpoint.is_set():
                    return
                seq+=1
                await asyncio.sleep(max(0,start+seq*FRAME_SECONDS-perf_counter()))
                await ws.send(silence)
            if not endpoint.is_set():
                raise ProbeFailure('vad_endpoint_timeout')

        sender=asyncio.create_task(send_audio())
        try:
            async with asyncio.timeout(timeout):
                while True:
                    # Monitor sender failure promptly while receiving events.
                    reader=asyncio.create_task(ws.recv())
                    try:
                        if not sender.done():
                            done,_=await asyncio.wait((reader,sender),return_when=asyncio.FIRST_COMPLETED)
                            if sender in done:
                                sender.result()
                        else:
                            sender.result()
                        message=await reader
                    finally:
                        if not reader.done():
                            reader.cancel()
                            await asyncio.gather(reader,return_exceptions=True)
                    instant=perf_counter()
                    if isinstance(message,bytes):
                        if len(message)<=4 or (len(message)-4)%2:
                            raise ProbeFailure('invalid_pcm_wire')
                        turn=struct.unpack('!I',message[:4])[0]
                        if turn==active and 'first_pcm' not in times:
                            if not speech_end_sent.is_set():
                                raise ProbeFailure('output_before_fixture_end')
                            times['first_pcm']=instant
                        continue
                    event=json.loads(message)
                    kind=event.get('type')
                    turn=event.get('turn_id')
                    if kind=='turn_started' and event.get('mode')=='voice':
                        if active is not None:
                            raise ProbeFailure('unexpected_second_turn')
                        active=turn
                        times['turn_start']=instant
                    if turn != active:
                        continue
                    if kind=='speech_ended':
                        times['endpoint']=instant
                        endpoint.set()
                    elif kind=='transcript':
                        times['asr_final']=instant
                        if not event.get('text'):
                            raise ProbeFailure('empty_transcript')
                    elif kind=='status':
                        stage=event.get('state')
                        if stage=='searching':
                            await ws.send(json.dumps({'type':'stop','turn_id':active}))
                            raise ProbeFailure('external_knowledge_search')
                        if stage=='planning':
                            times.setdefault('llm_start',instant)
                        elif stage=='synthesizing':
                            times.setdefault('tts_start',instant)
                    elif kind in ('answer','answer_partial'):
                        times.setdefault('llm_answer',instant)
                    elif kind=='audio_start':
                        times.setdefault('tts_start',instant)
                    elif kind=='segment_end':
                        index=event.get('index')
                        if type(index) is not int:
                            raise ProbeFailure('invalid_segment_ack')
                        await ws.send(json.dumps({'type':'segment_played','turn_id':active,'index':index}))
                    elif kind=='turn_cancelled':
                        raise ProbeFailure('unexpected_cancel')
                    elif kind=='error':
                        # Runtime/provider failures must stop the series rather than
                        # be averaged away. The remote error message is not printed.
                        raise ProbeFailure('runtime_provider_error')
                    elif kind=='turn_done':
                        await ws.send(json.dumps({'type':'playback_done','turn_id':active}))
                        break
        except TimeoutError:
            raise ProbeFailure('turn_timeout') from None
        finally:
            if not sender.done():
                sender.cancel()
            await asyncio.gather(sender,return_exceptions=True)
    required=('end_input','endpoint','asr_final','llm_start','llm_answer','tts_start','first_pcm')
    if not all(name in times for name in required) or times['first_pcm']<times['end_input']:
        raise ProbeFailure('missing_pipeline_milestone')
    if times['endpoint'] < times['end_input']:
        raise ProbeFailure('endpoint_before_fixture_end')
    result.update(status='ok',voice_to_first_pcm_ms=ms(times['first_pcm']-times['end_input']),
                  vad_endpoint_ms=ms(times['endpoint']-times['end_input']),
                  asr_after_endpoint_ms=ms(times['asr_final']-times['endpoint']),
                  llm_first_answer_ms=ms(times['llm_answer']-times['llm_start']),
                  tts_first_pcm_ms=ms(times['first_pcm']-times['tts_start']))
    return result


def _summary(report,target):
    observations=[m['voice_to_first_pcm_ms'] for m in report['measurements'] if m['status']=='ok']
    values=sorted(observations)
    report['completed']=len(values)
    report['p90_first_pcm_ms']=values[ceil(.9*len(values))-1] if values else None
    n=len(values)
    report['median_first_pcm_ms']=round(values[n//2] if n%2 else (values[n//2-1]+values[n//2])/2,2) if n else None
    report['min_first_pcm_ms']=values[0] if values else None
    report['max_first_pcm_ms']=values[-1] if values else None
    report['pcm_proxy_at_most_2s']=sum(value<=2000 for value in values)
    report['series_complete']=n==target
    report['p90_proxy_target_met']=n==target and report['p90_first_pcm_ms']<=2000


def _write(report,output):
    if output:
        output.parent.mkdir(parents=True,exist_ok=True)
        temporary=output.with_suffix(output.suffix+'.tmp')
        temporary.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        temporary.replace(output)


async def benchmark(args):
    settings=Settings()
    report={'observed_at_utc':datetime.now(UTC).isoformat(),'requested':args.samples,
            'mode':'deployed /ws/v3 original Wiki voice runtime, fresh connection per observation',
            'measurement':'last paced energy-trimmed synthetic input frame to first new PCM received; playback ack emulated',
            'limitations':['no human/acoustic output measurement','standalone Wiki dialogue, not campaign or SIP','repeated synthetic recordings','no business external API or DeepSeek'],
            'frame_ms':20,'input_rate_hz':16000,'output_rate_hz':24000,'vad':'silero',
            'vad_end_silence_ms':settings.vad_end_silence_ms,'vad_min_speech_ms':settings.vad_min_speech_ms,
            'stt_model':settings.active_stt_model,'stt_provider':settings.stt_provider,
            'llm_model':settings.llm_model,'tts_provider':settings.tts_provider,
            'fixtures':[],'measurements':[],'stop_reason':None}
    try:
        fixtures=await _fixture_audio(settings)
        report['fixtures']=[{key:value for key,value in item.items() if key!='audio'} for item in fixtures]
        for trial in range(1,args.samples+1):
            fixture=fixtures[(trial-1)%len(fixtures)]
            row=await measure(args.ws_url,fixture['audio'],settings,args.timeout)
            row.update(trial=trial,fixture=fixture['fixture'])
            report['measurements'].append(row)
            _summary(report,args.samples)
            _write(report,args.output)
            print(json.dumps({'trial':trial,'first_pcm_ms':row['voice_to_first_pcm_ms']}),flush=True)
    except Exception as error:
        code=error.code if isinstance(error,ProbeFailure) else type(error).__name__
        report['stop_reason']=code
        report['measurements'].append({'status':'failed','code':code})
    _summary(report,args.samples)
    _write(report,args.output)
    print(json.dumps({key:value for key,value in report.items() if key!='measurements'},ensure_ascii=False),flush=True)
    return 0 if report['series_complete'] else 1


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ws-url',default='ws://127.0.0.1:8002/ws/v3')
    parser.add_argument('--samples',type=int,default=30)
    parser.add_argument('--timeout',type=float,default=40)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if not 1<=args.samples<=30 or args.timeout<=0:
        parser.error('samples must be in [1,30] and timeout positive')
    raise SystemExit(asyncio.run(benchmark(args)))


if __name__=='__main__':
    main()
