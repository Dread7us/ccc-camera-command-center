/* One cached coordinator sampler; camera streams remain on their existing hosts. */
(()=>{'use strict';
const config=window.CCCCoordinator;if(!config)return;
const origins=(config.origins||[]).filter(value=>{try{return ['http:','https:'].includes(new URL(value).protocol)}catch{return false}});
const key='ccc-coordinator-health-open-v1',node=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e};
const bytes=value=>Number.isFinite(value)?(value/1073741824).toLocaleString(undefined,{maximumFractionDigits:2})+' GiB':'—';
const pct=value=>Number.isFinite(value)?value.toFixed(1)+'%':'—';
const age=value=>Number.isFinite(value)?Math.floor(value/86400)+'d '+Math.floor(value%86400/3600)+'h '+Math.floor(value%3600/60)+'m':'—';
const allowed=k=>/^(camera-overview-|camera-dvr-panel-open-v1:|ccc-media-zoom-v1$|ccc-library-|ccc-workflow-|ccc-coordinator-)/.test(k)&&k!=='camera-overview-last-known-discovery-v1';
function navigate(origin,fallback=false){if(origin===location.origin||!origins.includes(origin))return;const u=new URL(location.href);u.protocol=new URL(origin).protocol;u.host=new URL(origin).host;if(fallback)u.searchParams.set('ccc-fallback','1');else u.searchParams.delete('ccc-fallback');
 try{const values={};let total=0;for(const k of Object.keys(localStorage)){const v=localStorage.getItem(k);if(allowed(k)&&typeof v==='string'&&v.length<=262144&&total+v.length<=1048576){values[k]=v;total+=v.length}}const input=new TextEncoder().encode(JSON.stringify({sourceOrigin:location.origin,values}));let binary='';for(let i=0;i<input.length;i+=8192)binary+=String.fromCharCode(...input.subarray(i,i+8192));u.hash='ccc-migrate='+btoa(binary)}catch{}
 location.replace(u.href);
}
if(location.hash.startsWith('#ccc-migrate=')){
 try{const raw=location.hash.slice(13);if(raw.length>1500000)throw Error();const value=JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(raw),c=>c.charCodeAt(0))));if(origins.includes(value.sourceOrigin)){for(const[k,v]of Object.entries(value.values||{}))if(allowed(k)&&typeof v==='string'&&v.length<=262144&&localStorage.getItem(k)===null)localStorage.setItem(k,v)}}catch{}
 const u=new URL(location.href);u.hash='';location.replace(u.href);return;
}
let widget=null,summaryState=null,summaryCpu=null,summaryTemp=null,body=null,values={},interfaces=null,cameraInputs=null,cameraSummary=null,extra=null,notice=null,busy=false,last=null,failures=0,lastSwitchCheck=0,lastPreferredCheck=0;
function mount(){if(config.panel===false||widget?.isConnected)return;const main=document.querySelector('.camera-overview .overview-main');if(!main)return;
 widget=node('details',undefined,'ccc-coordinator-health');widget.setAttribute('aria-label',(config.label||'Coordinator')+' resources');
 try{widget.open=localStorage.getItem(key)==='true'}catch{}
 widget.addEventListener('toggle',()=>{try{localStorage.setItem(key,String(widget.open))}catch{}});
 const summary=node('summary'),mark=node('span','◈','ccc-host-mark'),title=node('span',undefined,'ccc-host-title');title.append(node('strong',(config.label||'DA')+' · Command Center'),node('small','Library, Coral and storage processing'));
 summaryState=node('span','Connecting…','ccc-host-link');summaryCpu=node('span','CPU —','ccc-host-stat');summaryTemp=node('span','— °C','ccc-host-stat');summary.append(mark,title,summaryState,summaryCpu,summaryTemp,node('span','⌄','ccc-host-chevron'));widget.append(summary);
 body=node('section',undefined,'camera-health-panel ccc-host-body');const grid=node('div',undefined,'camera-health-grid');values={};
 for(const [id,label] of [['cpu','CPU utilization'],['temp','CPU temperature'],['ram','RAM used / total'],['disk','System storage used / total'],['archive','DVR used / total'],['uptime','Uptime']]){const cell=node('div'),value=node('strong','—');cell.append(node('span',label),value);grid.append(cell);values[id]=value}
 interfaces=node('div',undefined,'ccc-host-interfaces');notice=node('p','Connecting to DA health…','camera-health-note');
 const cameras=node('details',undefined,'ccc-host-camera-inputs');cameraSummary=node('summary','Camera inputs · checking');cameraInputs=node('div');cameras.append(cameraSummary,cameraInputs);
 const details=node('details');details.append(node('summary','Processing services & network recovery'));extra=node('pre');details.append(extra);body.append(grid,interfaces,notice,cameras,details);widget.append(body);main.prepend(widget);if(last)render(last);
}
function render(state){last=state;mount();if(!widget?.isConnected)return;const stale=state.status!=='ready'||!Number.isFinite(state.sampleAgeSeconds)||state.sampleAgeSeconds>10;
 widget.dataset.stale=String(stale);const primary=state.network?.primary||{};
 const pageInterface=state.network?.interfaces?.find(link=>(link.addresses||[]).includes(location.hostname))||primary;
 summaryState.textContent=stale?'Reconnecting…':pageInterface.type==='ethernet'?'Ethernet preferred':pageInterface.type==='wifi'?'Wi-Fi fallback':'Network unavailable';
 summaryCpu.textContent='CPU '+pct(state.cpuPercent);summaryTemp.textContent=Number.isFinite(state.temperatureC)?state.temperatureC.toFixed(1)+' °C':'— °C';
 values.cpu.textContent=pct(state.cpuPercent);values.temp.textContent=summaryTemp.textContent;values.ram.textContent=bytes(state.memory?.usedBytes)+' / '+bytes(state.memory?.totalBytes);
 values.disk.textContent=bytes(state.storage?.usedBytes)+' / '+bytes(state.storage?.totalBytes);values.archive.textContent=state.archive?.available?bytes(state.archive.usedBytes)+' / '+bytes(state.archive.totalBytes):'DVR unavailable';values.uptime.textContent=age(state.uptimeSeconds);
 interfaces.replaceChildren();
 for(const link of state.network?.interfaces||[]){if(!link.connected&&!(link.addresses||[]).length)continue;const card=node('div',undefined,'network-link-card'),icon=node('div',undefined,'network-link-icon '+(link.type==='ethernet'?'ethernet':'wifi'));
  if(link.type==='wifi'){icon.dataset.bars=String(Number.isFinite(link.signalPercent)?Math.max(1,Math.min(4,Math.ceil(link.signalPercent/25))):0);for(let i=0;i<4;i++)icon.append(node('span'))}
  const content=node('div');content.append(node('div',(link.type==='ethernet'?'Ethernet':'Wi-Fi')+' · '+(link.primary?'Preferred connection':link.connected?'Standby / fallback':'Disconnected'),'network-link-title'));
  content.append(node('div',[link.ssid||link.name,(link.addresses||[]).join(', '),Number.isFinite(link.signalDbm)?link.signalDbm+' dBm':''].filter(Boolean).join(' · '),'network-link-detail'));
  content.append(node('div',link.type==='wifi'?[Number.isFinite(link.signalPercent)?link.signalPercent+'% signal':'',link.txBitrateMbps?link.txBitrateMbps+' Mbps link':''].filter(Boolean).join(' · '):link.speedMbps?link.speedMbps+' Mbps link speed':'Link speed unavailable','network-link-meta'));card.append(icon,content);interfaces.append(card);
 }
 notice.textContent=(stale?'Last values may be stale. ':'Updated '+state.sampleAgeSeconds+'s ago. ')+(state.warnings||[]).join(' · ');
 renderCameraInputs(state.cameraInputs);
 const flags=state.throttling,agents=state.networkRecovery?.agents||[];
 extra.textContent=[`Host: ${state.coordinator?.hostname||'DA'}`,`CPU: ${state.cpuCores||'—'} cores · I/O wait ${pct(state.ioWaitPercent)} · load ${(state.load||[]).map(n=>n.toFixed(2)).join(' / ')}`,`Available RAM: ${bytes(state.memory?.availableBytes)}`,`Throttling: ${flags?flags.current.join(', ')||'none':'not reported by this service'}`,
  'Ethernet is preferred for DA traffic; Wi-Fi stays ready as fallback. Both addresses reach this one coordinator.',
  'A second open CCC tab creates another viewer connection. Close unused tabs to reduce streaming work.',
  ...agents.map(agent=>`Network heartbeat · ${agent.label}: ${agent.ageSeconds}s ago`),
  ...(agents.length?[]:['Waiting for enrolled camera network heartbeats…']),
  ...(state.services||[]).map(service=>`${service.name}: ${service.active} / ${service.state} · ${service.restarts} restarts this boot`)].join('\n');
}
function renderCameraInputs(inventory){
 cameraInputs.replaceChildren();const current=inventory?.status==='ready'&&inventory?.stale!==true,cameras=Array.isArray(inventory?.cameras)?inventory.cameras:[];
 cameraSummary.textContent='Camera inputs · '+(current?(cameras.length?cameras.length+' detected':'none detected'):inventory?.status==='error'?'scan needs attention':inventory?.stale?'last scan is stale':'checking');
 cameraInputs.append(node('p','Automatic CSI ribbon and USB camera detection. Hardware detection does not start live viewing or recording.','ccc-host-camera-note'));
 if(!current&&cameras.length)cameraInputs.append(node('p','Last known inputs are shown below; the current scan is unavailable.','ccc-host-camera-note'));
 for(const camera of cameras.slice(0,32)){
  const card=node('article',undefined,'ccc-host-camera'),heading=node('div',undefined,'ccc-host-camera-head');
  heading.append(node('strong',String(camera.model||camera.label||'Camera')),node('span',camera.backend==='libcamera'?'CSI ribbon':camera.backend==='v4l2'?'USB / video capture':String(camera.kind||'Camera input'),'ccc-host-camera-kind'));
  card.append(heading,node('span','Detected hardware · Live viewing not enabled','ccc-host-camera-status'));
  const modes=(Array.isArray(camera.modes)?camera.modes:[]).filter(mode=>Number.isFinite(mode.width)&&Number.isFinite(mode.height)&&mode.width>0&&mode.height>0);
  const unique=new Map();for(const mode of modes){const key=mode.width+' × '+mode.height,prior=unique.get(key);if(!prior||Number(mode.fps)>Number(prior.fps))unique.set(key,mode)}
  const sorted=[...unique.values()].sort((a,b)=>b.width*b.height-a.width*a.height);
  if(sorted.length)card.append(node('p',sorted.slice(0,8).map(mode=>mode.width+' × '+mode.height+(Number.isFinite(mode.fps)&&mode.fps>0?' · '+mode.fps.toLocaleString(undefined,{maximumFractionDigits:2})+' FPS':'')).join('   /   '),'ccc-host-camera-modes'));
  cameraInputs.append(card);
 }
 const hint=inventory?.error||inventory?.detectionHint;if(hint)cameraInputs.append(node('p',String(hint),'ccc-host-camera-note'));
}
async function checkAlternative(){if(Date.now()-lastSwitchCheck<12000)return;lastSwitchCheck=Date.now();for(const origin of origins){if(origin===location.origin)continue;try{const response=await fetch(origin+'/ccc/health',{cache:'no-store',credentials:'omit',signal:AbortSignal.timeout(2500)});const state=await response.json();if(response.ok&&state.role==='coordinator-frontend'&&state.cameraHost===false){navigate(origin,true);return}}catch{}}}
async function checkPreferred(origin){if(!origins.includes(origin)||origin===location.origin||Date.now()-lastPreferredCheck<20000)return;lastPreferredCheck=Date.now();try{const response=await fetch(origin+'/ccc/health',{cache:'no-store',credentials:'omit',signal:AbortSignal.timeout(2500)});const state=await response.json();if(response.ok&&state.role==='coordinator-frontend'&&state.cameraHost===false)navigate(origin)}catch{}}
async function refresh(){if(busy||document.hidden)return;busy=true;mount();try{
 const response=await fetch('/ccc/system/health',{cache:'no-store',credentials:'omit',signal:AbortSignal.timeout(3500)});if(!response.ok)throw Error();const state=await response.json();failures=0;render(state);
 const preferred=state.coordinator?.preferredOrigin;if(preferred&&preferred!==location.origin)await checkPreferred(preferred);
 }catch{failures++;if(widget?.isConnected){widget.dataset.stale='true';summaryState.textContent='Reconnecting…';notice.textContent='Checking the DA’s alternate network connection…'}if(failures>=2)await checkAlternative()}finally{busy=false}}
const observer=new MutationObserver(()=>{if(!widget?.isConnected)mount()});observer.observe(document.documentElement,{childList:true,subtree:true});
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});setInterval(refresh,4000);refresh();
})();
