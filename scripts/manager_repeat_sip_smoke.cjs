// Use the original published synthetic equipment campaign to start one more
// allowed local SIP attempt without changing its configuration or contacts.
const { chromium }=require('playwright-core');
const assert=require('node:assert/strict');
const fs=require('node:fs');

(async()=>{
  const base=process.env.CALL_BOT_UI_BASE||'http://127.0.0.1:8002';
  const cid=process.env.CALL_BOT_REPORT_CAMPAIGN;
  const fixture='+12025550180';
  assert.ok(cid&&process.env.CALL_BOT_ADMIN_PASSWORD);
  assert.ok((process.env.CALL_BOT_ALLOWED_TARGETS||'').split(',').includes(fixture));
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||'/usr/bin/chromium',headless:true,args:['--no-sandbox']});
  const page=await browser.newPage({viewport:{width:1440,height:900},httpCredentials:{username:process.env.CALL_BOT_ADMIN_USER||'admin',password:process.env.CALL_BOT_ADMIN_PASSWORD,origin:base}});
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  const action=(act,id)=>page.locator(`button[data-act="${act}"]${id===undefined?'':`[data-id="${id}"]`}:visible`).first();
  const dialog=page.locator('#dialog[open]');
  const submit=()=>dialog.locator('button[type=submit]').click();
  const get=async route=>{
    const response=await page.request.get(base+route);assert.equal(response.status(),200,route);return response.json();
  };
  try{
    const tree=await get('/api/tree');assert.equal(tree.studio.mode,'live');assert.equal(tree.studio.dial,true);
    const campaign=tree.managers.flatMap(m=>m.campaigns).find(c=>c.id===cid);
    assert.equal(campaign.published_version,1);
    const prefix='/api/campaigns/'+cid;
    const draft=await get(prefix);
    assert.equal(draft.blocks.schema.fields[0].fields[0].key,'machine');
    const queue=await get(prefix+'/queue');
    assert.equal(queue.contacts.length,1);
    const contact=queue.contacts[0];assert.equal(contact.phone,fixture);assert.equal(contact.blocked,false);
    const previousRuns=queue.runs.map(run=>run.run_id);
    await page.goto(base+'/manager?screen=2&campaign='+cid);
    await action('tab','contacts').click();
    await page.locator(`[data-contact="${contact.contact_id}"]`).check();
    await action('q-start').click();await submit();await dialog.getByText('Проверьте запуск',{exact:true}).waitFor();
    const launched=page.waitForResponse(resp=>resp.url().endsWith(prefix+'/commands')&&resp.request().method()==='POST');
    await submit();const response=await launched;assert.equal(response.status(),200);
    const receipt=await response.json();assert.ok(receipt.run_id&&!previousRuns.includes(receipt.run_id));
    const after=await get(prefix);assert.deepEqual(after.blocks,draft.blocks);assert.equal(after.published_version,draft.published_version);
    assert.equal(errors.length,0,errors.join('\n'));
    const report={method:'Authenticated Chromium repeat start of the same published synthetic equipment campaign; only one local SIP fixture',campaignId:cid,runId:receipt.run_id,
      fixture,publishedVersion:campaign.published_version,previousRuns,sourceConfigurationUnchanged:true,apiReadsOnly:true,errors};
    if(process.env.CALL_BOT_UI_REPORT)fs.writeFileSync(process.env.CALL_BOT_UI_REPORT,JSON.stringify(report,null,2)+'\n');
    console.log(JSON.stringify(report));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
