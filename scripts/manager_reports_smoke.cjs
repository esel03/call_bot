// Authenticated Chromium acceptance against known synthetic live SIP results.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {createHash}=require('node:crypto');

(async()=>{
  const base=process.env.CALL_BOT_UI_BASE||'http://127.0.0.1:8002';
  const cid=process.env.CALL_BOT_REPORT_CAMPAIGN;
  const aid=process.env.CALL_BOT_REPORT_ATTEMPT;
  const run=process.env.CALL_BOT_REPORT_RUN;
  const refusalCid=process.env.CALL_BOT_REFUSAL_CAMPAIGN;
  const refusalAid=process.env.CALL_BOT_REFUSAL_ATTEMPT;
  assert.ok(cid&&aid&&refusalCid&&refusalAid);
  assert.ok(process.env.CALL_BOT_ADMIN_PASSWORD);
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||'/usr/bin/chromium',headless:true,
    args:['--no-sandbox','--autoplay-policy=no-user-gesture-required']});
  const page=await browser.newPage({viewport:{width:1440,height:900},acceptDownloads:true,
    httpCredentials:{username:process.env.CALL_BOT_ADMIN_USER||'admin',password:process.env.CALL_BOT_ADMIN_PASSWORD,origin:base}});
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  const action=(act,id)=>page.locator(`button[data-act="${act}"]${id===undefined?'':`[data-id="${id}"]`}:visible`).first();
  const dialog=page.locator('#dialog[open]');
  const api=async route=>{
    const response=await page.request.get(base+route);
    assert.equal(response.status(),200,route);
    return response.json();
  };
  const go=async(screen,campaign)=>{
    await page.goto(`${base}/manager?screen=${screen}&campaign=${campaign}`);
    await page.waitForFunction(()=>document.querySelector('#workspace h1')!==null && !document.querySelector('#workspace .loading'));
  };
  const download=async format=>{
    await action('ux-export').click();
    const event=page.waitForEvent('download');
    await action('export',format).click();
    const file=await event;
    const data=fs.readFileSync(await file.path());
    assert.ok(data.length>0);
    return {format,bytes:data.length,sha256:createHash('sha256').update(data).digest('hex')};
  };
  try{
    const prefix='/api/campaigns/'+cid;
    const record=await api(prefix+'/attempts/'+aid);
    assert.equal(record.recording_state,'ready');
    assert.equal(record.tracks.length,2);
    const tables=record.result.tables;
    const items=Object.values(tables).flat();
    assert.equal(items.length,2);
    await go(3,cid);
    await action('mode','list').click();
    if(run){
      assert.equal(record.run_id,run);
      await action('ux-filter').click();
      await dialog.locator('[name=run_id]').fill(run);
      await dialog.locator('button[type=submit]').click();
      await dialog.waitFor({state:'hidden'});
    }
    await page.locator('#rows .lot-table tbody tr').first().waitFor();
    const renderedRows=await page.locator('#rows .lot-table tbody tr').count();
    assert.equal(renderedRows,2);
    const tableText=await page.locator('#rows .lot-table').innerText();
    for(const item of items){
      const field=Object.values(item.fields).find(v=>v.status==='confirmed');
      assert.ok(field && tableText.includes(String(field.value)),tableText);
    }
    await page.locator('#rows .lot-table button[data-act=fact-source]').first().click();
    await dialog.locator('.utter.focus').waitFor();
    const source=await dialog.locator('.utter.focus p').innerText();
    assert.ok(source.length>2);
    const tracks=await dialog.locator('audio').count();
    assert.equal(tracks,2);
    const seek=dialog.locator('.utter.focus button[data-act=ux-seek]');
    await seek.click();
    await page.waitForFunction(()=>Array.from(document.querySelectorAll('#dialog audio')).some(a=>!a.hidden&&a.readyState>=2&&!a.paused));
    await page.evaluate(()=>document.querySelectorAll('#dialog audio').forEach(audio=>audio.pause()));
    const audioUrl=await dialog.locator('audio').first().getAttribute('src');
    const range=await page.request.get(base+audioUrl,{headers:{Range:'bytes=0-43'}});
    assert.equal(range.status(),206);
    assert.equal((await range.body()).length,44);
    await action('ux-calltab','api').click();
    const apiLog=await dialog.locator('[data-part=api]').innerText();
    assert.ok(apiLog.length>0);
    await action('close').click();
    const jsonFirst=await download('json'),zipFirst=await download('csv');
    const jsonAgain=await download('json'),zipAgain=await download('csv');
    assert.equal(jsonFirst.sha256,jsonAgain.sha256);
    assert.equal(zipFirst.sha256,zipAgain.sha256);
    await action('page','3').click();
    await action('attempt',aid).click();
    await dialog.locator('audio').first().waitFor();
    await action('ux-calltab','script').click();
    const transcriptCount=await dialog.locator('.utter').count();
    assert.ok(transcriptCount>=2);
    await action('close').click();
    await go(3,refusalCid);
    await action('mode','refusals').click();
    const refusalRow=(await api('/api/campaigns/'+refusalCid+'/refusals')).rows.find(row=>row.attempt_id===refusalAid);
    assert.equal(refusalRow.scope,'owner');
    assert.ok(refusalRow.source_id);
    await page.locator('#rows').getByText('Владелец',{exact:true}).waitFor();
    await action('refusal').click();
    await dialog.getByText('Проверить цитату').waitFor();
    const refusalText=await dialog.innerText();
    assert.ok(refusalText.toLowerCase().includes('звон'));
    await action('fact-source').click();
    await dialog.locator('.utter.focus').waitFor();
    const refusalQuote=await dialog.locator('.utter.focus p').innerText();
    assert.ok(refusalQuote.toLowerCase().includes('звон'));
    await action('close').click();
    await action('page','3').click();
    await action('attempt',refusalAid).click();
    await dialog.locator('audio').first().waitFor();
    await action('close').click();
    await action('ux-help').click();
    await action('ux-diagnostics').click();
    await dialog.getByText('Диагностика системы',{exact:true}).waitFor();
    const diagnostics=await dialog.innerText();
    assert.ok(diagnostics.includes('gigachat4')&&diagnostics.includes('deepseek-flash'));
    const status=await api('/api/diagnostics');
    assert.ok(Object.values(status.voice).every(provider=>provider.state==='ready'),JSON.stringify(status.voice));
    assert.equal(errors.length,0,errors.join('\n'));
    const report={campaignId:cid,attemptId:aid,runId:record.run_id,renderedRows,tableText,source,tracks,rangeStatus:range.status(),
      transcriptCount,apiLog,refusalCampaign:refusalCid,refusalAttempt:refusalAid,refusalScope:refusalRow.scope,refusalQuote,
      exports:[jsonFirst,zipFirst],repeatedExportsMatch:true,diagnostics:status,errors};
    if(process.env.CALL_BOT_UI_REPORT)fs.writeFileSync(process.env.CALL_BOT_UI_REPORT,JSON.stringify(report,null,2)+'\n');
    console.log(JSON.stringify(report));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
