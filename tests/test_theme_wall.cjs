// Optional offline visual regression. Run with Playwright and its Chromium browser available.
// To save screenshot fixtures, set CCC_SCREENSHOTS to an existing output folder.
const {chromium}=require('playwright');
const path=require('node:path'),vm=require('node:vm');
const assert=require('node:assert/strict'),fs=require('fs'),base='http://ccc.test';
const shared=path.resolve(__dirname,'../deploy/pi4/web');
const coordinator=path.resolve(__dirname,'../deploy/da/web');
const output=process.env.CCC_SCREENSHOTS;
const source=fs.readFileSync(path.join(shared,'ccc_themes.js'),'utf8');
const scope={window:{},document:{documentElement:{}},matchMedia:()=>({}),location:{pathname:'/'}};
vm.runInNewContext(source.slice(0,source.indexOf('function paint(s'))+'globalThis.ids=entries.map(t=>t.id);})();',scope);
const scene='<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360"><defs><linearGradient id="sky" x2="0" y2="1"><stop stop-color="#7197b7"/><stop offset="1" stop-color="#ffceaa"/></linearGradient></defs><path fill="url(#sky)" d="M0 0h640v360H0z"/><circle cx="425" cy="130" r="46" fill="#fff4d5"/><path d="M0 260L130 120 210 190 365 85 640 240V360H0" fill="#637e8c"/><path d="M0 270L300 250 640 175V360H0" fill="#315e55"/></svg>';
const devices=['IMX219','IMX415','IMX708','OV5647'].map((model,i)=>({id:'demo'+i,node:'node'+i,nodeLabel:['Camera hub','CM5','Raspberry Pi 4','DA'][i],model,cameraId:'demo'+i,url:base,connected:true,selected:true}));
(async()=>{
const browser=await chromium.launch({headless:true,executablePath:process.env.CCC_BROWSER || undefined,chromiumSandbox:true});
try{
const ctx=await browser.newContext({viewport:{width:1536,height:864},colorScheme:'light',reducedMotion:'reduce'});
await ctx.addCookies([{name:'ccc-ui-migrated-v1',value:'1',url:base}]);
const page=await ctx.newPage();page.setDefaultTimeout(8500);
const errors=[];page.on('pageerror',e=>errors.push(e.message));
await page.route('**/*',async r=>{
 const req=r.request(),u=new URL(req.url()),p=u.pathname;
 if(req.method()!=='GET')return r.abort();
 if(req.resourceType()==='image')return r.fulfill({body:scene,contentType:'image/svg+xml'});
 if(p.endsWith('/monitor/health'))return r.fulfill({json:{network:{primary:{type:'wifi',signalPercent:88,txBitrateMbps:433}}}});
 if(u.origin!==base)return r.abort();
 if(p==='/storage/discovery')return r.fulfill({json:{pages:devices,nodes:[]}});
 if(p==='/storage/discovery/view-settings')return r.fulfill({json:{cameraRotation:0,previewPath:'/monitor/preview.jpg'}});
 if(p==='/'||/^\/[a-z0-9_]+\.(css|js)$/.test(p)){
  const name=p==='/'?'index.html':p.slice(1);
  const file=path.join(fs.existsSync(path.join(coordinator,name))?coordinator:shared,name);
  if(fs.existsSync(file))return r.fulfill({path:file,contentType:p==='/'?'text/html; charset=utf-8':p.endsWith('.css')?'text/css':'text/javascript'});
  return r.abort();
 }
 return r.fulfill({json:{}});
});
await page.addInitScript(devices=>{
 localStorage.setItem('camera-overview-view-state-v1',JSON.stringify({version:1,cameras:Object.fromEntries(devices.map(x=>['camera|'+x.id,{mode:'still'}])),wall:true}));
 localStorage.setItem('camera-overview-fullscreen-slots-v1',JSON.stringify([{x:0,y:0,w:.5,h:.44},{x:.5,y:0,w:.5,h:.44},{x:0,y:.44,w:.57,h:.56},{x:.57,y:.44,w:.43,h:.56}]));
 window.switchTheme=(id,mode,scenery='page')=>{
  localStorage.setItem('camera-overview-studio-v1',JSON.stringify({id,scenery}));localStorage.setItem('camera-overview-theme-v1',mode);
  dispatchEvent(new StorageEvent('storage',{key:'camera-overview-studio-v1'}))
 };switchTheme('frost','light');
},devices);
await page.goto(base+'/?view=all&ccc-fallback=1',{waitUntil:'domcontentloaded',timeout:30000});
await page.waitForSelector('.camera-overview.overview-wall .wall-focus');
await page.waitForSelector('.cc-loading',{state:'detached'});
// Still fixtures may not advertise a syncable live layout. Reserve the same header space.
await page.evaluate(()=>{
 const head=document.querySelector('.overview-top');
 if(!head.textContent.toLowerCase().includes('watch')){
  const button=document.createElement('button');button.textContent='⌚ Watch synced';head.append(button);
 }
});
await page.waitForTimeout(450);
const shot=async name=>{if(output)await page.screenshot({path:path.join(output,name+'.png')})};
const resize=(width,height)=>page.setViewportSize({width,height});
const inspect=()=>page.evaluate(()=>{
 const head=document.querySelector('.overview-top'),one=document.querySelector('.overview-tile');
 return [head.clientWidth,head.scrollWidth,head.offsetHeight,one.offsetWidth,one.offsetHeight,document.querySelectorAll('.overview-tile').length,
 [...one.querySelectorAll('.overview-tile-head h3,.overview-state,.overview-network-badge,.wall-focus')].map(n=>n.textContent.trim().slice(0,25)),getComputedStyle(head,'::after').backgroundImage.includes('image/webp')]
});
await page.mouse.move(330,240);assert.equal((await inspect()).at(-1),true);console.log('wall',await inspect());await shot('snowfall');
const focus=page.locator('.wall-focus').first();
{
 const checks=await page.evaluate(ids=>{
  const lum=c=>c.match(/[\d.]+/g).slice(0,3).reduce((sum,v,i)=>{let a=Number(v)/255;return sum+[.2126,.7152,.0722][i]*(a<=.04045?a/12.92:((a+.055)/1.055)**2.4)},.05);
  const tile=document.querySelector('.overview-tile'),box=()=>JSON.stringify(tile.getBoundingClientRect()),start=box();
  let count=0,min=22,fail=[];
  for(const mode of ['light','dark','auto'])for(const id of ids){
   switchTheme(id,mode);
   if(document.documentElement.dataset.palette!==id||box()!==start)throw Error(id+' layout');
   for(const n of tile.querySelectorAll('h3,.overview-state,.overview-network-badge,.wall-focus,footer button,footer select,.overview-wall-drag')){
    if(!n.getClientRects().length)continue;
    const st=getComputedStyle(n),fg=st.color,bg=st.backgroundColor;
    const r=lum(fg)/lum(bg),ratio=Math.max(r,1/r);
    min=Math.min(min,ratio);count++;
    if(ratio<4.5||!bg.startsWith('rgb('))fail.push([mode,id,n.className,fg,bg,ratio]);
   }
  }
  switchTheme('frost','light');
  return [count,min,fail.slice(0,4)];
 },scope.ids);
 console.log('contrast',checks);assert(checks[0]>1500);assert.deepEqual(checks[2],[]);
 await page.mouse.move(331,235);
}
await focus.click();await page.waitForSelector('.wall-focused');
await page.mouse.move(410,200);await shot('maximized');
await page.waitForTimeout(3850);
assert(await page.evaluate(()=>getComputedStyle(document.querySelector('.wall-focused .overview-tile-head')).opacity==='0'),'auto-hide');
await page.mouse.move(600,320);await focus.click();await page.waitForSelector('.wall-focused',{state:'detached'});
await page.evaluate(()=>switchTheme('santa','dark'));await page.waitForTimeout(520);await shot('santa');
for(const [w,h] of [[2160,1090],[1140,768],[960,740],[390,844]]){
 await resize(w,h);await page.waitForTimeout(220);console.log(w,await inspect());if(w===390||w===2160)await shot(w);
 if(w>=960){const [width,scroll]=await inspect();assert.equal(width,scroll)}
 if(w===390)assert(await page.evaluate(()=>{
  const foot=document.querySelector('.overview-tile footer'),buttons=[...foot.querySelectorAll('button,select')].filter(el=>el.offsetWidth);
  foot.scrollLeft=0;
  const first=buttons[0].getBoundingClientRect().left>=foot.getBoundingClientRect().left;
  foot.scrollLeft=foot.scrollWidth;
  return first&&buttons.at(-1).getBoundingClientRect().right<=foot.getBoundingClientRect().right;
 }),'narrow controls accessible');
}
await resize(1536,864);await page.evaluate(()=>switchTheme('frost','light'));await page.locator('.overview-fullscreen').click();
await page.waitForSelector('.camera-overview:not(.overview-wall)');await page.waitForTimeout(420);await shot('dashboard');
for (const id of ['twilight','aurora','desert','orchid']){
 await page.evaluate(id=>switchTheme(id,'dark'),id);
 await page.waitForTimeout(600);
 await shot(id);
}
assert.deepEqual(errors,[]);console.log('PASS','offline');
}finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
