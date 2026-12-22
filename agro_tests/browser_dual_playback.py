"""Exercise the actual foreground AudioWorklet with real Piper PCM on loopback."""
import base64
from pathlib import Path
import os
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright
from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.dual_plan import training_map
from agrobot.dual_playback import PlaybackProof
from browser_dual_profile import serve
from cloud.studio.phone_api import narrow
from cloud.studio.phone_stream import samples
from test_dual_dialogue import dialogue


def main():
    with TemporaryDirectory() as home:
        service = Reports(Path(home)/'proof.sqlite')
        studio = LocalStudio(voices={'Дмитрий': Path(os.environ['DUAL_VOICE'])})
        service.voices = ('Дмитрий',)
        mid = service.create_manager('Илья', 'agro')['id']
        cid = service.create_campaign(mid, 'Учебная', 'agro')['id']
        service.publish(cid, service.preview(cid, 1, 1)['token'], uuid4().hex)
        mapping = training_map(service, cid, 1, 'vat')
        d = dialogue(mapping, cid)
        question = d.final('Здравствуйте')
        pcm = samples(narrow(studio.voice(service, mid, campaign_id=cid, text=question['text'],
                                         config_version=1, manager_version=1, version=1)))
        frames = [pcm[n:n+320].ljust(320, b'\0') for n in range(0, len(pcm), 320)]
        data = [base64.b64encode(frame).decode('ascii') for frame in frames]
        app = FastAPI()
        app.mount('/phone-test', StaticFiles(directory=Path(__file__).resolve().parents[1]/'телефон-тест'))
        os.environ.pop('LD_PRELOAD', None)
        with serve(app) as base, sync_playwright() as pw:
            browser = pw.chromium.launch(args=['--autoplay-policy=no-user-gesture-required',
                                              '--disable-background-networking'])
            page = browser.new_page()
            page.goto(base+'/phone-test/index.html')
            result = []
            for mode in ('whole', 'cut', 'overflow'):
                if mode != 'whole':
                    question = d.final('Не знаю' if mode == 'cut' else 'Алло')
                    pcm = samples(narrow(studio.voice(service, mid, campaign_id=cid, text=question['text'],
                                                     config_version=1, manager_version=1, version=1)))
                    frames = [pcm[n:n+320].ljust(320, b'\0') for n in range(0, len(pcm), 320)]
                    data = [base64.b64encode(frame).decode('ascii') for frame in frames]
                proof = PlaybackProof(d, question['id'], pcm)
                messages = [dict(pcm=chunk, markers=list(proof.observe(frame))) for chunk, frame in zip(data, frames)]
                marks = page.evaluate("""async ({messages, mode}) => {
                  const context = new AudioContext();
                  await context.audioWorklet.addModule('/phone-test/audio.js');
                  const output = new AudioWorkletNode(context, 'handset-audio', {
                    outputChannelCount:[1], channelCount:1, channelCountMode:'explicit'
                  });
                  output.connect(context.destination);
                  const marks = [];
                  output.port.onmessage = ({ data }) => { if (data.marker) marks.push(data.marker); };
                  await context.resume();
                  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
                  const start = performance.now();
                  for (const [i, msg] of messages.entries()) {
                    if (mode === 'cut' && i === Math.floor(messages.length / 2)) {
                      output.port.postMessage({epoch:1, reset:true});
                    }
                    const pcm = Uint8Array.from(atob(msg.pcm), c => c.charCodeAt(0)).buffer;
                    output.port.postMessage({pcm, epoch:0}, [pcm]);
                    for (const marker of msg.markers) output.port.postMessage({epoch:0, marker});
                    if (mode !== 'overflow') await wait(Math.max(0, start+(i+1)*20-performance.now()));
                  }
                  await wait(350);
                  await context.close();
                  return marks;
                }""", dict(messages=messages, mode=mode))
                for marker in marks:
                    assert proof.ack(marker)
                assert (proof.acks == 2) == (mode == 'whole'), (mode, marks)
                result.append((mode, len(data), [m['kind'] for m in marks]))
                if mode != 'whole':
                    d.interrupt()
            browser.close()
            print(result)
            assert [r['kind'] for r in d.close()['deliveries']].count('playback_done') == 1


if __name__ == '__main__':
    main()
