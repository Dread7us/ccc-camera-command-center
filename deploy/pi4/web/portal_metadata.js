/* Immutable archive-key metadata; no current camera frame substitution. */
(()=>{'use strict';
 const requests=new WeakMap();
 function element(tag,text,className){const value=document.createElement(tag);if(text)value.textContent=text;if(className)value.className=className;return value}
 function render(target,data){
  const rows=element('dl',null,'portal-metadata-grid');
  const numeric=value=>typeof value==='number'&&Number.isFinite(value);
  let captured='Not recorded';
  if(numeric(data.epoch)&&data.epoch>0){const date=new Date(data.epoch*1000);if(Number.isFinite(date.getTime()))captured=date.toLocaleString()}
  const pairs=[['Captured · local time',captured],['Permanent event',data.archiveId?'#'+data.archiveId:'Not recorded'],
   ['Trigger',data.trigger||'Not recorded'],['Camera / source',data.cameraLabel||data.source||'Not recorded'],
   ['Original image',numeric(data.width)&&numeric(data.height)?data.width+' × '+data.height:'Not recorded'],
   ['Original file size',numeric(data.jpegBytes)?(data.jpegBytes/1024).toFixed(1)+' KB':'Not recorded'],
   ['Viewers reported at capture',numeric(data.clients)?String(data.clients):'Not recorded']];
  for(const [label,value] of pairs){const row=element('div');row.append(element('dt',label),element('dd',String(value).slice(0,240)));rows.append(row)}
  target.replaceChildren(element('h3','Saved image metadata'),rows);
  const details=element('details'),summary=element('summary','All saved metadata'),pre=element('pre',JSON.stringify(data,null,2).slice(0,20000));
  details.append(summary,pre);target.append(details);
 }
 async function load(viewer,key){
  if(!viewer||typeof key!=='string'||!/^((event|history)-[0-9-]+)$/.test(key))return;
  requests.get(viewer)?.controller.abort();
  const controller=new AbortController(),request={controller,key};requests.set(viewer,request);
  const panel=element('section','Loading saved image metadata…','portal-metadata');viewer.append(panel);
  const timeout=setTimeout(()=>controller.abort(),5000);
  try{
   const response=await fetch('/archive/metadata?key='+encodeURIComponent(key),{cache:'no-store',signal:controller.signal});
   if(!response.ok)throw Error('Metadata unavailable');const data=await response.json();
   if(requests.get(viewer)!==request||!panel.isConnected)return;
   if(!data||typeof data!=='object'||Array.isArray(data))throw Error('Invalid saved metadata');
   if(data.storageKey&&data.storageKey!==key)throw Error('Different capture generation');
   render(panel,data);
  }catch(_){if(requests.get(viewer)===request&&panel.isConnected)panel.textContent='Saved metadata is unavailable for this generation. Original downloads remain unchanged.'}
  finally{clearTimeout(timeout)}
 }
 window.PortalMetadata={load};
})();
