// Exercise actual manager controls against a local, disposable observation instance.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');

(async () => {
  const base = process.env.CALL_BOT_UI_BASE || 'http://127.0.0.1:18082';
  const full = process.env.CALL_BOT_UI_E2E === '1';
  const credentials = process.env.CALL_BOT_ADMIN_PASSWORD ? {username: process.env.CALL_BOT_ADMIN_USER || 'admin', password: process.env.CALL_BOT_ADMIN_PASSWORD, origin:base} : undefined;
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE || '/Applications/Chromium.app/Contents/MacOS/Chromium',
    headless: true, args: ['--no-sandbox'],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, httpCredentials:credentials });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const get = async route => {
      const response = await page.request.get(base + route);
      assert.equal(response.status(), 200, route);
      return response.json();
    };
    const action = (act, id) => page.locator(`button[data-act="${act}"]${id === undefined ? '' : `[data-id="${id}"]`}:visible`).first();
    const bind = path => page.locator(`[data-bind="${path}"]:visible`).first();
    const openModal = page.locator('#dialog[open]');
    const sheet = page.locator('#ed-detail[open]');
    const submit = async () => openModal.locator('button[type="submit"]').click();
    const tab = async name => action('tab', name).click();
    const save = async () => {
      await action('save').click();
      await page.waitForFunction(() => /сохран[её]н/i.test(document.querySelector('#toast').innerText));
      await page.waitForTimeout(100);
    };
    const apply = async () => {
      await action('ed-apply').click();
      await sheet.waitFor({ state: 'hidden' });
    };
    const tree = await get('/api/tree');
    assert.equal(tree.studio.mode, 'observation');
    assert.equal(tree.studio.dial, false);
    const suffix = Date.now().toString(36);
    const managerName = 'Обслуживание оборудования ' + suffix;
    await page.goto(base + '/manager?screen=1');
    await action('tree').click();
    await action('new-manager').click();
    await openModal.locator('[name=name]').fill(managerName);
    await openModal.locator('[name=template]').selectOption('blank');
    await submit();
    await openModal.waitFor({ state: 'hidden' });
    await page.locator('[data-array="p.skills"][value="external"]').check();
    await bind('p.role').fill('Диспетчер сервисной службы');
    await save();
    const manager = (await get('/api/tree')).managers.find(m => m.name === managerName);
    assert.ok(manager.profile.skills.includes('external'));
    await action('new-campaign', manager.id).click();
    await openModal.locator('[name=name]').fill('Заявки на сервис');
    await openModal.locator('[name=template]').selectOption('blank');
    await submit();
    await openModal.waitFor({ state: 'hidden' });
    await bind('c.blocks.dialogue.role').fill('Диспетчер сервисной службы');
    await bind('c.blocks.dialogue.goal').fill('Принимать заявки на обслуживание');
    await bind('c.blocks.dialogue.script').fill('Уточняйте оборудование и срок обслуживания.');
    await save();
    await tab('schema');
    const fields = 'c.blocks.schema.fields';
    await action('add-field', fields).click();
    await bind(fields + '.0.label').fill('Приоритет');
    await bind(fields + '.0.key').fill('priority');
    if (full) {
      await bind(fields + '.0.type').selectOption('enum');
      await bind(fields + '.0.options').fill('плановое, срочное');
    }
    await bind(fields + '.0.ask_in_call').check();
    await bind(fields + '.0.required_for_completion').check();
    await apply();
    await action('add-field', fields).click();
    await bind(fields + '.1.label').fill('Заявки');
    await bind(fields + '.1.key').fill('requests');
    await bind(fields + '.1.type').selectOption('array<object>');
    await sheet.locator(`button[data-act=add-field][data-id="${fields}.1.fields"]`).click();
    await bind(fields + '.1.fields.0.label').fill('Оборудование');
    await bind(fields + '.1.fields.0.key').fill('equipment');
    await bind(fields + '.1.fields.0.ask_in_call').check();
    await bind(fields + '.1.fields.0.required_for_completion').check();
    if (full) {
      await bind(fields + '.1.fields.0.key').fill('machine');
      await sheet.locator(`button[data-act=add-field][data-id="${fields}.1.fields"]`).click();
      const duration=fields+'.1.fields.1';
      await bind(duration+'.label').fill('Длительность');
      await bind(duration+'.key').fill('duration');
      await bind(duration+'.type').selectOption('number');
      await bind(duration+'.unit').fill('ч');
      await bind(duration+'.ask_in_call').check();
      await bind(duration+'.required_for_completion').check();
      await sheet.locator('details.speech-settings summary').last().click();
      await bind(duration+'.unit_aliases').fill('часов, часа');
      await bind(duration+'.confirmation').selectOption('spoken');
    }
    await apply();
    await save();
    await tab('funnel');
    await action('ed-open', 'stages').click();
    await bind('c.blocks.funnel.stages.0').fill(full?'Новая':'Принята');
    if(full){
      await sheet.locator('button[data-act=add-stage]').click();
      await bind('c.blocks.funnel.stages.1').fill('Принята');
    }
    await apply();
    await action('add-rule', 'rules').click();
    await bind('c.blocks.funnel.rules.0.rule_id').fill('needs_priority');
    if(full){
      await bind('c.blocks.funnel.rules.0.when.op').selectOption('eq');
      await bind('c.blocks.funnel.rules.0.when.value').selectOption('плановое');
      await bind('c.blocks.funnel.rules.0.stage').selectOption('Принята');
    }
    await apply();
    await save();
    await tab('knowledge');
    await action('ed-open', 'upload').click();
    await sheet.locator('#file-doc').setInputFiles({
      name: 'Регламент.md', mimeType: 'text/markdown', buffer: Buffer.from('# Регламент\nПроверка каждые 30 дней.'),
    });
    await bind('docs.0.id').waitFor();
    await apply();
    if(full){
      for(const doc of [
        {name:'Часы.csv',mimeType:'text/csv',buffer:Buffer.from('machine,hours\nтрактор,5\nкомбайн,2')},
        {name:'Услуги.json',mimeType:'application/json',buffer:Buffer.from('{"service":"Плановый осмотр"}')},
      ]){
        await action('ed-open', 'upload').click();
        await sheet.locator('#file-doc').setInputFiles(doc);
        await sheet.locator('[data-bind$=".id"]:visible').waitFor();
        await apply();
      }
    }
    await save();
    await tab('tools');
    const tool = 'c.blocks.actions.tools.0';
    await action('add-tool').click();
    await bind(tool + '.id').fill('service_read');
    await bind(tool + '.label').fill('Проверить состояние заявки');
    await bind(tool + '.description').fill('Проверить, есть ли ранее оформленная заявка на обслуживание.');
    await bind(tool + '.url').fill('https://example.invalid/service');
    await bind(tool + '.secret_ref').fill('SERVICE_TEST');
    await bind(tool + '.success_status').fill('ok');
    await sheet.locator(`[data-pair="${tool}.result_paths"][data-column="1"]`).fill('status');
    await apply();
    const write = 'c.blocks.actions.tools.1';
    await action('add-tool').click();
    await bind(write + '.id').fill(full?'reserve':'service_write');
    await bind(write + '.label').fill('оформить заявку на обслуживание');
    await bind(write + '.description').fill('Создать заявку на обслуживание с согласованным приоритетом по просьбе клиента.');
    await bind(write + '.mode').selectOption('write');
    await bind(write + '.url').fill('https://example.invalid/service');
    await bind(write + '.secret_ref').fill('SERVICE_TEST');
    await bind(write + '.success_status').fill('ok');
    if(full){
      await bind(write + '.inputs').fill('priority');
      await sheet.locator(`button[data-act=add-pair][data-id="${write}.params"]`).click();
      await sheet.locator(`[data-pair="${write}.params"][data-column="0"]`).fill('priority');
      await sheet.locator(`[data-pair="${write}.params"][data-column="1"]`).fill('priority');
    }
    await sheet.locator(`[data-pair="${write}.result_paths"][data-column="1"][data-index="0"]`).fill('status');
    await sheet.locator(`[data-pair="${write}.result_paths"][data-column="1"][data-index="1"]`).fill('id');
    await apply();
    await save();
    await action('publish').click();
    await openModal.getByText('Публикация кампании', { exact: true }).waitFor();
    await submit();
    await openModal.waitFor({state:'hidden'});
    const campaign = (await get('/api/tree')).managers.find(m => m.id === manager.id).campaigns[0];
    const draft = await get('/api/campaigns/' + campaign.id);
    const docs = await get('/api/campaigns/' + campaign.id + '/knowledge');
    assert.equal(campaign.published_version, 1);
    assert.equal(draft.template, 'blank');
    assert.equal(draft.blocks.schema.fields[0].key, 'priority');
    assert.equal(draft.blocks.schema.fields[1].type, 'array<object>');
    assert.equal(draft.blocks.schema.fields[1].fields[0].key, full?'machine':'equipment');
    assert.equal(draft.blocks.funnel.rules[0].rule_id, 'needs_priority');
    assert.ok(draft.blocks.funnel.stages.includes('Принята'));
    assert.equal(draft.blocks.actions.tools[0].id, 'service_read');
    assert.equal(draft.blocks.actions.tools[0].label, 'Проверить состояние заявки');
    assert.equal(draft.blocks.actions.tools[1].description, 'Создать заявку на обслуживание с согласованным приоритетом по просьбе клиента.');
    assert.equal(draft.blocks.actions.tools[1].mode, 'write');
    assert.equal(draft.blocks.actions.tools[1].consent_required, true);
    assert.equal(draft.blocks.actions.tools[1].idempotency_header, 'Idempotency-Key');
    assert.equal(docs.documents[0].id, 'Регламент');
    await action('page', '1').click();
    await action('q-import').click();
    await openModal.locator('#q-raw').fill('Предприятие,Телефон,Часовой пояс\nСервис A,+12025550190,UTC\nСервис A,+12025550190,UTC');
    await submit();
    await openModal.getByText('Добавим 1 · Дубли 1 · Ошибки 0', {exact:true}).waitFor();
    await submit();
    await openModal.waitFor({state:'hidden'});
    const queue = await get('/api/campaigns/' + campaign.id + '/queue');
    assert.equal(queue.contacts.length, 1);
    assert.equal(errors.length, 0, errors.join('\n'));
    const result = {manager: manager.name, campaign: campaign.name, published: campaign.published_version,
      schema: draft.blocks.schema.fields.map(f=>f.key), stage: draft.blocks.funnel.stages[0], rule: draft.blocks.funnel.rules[0].rule_id,
      document: docs.documents[0].id, collection: draft.blocks.schema.fields[1].fields.map(f => f.key),
      tools: draft.blocks.actions.tools.map(t => ({id:t.id, mode:t.mode, consent:t.consent_required, idempotency:t.idempotency_header})),
      imported: queue.contacts.length, duplicate: 1,
      uiMutations: true, apiReadsOnly: true, liveExecutor: false, errors};
    if(full){
      await page.addInitScript(()=>{
        navigator.mediaDevices.getUserMedia=async()=>{throw new Error('Synthetic acceptance uses UI text input');};
        const native=WebSocket;
        window.acceptanceEvents=[];
        window.WebSocket=class extends native{
          send(data){
            if(typeof data==='string'){
              const event=JSON.parse(data);
              if(event.type==='playback_done')window.acceptanceEvents.push(event.turn_id);
            }
            return super.send(data);
          }
        };
      });
      await page.goto(base+'/campaign-test?campaign='+campaign.id);
      await page.locator('#toggle').click();
      await page.waitForFunction(()=>window.acceptanceEvents.length===1 && !document.querySelector('#question').disabled,null,{timeout:30000});
      const turns=[];
      for(const input of ['Обслуживание плановое.','Подскажите, как у вас устроен регламент?','Для ремонта нужен трактор на пять часов.','Именно так, устраивает.','Да, ещё одна заявка.','Комбайн понадобится на два часа.','Всё правильно, оставим так.','На этом с оборудованием всё.','Ошибся насчёт длительности первой позиции: семь часов.','Угу, семь часов, именно так.','Забронируйте обслуживание, пожалуйста.','Согласен, оформляйте.','Благодарю, можем завершить разговор.']){
        const before=await page.evaluate(()=>window.acceptanceEvents.length);
        await page.locator('#question').fill(input);
        await page.locator('#question').press('Enter');
        await page.waitForFunction(n=>window.acceptanceEvents.length>n && !document.querySelector('#question').disabled,before,{timeout:30000});
        const answer=await page.locator('#messages article').last().innerText().catch(()=>page.locator('#messages').innerText());
        assert.equal(await page.locator('#messages article').last().locator('small').innerText(),'Менеджер');
        turns.push({input,answer});
        console.log(JSON.stringify({turn:input,answer}));
      }
      const testId=(await page.locator('#test-status').innerText()).split(': ').at(-1);
      const acks=await page.evaluate(()=>window.acceptanceEvents.length);
      await page.locator('#toggle').click();
      await page.waitForFunction(()=>document.querySelector('#test-status').textContent.startsWith('Результат принят'),null,{timeout:90000});
      const data=JSON.parse(await page.locator('#test-data').innerText());
      const item=await get('/api/campaigns/'+campaign.id+'/test-results/'+testId);
      const fields=data.decision.card.fields;
      assert.deepEqual(fields.requests.map(x=>x.duration),[7,2]);
      assert.equal(data.decision.axes.stage,'Принята');
      assert.equal(item.job.state,'done');
      assert.ok(item.materials.proposal);
      const receipts=data.tool_receipts;
      assert.deepEqual(receipts,item.materials.capture.tool_receipts);
      assert.equal(data.job.state,'done');
      assert.ok(receipts.some(r=>r.mode==='read'&&r.outcome==='succeeded'&&r.result?.rows));
      assert.ok(receipts.some(r=>r.mode==='write'&&r.outcome==='succeeded'&&r.external_id?.startsWith('test-')));
      const after=await get('/api/campaigns/'+campaign.id+'/queue');
      assert.equal(after.runs.length,0);
      Object.assign(result,{campaignId:campaign.id,attemptId:testId,turns,acks,card:fields,axes:data.decision.axes,
        testAudioControls:await page.locator('#test-audio audio').count(),providerValid:true,readSuccess:true,mockWriteSuccess:true,liveRuns:0});
    }
    if(process.env.CALL_BOT_UI_REPORT)fs.writeFileSync(process.env.CALL_BOT_UI_REPORT,JSON.stringify(result,null,2)+'\n');
    console.log(JSON.stringify(result));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
