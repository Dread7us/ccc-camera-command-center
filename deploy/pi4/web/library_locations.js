/* One recording, multiple locations. Cloud access is always demand-driven. */
(()=>{'use strict';
 const cloudOnly=item=>item?.storage?.cloudOnly===true;
 const label=item=>item.storage?.dvr&&item.storage?.cloud?'DVR + Cloud':item.storage?.cloud?'Cloud':'DVR';
 const locationKey='ccc-library-location-v1';
 const options=[['all','DVR + Cloud · all recordings'],['dvr','On DVR · includes backed-up items'],['cloud','In Cloud · includes DVR copies'],['both','Stored in both'],['cloud-only','Cloud only'],['dvr-only','DVR only']];
 const control=document.createElement('label');control.className='library-location-control';control.append(document.createTextNode('Storage location'));
 const select=document.createElement('select');select.id='location';for(const[value,text]of options)select.add(new Option(text,value));control.append(select);$('searchButton').before(control);
 filterDefaults.location='all';let saved='all';try{saved=localStorage.getItem(locationKey)||saved}catch(_){}select.value=new URLSearchParams(location.search).get('location')||saved;if(!options.some(([v])=>v===select.value))select.value='all';
 const originalParams=params;params=()=>{const p=originalParams();p.set('location',select.value);return p};
 const originalLoad=load;load=(...args)=>{try{localStorage.setItem(locationKey,select.value)}catch(_){}return originalLoad(...args)};select.onchange=()=>load(true);
 const originalKey=libraryItemKey;libraryItemKey=item=>item.sha?JSON.stringify([item.camera,item.id,item.sha]):originalKey(item);
 function badge(item){const span=document.createElement('span');span.className='storage-location-badge';span.dataset.location=item.storage?.location||'dvr';span.textContent=label(item);span.title=item.storage?.cloud?`${item.storage.provider||'Cloud archive'} · last verified ${dateText(item.storage.verifiedEpoch)}. ${item.storage.dvr?'DVR original also available.':'Original is cloud-only; playback uses a temporary cache.'}`:'Original stored on DVR';return span}
 const originalProperties=mediaPropertyRows;mediaPropertyRows=(item,...args)=>{const rows=originalProperties(item,...args);if(item?.storage){rows.splice(3,0,['Storage location',label(item)]);if(item.storage.cloud)rows.push(['Cloud destination',item.storage.provider||'Cloud archive'],['Cloud copy last verified',dateText(item.storage.verifiedEpoch)],['Cloud playback','On-demand, checksum-verified temporary copy. No permanent DVR restore.'])}return rows};
 async function retrieve(item,status,alive=()=>true){
  const query=new URLSearchParams({camera:item.camera,id:item.id,sha:item.sha,start:'1'}),deadline=Date.now()+45*60*1000;
  while(alive()&&Date.now()<deadline){
   const response=await fetch('/storage/cloud/prepare?'+query,{cache:'no-store',signal:AbortSignal.timeout(12000)}),result=await response.json();
   if(!alive())throw Object.assign(Error('Preview closed'),{name:'AbortError'});
   if(result.state==='ready'){status.textContent='Verified cloud copy ready · temporary DVR cache.';return}
   if(result.state==='error'||!response.ok&&![202,429,503].includes(response.status))throw Error(result.message||result.error||'Cloud retrieval unavailable. Try again.');
   status.textContent=(result.message||'Retrieving cloud archive…')+(result.totalBytes?` ${Math.min(100,Math.round((result.receivedBytes||0)/result.totalBytes*100))}% downloaded`:'');
   await new Promise(resolve=>setTimeout(resolve,Math.max(1,Math.min(5,result.retryAfter||1))*1000));
  }
  throw Object.assign(Error(alive()?'Cloud retrieval is still running; reopen this preview to check progress.':'Preview closed'),{name:alive()?'Error':'AbortError'});
 }
 const originalProgressive=progressiveLibraryVideo;
 progressiveLibraryVideo=async(item,video,status,alive,onFull)=>{if(cloudOnly(item))await retrieve(item,status,alive);return originalProgressive(item,video,status,alive,onFull)};
 const originalCoral=bindCoralAnalysis;bindCoralAnalysis=item=>{if(!cloudOnly(item))return originalCoral(item);$('previewAnalyze').disabled=true;$('previewAnalyze').textContent='Cloud analysis saved';$('previewAnalyze').title='Saved detection overlays are available. Restore an original to DVR before requesting fresh Coral analysis.';$('previewAnalysisStatus').textContent='Cloud archive · saved Coral/Pixy overlays remain available.';return Promise.resolve()};
 function bindPhotoDownload(link,item,status,alive=()=>true){let ready=false,busy=false;const href=link.href;link.onclick=async event=>{if(ready)return;event.preventDefault();if(busy)return;busy=true;link.setAttribute('aria-disabled','true');try{await retrieve(item,status,alive);if(!alive())return;ready=true;link.href=href;link.textContent='Download image';status.textContent='Cloud image ready. Click Download image to save it.'}catch(error){if(alive())status.textContent=error.message}finally{busy=false;link.removeAttribute('aria-disabled')}}}
 const originalOpen=openMediaPreview;
 openMediaPreview=(item,media,originVideo)=>{
  if(!cloudOnly(item)||item.kind==='videos')return originalOpen(item,media,originVideo);
  const urls=previewMediaUrls(item);originalOpen(item,urls.thumb,originVideo);const generation=previewGeneration,alive=()=>activePreviewItem===item&&previewGeneration===generation,status=$('previewPlaybackStatus');status.hidden=false;$('download').href=urls.play+'&download=1';bindPhotoDownload($('download'),item,status,alive);
  retrieve(item,status,alive).then(()=>{if(!alive())return;$('image').src=urls.media;$('download').href=urls.play+'&download=1';$('download').onclick=null;previewProperties=null;requestMediaProperties()}).catch(error=>{if(alive()){status.textContent=error.message;const retry=document.createElement('button');retry.type='button';retry.textContent='Retry cloud retrieval';retry.onclick=()=>openMediaPreview(item,media,originVideo);status.append(document.createTextNode(' '),retry)}});
 };
 const originalSelected=setItemSelected;setItemSelected=(item,checked)=>{if(cloudOnly(item)){if(checked)$('selectionStatus').textContent='Cloud-only archives are not deleted by DVR cleanup. Cloud copies remain safe.';return}return originalSelected(item,checked)};
 const originalReview=reviewItemDelete;reviewItemDelete=items=>{const local=items.filter(item=>!cloudOnly(item));if(!local.length){$('selectionStatus').textContent='Cloud-only archives are not deleted by DVR cleanup.';return}originalReview(local);if(local.some(item=>item.storage?.cloud))$('itemDeleteSummary').textContent+=' Only DVR copies will be removed; verified cloud archives stay in the Library.'};
 const originalRender=renderItem;renderItem=item=>{
  const card=originalRender(item);card.classList.add('has-storage-location');const actions=card.querySelector('.item-actions');actions?.append(badge(item));
  if(cloudOnly(item)){
   card.classList.add('cloud-only-item');for(const element of card.querySelectorAll('.item-select input,.trash-button')){element.disabled=true;element.title='Cloud-only archive. DVR deletion never deletes cloud data.'}
   const note=document.createElement('p');note.className='cloud-retrieval-note';note.textContent='Original in cloud · retrieve on demand';card.querySelector('.card-title')?.after(note);
   if(item.kind==='photos'){const status=document.createElement('span');status.className='detection-status';status.setAttribute('role','status');card.append(status);for(const link of card.querySelectorAll('.card-downloads a'))bindPhotoDownload(link,item,status,()=>card.isConnected)}
  }
  return card;
 };
 const css=document.createElement('style');css.textContent=`.searchbar:has(#location){grid-template-columns:minmax(180px,2fr) repeat(3,minmax(125px,1fr)) auto}.storage-location-badge{display:inline-flex;align-items:center;gap:5px;padding:5px 9px;border:1px solid var(--line2);border-radius:999px;font:750 10px/1.3 system-ui;white-space:nowrap;color:var(--muted);background:var(--panel2);margin-left:auto}.storage-location-badge[data-location=cloud]{color:var(--mint);border-color:color-mix(in srgb,var(--mint) 45%,var(--line2));background:color-mix(in srgb,var(--mint) 10%,var(--panel))}.storage-location-badge[data-location=both]{color:var(--text);border-color:var(--mint)}.has-storage-location .item-actions{flex-wrap:wrap;gap:7px}.cloud-retrieval-note{font:600 10px/1.5 system-ui;color:var(--mint);margin:0 14px 5px}.cloud-only-item .item-select,.cloud-only-item .trash-button{opacity:.45;cursor:not-allowed}.library-location-control select{max-width:100%}@media(max-width:1100px){.searchbar:has(#location){grid-template-columns:1fr 1fr}.searchbar:has(#location)>:first-child{grid-column:1/-1}}@media(max-width:600px){.searchbar:has(#location){grid-template-columns:1fr}.searchbar:has(#location)>:first-child{grid-column:auto}}`;
 document.head.append(css);
 window.CCCLibraryLocations={cloudOnly,label,retrieve};
})();
