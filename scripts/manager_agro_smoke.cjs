// Full Agro scenario on the isolated manager UI, including a published price and KB version change.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');

(async()=>{
  const base=process.env.CALL_BOT_UI_BASE||'http://127.0.0.1:8003';
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||'/usr/bin/chromium',headless:true,
    args:['--no-sandbox','--autoplay-policy=no-user-gesture-required']});
  const context=await browser.newContext({viewport:{width:1440,height:900},httpCredentials:{username:process.env.CALL_BOT_ADMIN_USER||'admin',password:process.env.CALL_BOT_ADMIN_PASSWORD,origin:base}});
  const page=await context.newPage();
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  const action=(act,id)=>page.locator(`button[data-act="${act}"]${id===undefined?'':`[data-id="${id}"]`}:visible`).first();
  const bind=name=>page.locator(`[data-bind="${name}"]:visible`).first();
  const dialog=page.locator('#dialog[open]'), sheet=page.locator('#ed-detail[open]');
  const submit=()=>dialog.locator('button[type=submit]').click();
  const apply=async()=>{await action('ed-apply').click();await sheet.waitFor({state:'hidden'});};
  const save=async()=>{
    await action('save').click();await page.waitForFunction(()=>/сохран[её]н/i.test(document.querySelector('#toast').innerText));
    await page.waitForTimeout(100);
  };
  const publish=async()=>{
    await action('publish').click();await dialog.getByText('Публикация кампании',{exact:true}).waitFor();
    await submit();await dialog.waitFor({state:'hidden'});
  };
  const get=async route=>{
    const response=await page.request.get(base+route);assert.equal(response.status(),200,route);return response.json();
  };
  async function addDoc(file,index,commercial=false){
    await action('ed-open','upload').click();await sheet.locator('#file-doc').setInputFiles(file);
    await bind(`docs.${index}.id`).waitFor();
    if(commercial)await bind(`docs.${index}.commercial`).check();
    await apply();
  }
  async function startTest(cid){
    const test=await context.newPage();
    test.on('pageerror',e=>errors.push(e.message));
    await test.addInitScript(()=>{
      navigator.mediaDevices.getUserMedia=async()=>{throw new Error('Synthetic acceptance uses UI text input');};
      const wire=window.WebSocket;window.testAcks=[];
      window.WebSocket=class extends wire{send(data){if(typeof data==='string'){
        const event=JSON.parse(data);if(event.type==='playback_done')window.testAcks.push(event.turn_id);
      }return super.send(data);}};
    });
    await test.goto(base+'/campaign-test?campaign='+cid);await test.locator('#toggle').click();
    await test.waitForFunction(()=>window.testAcks.length===1&&!document.querySelector('#question').disabled,null,{timeout:30000});
    const attemptId=(await test.locator('#test-status').innerText()).split(': ').at(-1);
    return {test,attemptId,turns:[]};
  }
  async function turn(session,input){
    const before=await session.test.evaluate(()=>window.testAcks.length);
    await session.test.locator('#question').fill(input);await session.test.locator('#question').press('Enter');
    await session.test.waitForFunction(n=>window.testAcks.length>n&&!document.querySelector('#question').disabled,before,{timeout:30000});
    const answer=await session.test.locator('#messages article').last().innerText();
    session.turns.push({input,answer});console.log(JSON.stringify({input,answer}));return answer;
  }
  async function finish(session,cid){
    const acks=await session.test.evaluate(()=>window.testAcks.length);
    await session.test.locator('#toggle').click();
    await session.test.waitForFunction(()=>document.querySelector('#test-status').textContent.startsWith('Результат принят'),null,{timeout:90000});
    const visible=JSON.parse(await session.test.locator('#test-data').innerText());
    const data=await get('/api/campaigns/'+cid+'/test-results/'+session.attemptId);
    assert.deepEqual(visible.tool_receipts,data.materials.capture.tool_receipts);
    assert.ok(visible.playback.length>0&&visible.job.state==='done');
    await session.test.close();return {data,acks};
  }
  try{
    const tree=await get('/api/tree');assert.equal(tree.studio.mode,'observation');assert.equal(tree.studio.dial,false);
    const name='Анна · Агро UI '+Date.now().toString(36);
    await page.goto(base+'/manager?screen=1');await action('tree').click();await action('new-manager').click();
    await dialog.locator('[name=name]').fill(name);await dialog.locator('[name=template]').selectOption('agro');
    await submit();await dialog.waitFor({state:'hidden'});
    const manager=(await get('/api/tree')).managers.find(m=>m.name===name);assert.ok(manager);
    await action('new-campaign',manager.id).click();await dialog.locator('[name=name]').fill('Агро · приёмка из UI');
    await dialog.locator('[name=template]').selectOption('agro');await submit();await dialog.waitFor({state:'hidden'});
    const campaign=(await get('/api/tree')).managers.find(m=>m.id===manager.id).campaigns[0], cid=campaign.id;
    await action('tab','knowledge').click();
    await addDoc({name:'prices.csv',mimeType:'text/csv',buffer:Buffer.from('product,price\nпшеница,14321\nячмень,12100')},0,true);
    await addDoc({name:'Регламент.md',mimeType:'text/markdown',buffer:Buffer.from('Регламент: отгрузка только по предварительной записи.')},1);
    await save();await action('tab','tools').click();
    await action('add-knowledge-tool').click();
    const tool='c.blocks.actions.tools.'+(await get('/api/campaigns/'+cid)).blocks.actions.tools.length;
    await bind(tool+'.id').fill('agro_price_lookup');await bind(tool+'.inputs').fill('product');
    await bind(tool+'.lookup.source_id').fill('prices');await bind(tool+'.lookup.table').selectOption('offers');
    await bind(tool+'.lookup.columns').fill('product');
    for(const [section,key,value] of [['match','product','product'],['speak','price','Справочная цена, рублей за тонну'],['types','price','number']]){
      const field=tool+'.lookup.'+section;
      await sheet.locator(`button[data-act=add-pair][data-id="${field}"]`).click();
      await sheet.locator(`[data-pair="${field}"][data-column="0"]`).fill(key);
      await sheet.locator(`[data-pair="${field}"][data-column="1"]`).fill(value);
    }
    await apply();await save();await publish();
    const first=(await get('/api/tree')).managers.find(m=>m.id===manager.id).campaigns[0];assert.equal(first.published_version,1);
    const active=await startTest(cid);
    // Publish a new knowledge document after opening the first real voice session.
    await action('tab','knowledge').click();await action('ed-open','docs.1').click();
    await bind('docs.1.content').fill('Регламент: отгрузка только по согласованию с диспетчером.');await apply();await save();await publish();
    const second=(await get('/api/tree')).managers.find(m=>m.id===manager.id).campaigns[0];assert.equal(second.published_version,2);
    await turn(active,'есть');await turn(active,'пшеница');
    const oldRef=await turn(active,'Подскажите регламент');assert.match(oldRef,/предварительной записи/i);assert.doesNotMatch(oldRef,/согласованию с диспетчером/i);
    const price=await turn(active,'Какая справочная цена пшеницы?');assert.match(price.replace(/\s/g,''),/14321/);
    for(const input of ['40 тонн','да','15000 рублей за тонну','да','включён','да','третий класс','самовывоз','да',
      'ячмень','12 тонн','да','12500 рублей за тонну','да','без НДС','да','второй класс','доставка','нет',
      'Исправьте цену первой позиции на 16000 рублей за тонну','да','готово'])await turn(active,input);
    const result=await finish(active,cid), fields=result.data.result.card.fields;
    assert.equal(result.data.result.axes.stage,'Б5');assert.deepEqual(fields.offers.map(row=>row.price),[16000,12500]);
    assert.ok(result.data.materials.proposal);
    const receipts=result.data.materials.capture.tool_receipts;
    assert.ok(receipts.some(r=>r.result?.source_id==='prices'&&r.outcome==='succeeded'));
    const later=await startTest(cid);
    const newRef=await turn(later,'Подскажите регламент');assert.match(newRef,/согласованию с диспетчером/i);assert.doesNotMatch(newRef,/предварительной записи/i);
    const after=await finish(later,cid);
    const queue=await get('/api/campaigns/'+cid+'/queue');assert.equal(queue.runs.length,0);
    assert.equal(errors.length,0,errors.join('\n'));
    const report={method:'Authenticated Chromium actual Agro creation, commercial CSV tool and versioned KB publication during an ongoing campaign test; real TTS, GigaChat4, DeepSeek and player ACK',
      campaignId:cid,publishedVersions:[1,2],oldAttempt:active.attemptId,newAttempt:later.attemptId,oldRef,newRef,price,prices:fields.offers.map(row=>row.price),
      axes:result.data.result.axes,turns:active.turns,acks:result.acks,postcallProviderValid:Boolean(result.data.materials.proposal),
      newAttemptJob:after.data.job.state,readReceipts:receipts.filter(r=>r.mode==='read').map(r=>({toolCallId:r.tool_call_id,sourceId:r.result?.source_id||null,outcome:r.outcome})),liveRuns:0,errors};
    if(process.env.CALL_BOT_UI_REPORT)fs.writeFileSync(process.env.CALL_BOT_UI_REPORT,JSON.stringify(report,null,2)+'\n');
    console.log(JSON.stringify(report));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
