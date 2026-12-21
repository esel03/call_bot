// Playwright against the isolated, executor-free SQLite copy only.
const {chromium}=require('playwright-core');
const seed=JSON.parse(require('node:fs').readFileSync('seed.json','utf8')),fs=require('node:fs'),assert=require('node:assert/strict');
const stressMode=process.argv.includes('stress');
const host=`http://127.0.0.1:${Number(process.env.AGRO_TEST_PORT)}`,route=(id,screen=2)=>host+'/?screen='+screen+'&campaign='+id;
const results={checks:[],requests:[],errors:[],overflow:{},importCounts:[]};
const passed=name=>{results.checks.push(name);console.log('OK',name);};
const idle=async p=>{await p.waitForFunction(()=>!document.body.hasAttribute('aria-busy'));};
const action=(p,a,id)=>p.locator('[data-act="'+a+'"]'+(id==null?'':'[data-id="'+id+'"]')).first();
const click=async(p,a,id)=>{await action(p,a,id).click();await idle(p);};
const tab=async(p,id)=>{await click(p,'tab',id);if(id!=='limits')assert.equal(await action(p,'tab',id).getAttribute('aria-pressed'),'true');};
const close=async p=>{await p.keyboard.press('Escape');await p.locator('#dialog[open]').waitFor({state:'hidden'});await idle(p);};
const submit=async(p,double=false)=>{
  const el=p.locator('#modal-form button[type=submit]');
  if(double)await el.evaluate(button=>{button.click();button.click()});else await el.click();
  await idle(p);
};
const title=async(p,expected)=>assert.equal((await p.locator('#dialog-title').textContent()).trim(),expected);
const go=async(p,id=seed.campaign)=>{await p.goto(route(id));await p.locator('.q-main .tabs').waitFor();await idle(p);await p.evaluate(()=>document.fonts.ready);};
const count=(end,kind)=>results.requests.filter(([m,path,s,k])=>m==='POST'&&path.endsWith(end)&&(!kind||k===kind)).length;
const post=async(p,path,fn,code=200)=>{
  const response=p.waitForResponse(r=>new URL(r.url()).pathname.endsWith(path)&&r.request().method()==='POST');
  const [r]=await Promise.all([response,fn()]);await idle(p);assert.equal(r.status(),code);return r;
};
const screen=async(p,k)=>{
  const n=await p.evaluate(()=>Math.max(0,document.documentElement.scrollWidth-window.innerWidth,
     ...[...document.querySelectorAll('dialog[open],dialog[open] .body')].map(e=>e.scrollWidth-e.clientWidth)));
  results.overflow[k]=n;
  if(n>1)results.errors.push('overflow '+k+' '+n);
};
async function page(b,w=1440){
  const p=await b.newPage({viewport:{width:w,height:w<600?844:900},isMobile:w<600,hasTouch:w<600,deviceScaleFactor:1,locale:'ru-RU',timezoneId:'Europe/Moscow'});
  p.setDefaultTimeout(4500);
  p.on('pageerror',err=>results.errors.push(err.name+' '+err.message.slice(0,120)));
  p.on('response',resp=>{
    const url=new URL(resp.url());
    if(!url.pathname.startsWith('/api/'))return;
    const r=resp.request(),data=r.postDataJSON()||{};
    results.requests.push([r.method(),url.pathname.replace(/[a-f0-9]{32}/g,':id'),resp.status(),data.kind||null,Object.keys(data),[...url.searchParams.keys()]]);
  });
  return p;
}
async function visuals(b){
  fs.mkdirSync('queue-visual',{recursive:true});
  for(const w of [390,1440])for(const theme of ['light','dark']){
    const p=await page(b,w);
    await go(p);
    if((await p.evaluate(()=>document.documentElement.dataset.theme||'light'))!==theme)await click(p,'ux-theme');
    assert.equal(await p.evaluate(()=>document.documentElement.dataset.theme||'light'),theme);
    const runs=await p.locator('#run-picker option').count();
    if(runs>2){await p.locator('#run-picker').selectOption({index:runs-2});await idle(p);}
    const shot=async label=>{
      await p.evaluate(()=>{window.scrollTo(0,0);document.activeElement?.blur();});
      await p.mouse.move(0,0);await p.evaluate(()=>document.fonts.ready);
      await p.screenshot({path:'queue-visual/'+theme+'-'+w+'-'+label+'.png',animations:'disabled'});
    };
    await shot('queue');
    await tab(p,'contacts');await shot('contacts');
    await click(p,'q-import');await p.locator('#contact-file').setInputFiles('contacts.csv');await idle(p);
    await post(p,'/import/preview',()=>submit(p));await shot('import-preview');await close(p);
    await tab(p,'delivery');await shot('telephony');await p.close();
  }
  passed('Снимки четырёх состояний в обеих темах при 390 и 1440 px');
}
async function layouts(b){
  for(const w of [320,390,768,1024,1280,1440]){
    const p=await page(b,w);await go(p);
    await screen(p,w+'-queue');
    assert(await action(p,'q-job').count()>0);await click(p,'q-job');
    await screen(p,w+'-job');await close(p);
    await tab(p,'contacts');await screen(p,w+'-contacts');
    await click(p,'q-person');await screen(p,w+'-person');await close(p);
    await click(p,'q-import');await screen(p,w+'-import');
    await p.locator('#contact-file').setInputFiles('contacts.csv');await idle(p);
    const r=await post(p,'/import/preview',()=>submit(p));
    const {accepted,duplicates,errors}=await r.json();results.importCounts.push({accepted,duplicates,errors});
    assert.deepEqual({accepted,duplicates,errors},{accepted:1,duplicates:0,errors:3});
    assert.equal(await p.locator('.q-receipt').count(),4);await screen(p,w+'-preview');
    await p.locator('.q-issues summary').first().click();assert.match(await p.locator('.q-issues[open]').innerText(),/E.164|номер/i);
    await screen(p,w+'-preview-errors');
    await close(p);await tab(p,'delivery');await screen(p,w+'-settings');
    await p.locator('.q-grid .q-details summary').click();await screen(p,w+'-settings-open');
    await tab(p,'limits');await screen(p,w+'-limits');await p.close();
    passed('Экран очереди, контакты, импорт и настройки, '+w+' px');
  }
  assert.equal(count('/commands'),0);assert.equal(count('/import'),0);
  passed('CSV с невалидными номерами проверен на сервере, без создания контактов или запусков');
}
async function interactions(b){
  const p=await page(b);await go(p);
  assert(await p.locator('#run-picker option').count()>=2);
  const original=await p.locator('#run-picker').inputValue();
  const previous=p.waitForResponse(r=>new URL(r.url()).pathname.endsWith('/queue'));
  await p.locator('#run-picker').selectOption({index:1});await previous;await idle(p);
  assert.notEqual(await p.locator('#run-picker').inputValue(),original);
  await p.locator('#run-picker').selectOption(original);await idle(p);assert.equal(await p.locator('#run-picker').inputValue(),original);
  await click(p,'q-job');const card=await p.locator('#dialog').innerText();assert.match(card,/Следующая проверка/);assert.match(card,/Набор не ранее/);
  await click(p,'q-history');assert.equal(await p.locator('#dialog[open]').count(),0);
  assert.equal(new URL(p.url()).searchParams.get('screen'),'4');
  assert(results.requests.some(([m,u,s,k,f,args])=>m==='GET'&&u.endsWith('/attempts')&&s===200&&args.includes('contact_id')));
  assert.equal(await p.locator('#notice').isVisible(),false);
  passed('Смена запуска и переход в журнал из карточки без попытки');
  await go(p);await click(p,'q-contacts');
  assert(await p.locator('[data-contact]:disabled').count()>0);assert(await p.locator('[data-act=q-start]').first().isDisabled());
  await p.locator('#check-all').check();
  assert.equal(await p.locator('[data-contact]:disabled:checked').count(),0);
  const available=await p.locator('[data-contact]:enabled').count();
  assert.equal(await p.locator('[data-contact]:checked').count(),available);
  assert.match(await p.locator('.q-card').innerText(),new RegExp(available+' из '));
  await p.locator('#check-all').uncheck();
  const search=p.locator('#q-find'),first=(await p.locator('[data-contact]:enabled').first().getAttribute('aria-label')).replace('Выбрать ','');
  await search.fill(first);assert.equal(await p.locator('.q-contact-row').count(),1);
  await p.locator('#q-all-filter').check();await search.fill('');assert.equal(await p.locator('[data-contact]:checked').count(),1);
  await search.fill('яяя-нет-такой-строки');await click(p,'q-clear');assert.equal(await p.locator('[data-contact]:checked').count(),1);
  await p.locator('[data-contact]:checked').first().uncheck();
  assert(await p.locator('[data-act=q-start]').first().isDisabled());assert.equal(count('/commands'),0);
  passed('Фильтр и выбор контактов исключают занятых, пустой выбор блокирует запуск');
  await tab(p,'delivery');
  const field=k=>p.locator('[data-bind="c.blocks.delivery.'+k+'"]');
  assert.equal(await p.locator('[data-array$=".days"]').count(),7);
  for(const key of ['did','line_id','timezone','window_start','window_end','evening_start','attempt_limit','limit','busy_minutes','no_answer_minutes','weight'])assert.equal(await field(key).count(),1);
  const busy=await field('busy_minutes').inputValue(),unanswered=await field('no_answer_minutes').inputValue();
  await field('busy_minutes').fill('0');await click(p,'save');
  assert(await field('busy_minutes').evaluate(el=>!el.validity.valid));
  await field('busy_minutes').fill(String(Number(busy)+1));
  assert.equal(await field('no_answer_minutes').inputValue(),unanswered);
  p.once('dialog',d=>d.dismiss());await click(p,'tab','contacts');assert(await field('busy_minutes').isVisible());
  p.once('dialog',d=>d.accept());await tab(p,'contacts');await tab(p,'delivery');
  assert.equal(await field('busy_minutes').inputValue(),busy);await tab(p,'limits');
  assert.equal(await p.locator('#timing input').count(),7);
  await p.locator('[name=stale_seconds]').fill('8');assert(await p.locator('#heartbeat').isVisible());
  if(await action(p,'limit').count()){await click(p,'limit');await title(p,'Лимит ресурса');await close(p);}
  await tab(p,'delivery');await click(p,'q-test');assert(await p.locator('#sample-form').isVisible());assert.equal(count('/commands'),0);
  passed('Окно, повторы, лимиты, отмена несохранённых изменений и безопасный переход к проверке');
  await go(p,seed.blank);await tab(p,'delivery');assert(await action(p,'q-test').isDisabled());
  await tab(p,'contacts');assert.equal(await action(p,'q-start').count(),0);
  passed('Пустая кампания без публикации не запускается');
  await p.close();
}


async function settings(b){
  const p=await page(b);await go(p,seed.rental);await tab(p,'delivery');
  const field=k=>p.locator('[data-bind="c.blocks.delivery.'+k+'"]');
  const before=await (await p.request.get(host+'/api/campaigns/'+seed.rental)).json();
  const original=before.blocks.delivery;
  const save=async expected=>{
    const response=p.waitForResponse(r=>new URL(r.url()).pathname==='/api/campaigns/'+seed.rental&&r.request().method()==='PUT');
    await click(p,'save');const r=await response;assert.equal(r.status(),expected);return r.json();
  };
  await field('timezone').fill('Never/Invalid');
  await save(422);assert(await p.locator('#notice').isVisible());assert.equal(await field('timezone').inputValue(),'Never/Invalid');
  await field('timezone').fill(original.timezone);
  const updated=original.busy_minutes===15?16:15;
  await field('busy_minutes').fill(String(updated));
  const result=await save(200);assert.equal(result.published_version,before.published_version);
  assert.deepEqual(result.blocks.delivery,{...original,busy_minutes:updated});
  assert.equal(await field('busy_minutes').inputValue(),String(updated));
  await field('busy_minutes').fill(String(original.busy_minutes));const restored=await save(200);
  assert.deepEqual(restored.blocks.delivery,original);assert.equal(restored.published_version,before.published_version);
  passed('Сервер отклонил неизвестную зону, изменение интервала занятости сохранилось отдельно от недозвона и публикации, исходный интервал восстановлен');
  await tab(p,'limits');
  const ownerPause=p.locator('#timing [name=pause_minutes]');
  const originalPause=Number(await ownerPause.inputValue()),changed=originalPause===5?6:5;
  await ownerPause.fill(String(changed));
  p.once('dialog',d=>d.dismiss());await p.locator('#timing button[type=submit]').click();await idle(p);
  assert.equal(count('/time'),0);
  for(const n of [changed,originalPause]){
    await ownerPause.fill(String(n));
    p.once('dialog',d=>d.accept());
    const r=await post(p,'/time',()=>p.locator('#timing button[type=submit]').click());
    assert.equal((await r.json()).values.pause_minutes,n);
    assert.equal(Number(await ownerPause.inputValue()),n);
  }
  assert.equal(count('/time'),2);assert.equal(count('/commands'),0);
  passed('Интервалы владельца меняются только после подтверждения, исходное значение восстановлено без создания заданий');
  await p.close();
}

async function stress(b){
  const n=8,replays=12,perClick=16,record=results.stress={tabs:n,clicksPerTab:perClick,replays};
  const get=async(p,id=seed.campaign)=>{const r=await p.request.get(host+'/api/campaigns/'+id+'/queue');assert.equal(r.status(),200);return r.json();};
  const actionURL='/api/campaigns/'+seed.campaign+'/commands';
  const checks=mode=>require('node:child_process').execFileSync(process.env.AGRO_TEST_PYTHON,[require('node:path').join(__dirname,'queue-stress-prepare.py'),mode],{encoding:'utf8'}).trim();
  const openRun=async(p,id)=>{
    await go(p);await tab(p,'contacts');await p.locator('[data-contact="'+id+'"]').check();
    await click(p,'q-start');
    await p.locator('#q-begin').fill(new Date(Date.now()+72*3600000).toISOString().slice(0,16));
    await submit(p);await title(p,'Проверьте запуск');
  };
  const repeatClicks=async p=>{
    const button=p.locator('#modal-form button[type=submit]');
    const arrived=p.waitForResponse(r=>new URL(r.url()).pathname===actionURL&&r.request().method()==='POST');
    await button.evaluate((el,num)=>{for(let i=0;i<num;i++)el.click();},perClick);
    const r=await arrived;await idle(p);return r;
  };
  let p=await page(b),q=await get(p),peer=await get(p,seed.rental);
  const scope=peer.contacts.map(c=>q.contacts.find(v=>v.phone===c.phone));
  assert.equal(scope.length,2);assert(scope.every(c=>c&&!c.blocked));
  await openRun(p,scope[0].contact_id);
  checks('refuse');
  const stale=await repeatClicks(p);assert.equal(stale.status(),409);assert(await p.locator('#dialog-error').isVisible());
  await close(p);await go(p);await tab(p,'contacts');
  for(const c of scope)assert(await p.locator('[data-contact="'+c.contact_id+'"]').isDisabled());
  await p.locator('#check-all').check();assert.equal(await p.locator('[data-contact]:checked:disabled').count(),0);
  await go(p,seed.rental);await tab(p,'contacts');
  assert.equal(await p.locator('[data-contact]:disabled').count(),1);
  assert.equal(await p.locator('[data-contact]:enabled').count(),1);
  q=await get(p);assert.equal(q.runs.length,2);
  passed('Два вида отказа через RefusalStore, повтор и конфликт события, запрет устаревшего запуска, верная область между кампаниями');
  const target=q.contacts.filter(c=>!c.blocked).at(-1).contact_id;
  const pages=await Promise.all([p,...Array.from({length:n-1},()=>page(b))]);
  const compete=async kind=>{
    const before=count('/commands',kind);
    const rs=await Promise.all(pages.map(repeatClicks));
    const winner=rs.findIndex(r=>r.status()===200);
    const statuses=rs.map(r=>r.status()).sort();
    record[kind]=statuses;
    assert.deepEqual(statuses,[200,...Array(n-1).fill(409)]);
    assert.equal(count('/commands',kind)-before,n);
    for(let i=0;i<n;i++)if(i!==winner)assert(await pages[i].locator('#dialog-error').isVisible());
    const r=rs[winner];
    const payload=r.request().postDataJSON(),receipt=await r.json();assert.equal(payload.kind,kind);
    const tokens=await (await p.request.get(host+'/api/tree')).json();
    const send=(data)=>p.request.post(host+actionURL,{headers:{'X-CSRF-Token':tokens.csrf},data});
    const repeated=await Promise.all(Array.from({length:replays},()=>send(payload)));
    for(const x of repeated){assert.equal(x.status(),200);assert.deepEqual(await x.json(),receipt);}
    const mixed=await send({...payload,version:payload.version+1});assert.equal(mixed.status(),409);
    record[kind+'Replay']=repeated.length;record[kind+'ChangedReplay']=mixed.status();
    passed(kind+' · восемь вкладок по 16 подтверждений дали один успех, семь конфликтов и 12 одинаковых квитанций при повторе');
    return receipt;
  };
  await Promise.all(pages.map(p=>openRun(p,target)));
  const created=await compete('start');let after=await get(p);
  assert.equal(after.run_id,created.run_id);assert.equal(after.jobs.length,1);assert.equal(after.jobs[0].contact_id,target);
  assert.equal(after.runs.length,q.runs.length+1);assert.equal(after.contacts.find(c=>c.contact_id===target).active_run_id,created.run_id);
  for(const kind of ['pause','resume','cancel_waiting']){
    await Promise.all(pages.map(async p=>{
      await go(p);assert.equal(await p.locator('#run-picker').inputValue(),created.run_id);
      if(kind==='cancel_waiting'){await click(p,'q-job');await click(p,'q-cancel-slot');}
      else await click(p,kind);
    }));
    const done=await compete(kind);assert.equal(done.run_id,created.run_id);after=await get(p);
    if(kind==='pause')assert.equal(after.state,'paused');
    if(kind==='resume')assert.notEqual(after.state,'paused');
    assert.equal(after.runs.length,q.runs.length+1);
    assert.deepEqual(after.runs.slice(1),q.runs);
  }
  assert.equal(after.jobs[0].state,'cancelled');assert.equal(after.contacts.find(c=>c.contact_id===target).active_run_id,null);
  await Promise.all(pages.map(p=>p.close()));
  checks('audit');passed('Отмена освободила выбранный контакт, другие запуски неизменны, целостность SQLite подтверждена, новых попыток и набора нет');
}


async function changes(b){
  const p=await page(b);await go(p);await tab(p,'contacts');await click(p,'q-import');
  const current=await (await p.request.get(host+'/api/campaigns/'+seed.campaign+'/queue')).json();
  const used=new Set(current.contacts.map(c=>c.phone));
  const digits=Array.from({length:60},(_,i)=>'+120255501'+(99-i)).filter(phone=>!used.has(phone));
  assert(digits.length>=2);
  const a=digits[0],d=digits[1];
  const tsv=['Предприятие\tТелефон','Регрессия А\t'+a,'Регрессия Б\t'+d,'Регрессия А\t'+a,'Неверный номер\tнет номера'].join('\n');
  await p.locator('#q-raw').fill(tsv);
  await p.locator('#modal-form .q-details summary').click();
  await p.locator('#modal-form [name=phone]').fill('Несуществующий столбец');
  await post(p,'/import/preview',()=>submit(p),422);
  assert.match(await p.locator('#dialog-error').innerText(),/сопоставление/);
  assert.equal(await p.locator('#q-raw').inputValue(),tsv);
  assert.equal(count('/import'),0);await p.locator('#modal-form [name=phone]').fill('');
  passed('Неверное сопоставление колонок возвращает 422, введённый текст и форма сохранены');
  const review=await post(p,'/import/preview',()=>submit(p));
  const preview=await review.json();assert.deepEqual([preview.accepted,preview.duplicates,preview.errors],[2,1,1]);
  assert.deepEqual(review.request().postDataJSON().mapping,{phone:'Телефон',enterprise:'Предприятие'});
  assert.equal(review.request().postDataJSON().source,'paste');assert.equal(count('/import'),0);
  await p.locator('#modal-form select[name=enterprise]').selectOption('');
  assert(await p.locator('#q-map-note').isVisible());assert.match(await p.locator('#modal-form button[type=submit]').innerText(),/Проверить строки/);
  await p.locator('#modal-form select[name=enterprise]').selectOption('Предприятие');assert(await p.locator('#q-receipt').isVisible());
  await p.getByRole('button',{name:'Исправить',exact:true}).click();await idle(p);
  assert.equal(await p.locator('#q-raw').inputValue(),tsv);
  const validated=await post(p,'/import/preview',()=>submit(p));
  const importID=(await validated.json()).import_id;
  assert.equal(count('/import'),0);assert.equal(count('/commands'),0);
  const receipt=await post(p,'/import',()=>submit(p,true));assert.equal(receipt.request().postDataJSON().import_id,importID);
  assert.equal(count('/import'),1);const ids=(await receipt.json()).contact_ids;
  assert.equal(ids.length,2);
  const picked=await p.locator('[data-contact]:checked').evaluateAll(nodes=>nodes.map(el=>Number(el.dataset.contact)));
  assert.deepEqual(picked,ids);
  passed('TSV, предпросмотр 2/1/1, контроль сопоставления, возврат, один импорт после двойного подтверждения, выборка по квитанции');
  const before=count('/commands','start');await click(p,'q-start');
  await p.locator('#q-begin').fill('2020-01-02T08:30');await submit(p);assert(await p.locator('#dialog-error').isVisible());assert.equal(count('/commands','start'),before);
  const begin=new Date(Date.now()+72*3600000).toISOString().slice(0,16),end=new Date(Date.now()+96*3600000).toISOString().slice(0,16);
  await p.locator('#q-begin').fill(begin);await p.locator('#q-end').fill(end);await submit(p);await title(p,'Проверьте запуск');
  assert.match(await p.locator('#dialog').innerText(),/Europe\/Moscow/);assert.equal(count('/commands','start'),before);
  await p.getByRole('button',{name:'Назад',exact:true}).click();await idle(p);assert.equal(await p.locator('#q-begin').inputValue(),begin);
  await submit(p);await title(p,'Проверьте запуск');assert.equal(count('/commands','start'),before);
  const started=await post(p,'/commands',()=>submit(p,true));
  const payload=started.request().postDataJSON();assert.equal(payload.kind,'start');assert.deepEqual(payload.contact_ids,ids);
  assert.equal(payload.starts_at,new Date(begin+':00+03:00').toISOString());assert.equal(payload.ends_at,new Date(end+':00+03:00').toISOString());
  assert.equal(count('/commands','start')-before,1);
  const run=(await started.json()).run_id;
  assert.equal(await p.locator('#run-picker').inputValue(),run);assert.equal(await p.locator('[data-act=q-job]').count(),2);
  passed('Предпросмотр без старта, запрет прошедшей даты, чёткая зона браузера, одна команда с точной выборкой после двойного клика');
  const stale=await page(b);await go(stale);await click(stale,'pause');
  await click(p,'pause');await title(p,'Приостановить работу');await close(p);
  const n=count('/commands','pause');await click(p,'pause');
  assert.equal(await p.locator('#modal-form select[name=level]').inputValue(),'run');
  const paused=await post(p,'/commands',()=>submit(p,true));
  assert.equal(count('/commands','pause'),n+1);assert.equal(paused.request().postDataJSON().run_id,run);assert.equal(paused.request().postDataJSON().level,'run');
  await post(stale,'/commands',()=>submit(stale),409);assert(await stale.locator('#dialog-error').isVisible());assert(await stale.locator('#dialog[open]').isVisible());
  await stale.close();
  await click(p,'resume');const resumed=await post(p,'/commands',()=>submit(p));
  assert.equal(resumed.request().postDataJSON().run_id,run);assert.equal(resumed.request().postDataJSON().level,'run');
  passed('Пауза только выбранного запуска, реальный конфликт 409 в другой вкладке, возобновление');
  await click(p,'q-job');await click(p,'q-cancel-slot');await close(p);assert.equal(count('/commands','cancel_waiting'),0);
  await click(p,'q-job');await click(p,'q-cancel-slot');const canceled=await post(p,'/commands',()=>submit(p));
  assert.equal(canceled.request().postDataJSON().kind,'cancel_waiting');assert.equal(canceled.request().postDataJSON().run_id,run);
  assert.equal(count('/commands','cancel_waiting'),1);
  const q=await (await p.request.get(host+'/api/campaigns/'+seed.campaign+'/queue')).json();
  assert.equal(q.jobs.filter(x=>x.state==='waiting').length,1);assert.equal(q.jobs.filter(x=>['cancelled','canceled'].includes(x.state)).length,1);
  passed('Отмена одного ожидающего задания только после подтверждения, второе задание сохранено');
  await p.close();
}
(async()=>{
  const b=await chromium.launch({args:['--disable-background-networking']});
  try{
    const selected=process.argv.slice(2);
    for(const fn of [visuals,layouts,interactions,settings,changes,stress])if((!selected.length&&fn!==stress)||selected.includes(fn.name))await fn(b);
    assert.deepEqual(results.errors,[]);
  }catch(e){results.errors.push(e.name+' '+e.message.slice(0,240));throw e;}
  finally{
    await b.close();fs.writeFileSync(stressMode?'queue-stress.json':process.argv.length>2?'queue-partial.json':'queue-qa.json',JSON.stringify(results,null,2));console.log('Обезличенные запросы',results.requests.length,'замечания',results.errors.length);
  }
})().catch(err=>{console.error(err);process.exitCode=1;});
