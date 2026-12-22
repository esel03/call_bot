// Run the exact prerecorded SIP subscriber utterances through the existing campaign UI.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {createHash}=require('node:crypto');

function encodeWav(pcm) {
  assert.equal(pcm.length%2,0);
  const header=Buffer.alloc(44);
  header.write('RIFF',0);header.writeUInt32LE(pcm.length+36,4);header.write('WAVEfmt ',8);
  header.writeUInt32LE(16,16);header.writeUInt16LE(1,20);header.writeUInt16LE(1,22);
  header.writeUInt32LE(16000,24);header.writeUInt32LE(32000,28);header.writeUInt16LE(2,32);
  header.writeUInt16LE(16,34);header.write('data',36);header.writeUInt32LE(pcm.length,40);
  return Buffer.concat([header,pcm]);
}

(async()=>{
  const base=process.env.CALL_BOT_UI_BASE||'http://127.0.0.1:8002';
  const cid=process.env.CALL_BOT_REPORT_CAMPAIGN, aid=process.env.CALL_BOT_REPORT_ATTEMPT;
  assert.ok(cid&&aid&&process.env.CALL_BOT_ADMIN_PASSWORD);
  const fixturePrefix=process.env.CALL_BOT_SIP_FIXTURE_PREFIX||'table-retest';
  const fixtures=Array.from({length:6},(_,i)=>fs.readFileSync(path.join(process.env.CALL_BOT_SIP_FIXTURES,`${fixturePrefix}-${i+1}.sln16`)));
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||'/usr/bin/chromium',headless:true,
    args:['--no-sandbox','--autoplay-policy=no-user-gesture-required']});
  const page=await browser.newPage({httpCredentials:{username:process.env.CALL_BOT_ADMIN_USER||'admin',password:process.env.CALL_BOT_ADMIN_PASSWORD,origin:base}});
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  const get=async route=>{
    const response=await page.request.get(base+route);assert.equal(response.status(),200,route);return response.json();
  };
  try{
    const prefix='/api/campaigns/'+cid;
    const live=await get(prefix+'/attempts/'+aid);
    const queueBefore=await get(prefix+'/queue');
    const values=live.result.tables.requests.map(row=>row.fields.machine.value);
    assert.equal(values.length,2);
    await page.addInitScript(({fixtures})=>{
      const native=window.AudioContext;let context,microphone;
      window.AudioContext=class extends native{constructor(...args){super(...args);context=this;}};
      navigator.mediaDevices.getUserMedia=async()=>{
        microphone=context.createMediaStreamDestination();return microphone.stream;
      };
      window.sendFixture=async index=>{
        const bytes=Uint8Array.from(atob(fixtures[index]),ch=>ch.charCodeAt(0));
        const audio=await context.decodeAudioData(bytes.buffer);
        const source=context.createBufferSource();source.buffer=audio;source.connect(microphone);
        source.start(context.currentTime+.05);
      };
      const wire=window.WebSocket;
      window.campaignProbe={acks:[],transcripts:[],errors:[]};
      window.WebSocket=class extends wire{
        constructor(...args){super(...args);this.addEventListener('message',({data})=>{
          if(typeof data!=='string')return;
          const event=JSON.parse(data);
          if(event.type==='transcript')window.campaignProbe.transcripts.push(event.text);
          if(event.type==='error')window.campaignProbe.errors.push(event.message||'voice_error');
        });}
        send(data){
          if(typeof data==='string'){
            const event=JSON.parse(data);
            if(event.type==='playback_done')window.campaignProbe.acks.push(event.turn_id);
          }
          return super.send(data);
        }
      };
    },{fixtures:fixtures.map(pcm=>encodeWav(pcm).toString('base64'))});
    await page.goto(base+'/campaign-test?campaign='+cid);
    await page.locator('#toggle').click();
    await page.waitForFunction(()=>window.campaignProbe.acks.length===1&&document.querySelector('#orb').dataset.state==='listening',null,{timeout:30000});
    const testId=(await page.locator('#test-status').innerText()).split(': ').at(-1);
    const turns=[];
    for(let i=0;i<fixtures.length;i++){
      await page.waitForTimeout(100);
      await page.evaluate(index=>window.sendFixture(index),i);
      await page.waitForFunction(n=>window.campaignProbe.acks.length>n&&document.querySelector('#orb').dataset.state==='listening',i+1,{timeout:30000});
      const observed=await page.evaluate(()=>window.campaignProbe.transcripts.at(-1));
      assert.ok(observed);
      const answer=await page.locator('#messages article').last().innerText();
      turns.push({transcript:observed,answer});console.log(JSON.stringify({turn:i+1,transcript:observed,answer}));
    }
    const probe=await page.evaluate(()=>window.campaignProbe);
    assert.equal(probe.transcripts.length,6);
    assert.equal(probe.acks.length,7);
    assert.deepEqual(probe.errors,[]);
    await page.locator('#toggle').click();
    await page.waitForFunction(()=>document.querySelector('#test-status').textContent.startsWith('Результат принят'),null,{timeout:90000});
    const result=await get(prefix+'/test-results/'+testId);
    const browserValues=result.result.card.fields.requests.map(row=>row.machine);
    const canonical=v=>v.trim().toLowerCase().replace(/[.!?]+$/u,'');
    assert.deepEqual(browserValues.map(canonical),values.map(canonical));
    for(const key of ['stage','next_action','refusal_status','technical_status'])assert.equal(result.result.axes[key],live.result.axes[key]);
    assert.equal(result.job.state,'done');assert.ok(result.materials.proposal);
    const queueAfter=await get(prefix+'/queue');
    assert.deepEqual(queueAfter.runs,queueBefore.runs);
    assert.deepEqual(queueAfter.jobs,queueBefore.jobs);
    assert.equal(errors.length,0,errors.join('\n'));
    const report={method:'Actual same published live SIP campaign, same 6 subscriber PCM utterances via Chromium MediaStream and production WebAudio ACK; real ASR/TTS/DeepSeek',
      campaignId:cid,liveAttemptId:aid,browserAttemptId:testId,liveValues:values,browserValues,axes:result.result.axes,turns,
      fixtureSha256:fixtures.map(pcm=>createHash('sha256').update(pcm).digest('hex')),acks:probe.acks.length,providerValid:true,liveQueueUnchanged:true,errors};
    if(process.env.CALL_BOT_UI_REPORT)fs.writeFileSync(process.env.CALL_BOT_UI_REPORT,JSON.stringify(report,null,2)+'\n');
    console.log(JSON.stringify(report));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
