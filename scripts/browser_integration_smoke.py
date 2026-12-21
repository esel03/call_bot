"""Exercise the deployed real providers over the campaign v3 websocket.

Uses synthetic utterances only. Segment ACKs emulate a browser's playback
completion; this measures transport/provider integration, not acoustic SLA.
Run inside the integrated container; credentials are read from its environment.
"""
import argparse
import asyncio
import base64
import io
import json
import os
import time
import wave

import httpx
import numpy as np
import soxr
import websockets
from app.bootstrap import build_services
from app.config import Settings
from app.contracts import SpeechRequest

BASE = os.environ.get('CALL_BOT_SMOKE_URL', 'http://127.0.0.1:8002')
WS_BASE = BASE.replace('http://', 'ws://', 1).replace('https://', 'wss://', 1)


def authorization():
    user = os.environ.get('CALL_BOT_ADMIN_USER', 'admin')
    password = os.environ['CALL_BOT_ADMIN_PASSWORD']
    return 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()


async def turn(socket):
    transcript, answer, pcm_bytes = '', '', 0
    async with asyncio.timeout(90):
        while True:
            raw = await socket.recv()
            if isinstance(raw, bytes):
                pcm_bytes += len(raw) - 4
                continue
            event = json.loads(raw)
            if event['type'] == 'error':
                raise RuntimeError(event.get('message'))
            if event['type'] == 'transcript':
                transcript = event['text']
            if event['type'] == 'answer':
                answer = event['text']
            if event['type'] == 'segment_end':
                await socket.send(json.dumps(dict(type='segment_played', turn_id=event['turn_id'], index=event['index'])))
            if event['type'] == 'turn_done':
                await socket.send(json.dumps(dict(type='playback_done', turn_id=event['turn_id'])))
                return {'transcript': transcript, 'answer': answer, 'pcm_bytes': pcm_bytes}


async def wait_result(client, cid, aid):
    async with asyncio.timeout(90):
        while True:
            data = (await client.get(f'{BASE}/api/campaigns/{cid}/test-results/{aid}')).json()
            if data.get('result'):
                return data
            await asyncio.sleep(.5)


async def voice_pcm(text):
    async with httpx.AsyncClient() as client:
        async with build_services(client, Settings()) as services:
            out = await services.tts.synthesize(SpeechRequest(text=text))
    with wave.open(io.BytesIO(out.data)) as stream:
        pcm = np.frombuffer(stream.readframes(stream.getnframes()), dtype='<i2')
        values = soxr.resample(pcm, stream.getframerate(), 16000)
        return values.astype('<i2').tobytes()


async def campaign_run(profile):
    headers = {'Authorization': authorization()}
    async with httpx.AsyncClient(headers=headers, timeout=15) as client:
        tree = (await client.get(f'{BASE}/api/tree')).json()
        cid = next(c['id'] for manager in tree['managers'] for c in manager['campaigns'] if c['name']=='Агро-закупки')
        url = f'{WS_BASE}/ws/campaign/{cid}'
        if profile == 'dnc':
            pcm = await voice_pcm('Не звоните мне больше, пожалуйста.')
        async with websockets.connect(url, additional_headers=headers, origin=BASE, max_size=2000000) as socket:
            opened = json.loads(await socket.recv())
            assert opened['type'] == 'test_started'
            aid = opened['attempt_id']
            assert json.loads(await socket.recv())['type'] == 'ready'
            greeting = await turn(socket)
            assert greeting['pcm_bytes'] > 0
            replies = []
            if profile == 'dnc':
                receiving = asyncio.create_task(turn(socket))
                # 20 ms frames, with actual elapsed transport pacing and VAD tail.
                for offset in range(0, len(pcm), 640):
                    await socket.send(pcm[offset:offset+640].ljust(640, b'\0'))
                    await asyncio.sleep(.020)
                for _ in range(40):
                    if receiving.done():
                        break
                    await socket.send(b'\0' * 640)
                    await asyncio.sleep(.020)
                replies.append(await receiving)
                assert replies[0]['transcript'], 'ASR returned empty transcription'
            else:
                utterances = ['есть','пшеница','40 тонн','да','15000 рублей за тонну','да','включён','да','третий класс','самовывоз','да',
                              'ячмень','12 тонн','да','12500 рублей за тонну','да','без НДС','да','второй класс','доставка','нет',
                              'Исправьте цену первой позиции на 16000 рублей за тонну','да','готово']
                for text in utterances:
                    await socket.send(json.dumps({'type':'question','text':text}, ensure_ascii=False))
                    reply = await turn(socket)
                    replies.append(reply)
                    print(json.dumps({'input':text,'answer':reply['answer'],'pcm_bytes':reply['pcm_bytes']},ensure_ascii=False), flush=True)
        data = await wait_result(client, cid, aid)
        axes = data['result']['axes']
        fields = data['result']['card'].get('fields',{})
        if profile == 'dnc':
            assert axes['refusal_status'] == 'refused_do_not_call', axes
        else:
            assert len(fields.get('offers') or []) == 2, fields
            assert axes['stage'] == 'Б5', axes
            assert [row['price'] for row in fields['offers']] == [16000,12500], fields
        report = {'profile':profile,'attempt_id':aid,'axes':axes, 'pcm_received':sum(r['pcm_bytes'] for r in replies),
                  'job_state':data['job']['state'],'last_error':data['job'].get('last_error'),
                  'provider_valid':data['materials'].get('proposal') is not None, 'rows':len(fields.get('offers') or []),
                  'transcribed':bool(replies[0]['transcript']) if replies else False,
                  'simulated_segment_ack':True}
        print(json.dumps(report,ensure_ascii=False),flush=True)


async def standalone_run():
    async with websockets.connect(WS_BASE + '/ws', max_size=16000000) as socket:
        assert json.loads(await socket.recv())['type']=='ready'
        await socket.send('Здравствуйте! Как нам лучше начать разговор?')
        answer, sources, audio = '', [], 0
        async with asyncio.timeout(90):
            while True:
                raw=await socket.recv()
                if isinstance(raw,bytes): audio+=len(raw); continue
                event=json.loads(raw)
                if event['type']=='error': raise RuntimeError(event.get('message'))
                if event['type']=='answer': answer=event['text']; sources=event['sources']
                if event['type']=='turn_done': break
        print(json.dumps({'profile':'standalone_voice','answer_chars':len(answer),'sources':len(sources),'wav_bytes':audio},ensure_ascii=False))
        assert answer and not sources and audio, 'Standalone conversation or TTS missing'


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('dnc','agro','voice','wiki'),default='dnc')
    options=parser.parse_args()
    asyncio.run(standalone_run() if options.profile in ('voice','wiki') else campaign_run(options.profile))
