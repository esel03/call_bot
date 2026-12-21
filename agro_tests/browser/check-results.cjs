const {chromium}=require('playwright-core'),assert=require('node:assert/strict'),fs=require('node:fs');
const seed=JSON.parse(require('node:fs').readFileSync('seed.json','utf8')),base=`http://127.0.0.1:${Number(process.env.AGRO_TEST_PORT)}`,url=(screen,cid=seed.campaign)=>base+'/?campaign='+cid+(screen?'&screen='+screen:'');
const checks=[],requests=[],errors=[],geometry=[];
const ok=name=>{checks.push(name);console.log('OK',name)};
const idle=async p=>p.waitForFunction(()=>!document.body.hasAttribute('aria-busy'));
const open=async(p,n,id)=>{await p.goto(url(n,id));await p.waitForSelector('#workspace h1, #notice:not([hidden])');await idle(p);await p.evaluate(()=>document.fonts.ready);};
const el=(p,a,id)=>p.locator(`button[data-act="${a}"]${id!=null?'[data-id="'+id+'"]':''}:visible`).first();
const click=async(p,a,id)=>{await el(p,a,id).click();await idle(p)};
const close=async p=>{await p.keyboard.press('Escape');await p.waitForSelector('dialog[open]',{state:'hidden'});};
async function instrument(b,w=1440){
 const p=await b.newPage({locale:'ru-RU',timezoneId:'America/New_York',viewport:{width:w,height:w<700?844:900},isMobile:w<700,hasTouch:w<700});
 p.setDefaultTimeout(5800);
 p.on('response',r=>{const u=new URL(r.url());if(u.pathname.startsWith('/api/'))requests.push([w,r.request().method(),u.pathname.replace(/[a-f0-9]{32}/g,':id').replace(/\/attempts\/[^/]+/,'/attempts/:id'),r.status(),Array.from(u.searchParams.keys())])});
 p.on('pageerror',e=>errors.push(e.message));
 p.on('request',r=>{if(r.url().startsWith('http')&&new URL(r.url()).origin!==base)errors.push('External request')});
 return p;
}
async function contact(p){
 await open(p,4);await click(p,'attempt',seed.aid);await click(p,'contact-history');
 assert.match(await p.locator('.pager').innerText(),/из 19\b/);
 assert.equal(await p.evaluate(()=>new Set(S.attempts.map(a=>a.contact_id)).size),1);
 await p.screenshot({path:'find-calls-after.png'});
 await click(p,'all-calls');assert.match(await p.locator('.pager').innerText(),/из 153\b/);
 await p.screenshot({path:'all-calls-after.png'});
 ok('Журнал по выбранному контакту — 19, вся кампания — 153');
 await click(p,'ux-next');assert.match(await p.locator('.pager').innerText(),/15–28/);await click(p,'ux-prev');
 await click(p,'ux-logtype','ref');assert.equal(await p.locator('#journalrows tbody tr').count(),2);
 await click(p,'ux-logtype','record');assert.equal(await p.locator('#journalrows tbody tr').count(),3);
 await click(p,'ux-logtype','miss');assert.equal(await p.evaluate(()=>S.attempts.filter(r=>!r.answered_at&&r.ended_at).length>0),true);
 await click(p,'ux-logtype','');await p.fill('#logsearch','Полевое');assert.match(await p.locator('.pager').innerText(),/из 19\b/);
 await click(p,'attempt',seed.aid);await click(p,'ux-tracks');await p.waitForSelector('#tracks .panel');
 await click(p,'compare');assert.equal(await p.locator('#tracks .panel').count(),2);
 assert.equal(await p.evaluate(()=>S.selected.length===2&&S.selected[0].contact_id===S.selected[1].contact_id&&S.selected[0].attempt_id!==S.selected[1].attempt_id),true);
 await click(p,'unselect','1');assert.equal(await p.locator('#tracks .panel').count(),1);
 ok('Пагинация, поиск, отказы, недозвоны, аудио и сравнение двух попыток');
}

async function stats(p){
 let initial=requests.length;
 await open(p);await p.waitForSelector('.metric');
 assert.equal(await p.locator('.metric').count(),7);
 assert.deepEqual(await p.locator('.metric .number').allTextContents(),['78','60','76,9%','01:22','—','0','2']);
 assert.equal(requests.slice(initial).filter(r=>r[2].endsWith('/results')).length,0);
 assert.equal(await p.locator('#overview .ux-table').count(),2);
 const start=requests.length;
 for(let j=0;j<3;j++)for(let i=0;i<7;i++){
   await click(p,'ux-metric',i);
   assert.equal(await el(p,'ux-metric',i).getAttribute('aria-pressed'),'true');
   assert.equal(await p.locator('#plot [d*="NaN"],#plot [d*="undefined"]').count(),0);
 }
 assert.equal(requests.length,start);
 ok('7 показателей и 21 переключение без новых запросов и снимка экспорта');
 for(let days of [7,90,30]){
   await p.selectOption('#days',String(days));await p.waitForSelector('#plot svg');
   assert.equal(await p.locator('.ux-measures tbody tr').count(),days);
 }
 await p.selectOption('#ux-goal',{index:1});await p.waitForSelector('#plot svg');
 assert.notEqual(await p.locator('.ux-biz .number').first().textContent(),'—');
 const goal=await p.inputValue('#ux-goal');
 await click(p,'tree');await click(p,'campaign',seed.rental);await p.waitForSelector('#ux-goal');
 assert.equal(await p.inputValue('#ux-goal'),'');
 await p.selectOption('#ux-goal',{index:1});await p.waitForSelector('.metric');
 assert.match(await p.locator('.ux-biz').innerText(),/Нет обработанных разговоров/);
 await click(p,'tree');await click(p,'campaign',seed.campaign);await p.waitForSelector('#ux-goal');
 assert.equal(await p.inputValue('#ux-goal'),goal);
 ok('У каждой кампании свой целевой этап, пустой знаменатель отличим от нулевой конверсии');
 await click(p,'ux-metric',2);
 await p.locator('#plot svg').focus();await p.keyboard.press('ArrowLeft');
 assert.match(await p.locator('#plot .tooltip').innerText(),/\(\d+\/\d+\)/);
 const expected=await p.evaluate(()=>overviewData.current.series.calls.at(-2));
 await p.keyboard.press('Enter');await p.waitForSelector('#journalrows');
 assert.equal(await p.locator('#journalrows tbody tr').count(),expected);
 await click(p,'ux-home');await p.waitForSelector('.metric');
 await click(p,'ux-formula');await close(p);
 await p.locator('.ux-measures summary').click();await click(p,'ux-day',29);
 assert.equal(await p.locator('#journalrows tbody tr').count(),4);
 ok('Периоды 7, 90 и 30 дней, цель, процент с числителем, клавиатура и переход по дню в другом часовом поясе браузера');
 await open(p,3,seed.blank);await p.waitForSelector('#overview .empty');assert.match(await p.locator('#overview').innerText(),/опубликуйте/);
 await open(p,3,seed.rental);await p.waitForSelector('#plot');
 assert.match(await p.locator('#overview').innerText(),/За выбранный период звонков нет/);
 assert.equal(await p.locator('.metric .delta').first().textContent(),'—');
 await open(p,3);await p.waitForSelector('.metric');
 await click(p,'ux-review');assert.equal(await p.evaluate(()=>S.rows.length),8);
 assert.ok(await p.evaluate(()=>S.rows.every(r=>r.axes.next_action==='manager_review')));
 await click(p,'mode','home');await p.waitForSelector('.metric');
 await click(p,'ux-all');assert.equal(await p.evaluate(()=>S.rows.length),12);
 await click(p,'mode','home');await p.waitForSelector('.metric');
 await click(p,'q-contacts');assert.ok(await p.locator('#check-all').count());assert.equal(await p.locator('dialog[open]').count(),0);
 assert.equal(requests.filter(r=>r[1]!=='GET').length,0);
 ok('Неопубликованная и пустая кампании, нулевая база, на проверке 8 из 12, новый запуск открывает выбор без команд');
}

async function results(p){
 await open(p,3);await click(p,'mode','board');
 assert.equal(await p.locator('.lane').count(),5);
 await click(p,'mode','list');
 assert.equal(await p.locator('.lot-table tbody tr').count(),13);
 const prices=p.locator('.pricebtn:visible');
 assert.equal(await prices.count(),1);
 await prices.first().click();await p.waitForSelector('.utter.focus');
 assert.match(await p.locator('.utter.focus').innerText(),/тринадцать тысяч/);
 assert.equal(await p.locator('dialog[open] audio').count(),2);
 await p.selectOption('#ux-track','1');assert.equal(await p.locator('#ux-audio-1').isVisible(),true);assert.equal(await p.locator('#ux-audio-0').isVisible(),false);
 await p.locator('.utter.focus button').click();assert.equal(await p.locator('#ux-audio-0').isVisible(),true);
 await p.waitForFunction(()=>[...document.querySelectorAll('dialog[open] audio')].some(a=>!a.paused&&a.currentTime>0));
 assert.ok((await p.locator('dialog[open] audio').evaluateAll(nodes=>nodes.find(a=>!a.paused).src)).endsWith('/at-01-3/audio/in'));
 await p.locator('dialog[open] .utter button').first().click();await idle(p);
 await p.waitForFunction(()=>[...document.querySelectorAll('dialog[open] audio')].some(a=>!a.paused&&a.src.endsWith('/out')));
 assert.equal(await p.locator('dialog[open] audio').evaluateAll(nodes=>nodes.filter(a=>!a.paused).length),1);
 await click(p,'ux-calltab','api');assert.match(await p.locator('dialog[open] [data-part=api]').innerText(),/catalog/);
 await close(p);
 assert.equal(await p.evaluate(()=>Array.from(document.querySelectorAll('audio')).every(a=>a.paused)),true);
 ok('Две позиции · ссылка только у подтверждённой цены. Реальный WAV, точная реплика, смена дорожки, API, остановка при закрытии');
 await click(p,'mode','refusals');assert.equal(await p.locator('#rows tbody tr').count(),2);
 await click(p,'refusal',0);assert.ok(await p.locator('dialog[open] p').count());await close(p);
 await click(p,'mode','list');await click(p,'ux-filter');
 const fields=await p.locator('#modal-form [name]').evaluateAll(nodes=>nodes.map(n=>n.name));
 assert.deepEqual(fields.sort(),['q','manager_id','stage','run_id','technical_status','refusal_status','business_outcome','next_action','urgent','incomplete'].sort());
 const values=await p.evaluate(()=>{const r=S.rows.find(x=>x.attempt_id==='at-01-3');return {q:r.enterprise,manager_id:r.manager_id,stage:r.stage,run_id:r.run_id,technical_status:r.technical_status,refusal_status:r.axes.refusal_status,business_outcome:r.axes.business_outcome,next_action:r.axes.next_action,urgent:String(r.urgent),incomplete:String(r.incomplete)}});
 for(const [k,v] of Object.entries(values)){
   let field=p.locator('#modal-form [name="'+k+'"]');
   if(await field.evaluate(e=>e.tagName==='SELECT'))await field.selectOption(v);else await field.fill(v);
 }
 await p.locator('#modal-form button[type=submit]').click();await idle(p);
 assert.equal(await p.evaluate(()=>S.rows.length),1);
 assert.equal(await p.locator('.lot-table tbody tr').count(),2);
 const frozen=await p.evaluate(()=>S.resultSnapshot.version);
 for(let format of ['json','csv']){
   await click(p,'ux-export');
   const [file]=await Promise.all([p.waitForEvent('download'),click(p,'export',format)]);
   const bytes=fs.readFileSync(await file.path());
   if(format==='json'){
     const obj=JSON.parse(bytes.toString());assert.equal(obj.snapshot_version,frozen);assert.equal(obj.cards.length,1);
     assert.deepEqual(obj.cards[0].tables.offers.map(t=>[t.item_id,t.fields.price.value]),[['lot-1',13000],['lot-2',15200]]);
   }else{
     assert.equal(bytes.subarray(0,2).toString(),'PK');assert.ok(bytes.includes(Buffer.from('contacts.csv')));
     fs.writeFileSync('qa-export.zip',bytes);
   }
 }
 await click(p,'mode','home');await p.waitForSelector('.metric');assert.equal(await p.evaluate(()=>S.resultSnapshot.version),frozen);
 await click(p,'mode','list');await click(p,'reset-filters');assert.equal(await p.evaluate(()=>S.rows.length),12);
 ok('10 фильтров вместе, независимый реестр отказов, JSON и ZIP для точного снимка, сохранение его при уходе в обзор');
 const search=p.locator('#search');
 await search.fill('Луговое');assert.ok(await p.locator('#export').isDisabled());
 await p.waitForFunction(()=>S.rows.length===1&&S.rows[0].enterprise==='Луговое');await idle(p);
 await click(p,'ux-urgent');await click(p,'reset-filters');
 await click(p,'result',0);await click(p,'contact-history');assert.match(await p.locator('.pager').innerText(),/из 19\b/);
 await click(p,'all-calls');assert.match(await p.locator('.pager').innerText(),/из 153\b/);
 await click(p,'attempt','at-01-2');assert.equal(await p.locator('dialog[open] audio').count(),0);await close(p);
 ok('Блокировка экспорта до применения поиска, сброс фильтра, карточка результата → 19 → 153, отсутствие источника без аудио');
}

async function faults(p){
 const ctx=p.context();
 await open(p,3);await p.waitForSelector('.metric');
 await ctx.setOffline(true);
 await click(p,'refresh');await p.waitForSelector('#overview [role=alert]');
 assert.equal(await p.locator('#overview .metric').count(),0);
 await ctx.setOffline(false);
 await click(p,'refresh');await p.waitForSelector('.metric');
 await click(p,'mode','list');
 assert.equal(await p.locator('#export').isDisabled(),false);
 await ctx.setOffline(true);await click(p,'refresh');await p.waitForSelector('#results-error');
 assert.equal(await p.locator('#export').isDisabled(),true);
 assert.equal(await p.evaluate(()=>S.resultSnapshot),null);
 await ctx.setOffline(false);await click(p,'retry-results');await p.waitForSelector('.lot-table');
 ok('Отключение сети и повтор чтения обзора и таблицы. Старый экспорт недоступен');
 const cdp=await ctx.newCDPSession(p);
 await cdp.send('Network.enable');
 await cdp.send('Network.emulateNetworkConditions',{offline:false,latency:950,downloadThroughput:-1,uploadThroughput:-1});
 const started=p.waitForRequest(r=>r.url().includes('/statistics?'));
 await click(p,'mode','home');await started;
 await cdp.send('Network.emulateNetworkConditions',{offline:false,latency:0,downloadThroughput:-1,uploadThroughput:-1});
 await click(p,'tree');await click(p,'campaign',seed.rental);
 await p.waitForSelector('.metric');await p.waitForTimeout(1100);
 assert.equal(await p.evaluate(()=>S.c.id===overviewData.campaign_id&&S.c.id),seed.rental);
 assert.equal(await p.locator('.metric .number').first().textContent(),'0');
 await click(p,'tree');await click(p,'campaign',seed.campaign);await p.waitForSelector('.metric');
 assert.equal(await p.locator('.metric .number').first().textContent(),'78');
 await cdp.detach();
 ok('Запаздывающий ответ не подменяет данные новой кампании');
 const before=requests.length;
 await p.evaluate(()=>{const s=document.querySelector('#days');for(let i=0;i<42;i++){s.value=[7,30,90][i%3];s.dispatchEvent(new Event('change',{bubbles:true}));}});
 await p.waitForSelector('.metric');assert.equal(await p.evaluate(()=>overviewData.days),90);
 assert.equal(await p.locator('.ux-measures tbody tr').count(),90);
 await click(p,'mode','list');
 for(let i=0;i<4;i++){await p.fill('#search','<img src=x onerror=alert(1)>');await p.fill('#search','Луговое');await p.fill('#search','Полевое');}
 await p.waitForFunction(()=>S.filters.q==='Полевое');await idle(p);
 assert.equal(await p.locator('.lot-table tbody tr').count(),2);
 assert.equal(await p.locator('img[src=x]').count(),0);
 await click(p,'reset-filters');
 await click(p,'ux-filter');await p.locator('#modal-form [name=q]').fill('<img src=x onerror=alert(1)>');await p.locator('#modal-form button[type=submit]').click();await idle(p);
 assert.equal(await p.locator('img[src=x]').count(),0);assert.match(await p.locator('.filterstrip').innerText(),/img src=x/);
 assert.equal(await p.locator('#export').isDisabled(),true);await click(p,'reset-filters');
 assert.equal(requests.slice(before).filter(r=>r[1]!=='GET').length,0);
 ok('42 быстрые смены периода, поиск с опережением, спецсимволы фильтра, никаких команд');
 const scripts=await p.request.get(base+'/static/app.js');assert.equal(scripts.status(),200);
 const policy=(await p.request.get(base)).headers()['content-security-policy'];
 assert.ok(policy.includes("default-src 'self'")&&policy.includes("frame-ancestors 'none'"));
 for(const f of ['geist-cyrillic','geist-latin','geist-mono-latin','geist-mono-cyrillic']){
   const fn=f+'-wght-normal.woff2',r=await p.request.get(base+'/static/'+fn);
   assert.equal(r.status(),200);assert.equal(r.headers()['content-type'],'font/woff2');
   assert.equal(require('node:crypto').createHash('sha256').update(await r.body()).digest('hex'),{
     'geist-cyrillic':'6894439694946a589d157ece003086960a6a4013d74a813dab7602efdb3d8c09',
     'geist-latin':'19f9c92546aa300c312235e3125af1b81394d8db9a4bc4a425cd5b641d2d54e1',
     'geist-mono-cyrillic':'4866787fc952dbdbd591d6923d67bc21c2d894b93f34ab69d0cdf25d47bfb2df',
     'geist-mono-latin':'684ad5b531f81d43c1e8c7038262d5db7cdc1f68006e04d6c7769efa8d33c8cc'
   }[f]);
 }
 for(const file of ['test.woff2','app.js.woff2','test.ttf','index.html','LICENSE-geist.txt'])assert.equal((await p.request.get(base+'/static/'+file)).status(),404);
 ok('4 шрифта совпадают побайтово, 5 посторонних файлов заблокированы, CSP на месте');
}
async function sizeChecks(b){
 for(const w of [320,390,768,1024,1280,1440]){
   const p=await instrument(b,w);
   const fits=async label=>{
     const v=await p.evaluate(()=>({page:document.documentElement.scrollWidth-document.documentElement.clientWidth,modal:Math.max(0,...Array.from(document.querySelectorAll('dialog[open]')).map(d=>d.scrollWidth-d.clientWidth)),theme:document.documentElement.dataset.theme}));
     geometry.push({w,label,...v});
     assert.ok(v.page<=1&&v.modal<=1,JSON.stringify(geometry.at(-1)));
   };
   await open(p,3);await p.waitForSelector('.metric');
   for(let round=0;round<2;round++){
     if(round){await click(p,'ux-theme');await open(p,3);await p.waitForSelector('.metric');assert.equal(await p.locator('html').getAttribute('data-theme'),'light');}
     await fits('overview');
     await click(p,'ux-metric',3);await click(p,'ux-formula');await fits('formula');await close(p);
     await click(p,'mode','board');await fits('board');
     await click(p,'ux-filter');await fits('filters');await close(p);
     assert.equal(await p.evaluate(()=>document.activeElement.dataset.act),'ux-filter');
     await click(p,'mode','list');await fits('list');
     await p.locator('.pricebtn:visible').first().click();await p.waitForSelector('.utter.focus');await fits('source');await close(p);
     await click(p,'mode','refusals');await fits('refusals');await click(p,'refusal',0);await fits('refusal');await close(p);
     if(w<721){await click(p,'ux-menu');await fits('menu');await p.locator('dialog[open] [data-act=page][data-id="3"]').click();await idle(p);}
     else await click(p,'page',3);
     await p.locator('#journalrows').waitFor();await fits('journal');
     await click(p,'attempt',seed.aid);await fits('call');await click(p,'ux-calltab','api');await fits('api');await close(p);
     await click(p,'tree');await fits('tree');await close(p);
   }
   await p.close();ok('Обе темы, размеры панелей, меню, возврат фокуса · '+w);
 }
}

(async()=>{const browser=await chromium.launch({args:['--disable-background-networking','--mute-audio']});let p;try{
 p=await instrument(browser);
 await contact(p);
 await stats(p);await results(p);await faults(p);await sizeChecks(browser);
 assert.deepEqual(errors,[]);assert.ok(requests.every(a=>a[1]==='GET'));console.log('DONE',checks.length,requests.length);
 }catch(e){if(p){console.log((await p.locator('body').innerText()).slice(0,420));await p.screenshot({path:'qa-error.png'});}throw e}
 finally{fs.writeFileSync('report-qa.json',JSON.stringify({checks,requests,errors,geometry},null,2));await browser.close()}})().catch(e=>{console.error(e);process.exitCode=1});
