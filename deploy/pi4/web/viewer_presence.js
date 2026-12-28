/* Temporary page/device presence only. No cookies, storage or fingerprinting. */
(()=>{'use strict';
const entries=new Map(), heartbeatMs=10000;
const cameraId=/^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$/, modePriority={live:3,still:2,paused:1,hidden:0};
let suspended=false;
function randomId(){
 const bytes=new Uint8Array(16);
 if(!window.crypto?.getRandomValues)return null; // Never substitute a persistent identifier.
 window.crypto.getRandomValues(bytes);
 return Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');
}
function leave(entry){
 if(!entry.registered)return;
 entry.registered=false;entry.lastState='';
 // Best effort only: expiry handles browser/connection loss, even if beacon fails.
 try{navigator.sendBeacon(entry.origin+'/monitor/viewer',new Blob([JSON.stringify({id:entry.id,action:'leave'})],{type:'text/plain'}))}catch(_){}
}
function stateFor(entry){
 const states=[];
 for(const claim of entry.claims){
  if(!claim.target.isConnected)continue;
  try{const state=claim.getState();if(state)states.push(state)}catch(_){}
 }
 // Visible command-center tiles replace the underlying portal, but a paused
 // tile must never hide another camera that is still being watched.
 const overview=states.filter(s=>s.page==='overview'), eligible=overview.length?overview:states;
 if(!eligible.length)return null;
 const cameras=new Map();
 for(const state of eligible){
  const camera=typeof state.camera==='string'&&cameraId.test(state.camera)?state.camera:'primary';
  const mode=Object.hasOwn(modePriority,state.mode)?state.mode:'paused';
  if(!cameras.has(camera)||modePriority[mode]>modePriority[cameras.get(camera)])cameras.set(camera,mode);
 }
 const ranked=Array.from(cameras,([camera,mode])=>({camera,mode})).sort((a,b)=>modePriority[b.mode]-modePriority[a.mode]||a.camera.localeCompare(b.camera));
 const strongest=ranked[0], views=ranked.slice(0,16).map(view=>({camera:view.camera,mode:document.hidden?'hidden':view.mode}));
 return {page:overview.length?'overview':'portal',camera:strongest.camera,
  mode:document.hidden?'hidden':strongest.mode,views};
}
async function tick(entry){
 if(suspended||entry.busy||!entry.id)return;
 const state=stateFor(entry);
 if(!state){leave(entry);return}
 const signature=JSON.stringify(state),now=performance.now();
 // Hidden sessions report once and then expire; no background keepalive traffic.
 if(signature===entry.lastState&&(state.mode==='hidden'||now-entry.sent<heartbeatMs))return;
 if(now-entry.attempt<1000)return;
 entry.attempt=now;entry.busy=true;
 const controller=new AbortController(),deadline=setTimeout(()=>controller.abort(),2500);
 try{
  const response=await fetch(entry.origin+'/monitor/viewer',{method:'POST',
   credentials:'omit',cache:'no-store',headers:{'Content-Type':'text/plain'},
   // Older camera hosts accept only these two buckets. Keep physical views
   // internally until a host advertises support for the extended contract.
   body:JSON.stringify({id:entry.id,action:'heartbeat',page:state.page,
    camera:state.camera==='t-camera'?'t-camera':'primary',mode:state.mode}),signal:controller.signal});
  if(response.ok){entry.lastState=signature;entry.sent=now;entry.registered=true}
  else entry.attempt=performance.now()+9000;
 }catch(_){entry.attempt=performance.now()+9000}finally{
  clearTimeout(deadline);entry.busy=false;
  // Disposal can race an in-flight heartbeat; leave after it completes too.
  if(suspended||!entry.claims.size||!stateFor(entry))leave(entry);
  if(!entry.claims.size&&entries.get(entry.origin)===entry)entries.delete(entry.origin);
 }
}
function track(target,origin,getState){
 origin=new URL(origin,location.href).origin;
 if(!/^https?:\/\//.test(origin))return ()=>{};
 let entry=entries.get(origin);
 if(!entry){if(entries.size>=32)return ()=>{};entry={origin,id:randomId(),claims:new Set(),busy:false,registered:false,
  lastState:'',sent:-Infinity,attempt:-Infinity};entries.set(origin,entry)}
 const claim={target,getState};entry.claims.add(claim);tick(entry);
 let disposed=false;
 return ()=>{if(disposed)return;disposed=true;entry.claims.delete(claim);
  if(!entry.claims.size){leave(entry);if(!entry.busy)entries.delete(origin)}else tick(entry)};
}
// One timer per document, not one per panel; panel visibility never gates presence.
setInterval(()=>{for(const entry of entries.values())tick(entry)},1000);
document.addEventListener('visibilitychange',()=>{for(const e of entries.values())tick(e)});
window.addEventListener('pagehide',()=>{suspended=true;for(const e of entries.values())leave(e)});
window.addEventListener('pageshow',()=>{suspended=false;for(const e of entries.values()){e.attempt=-Infinity;tick(e)}});
window.ViewerPresence={track};
})();
