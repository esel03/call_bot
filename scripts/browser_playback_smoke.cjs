// Real Chromium app, fake synthetic microphone, real WebAudio output and player ACK.
// Local loopback tunnel or local deployment only. No human microphone is opened.
const { chromium } = require('playwright-core');
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const base = process.env.CALL_BOT_UI_BASE || 'http://127.0.0.1:18083';
  const fixture = fs.readFileSync(process.env.CALL_BOT_MIC_FIXTURE).toString('base64');
  const barge = process.env.CALL_BOT_BARGE_IN === '1';
  const campaign = process.env.CALL_BOT_CAMPAIGN === '1';
  const credentials = process.env.CALL_BOT_ADMIN_PASSWORD ? {username:process.env.CALL_BOT_ADMIN_USER || 'admin', password:process.env.CALL_BOT_ADMIN_PASSWORD, origin:base} : undefined;
  const count = Number(process.env.CALL_BOT_SAMPLES || (barge ? 1 : 30));
  assert.ok(Number.isInteger(count) && count > 0 && count <= 30);
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE || '/Applications/Chromium.app/Contents/MacOS/Chromium',
    headless: true, args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'],
  });
  const report = { method: 'Actual Chromium UI, synthetic microphone MediaStream to production PCM AudioWorklet, actual WebAudio energy at playback branch, real playback acknowledgements; digital browser device only', campaign,
    mode: barge ? 'barge_in' : 'ordinary_turn', samples: [], requested: count };
  try {
    let campaignId;
    if(campaign){
      const page=await browser.newPage({httpCredentials:credentials});
      try {
        const get=async route=>{
          const response=await page.request.get(base+route);
          assert.equal(response.status(),200,route);
          return response.json();
        };
        const tree=await get('/api/tree');
        assert.equal(tree.studio.mode,'observation');
        assert.equal(tree.studio.dial,false);
        const api=async(method,route,data)=>{
          const response=await page.request.fetch(base+route,{method,data,headers:{'x-csrf-token':tree.csrf}});
          assert.ok(response.ok(),`${method} ${route}: ${response.status()}`);
          return response.json();
        };
        const key=()=>require('node:crypto').randomUUID();
        const manager=await api('POST','/api/managers',{name:'Анна — SLA campaign',template:'blank',command_id:key()});
        const entry=await api('POST','/api/managers/'+manager.id+'/campaigns',{name:'Измерение campaign WebAudio',template:'blank',command_id:key()});
        campaignId=entry.id;
        const prefix='/api/campaigns/'+campaignId;
        const blocks=entry.blocks;
        Object.assign(blocks.dialogue,{role:'Диспетчер',goal:'Собрать образцы',script:'Задавайте вопросы по одному.'});
        blocks.schema={fields:Array.from({length:barge?3:count},(_,i)=>({key:`value_${String(i+1).padStart(2,'0')}`,
          type:'string',label:`Образец ${i+1}`,question:'Назовите образец.',confirmation:'none',ask_in_call:true,required_for_completion:true}))};
        const saved=await api('PUT',prefix,{version:entry.version,name:entry.name,blocks});
        const preview=await api('POST',prefix+'/preview',{version:saved.version,manager_version:manager.version});
        await api('POST',prefix+'/publish',{token:preview.token,command_id:key()});
        report.campaignId=campaignId;
      } finally { await page.close(); }
    }
    const runCount=campaign?1:count;
    for (let session = 1; session <= runCount; session++) {
      const page = await browser.newPage({httpCredentials:credentials});
      try {
        await page.addInitScript(({ fixture, barge }) => {
          const stats = window.probeStats = {};
          window.resetAudioProbe=()=>Object.assign(stats,{events: [], lastSpeechInput: null, firstOutput: null, playbackDone: false,
            bargeInput: null, oldLastEnergy: null, newFirstEnergy: null, cancelled: false, newAudio: false});
          window.resetAudioProbe();
          const NativeAudioContext = window.AudioContext;
          let ctx, mic, analyser;
          const connect = AudioNode.prototype.connect;
          window.AudioContext = class extends NativeAudioContext {
            constructor(...args) { super(...args); ctx = this; }
          };
          AudioNode.prototype.connect = function (destination, ...args) {
            if (ctx && this instanceof AudioBufferSourceNode && destination === ctx.destination) {
              if (!analyser) {
                analyser = ctx.createAnalyser();
                analyser.fftSize = 256;
                const silent = ctx.createGain();
                silent.gain.value = 0;
                connect.call(analyser, silent);
                connect.call(silent, ctx.destination);
                const wave = new Float32Array(analyser.fftSize);
                setInterval(() => {
                  analyser.getFloatTimeDomainData(wave);
                  const energy = Math.sqrt(wave.reduce((sum, sample) => sum + sample * sample, 0) / wave.length);
                  if (energy <= 0.006) return;
                  const at = performance.now();
                  if (stats.firstOutput === null) stats.firstOutput = at;
                  if (!stats.newAudio) stats.oldLastEnergy = at;
                  else if (stats.newFirstEnergy === null) stats.newFirstEnergy = at;
                }, 5);
              }
              connect.call(this, analyser);
            }
            return connect.call(this, destination, ...args);
          };
          navigator.mediaDevices.getUserMedia = async () => {
            mic = ctx.createMediaStreamDestination();
            return mic.stream;
          };
          window.playFixture = async () => {
            const bytes = Uint8Array.from(atob(fixture), c => c.charCodeAt(0));
            const buffer = await ctx.decodeAudioData(bytes.buffer);
            const source = ctx.createBufferSource();
            source.buffer = buffer;
            source.connect(mic);
            source.start(ctx.currentTime + 0.05);
          };
          const NativeWebSocket = window.WebSocket;
          window.WebSocket = class extends NativeWebSocket {
            constructor(...args) {
              super(...args);
              this.addEventListener('message', ({data}) => {
                if (typeof data !== 'string') return;
                const event = JSON.parse(data);
                stats.events.push(event.type === 'status' ? event.state : event.type);
                if (event.type === 'turn_cancelled') stats.cancelled = true;
                if (stats.cancelled && event.type === 'audio_start') stats.newAudio = true;
              });
            }
            send(data) {
              if (data instanceof ArrayBuffer) {
                const samples = new Int16Array(data);
                const rms = Math.sqrt(samples.reduce((sum, sample) => sum + sample * sample, 0) / samples.length);
                if (rms > 200 && stats.firstOutput === null) stats.lastSpeechInput = performance.now();
                else if (barge && rms > 200 && stats.firstOutput !== null && stats.bargeInput === null) stats.bargeInput = performance.now();
              } else if (typeof data === 'string') {
                if (JSON.parse(data).type === 'playback_done') stats.playbackDone = true;
              }
              return super.send(data);
            }
          };
        }, { fixture, barge });
        await page.goto(base + (campaign?'/campaign-test?campaign='+campaignId:'/'));
        await page.locator('#toggle').click();
        if(campaign){
          await page.waitForFunction(()=>window.probeStats.playbackDone && document.querySelector('#orb').dataset.state==='listening',null,{timeout:30000});
          report.attemptId=(await page.locator('#test-status').innerText()).split(': ').at(-1);
        }else{
          await page.waitForFunction(() => document.querySelector('#orb').dataset.state === 'listening', null, {timeout: 10000});
        }
        const turns=campaign?count:1;
        for(let turn=1;turn<=turns;turn++){
          const trial=campaign?turn:session;
          await page.waitForTimeout(200);
          await page.evaluate(() => {window.resetAudioProbe(); return window.playFixture();});
        if (barge) {
          await page.waitForFunction(() => window.probeStats.firstOutput !== null, null, {timeout: 10000});
          await page.waitForTimeout(150);
          await page.evaluate(() => window.playFixture());
        }
        await page.waitForFunction(() => window.probeStats.playbackDone || window.probeStats.events.includes('error'), null, {timeout: 20000});
        const stats = await page.evaluate(() => window.probeStats);
        assert.ok(stats.playbackDone && stats.events.includes('transcript') && !stats.events.includes('searching') && !stats.events.includes('error'), JSON.stringify(stats));
        assert.ok(stats.lastSpeechInput !== null && stats.firstOutput > stats.lastSpeechInput, JSON.stringify(stats));
        const ms = Math.round((stats.firstOutput - stats.lastSpeechInput) * 10) / 10;
        let row = {trial, latency_ms: ms, playback_done: stats.playbackDone};
        if (barge) {
          assert.ok(stats.cancelled && stats.bargeInput !== null && stats.oldLastEnergy > stats.bargeInput &&
            stats.newFirstEnergy > stats.oldLastEnergy + 100, JSON.stringify(stats));
          row = {trial, latency_ms: Math.round((stats.oldLastEnergy - stats.bargeInput) * 10) / 10,
            first_response_interrupted: true, new_playback_done: stats.playbackDone,
            digital_silence_between_responses_ms: Math.round(stats.newFirstEnergy - stats.oldLastEnergy)};
        }
          report.samples.push(row);
          console.log(JSON.stringify(row));
        }
        if(campaign){
          await page.locator('#toggle').click();
          await page.waitForFunction(()=>document.querySelector('#test-status').textContent.startsWith('Результат принят'),null,{timeout:90000});
          const result=await page.request.get(base+'/api/campaigns/'+campaignId+'/test-results/'+report.attemptId);
          assert.equal(result.status(),200);
          const payload=await result.json();
          report.postCall={state:payload.job.state, providerValid:Boolean(payload.materials?.proposal),
            values:Object.values(payload.result.card.fields).filter(value=>value!==null).length,
            transcripts:payload.materials.capture.transcripts.length,
            observations:payload.materials.capture.observations.filter(o=>o.status==='confirmed').length};
          const queue=await (await page.request.get(base+'/api/campaigns/'+campaignId+'/queue')).json();
          report.liveRuns=queue.runs.length;
          assert.equal(report.liveRuns,0);
        }
      } finally { await page.close(); }
    }
  } catch (error) {
    report.error = error.message;
  } finally {
    await browser.close();
    const values = report.samples.map(row => row.latency_ms).sort((a,b) => a-b);
    report.completed = values.length;
    report.p90_ms = values.length ? values[Math.ceil(values.length * 0.9) - 1] : null;
    report.max_ms = values.length ? values.at(-1) : null;
    report.complete = report.completed === count && !report.error;
    if (process.env.CALL_BOT_PLAYBACK_REPORT) fs.writeFileSync(process.env.CALL_BOT_PLAYBACK_REPORT, JSON.stringify(report,null,2)+'\n');
    console.log(JSON.stringify(report));
    if (!report.complete) process.exitCode = 1;
  }
})().catch(error => { console.error(error); process.exit(1); });
