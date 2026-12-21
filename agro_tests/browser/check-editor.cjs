// Run via run.py, using an isolated copy with no executor.
const {chromium}=require('playwright-core');
const seed=JSON.parse(require('node:fs').readFileSync('seed.json','utf8')),fs=require('node:fs'),assert=require('node:assert/strict');
const base=`http://127.0.0.1:${Number(process.env.AGRO_TEST_PORT)}`, route=id=>base+'/?screen=1&campaign='+id;
const results={checks:[],api:[],errors:[],widths:{}};
const passed=name=>{results.checks.push(name);console.log('OK',name)};
const sanitized=path=>path.replace(/[a-f0-9]{32}/g,':id');
const idle=async p=>{await p.waitForFunction(()=>!document.body.hasAttribute('aria-busy'));};
const action=(p,a,id)=>p.locator((["new-campaign","manager"].includes(a)?"#workspace ":"")+'[data-act="'+a+'"]'+(id==null?'':'[data-id="'+id+'"]')).first();
const bind=(p,k)=>p.locator('[data-bind="'+k+'"]');
const click=async(p,a,id)=>{await action(p,a,id).click();await idle(p);};
const tab=async(p,k)=>{await click(p,'tab',k);if(k!=='simulate')assert.equal(await action(p,'tab',k).getAttribute('aria-pressed'),'true');};
const detail=p=>p.locator('#ed-detail[open]');
const close=async p=>{await p.keyboard.press('Escape');await p.locator('#ed-detail[open],#dialog[open]').waitFor({state:'hidden'});await idle(p);};
async function disclosure(p,id){
  const n=p.locator('[data-ed-details="'+id+'"]');if(!await n.evaluate(v=>v.open))await n.locator('> summary').click();
}
const go=async(p,id)=>{await p.goto(route(id));await p.locator('#ed-status').waitFor();await idle(p);await p.evaluate(()=>document.fonts.ready);};
const status=async(p,method,path,fn,code=200)=>{
  const wait=p.waitForResponse(r=>new URL(r.url()).pathname===path&&r.request().method()===method);
  const [r]=await Promise.all([wait,fn()]);await idle(p);assert.equal(r.status(),code,method+' '+sanitized(path));return r;
};
const double=async loc=>loc.evaluate(el=>{el.click();el.click()});
const get=async(p,path)=>{let r=await p.request.get(base+path);assert.equal(r.status(),200);return r.json();};
const count=(type,end)=>results.api.filter(x=>x[0]===type&&x[1].endsWith(end)).length;
async function page(b,w=1440){
  const p=await b.newPage({viewport:{width:w,height:w<600?844:900},isMobile:w<600,hasTouch:w<600,deviceScaleFactor:1,locale:'ru-RU',timezoneId:'Europe/Moscow'});
  p.setDefaultTimeout(4500);
  p.on('pageerror',err=>results.errors.push(err.message));
  p.on('response',resp=>{
    const url=new URL(resp.url());
    if(!url.pathname.startsWith('/api/'))return;
    const r=resp.request(),fields=Object.keys(r.postDataJSON()||{});
    results.api.push([r.method(),sanitized(url.pathname),resp.status(),fields]);
  });
  return p;
}
async function responsive(b){
  for(const w of [320,390,768,1024,1280,1440]){
    const p=await page(b,w);await go(p,seed.campaign);const dims={};
    for(const k of ['dialogue','knowledge','schema','funnel','tools']){
      if(k!=='dialogue')await tab(p,k);
      if(process.argv.includes('--responsive')&&[390,1440].includes(w)&&['dialogue','knowledge'].includes(k))await p.screenshot({path:'editor-'+k+'-'+w+'.png',animations:'disabled'});
      const dim=await p.evaluate(()=>{
        const rect=s=>{const el=document.querySelector(s);if(!el)return null;const {x,y,width,height}=el.getBoundingClientRect();return [x,y,width,height].map(v=>Math.round(v*100)/100)};
        return {overflow:document.documentElement.scrollWidth-innerWidth,primary:rect('.ed-primary>.box'),tabs:rect('.ed-nav .tabs'),title:rect('#workspace h1'),rail:rect('.ed .rail>.box')};
      });dims[k]=dim;
      if(dim.overflow>1)results.errors.push('overflow '+w+' '+k+' '+dim.overflow);
      if(k==='schema'||k==='tools'){
        await click(p,k==='schema'?'add-field':'add-tool');
        await detail(p).waitFor();
        const over=await detail(p).evaluate(el=>el.scrollWidth-el.clientWidth);
        if(over>1)results.errors.push('modal overflow '+w+' '+k+' '+over);
        await close(p);
      }
    }
    const checkExtra=async label=>{
      const over=await p.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
      if(over>1)results.errors.push('overflow '+w+' '+label+' '+over);
    };
    await tab(p,'simulate');await checkExtra('simulate');
    await tab(p,'dialogue');await disclosure(p,'branches');await disclosure(p,'settings');await checkExtra('advanced');
    await click(p,'manager',seed.manager);await checkExtra('profile');
    results.widths[w]=dims;await p.close();
  }
  passed('Пять вкладок и модалки на шести ширинах');
}
async function controls(p,tree){
  await go(p,seed.campaign);
  assert(await action(p,'save').isDisabled());
  await disclosure(p,'branches');await click(p,'add-pair','c.blocks.dialogue.branches');
  await click(p,'save');await p.locator('#notice:not([hidden])').waitFor();
  assert.equal(count('PUT','/:id'),0);
  p.once('dialog',d=>d.dismiss());await click(p,'tab','knowledge');
  assert.equal(await action(p,'tab','dialogue').getAttribute('aria-pressed'),'true');
  p.once('dialog',d=>d.accept());await tab(p,'knowledge');
  passed('Ветки, неполная пара и отказ от потери ввода');
  const hits=p.locator('#ed-hits .ed-row'),n=await hits.count();assert(n>0);
  await p.fill('#ed-search','ячмень');assert.equal(await hits.count(),1);
  await p.locator('#ed-hits button').first().click();await detail(p).waitFor();
  const doc=p.locator('#ed-form textarea').first(),old=await doc.inputValue();await doc.fill('Отмена');await close(p);
  assert.equal(await p.inputValue('#ed-search'),'ячмень');
  assert(await p.locator('#ed-hits button').first().evaluate(el=>el===document.activeElement));
  await p.locator('#ed-hits button').first().click();assert.equal(await doc.inputValue(),old);await close(p);
  await p.fill('#ed-search','');await click(p,'ed-open','upload');
  await p.setInputFiles('#file-doc',{name:'control.zip',mimeType:'application/zip',buffer:Buffer.from('x')});
  await p.locator('#ed-error:not(:empty)').waitFor();
  await p.setInputFiles('#file-doc',{name:'control.txt',mimeType:'text/plain',buffer:Buffer.from('Пример загрузки')});
  await p.locator('#ed-form textarea').waitFor();assert.equal(await p.locator('#ed-form textarea').inputValue(),'Пример загрузки');
  await close(p);assert.equal(await hits.count(),n);
  await click(p,'ed-open','upload');await click(p,'add-doc');await detail(p).waitFor();
  await p.locator('#ed-form [data-bind$=".id"]').fill('manual');await close(p);
  assert.equal(await hits.count(),n);assert(await action(p,'save').isDisabled());
  await click(p,'ed-open','upload');
  await p.evaluate(()=>document.addEventListener('change',()=>document.querySelector('#ed-detail').requestClose(),{once:true}));
  await p.setInputFiles('#file-doc',{name:'cancel.txt',mimeType:'text/plain',buffer:Buffer.from('Отменённая загрузка')});
  await idle(p);assert.equal(await hits.count(),n);assert(await action(p,'save').isDisabled());
  passed('Закрытие панели во время чтения файла не добавляет отменённый документ');
  await disclosure(p,'search');await p.fill('#search-doc input[name=query]','объём');
  await status(p,'POST','/api/campaigns/'+seed.campaign+'/knowledge/search',()=>p.locator('#search-doc button').click());
  await p.locator('#matches h3').waitFor();
  passed('Локальный и серверный поиск, неверный формат, загрузка, ручное добавление, отмена и фокус');
  await tab(p,'schema');
  const list=p.locator('.ed-primary .ed-row'),first=list.first().locator('strong');
  const label=await first.textContent();await list.first().locator('button').click();
  await p.locator('#ed-form [data-bind$=".label"]').first().fill('Отмена');await close(p);assert.equal(await first.textContent(),label);
  await list.first().locator('button').click();await click(p,'delete-field');await p.locator('#dialog[open]').waitFor();
  assert.match(await p.locator('#dialog').innerText(),/Зависимости/);await p.keyboard.press('Escape');await detail(p).waitFor();await close(p);
  await p.locator('.ed-primary [data-act="add-field"][data-id$=".fields"]:not([data-id="c.blocks.schema.fields"])').first().click();
  await detail(p).waitFor();await p.locator('#ed-form select[data-bind$=".type"]').first().selectOption('enum');
  await p.locator('#ed-form [data-bind$=".options"]').first().fill('А, Б');await close(p);
  await click(p,'add-field','c.blocks.schema.fields');await p.locator('#ed-form select[data-bind$=".type"]').first().selectOption('array<object>');
  await p.locator('#ed-form [data-act="add-field"]').first().click();assert.equal(await p.locator('#ed-form [data-bind$=".label"]').count(),2);await close(p);
  assert(await action(p,'save').isDisabled());passed('Поля 1:1 и 1:N, смена типа, отмена, зависимости удаления');
  await tab(p,'funnel');await click(p,'add-rule','rules');await detail(p).waitFor();
  await p.locator('#ed-form [data-bind$=".rule_id"]').fill('custom_draft');await close(p);
  await click(p,'ed-open','stages');const stages=p.locator('#ed-form [data-bind*=".stages."]');const countStages=await stages.count();
  await click(p,'add-stage');assert.equal(await stages.count(),countStages+1);await close(p);
  await disclosure(p,'refusal');await click(p,'add-rule','triggers');await detail(p).waitFor();await close(p);
  assert(await action(p,'save').isDisabled());passed('Переходы, этапы воронки, отложенные действия и отмена');
  await tab(p,'tools');await click(p,'add-tool');await detail(p).waitFor();
  await p.locator('#ed-form [data-bind$=".mode"]').selectOption('write');
  const consent=p.locator('#ed-form [data-bind$=".consent_required"]');assert(await consent.isChecked()&&await consent.isDisabled());
  await p.locator('#ed-form [data-bind$=".url"]').fill('некорректный адрес');await click(p,'ed-apply');assert(await detail(p).isVisible());
  await close(p);await click(p,'add-knowledge-tool');await detail(p).waitFor();await click(p,'time-on');await p.locator('#ed-form [data-bind$=".time.date"]').waitFor();await close(p);
  assert(await action(p,'save').isDisabled());passed('REST, обязательное согласие на запись, валидация URL, CSV и расписание');
  await disclosure(p,'versions');await click(p,'reassign');await p.locator('#dialog[open]').waitFor();assert.match(await p.locator('#dialog').innerText(),/Права/);await close(p);
  await tab(p,'simulate');await p.locator('#sample-form').waitFor();
  assert.equal(await action(p,'training-list').count(),tree.studio.training?1:0);
  assert.equal(await action(p,'q-browser-call').count(),0);
  await tab(p,'dialogue');await click(p,'manager',seed.manager);
  await bind(p,'p.identity.name').waitFor();
  const mgr=tree.managers.find(m=>m.id===seed.manager);
  for(const k of ['dids','skills']){
    const selected=await p.locator('[data-array="p.'+k+'"]:checked').evaluateAll(nodes=>nodes.map(el=>el.value).sort());
    assert.deepEqual(selected,[...mgr.profile[k]].sort());
  }
  passed('Публикация и черновик разделены, смена менеджера, навыки, номера и ограничения стенда');
}

async function mutation(p,b){
  await click(p,'new-campaign',seed.manager);await p.locator('#dialog[open]').waitFor();
  await p.fill('#modal-form [name=name]','Браузерная проверка редактора');
  await p.selectOption('#modal-form [name=template]','agro');
  const create='/api/managers/'+seed.manager+'/campaigns';
  const submitted=await status(p,'POST',create,()=>double(p.locator('#modal-form [type=submit]')));
  const cid=(await submitted.json()).id;assert(cid&&!Object.values(seed).includes(cid));
  assert.equal(count('POST','/campaigns'),1);
  const cpath='/api/campaigns/'+cid,role='c.blocks.dialogue.role',goal='c.blocks.dialogue.goal';
  await bind(p,role).waitFor();assert(await action(p,'tab','simulate').isDisabled());
  await disclosure(p,'settings');
  const name=bind(p,'c.name');const original=await name.inputValue();
  await name.fill('   ');await status(p,'PUT',cpath,()=>click(p,'save'),422);
  assert(await p.locator('#notice').isVisible());assert.equal(await name.inputValue(),'   ');
  await name.fill(original);await bind(p,role).fill('Проверка роли в черновике');
  const stale=await page(b);await go(stale,cid);
  await bind(stale,role).fill('Конкурирующий ввод');
  await status(p,'PUT',cpath,()=>double(action(p,'save')));
  assert.equal(count('PUT','/:id'),2);
  await status(stale,'PUT',cpath,()=>click(stale,'save'),409);
  assert.equal(await bind(stale,role).inputValue(),'Конкурирующий ввод');
  assert.match(await stale.locator('#notice').innerText(),/Обновите/);await stale.close();
  await go(p,cid);assert.equal(await bind(p,role).inputValue(),'Проверка роли в черновике');
  passed('Создание, двойное нажатие, 422 и 409 на двух реальных вкладках, сохранение и перечитывание');
  await tab(p,'knowledge');await click(p,'ed-open','upload');await click(p,'add-doc');
  await p.locator('#ed-form [data-bind$=".id"]').fill('manual');await p.locator('#ed-form textarea').fill('Срок доставки согласуем отдельно.');
  await click(p,'ed-apply');await status(p,'POST',cpath+'/knowledge',()=>click(p,'save'));
  await go(p,cid);await tab(p,'knowledge');assert.match(await p.locator('#ed-hits').innerText(),/Срок доставки/);await tab(p,'dialogue');
  passed('Изменение базы знаний сохраняется отдельно от черновика');
  const preview=async()=>{
    const r=await status(p,'POST',cpath+'/preview',()=>click(p,'publish'));const data=await r.json();assert(data.token);
    await p.locator('#dialog[open]').waitFor();assert.match(await p.locator('#dialog').innerText(),/Затронутые задания/);
    assert.match(await p.locator('#dialog').innerText(),/Изменения/);return data.token;
  };
  const publish=async()=>{
    const token=await preview(),prev=count('POST','/publish');
    const r=await status(p,'POST',cpath+'/publish',()=>double(p.locator('#modal-form [type=submit]')));
    const body=r.request().postDataJSON();assert(body.token===token,'Предпросмотр не связан с публикацией');assert(/^[a-f\d-]{36}$/.test(body.command_id));
    assert.equal(count('POST','/publish'),prev+1);return (await r.json()).published_version;
  };
  await preview();await close(p);assert.equal(count('POST','/publish'),0);assert(!(await get(p,cpath)).published_version);
  const originalGoal=await bind(p,goal).inputValue();
  const v1=await publish();assert(v1>0);
  await bind(p,goal).fill('Уточнить условия новой поставки.');
  await status(p,'PUT',cpath,()=>click(p,'save'));
  const v2=await publish();assert(v2>v1);
  passed('Отмена предпросмотра, diff, связь token и command_id, две версии без двойной публикации');
  await disclosure(p,'versions');
  p.once('dialog',d=>d.dismiss());await click(p,'restore-draft',String(v1));assert.equal(count('POST','/restore-draft'),0);
  p.once('dialog',d=>d.accept());await status(p,'POST',cpath+'/restore-draft',()=>click(p,'restore-draft',String(v1)));
  assert.equal(await bind(p,goal).inputValue(),originalGoal);assert.equal((await get(p,cpath)).published_version,v2);
  passed('Отмена и восстановление прежней версии без изменения публикации');
  await stress(p,b,cid);
}
async function stress(p,b,cid){
  const cpath='/api/campaigns/'+cid,script='c.blocks.dialogue.script',role='c.blocks.dialogue.role';
  const marker='Проверка правок <b>одного</b> редактора. '+('Длинное русское название без разделителей '.repeat(5)).trim();
  const before=await get(p,cpath),v0=before.published_version;
  await bind(p,script).fill(marker);
  const numberOfChanges=()=>results.api.filter(x=>x[0]!=='GET').length;
  const start=numberOfChanges();
  for(let i=0;i<3;i++){
    await tab(p,'schema');await click(p,'add-field');await p.locator('#ed-form [data-bind$=".label"]').fill('Поле '+i);await close(p);
    await tab(p,'funnel');await click(p,'add-rule','rules');await close(p);
    await tab(p,'tools');await click(p,'add-tool');await close(p);
    await tab(p,'dialogue');await click(p,'ux-theme');assert.equal(await bind(p,script).inputValue(),marker);
    assert(!(await action(p,'save').isDisabled()));
  }
  for(const operation of [
    ()=>click(p,'manager',seed.manager),
    ()=>click(p,'page','1'),
    ()=>click(p,'ux-sim'),
    ()=>click(p,'tab','knowledge'),
    async()=>{await click(p,'tree');await click(p,'campaign',seed.rental);}
  ]){
    let asked=false;
    p.once('dialog',async d=>{asked=true;await d.dismiss()});await operation();assert(asked);
    assert.equal(new URL(p.url()).searchParams.get('campaign'),cid);
    assert.equal(await bind(p,script).inputValue(),marker);
  }
  assert.equal(numberOfChanges(),start);
  assert.equal((await get(p,cpath)).version,before.version);
  passed('Три цикла вкладок, смены темы и девять отмен без потери черновика или записи в БД');
  passed('Пять отказов от перехода сохраняют контекст и ввод');
  const burst=loc=>loc.evaluate(el=>{for(let i=0;i<20;i++)el.click()});
  const firstVersion=(await get(p,cpath)).version;
  await status(p,'PUT',cpath,()=>burst(action(p,'save')));
  const saved=await get(p,cpath);
  assert.equal(saved.version,firstVersion+1);assert.equal(saved.blocks.dialogue.script,marker);
  await tab(p,'knowledge');await p.locator('#ed-hits button').first().click();await detail(p).waitFor();
  await p.locator('#ed-form textarea').fill('Изменение только в черновике');await click(p,'ed-apply');
  await click(p,'ed-open','upload');await click(p,'add-doc');await p.locator('#ed-form textarea').fill('Отменённая запись');await close(p);
  assert.match(await p.locator('#ed-hits').innerText(),/Изменение только в черновике/);assert(!(await action(p,'save').isDisabled()));
  assert.doesNotMatch(await p.locator('#ed-hits').innerText(),/Отменённая запись/);
  p.once('dialog',d=>d.dismiss());await click(p,'tab','schema');assert.match(await p.locator('#ed-hits').innerText(),/Изменение только в черновике/);
  p.once('dialog',d=>d.accept());await tab(p,'dialogue');assert.equal(await bind(p,script).inputValue(),marker);
  assert(!(await get(p,cpath+'/knowledge')).documents.some(d=>d.content.includes('только в черновике')));
  passed('Повторное сохранение двадцатью нажатиями и раздельная отмена правок документов');
  const parallel=await page(b);await go(parallel,cid);
  const preview=await status(p,'POST',cpath+'/preview',()=>burst(action(p,'publish')));
  const previewData=await preview.json();assert(previewData.token);await p.locator('#dialog[open]').waitFor();
  await bind(parallel,role).fill('Изменение из второго окна');await status(parallel,'PUT',cpath,()=>click(parallel,'save'));
  const published=count('POST','/publish'),submit=p.locator('#modal-form [type=submit]');
  const stale=await status(p,'POST',cpath+'/publish',()=>burst(submit),409);
  assert.equal(count('POST','/publish'),published+1);
  assert(stale.request().postDataJSON().token===previewData.token);
  assert.match(await p.locator('#dialog-error').innerText(),/Обновите/);
  assert.equal((await get(p,cpath)).published_version,v0);
  await close(p);await go(p,cid);assert.equal(await bind(p,role).inputValue(),'Изменение из второго окна');
  await parallel.close();
  passed('Устаревший предпросмотр после сохранения в другом окне заблокирован ответом 409 без смены публикации');
  const fresh=await status(p,'POST',cpath+'/preview',()=>burst(action(p,'publish')));
  const ticket=(await fresh.json()).token;assert(ticket&&ticket!==previewData.token);
  const pub=await status(p,'POST',cpath+'/publish',()=>burst(submit));
  const command=pub.request().postDataJSON();assert(command.token===ticket);
  assert(command.command_id!==stale.request().postDataJSON().command_id);
  assert.equal(count('POST','/publish'),published+2);assert.equal((await get(p,cpath)).published_version,v0+1);
  passed('Свежий предпросмотр и новая команда после конфликта, двадцать нажатий дают одну публикацию');
}
async function alternatives(p){
  await go(p,seed.rental);await tab(p,'schema');assert(await p.locator('.ed-primary').getByText(/1:N/).count()>0);
  await go(p,seed.blank);assert(await action(p,'tab','simulate').isDisabled());await tab(p,'funnel');await click(p,'add-rule','rules');
  assert.match(await p.locator('#notice').innerText(),/Сначала добавьте поле/);
  await tab(p,'schema');await click(p,'add-field');await p.locator('#ed-form [data-bind$=".label"]').fill('Пункт выдачи');await p.locator('#ed-form [data-bind$=".key"]').fill('office');
  await click(p,'ed-apply');assert.match(await p.locator('.ed-primary').innerText(),/Пункт выдачи/);
  await tab(p,'funnel');await click(p,'add-rule','rules');await detail(p).waitFor();
  assert.equal(await p.locator('#ed-form [data-bind$=".when.field"]').inputValue(),'office');await close(p);
  assert(!(await action(p,'save').isDisabled()));
  p.once('dialog',d=>d.accept());await tab(p,'knowledge');
  passed('Прокат, пустая схема, защита неопубликованной версии и новое поле в условии');
}
(async()=>{
  const b=await chromium.launch({args:['--disable-background-networking']});
  let p;
  try{
    p=await page(b);
    const tree=await get(p,'/api/tree');
    assert(!tree.studio.browser_phone&&!tree.studio.training&&!tree.studio.stock,'Нужен изолированный стенд');
    assert(tree.managers.some(m=>m.id===seed.manager&&m.campaigns.some(c=>c.id===seed.campaign)));
    if(!process.argv.includes('--responsive')){
      await controls(p,tree);
      await mutation(p,b);
      await alternatives(p);
    }
    await responsive(b);
    assert.equal(results.api.filter(r=>/\/(dialogue|commands|browser-phone|voice|transcribe)(\/|$)/.test(r[1])).length,0);
    assert.deepEqual(results.errors,[]);
    passed('Без команд телефонии, внешних запросов модели, переполнений и ошибок страницы');
  }catch(e){
    results.failure=e.message.split('\n')[0];console.error(e.message.slice(0,700),e.stack?.split('\n').filter(l=>l.includes('check-editor')).join('\n'));
    if(p){await p.screenshot({path:'editor-failure.png'}).catch(()=>{});console.error(await p.locator('#notice,#dialog-error,#ed-error').allTextContents().catch(()=>[]));}
    process.exitCode=1;
  }finally{fs.writeFileSync(process.argv.includes('--responsive')?'editor-geometry.json':'editor-qa.json',JSON.stringify(results,null,2));await b.close();}
})();
