"""Loopback audio receiver. Playback measured AFTER the shipped AudioWorklet, never inferred from send."""
import asyncio
from contextlib import contextmanager, suppress
from pathlib import Path
from queue import Queue
from threading import Event
from time import monotonic_ns, sleep
import json
import os

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from playwright.sync_api import sync_playwright
from browser_dual_profile import serve

_PROBE = """
class ReceiverProbe extends AudioWorkletProcessor {
  process(inputs, outputs) {
    const input=inputs[0]?.[0], out=outputs[0]?.[0];
    if (!input || !out) return true;
    out.set(input);
    let sum=0;
    for (const x of input) sum+=x*x;
    if (sum / input.length > (32/32768)**2)
      this.port.postMessage({audible:true, frame:currentFrame, rate:sampleRate});
    return true;
  }
}
registerProcessor('receiver-probe',ReceiverProbe);
"""
_HTML = """<!doctype html><meta charset="utf-8"><title>Контроль приёмника</title>
<script>
async function openAudio(){
  const ctx=new AudioContext({latencyHint:'interactive'});
  await ctx.audioWorklet.addModule('/audio.js');
  await ctx.audioWorklet.addModule('/probe.js');
  const player=new AudioWorkletNode(ctx,'handset-audio',{outputChannelCount:[1],
    channelCount:1,channelCountMode:'explicit'});
  const monitor=new AudioWorkletNode(ctx,'receiver-probe',{outputChannelCount:[1]});
  player.connect(monitor).connect(ctx.destination);
  await ctx.resume();
  const ws=new WebSocket('ws://'+location.host+'/measure');
  ws.binaryType='arraybuffer';
  const send=(info)=>{if(ws.readyState===1) ws.send(JSON.stringify(info))};
  monitor.port.onmessage=({data})=>send(data);
  player.port.onmessage=({data})=>{if(data.marker || data.empty) send(data)};
  let epoch=0;
  ws.onmessage=({data})=>{
    if(typeof data==='string'){
      const ev=JSON.parse(data);
      if(ev.end){send({end:true});return;}
      if(ev.reset)epoch=ev.epoch;
      player.port.postMessage({...ev,epoch});
    }else{
      player.port.postMessage({pcm:data,epoch},[data]);
    }
  };
  ws.onopen=()=>send({ready:true,rate:ctx.sampleRate});
}
openAudio().catch(e=>{document.title=String(e)});
</script>"""


class Receiver:
    def __init__(self):
        self.events = []
        self.ready = Event()
        self.closed = Event()
        self.epoch = 0
        self.queue = Queue(maxsize=256)

    def push(self, frame, markers=()):
        if len(frame) != 320:
            raise ValueError('20 ms PCM16 8 kHz')
        self.queue.put_nowait(bytes(frame))
        for marker in markers:
            self.queue.put_nowait(dict(marker=marker))

    def reset(self):
        self.epoch += 1
        self.queue.put_nowait(dict(reset=True,epoch=self.epoch))

    def empty_receipt(self, epoch):
        return next((stamp for stamp,item in reversed(self.events)
                     if item.get('empty') and item.get('epoch')==epoch), None)

    def marker(self, target, kind, generation=None):
        if kind not in ('start','end'):
            raise ValueError('Ожидается граница воспроизведения')
        self.queue.put_nowait(dict(marker=dict(id=target, kind=kind, generation=generation)))

    def audible(self, after=0):
        return [stamp for stamp,data in self.events if data.get('audible') and stamp>=after]

    def receipts(self):
        return [(stamp,data['marker']) for stamp,data in self.events if 'marker' in data]

    async def websocket(self, ws: WebSocket):
        await ws.accept()
        async def send():
            while True:
                data = await asyncio.to_thread(self.queue.get)
                if data is None:
                    return
                if isinstance(data,bytes):
                    await ws.send_bytes(data)
                else:
                    await ws.send_json(data)
        worker = asyncio.create_task(send())
        try:
            while True:
                msg = await ws.receive_text()
                stamp = monotonic_ns()
                data = json.loads(msg)
                if data.get('ready'):
                    self.ready.set()
                if data.get('end'):
                    self.closed.set()
                    break
                self.events.append((stamp,data))
        except WebSocketDisconnect:
            self.closed.set()
        finally:
            self.queue.put_nowait(None)
            worker.cancel()
            with suppress(asyncio.CancelledError, WebSocketDisconnect):
                await worker


@contextmanager
def receiver():
    app = FastAPI()
    sink = Receiver()
    app.websocket('/measure')(sink.websocket)

    @app.get('/')
    async def index():
        return HTMLResponse(_HTML)

    @app.get('/audio.js')
    async def audio():
        return FileResponse(Path(__file__).resolve().parents[1]/'телефон-тест'/'audio.js',
                            media_type='application/javascript')

    @app.get('/probe.js')
    async def probe():
        return Response(_PROBE,media_type='application/javascript')

    with serve(app) as base, sync_playwright() as pw:
        browser = pw.chromium.launch(args=['--autoplay-policy=no-user-gesture-required',
            '--disable-background-networking'],env={k:v for k,v in os.environ.items() if k!='LD_PRELOAD'})
        try:
            page = browser.new_page()
            page.goto(base)
            if not sink.ready.wait(6):
                raise RuntimeError(page.title())
            yield sink
        finally:
            sink.queue.put_nowait(dict(end=True))
            sink.closed.wait(.8)
            browser.close()


def baseline():
    """Headless output timing, without ASR or generation. No calls and no public listeners."""
    from cloud.studio.phone_api import narrow
    from cloud.studio.phone_stream import samples
    path = Path(os.environ['D'])/'proof'/'voice12'/'v01-1.wav'
    pcm = samples(narrow(path.read_bytes()))
    frames = [pcm[n:n+320].ljust(320,b'\0') for n in range(0,len(pcm),320)]
    with receiver() as r:
        for period in ('normal','interrupted','before'):
            r.reset()
            sleep(.12)
            assert r.empty_receipt(r.epoch), 'нет подтверждения сброса'
            start = monotonic_ns()
            if period != 'before':
                for i, block in enumerate(frames):
                    if period=='interrupted' and i>=len(frames)//2:
                        break
                    r.push(block)
                    sleep(max(0,(start+(i+1)*20000000-monotonic_ns())/1e9))
            end = monotonic_ns()
            if period!='normal':
                r.reset()
            sleep(.32)
            actual = r.audible(start)
            assert bool(actual)==(period!='before')
            print(json.dumps(dict(mode=period,windows=len(actual),
                first_ms=round((actual[0]-start)/1e6,2) if actual else None,
                remaining_ms=round(max(0,actual[-1]-end)/1e6,2) if actual and period=='interrupted' else None)))


if __name__ == '__main__':
    baseline()
