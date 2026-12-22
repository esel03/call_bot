// Build and launch an isolated equipment campaign entirely through manager UI.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');

(async()=>{
  const base=process.env.CALL_BOT_UI_BASE||'http://127.0.0.1:8002';
  const fixture=process.env.CALL_BOT_UI_FIXTURE||'+12025550183';
  assert.ok(['+12025550183','+12025550182','+12025550181','+12025550180','+12025550179'].includes(fixture));
  assert.ok(process.env.CALL_BOT_ADMIN_PASSWORD);
  assert.ok((process.env.CALL_BOT_ALLOWED_TARGETS||'').split(',').includes(fixture));
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM_EXECUTABLE||'/usr/bin/chromium',headless:true,args:['--no-sandbox']});
  const page=await browser.newPage({viewport:{width:1440,height:900},httpCredentials:{username:process.env.CALL_BOT_ADMIN_USER||'admin',password:process.env.CALL_BOT_ADMIN_PASSWORD,origin:base}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  const action=(act,id)=>page.locator(`button[data-act="${act}"]${id===undefined?'':`[data-id="${id}"]`}:visible`).first();
  const bind=name=>page.locator(`[data-bind="${name}"]:visible`).first();
  const dialog=page.locator('#dialog[open]'), sheet=page.locator('#ed-detail[open]');
  const submit=()=>dialog.locator('button[type=submit]').click();
  const save=async()=>{
    await action('save').click();
    await page.waitForFunction(()=>/сохран[её]н/i.test(document.querySelector('#toast').innerText));
    await page.waitForTimeout(100);
  };
  const get=async route=>{
    const response=await page.request.get(base+route);assert.equal(response.status(),200,route);return response.json();
  };
  try{
    const tree=await get('/api/tree');
    assert.equal(tree.studio.mode,'live');assert.equal(tree.studio.dial,true);
    await page.goto(base+'/manager?screen=1');
    await action('tree').click();await action('new-manager').click();
    await dialog.locator('[name=name]').fill('Олег');await dialog.locator('[name=template]').selectOption('blank');
    await submit();await dialog.waitFor({state:'hidden'});
    await bind('p.role').fill('Диспетчер оборудования');await save();
    const originalManagers=new Set(tree.managers.map(m=>m.id));
    const manager=(await get('/api/tree')).managers.find(m=>!originalManagers.has(m.id)&&m.name==='Олег');
    assert.ok(manager);
    await action('new-campaign',manager.id).click();
    await dialog.locator('[name=name]').fill('Две заявки на оборудование · запуск через UI');
    await dialog.locator('[name=template]').selectOption('blank');await submit();await dialog.waitFor({state:'hidden'});
    await bind('c.blocks.dialogue.role').fill('Диспетчер оборудования');
    await bind('c.blocks.dialogue.goal').fill('Собрать заявки на обслуживание');
    await bind('c.blocks.dialogue.script').fill('Уточните оборудование по каждой позиции.');await save();
    await action('tab','schema').click();
    const fields='c.blocks.schema.fields';
    await action('add-field',fields).click();
    await bind(fields+'.0.label').fill('Заявки');await bind(fields+'.0.key').fill('requests');
    await bind(fields+'.0.type').selectOption('array<object>');
    await sheet.locator(`button[data-act=add-field][data-id="${fields}.0.fields"]`).click();
    const machine=fields+'.0.fields.0';
    await bind(machine+'.label').fill('оборудование');await bind(machine+'.key').fill('machine');
    await bind(machine+'.ask_in_call').check();await bind(machine+'.required_for_completion').check();
    await sheet.locator('details.speech-settings summary').last().click();
    await bind(machine+'.question').fill('Какое оборудование?');
    await bind(machine+'.confirmation').selectOption('none');
    await action('ed-apply').click();await sheet.waitFor({state:'hidden'});await save();
    await action('page','1').click();await action('tab','delivery').click();
    const delivery='c.blocks.delivery.';
    await bind(delivery+'timezone').fill('UTC');await bind(delivery+'window_start').fill('00:00');
    await bind(delivery+'window_end').fill('23:59');await bind(delivery+'attempt_limit').fill('1');
    await page.locator('details.q-details summary',{hasText:'Дни недели'}).click();
    for(let i=1;i<=7;i++)await page.locator(`[data-array="${delivery}days"][value="${i}"]`).check();
    await save();await action('publish').click();await dialog.getByText('Публикация кампании',{exact:true}).waitFor();
    await submit();await dialog.waitFor({state:'hidden'});
    const campaign=(await get('/api/tree')).managers.find(m=>m.id===manager.id).campaigns[0];
    const prefix='/api/campaigns/'+campaign.id;
    const draft=await get(prefix);assert.equal(campaign.published_version,1);
    assert.equal(draft.blocks.schema.fields[0].fields[0].key,'machine');assert.equal(draft.blocks.delivery.timezone,'UTC');
    await action('tab','contacts').click();await action('q-import').click();
    await dialog.locator('#q-raw').fill('Предприятие,Телефон,Часовой пояс\nСинтетическое оборудование,'+fixture+',UTC\nСинтетическое оборудование,'+fixture+',UTC');
    await submit();await dialog.getByText('Добавим 1 · Дубли 1 · Ошибки 0',{exact:true}).waitFor();
    await submit();await dialog.waitFor({state:'hidden'});
    const queueBefore=await get(prefix+'/queue');assert.equal(queueBefore.contacts.length,1);assert.equal(queueBefore.contacts[0].phone,fixture);
    assert.equal(queueBefore.runs.length,0);
    await page.locator(`[data-contact="${queueBefore.contacts[0].contact_id}"]`).check();
    await action('q-start').click();await submit();await dialog.getByText('Проверьте запуск',{exact:true}).waitFor();
    const launched=page.waitForResponse(resp=>resp.url().endsWith(prefix+'/commands')&&resp.request().method()==='POST');
    await submit();const response=await launched;assert.equal(response.status(),200);
    const receipt=await response.json();assert.ok(receipt.run_id);
    const report={method:'Actual authenticated Chromium UI creation, schema, delivery, publication, deduplicated CSV import and explicit live start',
      campaignId:campaign.id,runId:receipt.run_id,fixture,publishedVersion:campaign.published_version,managerId:manager.id,
      deduplicated:1,apiReadsOnly:true,errors};
    assert.equal(errors.length,0,errors.join('\n'));
    if(process.env.CALL_BOT_UI_REPORT)fs.writeFileSync(process.env.CALL_BOT_UI_REPORT,JSON.stringify(report,null,2)+'\n');
    console.log(JSON.stringify(report));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exit(1);});
