import {createHash} from 'node:crypto';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const read=name=>readFileSync(new URL('../deploy/pi4/web/'+name,import.meta.url),'utf8'),source=read('library_space_guard.js'),GiB=1024**3;
const plain=value=>JSON.parse(JSON.stringify(value));
const fixture=(overrides={})=>({settings:{enabled:true,minimumFreeGiB:50,destination:'drive'},state:'monitoring',message:'Enough room for new recordings.',freeBytes:90*GiB,totalBytes:900*GiB,minimumBytes:50*GiB,triggerBytes:75*GiB,targetBytes:100*GiB,dailyLimitBypass:true,destinations:[{id:'drive',name:'Family Google Drive',folder:'Camera-Library'}],...overrides});
class Node{
 constructor(tag='div'){this.tagName=tag.toUpperCase();this.children=[];this.dataset={};this.value='';this.textContent='';this.events={};this.attributes={};this.classes=new Set();this.classList={add:name=>this.classes.add(name)};}
 append(...nodes){for(const n of nodes){n.parentElement=this;this.children.push(n);}}
 prepend(node){this.children.unshift(node);}
 replaceChildren(...nodes){this.children=[];this.append(...nodes);}
 setAttribute(k,v){this.attributes[k]=String(v);}
 addEventListener(type,fn){(this.events[type]??=[]).push(fn);}
 dispatchEvent(event){for(const fn of this.events[event.type]||[])fn(event);}
}
function harness(options={}){
 const requests=[],timers=new Map(),host=new Node(),document={hidden:false,createElement:t=>new Node(t),getElementById:id=>id==='spaceGuard'?host:null,addEventListener(){}};let nextTimer=1,data=fixture(),failure=null;
 const events={},env={Intl,Date,URL,AbortSignal,Event,location:{href:'http://fixture/library-workflows'},setTimeout:fn=>{const id=nextTimer++;timers.set(id,fn);return id;},clearTimeout:id=>timers.delete(id),addEventListener:(type,fn)=>(events[type]??=[]).push(fn),dispatchEvent:event=>{for(const fn of events[event.type]||[])fn(event);}};
 env.fetch=async(url,request={})=>{requests.push({url,options:request});if(failure)throw failure;let result;if(request.method==='POST'){result=options.post?await options.post(JSON.parse(request.body)):fixture({settings:JSON.parse(request.body),state:JSON.parse(request.body).enabled?'monitoring':'disabled'});}else result=options.get?await options.get(url):data;if(result instanceof Error)throw result;return{ok:!result.httpStatus||result.httpStatus<400,json:async()=>result};};
 vm.createContext(env);vm.runInContext(source,env);const api=env.CCCLibrarySpaceGuard,ui=api.mount({document,host,fetch:env.fetch});
 return{api,ui,host,env,requests,timers,setData:value=>{data=value;},fail:error=>{failure=error;},event:(name,detail)=>env.dispatchEvent({type:name,detail})};
}
async function settle(){for(let i=0;i<7;i++)await new Promise(setImmediate);}
function edit(h,key,value){const node=h.ui.elements[key];if(key==='enabled')node.checked=value;else node.value=String(value);node.dispatchEvent(new Event('input'));}

test('guard loads enabled50 GiB default and server-calculated75/100 GiB thresholds without any write',async()=>{
 const h=harness();await settle();assert.equal(h.ui.elements.enabled.checked,true);assert.equal(h.ui.elements.minimum.value,'50');assert.equal(h.ui.elements.destination.value,'drive');assert.equal(h.ui.elements.free.textContent,'90 GiB');assert.equal(h.ui.elements.trigger.textContent,'75 GiB');assert.match(h.ui.elements.threshold.textContent,/75 GiB.*100 GiB/);assert.equal(h.ui.elements.save.disabled,true);assert.equal(h.requests.some(r=>r.options.method==='POST'),false);assert.match(h.ui.elements.allowance.textContent,/beyond normal daily.*Upload speed limits/);
});
test('firm backend states remain distinct and global disable never claims to be monitoring',()=>{
 const h=harness();for(const[state,title]of [['disabled','off'],['monitoring','Watching'],['offloading','Moving'],['reconnecting','Reconnect'],['waiting','Waiting'],['needs-destination','Choose'],['insufficient-capacity','fits this recording drive'],['unavailable','attention']])assert.match(h.api.view(fixture({state})).title,new RegExp(title));assert.equal(h.api.view(fixture({settings:{enabled:false},state:'offloading'})).badge,'Off');
});
test('saving sends only explicit settings and does not alter workflow rules, batch approvals, or camera profiles',async()=>{
 const h=harness();await settle();edit(h,'minimum','60');await h.ui.save();const posted=h.requests.filter(r=>r.options.method==='POST');assert.equal(posted.length,1);assert.equal(posted[0].url,'/storage/library/space-guard');assert.deepEqual(JSON.parse(posted[0].options.body),{enabled:true,minimumFreeGiB:60,destination:'drive'});assert.equal(h.ui.state.dirty,false);assert.match(h.ui.elements.feedback.textContent,/Saved/);
});
test('invalid reserve or enabled-without-destination stays inline and never posts',async()=>{
 const h=harness();await settle();for(const value of ['',0,-1,50.5,'Infinity',20000]){edit(h,'minimum',value);await h.ui.save();assert.equal(h.requests.some(r=>r.options.method==='POST'),false);}edit(h,'minimum',50);edit(h,'destination','');await h.ui.save();assert.match(h.ui.elements.feedback.textContent,/connected Google Drive/);assert.equal(h.requests.some(r=>r.options.method==='POST'),false);assert.deepEqual(plain(h.api.validate({enabled:false,minimumFreeGiB:50,destination:''})),{enabled:false,minimumFreeGiB:50,destination:''});
});
test('background polling never overwrites unsaved edits',async()=>{
 const h=harness();await settle();edit(h,'minimum',65);h.setData(fixture({freeBytes:60*GiB}));await h.ui.refresh();assert.equal(h.ui.elements.minimum.value,'65');assert.equal(h.ui.elements.free.textContent,'60 GiB');assert.equal(h.ui.state.dirty,true);assert.equal(h.ui.elements.save.disabled,false);assert.equal(h.ui.elements.saved.textContent,'Unsaved changes');
});
test('failed save preserves previous saved settings and keeps the draft available for correction',async()=>{
 const h=harness({post:()=>({httpStatus:409,error:'Cloud folder cannot be reached. Saved settings unchanged.'})});await settle();edit(h,'enabled',false);edit(h,'minimum',75);await h.ui.save();assert.equal(h.ui.state.data.settings.enabled,true);assert.equal(h.ui.state.data.settings.minimumFreeGiB,50);assert.equal(h.ui.elements.enabled.checked,false);assert.equal(h.ui.elements.minimum.value,'75');assert.equal(h.ui.state.dirty,true);assert.equal(h.ui.elements.save.disabled,false);assert.match(h.ui.elements.feedback.textContent,/unchanged/);
});
test('refresh failure retains last good storage/job figures while marking status unavailable',async()=>{
 const h=harness();await settle();h.fail(new Error('Connection temporarily unavailable'));await h.ui.refresh();assert.equal(h.ui.elements.free.textContent,'90 GiB');assert.equal(h.ui.elements.minimumDisplay.textContent,'50 GiB');assert.equal(h.ui.state.data.state,'monitoring');assert.equal(h.ui.elements.badge.textContent,'Unavailable');assert.match(h.ui.elements.message.textContent,/temporarily unavailable/);
});
test('job display uses real completed/skipped/failed counts, freed bytes and source size',async()=>{
 const h=harness({get:()=>fixture({state:'offloading',job:{id:'guard-batch',total:20,completed:5,skipped:2,failed:1,freedBytes:3*GiB,bytes:15*GiB,message:'Verifying archive',reportUrl:'/library-workflows#reports'}})});await settle();assert.equal(h.ui.elements.jobCount.textContent,'8 of 20 files handled');assert.equal(h.ui.elements.progress.value,40);assert.equal(h.ui.elements.jobBytes.textContent,'3 GiB freed on DVR');assert.match(h.ui.elements.jobDetail.textContent,/5 completed.*2 skipped.*1 failed.*15 GiB/);assert.equal(h.ui.elements.report.href,'/library-workflows#reports');
});
test('reconnect destination is safe, meaningful and never accepts a third-party or script URL',async()=>{
 const h=harness({get:()=>fixture({state:'reconnecting',reconnectUrl:'/library-workflows?reconnect=drive#cloud'})});await settle();assert.equal(h.ui.elements.reconnect.hidden,false);assert.equal(h.ui.elements.reconnect.href,'/library-workflows?reconnect=drive#cloud');for(const url of ['https://unrelated.example/','//unrelated.example/','javascript:alert(1)']){h.setData(fixture({state:'reconnecting',reconnectUrl:url}));}const unsafe=harness({get:()=>fixture({state:'reconnecting',reconnectUrl:'https://unrelated.example/'})});await settle();assert.equal(unsafe.ui.elements.reconnect.href,'/library-workflows#cloud');
});
test('Pause all lifecycle status updates disable the card promptly without a preference write',async()=>{
 const h=harness();await settle();h.event('ccc-space-guard-status',fixture({state:'disabled',settings:{enabled:false,minimumFreeGiB:50,destination:'drive'}}));assert.equal(h.ui.elements.enabled.checked,false);assert.equal(h.ui.elements.badge.textContent,'Off');assert.equal(h.requests.some(r=>r.options.method==='POST'),false);
});
test('a delayed older GET cannot undo a successful preference save',async()=>{
 let count=0,resolveGet;const h=harness({get:()=>{if(++count===1)return fixture();return new Promise(resolve=>{resolveGet=resolve});}});await settle();const delayed=h.ui.refresh();edit(h,'minimum',70);await h.ui.save();resolveGet(fixture({settings:{enabled:true,minimumFreeGiB:50,destination:'drive'}}));await delayed;assert.equal(h.ui.elements.minimum.value,'70');assert.equal(h.ui.state.data.settings.minimumFreeGiB,70);
});
test('card is responsive, matches existing theme variables, and adds no controls outside workflows',()=>{
 const css=read('library_space_guard.css'),html=read('library_workflows.html');assert.match(css,/@media\(max-width:650px\)/);for(const variable of ['--accent','--ink','--panel','--soft','--muted','--line'])assert.ok(css.includes(variable));assert.equal((html.match(/id="spaceGuard"/g)||[]).length,1);assert.match(html,/<section id="tab-rules"[^>]*>\s*<section id="spaceGuard"/);assert.match(html,/library_space_guard\.css/);assert.match(html,/library_space_guard\.js/);assert.equal((html.match(/id="dailyGiB"/g)||[]).length,1);assert.match(source,/Pause all workflows also turns this protection off/);
});

test('guard allowance reports usage, never a false zero-byte maximum, and normal limits still render',()=>{
 const js=read('library_workflows.js'),elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,{textContent:'',hidden:false,value:0});return elements.get(id)};const code=js.slice(js.indexOf(' function scheduleTime('),js.indexOf(' function renderStatus('));const budget=vm.runInNewContext(code+';renderBudget',{$,Date,formatBytes:n=>String(n)});budget({budgetSource:'space-protection',usedItems:23,maxItems:0,usedBytes:1234,maxBytes:0});assert.equal($('dailyBudgetLabel').textContent,'23 files · 1234 source data');assert.equal($('dailyBudgetProgress').hidden,true);assert.match($('dailyBudgetDetail').textContent,/do not pause.*Upload speed/);budget({usedItems:25,maxItems:100,usedBytes:50,maxBytes:200});assert.equal($('dailyBudgetProgress').hidden,false);assert.equal($('dailyBudgetProgress').value,25);assert.equal($('dailyBudgetLabel').textContent,'25 of 100 files · 50 of 200 source data');
});
test('hero and pause button recognize guard-only automation and new report label is unambiguous',()=>{
 const js=read('library_workflows.js'),start=js.indexOf(' function renderStatus('),end=js.indexOf('  cloud.render(value);',start);const part=js.slice(start,end)+'}';const nodes=new Map(),$=id=>{if(!nodes.has(id))nodes.set(id,{});return nodes.get(id)};const fn=vm.runInNewContext(part+';renderStatus',{state:{},$,renderProcessing(){},renderBudget(){}});fn({enabled:false,plans:[],spaceGuard:{settings:{enabled:true}}},{});assert.equal($('mode').textContent,'Space protection is on');assert.equal($('pause').disabled,false);fn({enabled:false,plans:[],spaceGuard:{settings:{enabled:false}}},{});assert.equal($('pause').disabled,true);assert.match(read('library_workflow_manager.js'),/p\.mode==='space_guard'\?'Space protection'/);
});
test('historical completed, cancelled, or failed jobs never turn monitoring or disabled status into Making room',()=>{
 const h=harness();for(const state of ['complete','cancelled','failed']){const job={id:'older-batch',state,total:20,completed:18,skipped:2};assert.equal(h.api.view(fixture({state:'monitoring',job})).badge,'On');assert.equal(h.api.view(fixture({state:'disabled',settings:{enabled:false},job})).badge,'Off');}assert.equal(h.api.view(fixture({state:'monitoring',job:{state:'running'}})).badge,'On');assert.equal(h.api.view(fixture({state:'offloading',job:{state:'running'}})).badge,'Making room');assert.equal(h.api.view(fixture({state:'waiting',job:{state:'waiting'}})).badge,'Waiting');
});
test('new workflow and manager behavior uses fresh script cache versions',()=>{const html=read('library_workflows.html');const version=createHash('sha256').update(read('library_workflows.js').replaceAll('\r\n','\n')).digest('hex').slice(0,12);assert.ok(html.includes('library_workflows.js?v='+version));assert.match(html,/library_workflow_manager\.js\?v=20261122-1/);assert.doesNotMatch(html,/library_workflows\.js\?v=20261118-1|library_workflow_manager\.js\?v=20261108-1/);});
