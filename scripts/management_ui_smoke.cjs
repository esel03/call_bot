// Run against an observation-only, localhost seeded instance with no admin credentials.
// Install playwright-core in a test-only NODE_PATH; use a local Chromium executable.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const path = require('node:path');
(async () => {
  const base = process.env.CALL_BOT_UI_BASE || 'http://127.0.0.1:18082';
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM_EXECUTABLE || '/Applications/Chromium.app/Contents/MacOS/Chromium', headless:true,args:['--no-sandbox']});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:900}});
    const errors=[]; page.on('pageerror', e=>errors.push(e.message));
    const tree=await (await page.request.get(base+'/api/tree')).json();
    assert.equal(tree.studio.mode,'observation');
    const campaign=tree.managers[0].campaigns[0]; const screens=[];
    for(let screen=1;screen<=4;screen++) {
      const response=await page.goto(base+'/manager?screen='+screen+'&campaign='+campaign.id);
      assert.equal(response.status(),200);
      await page.waitForFunction(()=>document.querySelector('#workspace') && !document.querySelector('#workspace .loading') && !document.body.hasAttribute('aria-busy'));
      await page.waitForTimeout(300);
      const rendered=await page.evaluate(()=>({headers:[...document.querySelectorAll('#workspace h1,#workspace h2')].slice(0,8).map(x=>x.textContent.trim()),text:document.querySelector('#workspace').innerText,bodyOverflow:document.documentElement.scrollWidth-innerWidth}));
      assert.ok(rendered.text.length>25,'Empty screen '+screen);
      screens.push({screen,headers:rendered.headers,overflow:rendered.bodyOverflow,contentChars:rendered.text.length});
      if(process.env.UI_SCREENSHOTS_DIR) await page.screenshot({path:path.join(process.env.UI_SCREENSHOTS_DIR,'screen-'+screen+'.png')});
    }
    await page.goto(base+'/'); await page.waitForSelector('#toggle');
    await page.waitForFunction(()=>!document.querySelector('#management-link').hidden);
    await page.goto(base+'/campaign-test?campaign='+campaign.id);
    await page.waitForFunction(()=>document.querySelector('#status').textContent==='Тест кампании');
    assert.equal(errors.length,0,errors.join(';'));
    console.log(JSON.stringify({screens,errors,wikiUI:true,campaignTestUI:true,campaignPublished:campaign.published_version}));
  } finally { await browser.close(); }
})().catch(err=>{console.error(err.message);process.exit(1)});
