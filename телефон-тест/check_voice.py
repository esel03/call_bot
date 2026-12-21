"""Real spoken round trip. Invoked by check_browser.py with TEST_VOICE=1.

Only the operator's HTTP client has a Studio session. The telephone connects
anonymously. The test keeps audio in memory and prints no raw transcript.
"""
import audioop
import base64
import io
import json
import re
import time
import wave
from uuid import uuid4

from websockets.sync.client import connect

QUESTION = 'Я сейчас в Самаре, какой город я назвал?'
CITY = re.compile(r'\bсамар(?:а|е|у|ы)\b', re.I)


def require(ok, label):
    if not ok:
        raise RuntimeError(label)


def narrow(wav):
    with wave.open(io.BytesIO(wav), 'rb') as src:
        require(src.getnchannels() == 1 and src.getsampwidth() == 2, 'Expected Piper mono PCM16')
        data = src.readframes(src.getnframes())
        return audioop.ratecv(data, 2, 1, src.getframerate(), 8000, None, 1, 1)[0]


def wav_base64(pcm):
    sink = io.BytesIO()
    with wave.open(sink, 'wb') as out:
        out.setparams((1, 2, 8000, 0, 'NONE', ''))
        out.writeframes(pcm)
    return base64.b64encode(sink.getvalue()).decode('ascii')


def event(ws, state):
    message = ws.recv(timeout=30)
    require(isinstance(message, str), f'Expected {state} before media')
    info = json.loads(message)
    require(info['state'] == state, f'Phone did not reach {state}')
    return info


def listen(ws, label):
    """Capture one telephone utterance, tolerating silence before the first voiced frame."""
    pcm = bytearray()
    last_voice = None
    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        try:
            frame = ws.recv(timeout=1.2)
        except TimeoutError:
            if last_voice is not None:
                break
            continue
        require(isinstance(frame, bytes) and len(frame) == 320, f'Invalid media while awaiting {label}')
        if audioop.rms(frame, 2) > 40:
            last_voice = len(pcm)
        if last_voice is not None:
            pcm.extend(frame)
            require(len(pcm) <= 30 * 16000, f'{label} too long')
            if len(pcm) - last_voice >= 16000:
                break
    require(len(pcm) > 4000 and last_voice is not None, f'Missing {label}')
    return bytes(pcm)


def speak(ws, pcm):
    # The actual handset sends 20 ms frames followed by silence, needed for end-of-turn VAD.
    next_at = time.monotonic()
    for pos in range(0, len(pcm) + 16000, 320):
        ws.send(pcm[pos:pos + 320].ljust(320, b'\0'))
        next_at = max(next_at + .020, time.monotonic())
        time.sleep(max(0, next_at - time.monotonic()))


def run_voice(request, origin, campaign, csrf, number, contact_id):
    require(number == '+12025550103', 'Test phone required')
    prefix = f'/api/campaigns/{campaign}'
    phone = prefix + '/browser-phone'

    def api(path, body=None):
        response = request.fetch(origin + path, method='GET' if body is None else 'POST',
                                 headers={'Origin': origin, 'X-CSRF-Token': csrf},
                                 data=body, max_redirects=0, timeout=60000)
        require(response.ok, f'Voice check HTTP {response.status} at {path.rsplit("/", 1)[-1]}')
        return response

    def recognize(pcm):
        result = api(prefix + '/transcribe', {'wav': wav_base64(pcm)}).json()
        require(result['model'] == 'whisper-large-v3', 'Unexpected recognition engine')
        return result['raw_text']

    current = api(prefix).json()
    speech = api(f"/api/managers/{current['manager_id']}/voice",
                 {'version': current['manager_version'], 'text': QUESTION})
    require(speech.headers.get('x-voice-sha256'), 'Missing voice model fingerprint')
    question = narrow(speech.body())
    require(CITY.search(recognize(question)), 'Whisper did not recover the city from Piper')
    with connect(origin.replace('http:', 'ws:', 1) + '/phone-test/ws', origin=origin,
                 proxy=None, compression=None, max_queue=1024, close_timeout=2) as ws:
        ws.send(json.dumps(dict(op='register', number=number)))
        event(ws, 'ready')
        before = api(phone).json()
        require(any(c['contact_id'] == contact_id and c['phone'] == number and c['status'] == 'ready'
                    for c in before['contacts']), 'Voice line not ready')
        api(phone, dict(command_id=str(uuid4()), confirm=True, contact_ids=[contact_id],
                        config_version=before['config_version'], manager_version=before['manager_version']))
        call_id = event(ws, 'ringing')['call_id']
        ws.send(json.dumps(dict(op='answer', call_id=call_id)))
        require(event(ws, 'connected')['call_id'] == call_id, 'Unexpected call')
        listen(ws, 'greeting')
        speak(ws, question)
        reply = listen(ws, 'reply')
        ws.send(json.dumps(dict(op='hangup', call_id=call_id)))
        deadline = time.monotonic() + 12
        while True:
            result = next(c for c in api(phone).json()['calls'] if c['call_id'] == call_id)
            if result['status'] == 'completed':
                break
            require(time.monotonic() < deadline, 'Call did not complete')
            time.sleep(.15)

    require(result['turns'] == 1 and result['last_origin'] == 'qwen', 'Expected one real Qwen turn')
    heard = recognize(reply)
    require(CITY.search(heard) and not re.search(
        r'\b(?:не (?:в )?самар|не знаю|не расслышал|не понял|повторите|москв|казан)', heard, re.I),
        'Expected Samara in spoken answer')
    return dict(ok=True, origin=result['last_origin'], turns=result['turns'], asr='whisper-large-v3',
                expected_city_heard=True, reply_pcm_ms=len(reply) // 16)
