"""Read an approved synthetic SIP recording and replay captured utterances into configured Qwen ASR."""

import argparse
import asyncio
from contextlib import closing
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import sys
import wave

import httpx

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

from agrobot.evidence import get_audio
from agrobot.field_values import canonical
from app.bootstrap import build_detector_factory, build_services
from app.config import Settings
from app.contracts import PCMInputChunk,UtteranceAudio,UtteranceEnded,UtteranceStarted
from app.conversation import ASR_BATCH_BYTES
from app.turn_detector import FRAME_BYTES


def load_fixture(path,attempt_id):
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute('''SELECT r.owner_id,r.campaign_id,r.run_id,p.phone_e164,a.ended_at,a.status
             FROM attempts a JOIN attempt_runs r ON r.id=a.run JOIN campaign_contacts c USING(contact_id)
             JOIN recipients p USING(recipient_id) WHERE a.attempt_id=?''',(attempt_id,)).fetchone()
        if not row or row['phone_e164']!='+12025550180' or not row['ended_at'] or row['status']!='answered':
            raise ValueError('Only the authorized completed synthetic +180 SIP fixture may be replayed')
        actor={key:row[key] for key in ('owner_id','campaign_id','run_id')}
        raw,_=get_audio(db,actor,attempt_id,'in')
    with wave.open(io.BytesIO(raw)) as source:
        assert (source.getframerate(),source.getnchannels(),source.getsampwidth())==(16000,1,2)
        pcm=source.readframes(source.getnframes())
    return pcm,sha256(raw).hexdigest()


def extract(pcm,settings):
    detector=build_detector_factory(settings)()
    audio=None;utterances=[];start=None
    for offset in range(0,len(pcm),FRAME_BYTES):
        for event in detector.feed(PCMInputChunk(pcm[offset:offset+FRAME_BYTES])):
            if isinstance(event,UtteranceStarted):
                audio=bytearray(event.audio.data)
                start=(offset+FRAME_BYTES-len(audio))//32
            elif isinstance(event,UtteranceAudio) and audio is not None:
                audio.extend(event.audio.data)
            elif isinstance(event,UtteranceEnded) and audio is not None:
                utterances.append((start,(offset+FRAME_BYTES)//32,bytes(audio)))
                audio=None;start=None
    return utterances


async def replay(args):
    settings=Settings()
    pcm,wav_hash=load_fixture(args.db,args.attempt)
    segments=extract(pcm,settings)
    report=dict(attempt_id=args.attempt,original_wav_sha256=wav_hash,complete_utterances=len(segments),
                checks=[],passed=False,live_originated_calls=0)
    try:
        assert len(segments)==4, 'Updated VAD must detect all four actual synthetic phrases'
        async with httpx.AsyncClient() as client, build_services(client, settings) as services:
            stt=services.stt
            for idx,expected in ((2,'фрезерный станок'),(3,'на этом все')):
                start,end,audio=segments[idx]
                stream=await stt.open_stream()
                try:
                    for offset in range(0,len(audio),ASR_BATCH_BYTES):
                        await stream.feed(PCMInputChunk(audio[offset:offset+ASR_BATCH_BYTES]))
                    transcript=await stream.finish()
                finally:
                    await stream.close()
                normalized=canonical(transcript.text).strip(' .!?')
                check=dict(utterance=idx+1,source_buffer_start_ms=start,detector_end_ms=end,
                           input_pcm_ms=len(audio)//32,input_pcm_sha256=sha256(audio).hexdigest(),
                           expected=expected,asr=transcript.text,exact=normalized==expected)
                report['checks'].append(check)
        report['passed']=all(check['exact'] for check in report['checks'])
    finally:
        args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False),flush=True)
    assert report['passed'],'Exact actual-capture ASR still requires correction'


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,default=Path('/state/live.sqlite'))
    parser.add_argument('--attempt',default='32f06903a3db4e758c584c9e15d230d6')
    parser.add_argument('--output',type=Path,default=Path('/tmp/callbot-sip-vad-asr-replay.json'))
    asyncio.run(replay(parser.parse_args()))
