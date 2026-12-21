"""CPU-only Qwen, Whisper large-v3 and Piper on a private SQLite campaign.

No GPU allocation, PBX, remote model requests or live datasets. The receipt here
checks the PCM at the application boundary. browser_dual_playback.py exercises
the actual browser player separately; neither test attests to a real PBX bridge.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4
import json
import os

from faster_whisper import WhisperModel

from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.dual_final import verify
from agrobot.dual_line import LineQuestions
from agrobot.dual_plan import training_map
from agrobot.local_dialogue import LocalLLM
from agrobot.qwen import load_qwen
from cloud.studio.phone_api import narrow
from cloud.studio.phone_dialogue import PhoneDialogue
from cloud.studio.phone_stream import samples
from test_dual_dialogue import DIALOGUE, identity


def exercise(studio, q, mid, cid):
    phone = PhoneDialogue(studio, q, cid, 1, manager_version=1, dual_example='repeat')
    line = LineQuestions(identity(cid), training_map(q, cid, 1, 'repeat'), q.dual)
    for n, text in enumerate(DIALOGUE):
        utterance = narrow(studio.voice(q, mid, text=text, version=1))
        start = monotonic()
        wav, done = phone.respond(utterance)
        elapsed = monotonic()-start
        pcm = samples(narrow(wav))
        recognized = phone.individual.turns[-1]['text']
        print(n, round(elapsed, 3), recognized, phone._said, len(pcm), done, flush=True)
        assert any(pcm)
        line.final(dict(line.address, kind='final', turn_id=str(n), revision=0, text=recognized))
        if done:
            assert n == len(DIALOGUE)-1 and line.row is None
            break
        assert line.row and line.row['text'] == phone._said
        phone.bind_audio(pcm)
        proof = phone._playback
        assert proof is not None
        response = uuid4().hex
        assert line.frame(dict(line.row, response_id=response))
        for at in range(0, len(pcm), 320):
            for marker in proof.observe(pcm[at:at+320].ljust(320, b'\0')):
                assert proof.ack(marker)
                kind = 'playback_started' if marker['kind'] == 'start' else 'playback_done'
                assert line.dialogue.playback(kind, line.row['question_id'], response)
        assert proof.acks == 2
    phone.close()
    deadline = monotonic()+5
    while phone.dual_pending and monotonic() < deadline:
        sleep(.01)
    report = phone.dual_report
    actual = line.dialogue.close()
    assert verify(actual)[-1]['decision'] == 'verified'
    for channel in (report, actual):
        print(json.dumps({k: channel[k] for k in ('card', 'stopped', 'review')}, ensure_ascii=False))
        a, b = channel['card']['offers']
        assert channel['stopped'] == 'busy'
        assert (a['product'], a['volume'], a['price'], a['vat']) == ('пшеница', 500, 15200, 'без НДС')
        assert b['product'] == 'ячмень' and not b.get('price') and not b.get('volume')
    assert report['automatic_callback'] is False
    with q.db() as db:
        for table in ('attempt_jobs', 'attempt_cards', 'attempts', 'dual_audit'):
            assert not db.execute('SELECT 1 FROM ' + table).fetchone()


def main():
    qwen = load_qwen(Path(os.environ['DUAL_QWEN']), gpu_layers=0)
    qwen._llama._ctx.set_n_threads(3, 3)
    studio = LocalStudio(voices={'Дмитрий': Path(os.environ['DUAL_VOICE'])})
    studio._llm = LocalLLM(qwen)
    whisper = WhisperModel(os.environ['DUAL_ASR'], device='cpu', compute_type='int8',
                           cpu_threads=3, local_files_only=True)
    studio._recognition.put((0, whisper))
    studio._workers = 1
    print('models ready', studio.capabilities(), flush=True)
    with TemporaryDirectory() as home:
        q = Reports(Path(home)/'sandbox.db')
        q.voices = ('Дмитрий',)
        mid = q.create_manager('Илья', 'agro')['id']
        cid = q.create_campaign(mid, 'Учебная', 'agro')['id']
        q.publish(cid, q.preview(cid, 1, 1)['token'], uuid4().hex)
        q.dual = Dual(q.path, q.owner)
        exercise(studio, q, mid, cid)


if __name__ == '__main__':
    main()
