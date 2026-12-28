// Run from the repository root with Node, Playwright and Chromium.
const assert=require('node:assert/strict'),path=require('node:path');
const {chromium}=require('playwright');
const base=process.argv.includes('--public')?'https://dread7us.github.io/ccc-camera-command-center/':'http://demo.test/';
const local=base.startsWith('http:');
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CCC_BROWSER||undefined,chromiumSandbox:true});
 try{
 const p=await browser.newPage({viewport:{width:1440,height:970},reducedMotion:'no-preference'});
 p.setDefaultTimeout(6000);
 const errors=[],files=new Set();
 p.on('pageerror',e=>{errors.push(e.message);console.error(e.message)});
 p.on('console',m=>{if(m.type()==='error')errors.push(m.text().slice(0,170))});
 await p.route('**/*',route=>{
   const r=route.request(),url=r.url();
   const rel=url.slice(base.length).split('?')[0]||'index.html';
   if(!url.startsWith(base)||r.method()!=='GET'||! /^(index\.html|demo\/(wall\.(js|css)|scenes\.js)|deploy\/pi4\/web\/ccc_(themes\.(css|js)|scene_[a-z]+\.css))$/.test(rel)){
     errors.push('Unexpected request '+r.method()+' '+url.slice(0,100));return route.abort();
   }
   files.add(rel);
   return local?route.fulfill({path:path.resolve(__dirname,'..',rel)}):route.continue();
 });
 const shot=async name=>{if(process.env.CCC_SCREENSHOTS)await p.screenshot({path:path.join(process.env.CCC_SCREENSHOTS,'sim-'+name+'.png')})};
 const act=(a,id)=>p.locator('[data-act="'+a+'"]'+(id===undefined?'':'[data-id="'+id+'"]')).first().click();
 const dialog=()=>p.locator('#sheet');
 const reset=()=>p.locator('.feed').first().waitFor();
 const noOverflow=async()=>assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
 await p.goto(base,{waitUntil:'load',timeout:35000});await reset();await p.waitForTimeout(400);
 await shot('home');assert.equal(await p.locator('.feed').count(),4);
 assert(await p.evaluate(()=>document.querySelector('meta[http-equiv="Content-Security-Policy"]').content.includes("connect-src 'none'")));
 await act('arrange');await p.locator('[data-include="3"]').uncheck();await act('up',1);await act('close');
 await act('full');assert.equal(await p.locator('.feed').count(),3);
 await act('focus',0);await act('zoom',0);await act('pause',0);await shot('max');
 const frame=()=>p.locator('.feed canvas').evaluate(c=>c.toDataURL().slice(0,30000));
 const before=await frame();await p.mouse.move(540,400);await p.mouse.down();await p.mouse.move(695,500);await p.mouse.up();
 assert.notEqual(before,await frame());await act('pause',0);
 await act('back');await act('full');
 await act('controls',2);await shot('settings');await act('event',2);
 assert.match(await dialog().innerText(),/Person alert/);await act('open',26);
 await act('play');await p.waitForTimeout(400);assert(+await p.locator('#seek').inputValue()>0);
 await act('play');await p.locator('#moments').selectOption({index:2});await act('overlay');await act('magnify');await shot('clip');await act('close');
 await act('record',1);await act('open',27);await act('analyze',27);await act('queue');await shot('queue');
 await act('page','wall');await act('photo',0);await dialog().getByText('Go to Library').click();await shot('library');
 await p.locator('#kind').selectOption('Person alerts');assert.equal(await p.locator('.tile').count(),8);
 await p.locator('input[type=search]').fill('<hello>');assert.equal(await p.locator('.tile').count(),0);
 await act('clear');await act('lock',28);await p.locator('[data-select="28"]').check();await act('delete');
 assert(await p.locator('[data-act=remove]').isDisabled());await act('close');await act('clear');
 await p.locator('[data-select="27"]').check();await act('protect');
 await act('page','devices');await act('disconnect',1);await act('page','wall');await act('restart',1);
 await act('page','storage');await act('review');assert.equal(await p.locator('[data-move="28"]').count(),0);await act('move');
 await p.waitForTimeout(520);await act('pauseTransfers');await shot('storage');
 const held=await p.locator('#transfer').getAttribute('value');assert(+held>0);
 await p.waitForTimeout(330);assert.equal(await p.locator('#transfer').getAttribute('value'),held);await act('pauseTransfers');
 await p.getByText(/verified · .* MiB freed/).waitFor({timeout:8500});
 await act('page','library');await p.locator('#kind').selectOption('Cloud');assert.equal(await p.locator('.tile').count(),11);
 await p.locator('#kind').selectOption('Awaiting analysis');await p.waitForFunction(()=>document.querySelectorAll('.tile').length===1,null,{timeout:14000});
 assert(await p.locator('[data-select="28"]').count());
 await p.setViewportSize({width:375,height:812});
 for(const id of ['wall','library','coral','storage','devices','settings']){
   await act('page',id);await noOverflow();await shot('small-'+id);
 }
 await act('themes');await p.locator('.cc-settings[open]').waitFor();await p.keyboard.press('Escape');
 await act('controls',0);await p.locator('[data-axis="2"]').press('Home');await act('event',0);
 assert.match(await dialog().innerText(),/Outside the zone/);await dialog().getByText('Adjust zone').click();
 await p.locator('[data-mode="0"]').check();await p.locator('[data-mode="2"]').check();
 await act('sample',0);assert.equal(await dialog().locator('[data-act=open]').count(),2);await act('close');
 await act('page','devices');await act('reboot',0);await act('confirm',0);
 await p.locator('[data-act=restart][data-id="0"]').waitFor({state:'detached'});
 await act('page','settings');
 await act('reset');await act('restore');await reset();await act('page','library');assert.equal(await p.locator('.tile').count(),24);
 await p.goto(base+'?gallery=1#themes',{waitUntil:'load',timeout:30000});
 await p.locator('.cc-settings[open]').waitFor();await shot('themes');
 console.log('Static assets',files.size,'errors',errors);assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
