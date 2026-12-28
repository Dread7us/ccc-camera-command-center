/* Persistent local status only: never invokes a provider check or starts a job. */
(function(root,factory){'use strict';const api=factory();if(typeof module==='object'&&module.exports)module.exports=api;if(root?.document){root.CCCCloudAttention=api;api.start(root)}})(typeof window==='undefined'?null:window,function(){'use strict';
const KEY='ccc-cloud-attention-v1',ENDPOINT='/storage/library/attention',POLL_MS=30000,MAX=128;
const stamp=value=>typeof value==='number'&&Number.isFinite(value)&&value>=0;
function row(value){
 if(!value||typeof value!=='object'||typeof value.id!=='string'||!/^[A-Za-z0-9_.-]{1,128}$/.test(value.id)||!['authorization-required','verified','unverified'].includes(value.state))throw Error('Invalid attention state');
 if(!stamp(value.failedAt)||!stamp(value.verifiedAt))throw Error('Invalid verification time');
 return {id:value.id,name:typeof value.name==='string'?value.name.slice(0,120):'Google Drive',provider:typeof value.provider==='string'?value.provider.slice(0,40):'drive',state:value.state,failedAt:value.failedAt,verifiedAt:value.verifiedAt};
}
function merge(previous,payload){
 if(payload?.version!==1||!Array.isArray(payload.destinations)||payload.destinations.length>MAX)throw Error('Connection status unavailable');
 const incoming=payload.destinations.map(row),ids=new Set();for(const item of incoming){if(ids.has(item.id))throw Error('Duplicate connection');ids.add(item.id)}
 let configured=null;
 if(Object.prototype.hasOwnProperty.call(payload,'configuredDestinationIds')){
  const values=payload.configuredDestinationIds;
  if(!Array.isArray(values)||values.length>20||values.some(id=>typeof id!=='string'||!/^[A-Za-z0-9_-]{1,48}$/.test(id))||new Set(values).size!==values.length)throw Error('Configured destinations unavailable');
  configured=new Set(values);if(incoming.some(item=>!configured.has(item.id)))throw Error('Contradictory configured destinations');
 }
 const current=new Map(previous.filter(item=>!configured||configured.has(item.id)).map(item=>[item.id,{...item}]));
 for(const item of incoming){const old=current.get(item.id);
  if(item.state==='authorization-required'&&item.failedAt>=Math.max(old?.failedAt||0,item.verifiedAt))current.set(item.id,item);
  else if(item.state==='verified'&&item.verifiedAt>0&&item.verifiedAt>=Math.max(item.failedAt,old?.failedAt||0))current.delete(item.id);
 }
 return [...current.values()].sort((a,b)=>a.id.localeCompare(b.id));
}
function load(storage){try{const value=JSON.parse(storage.getItem(KEY)||'null');if(value?.version!==1||!Array.isArray(value.issues)||value.issues.length>MAX)return [];return value.issues.map(row).filter(item=>item.state==='authorization-required')}catch{return []}}
function save(storage,issues){try{storage.setItem(KEY,JSON.stringify({version:1,issues}))}catch{}}
function reconnect(issues){return '/library-workflows'+(issues.length===1?'?'+new URLSearchParams({reconnect:issues[0].id}):'')+'#cloud'}
function start(win){
 if(win.__cccCloudAttentionStarted||win.top!==win)return null;win.__cccCloudAttentionStarted=true;
 const doc=win.document;let storage;try{storage=win.localStorage}catch{}
 let issues=load(storage),banner=null,signature='',timer=null,busy=false,stopped=false,generation=0,controller=null;
 const make=(tag,text,cls)=>{const el=doc.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el};
 function mount(){if(!banner||!doc.body)return;const overview=doc.querySelector('.camera-overview[open]'),header=overview?.querySelector('.overview-top'),container=header?.parentNode;
  if(overview&&header&&container){if(banner.parentNode!==container||banner.previousElementSibling!==header)container.insertBefore(banner,header.nextSibling)}
  else if(banner.parentNode!==doc.body)doc.body.prepend(banner);
 }
 function render(){const next=JSON.stringify(issues);if(!issues.length){if(banner)banner.remove();banner=null;signature=next;return}
  if(!banner){banner=make('aside',undefined,'ccc-cloud-attention');banner.id='ccc-cloud-attention';banner.setAttribute('role','status');banner.setAttribute('aria-live','polite');banner.setAttribute('aria-atomic','true')}
  if(signature!==next){const icon=make('span','!','ccc-cloud-attention-mark');icon.setAttribute('aria-hidden','true');
   const drive=issues.length===1&&issues[0].provider==='drive',copy=make('div',undefined,'ccc-cloud-attention-copy');copy.append(make('strong',issues.length===1?(drive?'Google Drive needs reconnecting':'Cloud account needs reconnecting'):'Cloud accounts need reconnecting'),make('span','Reconnect to resume verified cloud backups.','ccc-cloud-attention-detail'));
   const link=make('a',issues.length===1?(drive?'Reconnect Drive':'Reconnect account'):'Review connections','ccc-cloud-attention-action');link.href=reconnect(issues);link.setAttribute('aria-label',issues.length===1?'Reconnect '+(drive?'Google Drive':'cloud account')+' for '+issues[0].name:'Review cloud connections that need reconnecting');
   banner.replaceChildren(icon,copy,link);signature=next;
  }mount();
 }
 function schedule(){win.clearTimeout(timer);if(!stopped)timer=win.setTimeout(refresh,POLL_MS)}
 async function refresh(){
  if(stopped||busy||doc.hidden){schedule();return}busy=true;const session=++generation,request=new win.AbortController();controller=request;const deadline=win.setTimeout(()=>request.abort(),6000);
  try{const response=await win.fetch(ENDPOINT,{method:'GET',cache:'no-store',credentials:'same-origin',signal:request.signal});if(!response.ok)throw Error('Status unavailable');const payload=await response.json();
   if(stopped||session!==generation)return;issues=merge(issues,payload);save(storage,issues);render();
  }catch{/* A failed/unknown check cannot clear an existing reconnect notice. */}
  finally{win.clearTimeout(deadline);if(session===generation){controller=null;busy=false;schedule()}}
 }
 const observer=new win.MutationObserver(mount);observer.observe(doc.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['open']});
 doc.addEventListener('visibilitychange',()=>{if(!doc.hidden&&!stopped)refresh()});
 win.addEventListener('pagehide',()=>{stopped=true;generation++;busy=false;controller?.abort();controller=null;win.clearTimeout(timer);observer.disconnect()});
 win.addEventListener('pageshow',event=>{if(!event.persisted)return;stopped=false;observer.observe(doc.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:['open']});render();refresh()});
 render();refresh();return {refresh,get issues(){return issues.map(item=>({...item}))}};
}
return {KEY,ENDPOINT,POLL_MS,merge,load,reconnect,start};
});
