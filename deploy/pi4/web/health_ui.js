/* Health panels and anonymous ephemeral page presence; no camera/control changes. */
(()=>{'use strict';
const style=document.createElement('style');style.textContent=`.camera-health-panel{margin:12px;padding:14px;border:1px solid #294952;border-radius:14px;background:#0b1b22;color:#deedf0;font:12px/1.5 system-ui;min-width:0}.camera-health-panel h3{margin:0 0 10px;font-size:12px;letter-spacing:.1em}.camera-health-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.network-link-card{margin:10px 0 0;padding:10px;border:1px solid rgba(72,213,183,.28);border-radius:13px;background:linear-gradient(135deg,rgba(72,213,183,.10),rgba(117,157,255,.08));display:grid;grid-template-columns:auto 1fr;gap:10px;align-items:center}.network-link-icon{width:42px;height:34px;display:flex;align-items:flex-end;gap:3px;justify-content:center}.network-link-icon.wifi span{width:6px;border-radius:6px;background:#41606b;animation:wifiPulse 1.7s ease-in-out infinite}.network-link-icon.wifi span:nth-child(1){height:9px}.network-link-icon.wifi span:nth-child(2){height:15px;animation-delay:.12s}.network-link-icon.wifi span:nth-child(3){height:22px;animation-delay:.24s}.network-link-icon.wifi span:nth-child(4){height:29px;animation-delay:.36s}.network-link-icon.wifi[data-bars='1'] span:nth-child(-n+1),.network-link-icon.wifi[data-bars='2'] span:nth-child(-n+2),.network-link-icon.wifi[data-bars='3'] span:nth-child(-n+3),.network-link-icon.wifi[data-bars='4'] span:nth-child(-n+4){background:#38e0b7;box-shadow:0 0 12px rgba(56,224,183,.45)}.network-link-icon.ethernet{align-items:center}.network-link-icon.ethernet::before{content:'↔';font-size:22px;font-weight:900;color:#38e0b7;border:2px solid #38e0b7;border-radius:10px;padding:2px 7px;box-shadow:0 0 14px rgba(56,224,183,.28);animation:etherPulse 1.8s ease-in-out infinite}.network-link-title{font-weight:800;color:#deedf0}.network-link-detail{color:#9eb3bd;font-size:11px}.network-link-meta{color:#77e8d1;font-size:11px;font-weight:700;margin-top:2px}@keyframes wifiPulse{0%,100%{transform:scaleY(.82);opacity:.72}50%{transform:scaleY(1);opacity:1}}@keyframes etherPulse{0%,100%{transform:translateX(0)}50%{transform:translateX(2px)}}.camera-health-grid span{display:block;color:#9eb3bd;font-size:10px;text-transform:uppercase}.camera-health-grid strong{display:block;font-size:13px;font-weight:600}.camera-health-note{color:#9eb3bd;margin:10px 0 0;overflow-wrap:anywhere}.camera-health-warning{color:#ffd195;margin:8px 0 0;white-space:pre-line}.camera-health-panel[data-stale=true]{border-color:#a36c42}.camera-health-panel details{margin-top:8px}.camera-health-panel summary{cursor:pointer}.camera-health-panel pre{white-space:pre-wrap;font:11px/1.5 system-ui;color:#acbec5}.overview-wall .camera-health-panel{display:none}:root[data-theme="light"] .network-link-card{background:#fff!important;border-color:#bfd1d8!important}:root[data-theme="light"] .network-link-title{color:#18303a!important}:root[data-theme="light"] .network-link-detail{color:#58717c!important}@media(prefers-color-scheme:light){:root[data-theme="auto"] .network-link-card{background:#fff!important;border-color:#bfd1d8!important}:root[data-theme="auto"] .network-link-title{color:#18303a!important}:root[data-theme="auto"] .network-link-detail{color:#58717c!important}}
@media(min-width:1100px){.viewer>.camera-health-panel .camera-health-grid{grid-template-columns:repeat(4,minmax(0,1fr))}}`;
document.head.append(style);
const n=(tag,text)=>{const e=document.createElement(tag);if(text)e.textContent=text;return e};
const size=v=>Number.isFinite(v)?(v/1073741824).toFixed(2)+' GiB':'—';
const percent=v=>Number.isFinite(v)?v.toFixed(1)+'%':'Measuring…';
const physicalCameraId=/^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$/;
let watchCached=null,watchChecked=-Infinity,watchPending=null;
function watchEndpoint(){return null} // No enrolled watch provider in the preview.
function normalizedOrigin(value){try{const url=new URL(value);return ['http:','https:'].includes(url.protocol)&&!url.username&&!url.password?url.origin:null}catch(_){return null}}
function viewerAddress(value){
 if(typeof value!=='string'||value.length>64)return null;
 if(/^\d{1,3}(\.\d{1,3}){3}$/.test(value)){const parts=value.split('.').map(Number);return parts.every(part=>part<=255)?parts.join('.'):null}
 if(!/^[0-9a-fA-F:]+$/.test(value)||!value.includes(':'))return null;
 try{return new URL('http://['+value+']/').hostname.slice(1,-1).toLowerCase()}catch(_){return null}
}
async function watchPresence(){
 const endpoint=watchEndpoint();if(!endpoint)return{status:'disabled'};
 if(watchPending)return watchPending;
 if(watchCached&&performance.now()-watchChecked<5000)return watchCached;
 const started=performance.now(),controller=new AbortController(),deadline=setTimeout(()=>controller.abort(),1500);
 watchPending=(async()=>{
  try{
   const response=await fetch(endpoint,{method:'GET',credentials:'omit',cache:'no-store',signal:controller.signal});
   if(!response.ok)throw Error('Watch presence unavailable');
   const data=await response.json();
   if(!data||data.version!==1||!Array.isArray(data.sessions)||data.sessions.length>128||!Number.isFinite(data.expiresAfterSeconds)||data.expiresAfterSeconds<=0||data.expiresAfterSeconds>25)throw Error('Invalid Watch presence');
   watchCached={status:'ready',data,receivedAt:started};
  }catch(_){watchCached={status:'unavailable'}}
  finally{clearTimeout(deadline);watchChecked=performance.now();watchPending=null}
  return watchCached;
 })();
 return watchPending;
}
function watchViewerSummary(base,result,origin,camera,now=performance.now()){
 const summary={status:result?.status||'unavailable',count:0,added:0,sessions:[],active:Number.isFinite(base?.active)?base.active:null};
 if(summary.status!=='ready')return summary;
 const data=result.data,age=Math.max(0,(now-result.receivedAt)/1000);
 if(!Number.isFinite(age)||age>=data.expiresAfterSeconds){summary.status='unavailable';return summary}
 const physical=typeof camera==='string'&&camera!=='primary'&&physicalCameraId.test(camera)?camera:null,host=normalizedOrigin(origin);
 const byAddress=new Map();
 for(const session of data.sessions){
  const address=viewerAddress(session?.address);
  if(!address||session.mode!=='live'||!Number.isFinite(session.lastSeenSeconds)||session.lastSeenSeconds<0||session.lastSeenSeconds+age>=data.expiresAfterSeconds||!Array.isArray(session.views))continue;
  const views=session.views.slice(0,16).filter(view=>view&&typeof view.cameraId==='string'&&physicalCameraId.test(view.cameraId)&&normalizedOrigin(view.origin)&&(physical?view.cameraId===physical:host&&normalizedOrigin(view.origin)===host));
  if(!views.length)continue;
  let row=byAddress.get(address);
  if(!row){row={address,browser:'CCC Watch',platform:'Watch',mode:'live',page:'watch',durationSeconds:0,lastSeenSeconds:Infinity,views:[]};byAddress.set(address,row)}
  row.durationSeconds=Math.max(row.durationSeconds,Number.isFinite(session.durationSeconds)?Math.max(0,Math.floor(session.durationSeconds)):0);
  row.lastSeenSeconds=Math.min(row.lastSeenSeconds,Math.floor(session.lastSeenSeconds+age));
  for(const view of views)if(!row.views.some(saved=>saved.origin===normalizedOrigin(view.origin)&&saved.cameraId===view.cameraId))row.views.push({origin:normalizedOrigin(view.origin),cameraId:view.cameraId,label:typeof view.label==='string'?view.label.slice(0,120):view.cameraId});
 }
 const activeAddresses=new Set((Array.isArray(base?.sessions)?base.sessions:[]).filter(session=>session&&['live','still'].includes(session.mode)).map(session=>viewerAddress(session.address)).filter(Boolean));
 summary.sessions=Array.from(byAddress.values()).map(session=>({...session,alsoBrowser:activeAddresses.has(session.address)}));
 summary.count=summary.sessions.length;summary.added=summary.sessions.filter(session=>!session.alsoBrowser).length;
 if(summary.active!==null)summary.active+=summary.added;
 return summary;
}
function renderWatchViewers(list,summary){
 if(summary.status==='unavailable'){list.append(n('p','Watch presence unavailable · retrying; browser counts are unchanged.'));return}
 for(const session of summary.sessions){const cameras=[...new Set(session.views.map(view=>view.label||view.cameraId))].join(', ');
  list.append(n('p',`${session.address} · CCC Watch · ${cameras} · live${session.alsoBrowser?' · already counted with an active browser':''} · ${Math.floor(session.durationSeconds/60)}m ${session.durationSeconds%60}s here · seen ${session.lastSeenSeconds}s ago`))}
}
function renderNetworkLink(card,net){const primary=net?.primary||{},icon=card.querySelector('.network-link-icon'),title=card.querySelector('.network-link-title'),detail=card.querySelector('.network-link-detail'),meta=card.querySelector('.network-link-meta');const type=primary.type||'offline';icon.className='network-link-icon '+(type==='ethernet'?'ethernet':'wifi');if(type==='wifi'){const pct=Number.isFinite(primary.signalPercent)?primary.signalPercent:null,bars=pct===null?0:Math.max(1,Math.min(4,Math.ceil(pct/25)));icon.dataset.bars=String(bars);title.textContent='Wi‑Fi link · '+(pct===null?'connected':pct+'%');detail.textContent=[primary.ssid||primary.name||'Wireless',primary.signalDbm?primary.signalDbm+' dBm':'',primary.state||''].filter(Boolean).join(' · ');meta.textContent=primary.txBitrateMbps?'Tx '+primary.txBitrateMbps+' Mbps':''}else if(type==='ethernet'){delete icon.dataset.bars;title.textContent='Ethernet link · connected';detail.textContent=primary.name||'Wired network';meta.textContent=primary.speedMbps?primary.speedMbps+' Mbps link speed':'Link speed unavailable'}else{icon.dataset.bars='0';title.textContent='Network link · offline';detail.textContent='No active uplink detected';meta.textContent=''}}
function mount(target,origin,prepend=false,getViewState=null){
 const panel=n('section');panel.className='camera-health-panel';panel.setAttribute('aria-label','Live device health');panel.append(n('h3','DEVICE HEALTH · LIVE'));
 const grid=n('div');grid.className='camera-health-grid';panel.append(grid);const values={};
 for(const [key,label] of [['cpu','CPU utilization'],['temp','CPU temperature'],['ram','RAM used / total'],['disk','Storage used / total']]){const item=n('div'),val=n('strong','—');item.append(n('span',label),val);grid.append(item);values[key]=val}
 const netCard=n('div');netCard.className='network-link-card';netCard.innerHTML='<div class="network-link-icon wifi" data-bars="0"><span></span><span></span><span></span><span></span></div><div><div class="network-link-title">Network link · checking</div><div class="network-link-detail">Detecting Wi‑Fi or Ethernet…</div><div class="network-link-meta"></div></div>';
  const note=n('p','Connecting to device health…');note.className='camera-health-note';const warning=n('p');warning.className='camera-health-warning';const details=n('details');details.append(n('summary','Bottlenecks & service status'));const extra=n('pre');details.append(extra);panel.append(netCard,note,warning,details);prepend?target.prepend(panel):target.append(panel);
 const viewers=n('details'),viewerTitle=n('summary','Active viewers · —'),viewerSummary=n('p'),viewerList=n('div'),viewerHelp=n('p','Counts browser sessions, not people. Tabs and embedded camera pages can appear separately, even at the same IP address. Live/still views are active; paused and hidden views are listed separately. Short heartbeat gaps show Reconnecting, not a new viewer. Visible sessions expire after 90 seconds; hidden sessions after 35 seconds. IP and approximate browser/platform labels are temporary, not authenticated identities or device hostnames. Internal probes and DVR jobs do not count.');
 viewerSummary.className=viewerHelp.className='camera-health-note';viewerList.style.cssText='max-height:240px;overflow:auto;overflow-wrap:anywhere';viewers.append(viewerTitle,viewerSummary,viewerList,viewerHelp);panel.insertBefore(viewers,details);
 const untrack=getViewState&&window.ViewerPresence?window.ViewerPresence.track(target,origin,getViewState):()=>{};
 let retired=false,busy=false,controller=null,timer=0;
 async function refresh(){if(retired||busy||document.hidden||!panel.getClientRects().length)return;busy=true;controller=new AbortController();const deadline=setTimeout(()=>controller.abort(),3000),watchRequest=watchPresence();
  try{const r=await fetch(new URL('/monitor/health',origin),{cache:'no-store',credentials:'omit',signal:controller.signal});if(!r.ok)throw Error('Health endpoint unavailable');const s=await r.json();if(retired)return;
   const stale=s.status!=='ready'||!Number.isFinite(s.sampleAgeSeconds)||s.sampleAgeSeconds>8;panel.dataset.stale=String(stale);
   renderNetworkLink(netCard,s.network);
    values.cpu.textContent=percent(s.cpuPercent);values.temp.textContent=Number.isFinite(s.temperatureC)?s.temperatureC.toFixed(1)+' °C':'Unavailable';values.ram.textContent=size(s.memory?.usedBytes)+' / '+size(s.memory?.totalBytes);values.disk.textContent=size(s.storage?.usedBytes)+' / '+size(s.storage?.totalBytes);
   note.textContent=(stale?'STALE / STARTING · ':'Updated '+s.sampleAgeSeconds+'s ago · ')+(s.storage?'Free '+size(s.storage.freeBytes):'Waiting for sample');warning.textContent=(s.warnings||[]).join('\n');
   const watchResult=await watchRequest;if(retired)return;
   let camera=null;try{camera=getViewState?.()?.camera}catch(_){}
   const v=s.viewers,watch=watchViewerSummary(v,watchResult,origin,camera);viewerList.replaceChildren();
   if(v&&Number.isFinite(v.active)){
    viewerTitle.textContent='Active viewers · '+watch.active+(watch.status==='unavailable'?' browser · Watch unavailable':'');
    viewerSummary.textContent=`${v.total} recent sessions · ${v.counts.live} live · ${v.counts.still} still · ${v.counts.paused} paused · ${v.counts.hidden} hidden`+(Number.isFinite(v.networkAddresses)?` · ${v.networkAddresses} network address(es)`:'');
    for(const [camera,counts] of Object.entries(v.cameras||{})){if(Object.values(counts).some(x=>x>0))viewerList.append(n('p',`${camera==='t-camera'?'T-Camera':camera==='primary'?'Primary HD camera':camera}: ${counts.live} live / ${counts.still} still / ${counts.paused} paused / ${counts.hidden} hidden`))}
    for(const session of v.sessions||[]){const mins=Math.floor(session.durationSeconds/60),secs=session.durationSeconds%60;viewerList.append(n('p',`Session ${session.number} · ${session.address||'IP unavailable'} · ${session.browser||'Unknown browser'} on ${session.platform||'unknown platform'} · ${session.page==='overview'?'Command Center':'Camera portal'} · ${session.camera==='t-camera'?'T-Camera':session.camera==='primary'?'Primary HD':session.camera} · ${session.mode}${session.connection==='reconnecting'?' · Reconnecting heartbeat':''} · ${mins}m ${secs}s here · seen ${session.lastSeenSeconds}s ago`))}
    if(!v.total)viewerList.append(n('p','No current browser sessions reported.'));
   }else{viewerTitle.textContent='Active viewers · unavailable';viewerSummary.textContent='Viewer reporting is not available on this device yet.'}
   if(watch.status==='ready')viewerSummary.textContent+=` · ${watch.count} Watch device(s) (${watch.added} additional)`;
   else if(watch.status==='unavailable')viewerSummary.textContent+=' · Watch presence unavailable';
   renderWatchViewers(viewerList,watch);
   if(watch.status!=='disabled')viewerHelp.textContent='Browser sessions retain their existing count. Watch viewers count once per network address and are not added again when that address already has an active browser. A shared address may represent several people. Watch entries expire after 25 seconds. '+viewerHelp.textContent.replace(/^Browser sessions retain their existing count\.[\s\S]*?Watch entries expire after 25 seconds\. /,'');
   const th=s.throttling;extra.textContent=[`CPU is total machine utilization across ${s.cpuCores||'—'} cores.`,`I/O wait: ${percent(s.ioWaitPercent)} · load: ${(s.load||[]).map(v=>v.toFixed(2)).join(' / ')}`,`RAM available: ${size(s.memory?.availableBytes)} (file cache is reclaimable).`,`Swap used: ${size(Number.isFinite(s.memory?.swapTotalBytes)?s.memory.swapTotalBytes-s.memory.swapFreeBytes:null)}`,`Throttling now: ${th?th.current.join(', ')||'none':'unavailable'}`,`Flags seen since boot: ${th?th.sinceBoot.join(', ')||'none':'unavailable'} (not necessarily active now)`,...(s.services||[]).map(v=>`${v.name}: ${v.active} / ${v.state} · ${v.restarts} restarts this boot`),'Service status samples every 15s; resource samples every 2s.','Camera capture rate, network delivery, and browser display rate are different measurements.'].join('\n');
  }catch(e){if(!retired){panel.dataset.stale='true';note.textContent='Health unavailable · last values may be stale';warning.textContent='Check device connection. Monitoring will retry.';viewerTitle.textContent='Active viewers · unavailable';viewerSummary.textContent='Last session details may be stale.'}}finally{clearTimeout(deadline);busy=false;controller=null}}
 const visible=()=>refresh();document.addEventListener('visibilitychange',visible);timer=setInterval(()=>{if(!panel.isConnected){dispose();return}refresh()},4000);refresh();
 function dispose(){retired=true;untrack();clearInterval(timer);controller?.abort();document.removeEventListener('visibilitychange',visible)}
 return dispose;
}
window.CameraHealth={mount};
document.addEventListener('DOMContentLoaded',()=>{const target=document.title.includes('Pi 3 Camera Controls')?document.querySelector('aside'):document.querySelector('.viewer');if(target)mount(target,location.origin,true,()=>window.CameraViewerState?.()||null)});
})();
