/* Lightweight Library entry point; never waits on cloud/encoding in a list load. */
(()=>{'use strict';
 const root=document.querySelector('.storage-overview');if(!root)return;
 const section=document.createElement('section');section.dataset.storageDashboard='library';section.setAttribute('aria-label','Storage and automation overview');root.after(section);
 const dashboard=window.LibraryStorageOverview?.mount(section);
 async function status(){await dashboard?.refresh()}
 const toolbar=document.querySelector('.selection-toolbar');if(toolbar&&typeof selectedLibraryItems!=='undefined'){
  for(const [label,enabled]of [['Protect selected',true],['Remove protection',false]]){const button=document.createElement('button');button.type='button';button.textContent=label;button.title='Protection affects automatic storage workflows only—not your explicit manual deletions.';button.disabled=true;toolbar.append(button);const sync=()=>{button.disabled=selectedLibraryItems.size===0};new MutationObserver(sync).observe(document.getElementById('selectionSummary'),{childList:true,subtree:true});button.onclick=async()=>{button.disabled=true;try{const items=[...selectedLibraryItems.values()].map(({camera,id,sha,bytes})=>({camera,id,sha,bytes})),r=await fetch('/storage/lifecycle/protect',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items,enabled}),signal:AbortSignal.timeout(10000)}),d=await r.json();if(!r.ok)throw Error(d.error);document.getElementById('selectionStatus').textContent=`${d.items} item(s) ${enabled?'protected from':'no longer protected from'} automatic workflows.`;await status()}catch(e){document.getElementById('selectionStatus').textContent=e.message}finally{sync()}}}
 }
})();
