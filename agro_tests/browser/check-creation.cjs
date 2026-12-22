const {chromium}=require('playwright-core'),assert=require('node:assert/strict'),fs=require('node:fs');
const base=`http://127.0.0.1:${Number(process.env.AGRO_TEST_PORT)}`;
(async()=>{
 const b=await chromium.launch({args:['--disable-background-networking']});
 try{
   const p=await b.newPage({viewport:{width:320,height:844},isMobile:true,hasTouch:true,locale:'ru-RU'});
   p.setDefaultTimeout(5000);
   const failures=[],commands=[],checks=[];
   const ok=s=>{checks.push(s);console.log('OK',s)};
   p.on('pageerror',err=>failures.push(err.message));
   p.on('request',r=>{if(r.method()==='POST'&&r.url()===base+'/api/managers')commands.push(r.postDataJSON().command_id)});
   const idle=()=>p.waitForFunction(()=>!document.body.hasAttribute('aria-busy'));
   const click=async selector=>{await p.locator(selector+':visible').first().click();await idle()};
   const fits=async label=>{
     const overflow=await p.evaluate(()=>Math.max(0,document.documentElement.scrollWidth-window.innerWidth,
       ...[...document.querySelectorAll('dialog[open]')].map(e=>e.scrollWidth-e.clientWidth)));
     assert.ok(overflow<=1,label+' '+overflow);
   };
   await p.goto(base);await p.locator('.welcome').waitFor();
   await fits('welcome');
   await click('#workspace [data-act=templates]');await fits('templates');
   await click('[data-act=template-new][data-id=blank]');await fits('new');
   ok('Пустое пространство и библиотека шаблонов на 320 px');
   const name='Менеджер отдела обслуживания корпоративных клиентов по индивидуальным договорам';
   await p.fill('#modal-form [name=name]',name);
   let committed;
   // Forward the real request and drop its response only after the server commits.
   await p.route(base+'/api/managers',async route=>{
     const res=await route.fetch({maxRetries:0});assert.ok(res.ok());
     committed=(await res.json()).id;await route.abort('connectionclosed');
   },{times:1});
   await click('#modal-form [type=submit]');
   assert.ok(committed);assert.match(await p.locator('#dialog-error').innerText(),/нет подтверждения/i);
   assert.equal(await p.locator('#modal-form [name=name]').inputValue(),name);
   await click('#modal-form [type=submit]');await p.locator('#workspace [data-act=new-campaign]').first().waitFor();
   assert.ok(commands.length===2&&!!commands[0]&&commands[0]===commands[1]);
   const tree=await (await p.request.get(base+'/api/tree')).json();
   assert.equal(tree.managers.length,1);assert.equal(tree.managers[0].id,committed);
   await fits('profile');ok('Потерян ответ после создания. Повтор с исходным command_id, один менеджер');
   await click('#workspace [data-act=new-campaign]');
   const campaign='Запись на обслуживание автомобиля и уточнение наличия запасных частей на складе';
   await p.fill('#modal-form [name=name]',campaign);await p.selectOption('#modal-form [name=template]','blank');
   await click('#modal-form [type=submit]');await p.waitForSelector('#ed-status');await fits('editor');
   await click('[data-act=tree]');await fits('tree');await p.keyboard.press('Escape');
   await p.reload();await p.waitForSelector('#ed-status');
   assert.equal(await p.evaluate(()=>S.c.name),campaign);
   await p.goto(base);await p.waitForSelector('#overview .empty');await fits('overview');
   assert.equal(await p.locator('dialog[open]').count(),0);
   ok('Новая кампания без отраслевого шаблона, длинные русские подписи и повторное открытие');
   assert.deepEqual(failures,[]);fs.writeFileSync('creation-qa.json',JSON.stringify({checks,failures},null,2));
 }finally{await b.close()}
})().catch(err=>{console.error(err);process.exitCode=1});
