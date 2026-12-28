/* Local-camera empty state and ephemeral presence; no capture/settings writes. */
(()=>{'use strict';
 document.addEventListener('DOMContentLoaded',()=>{
  const health=document.querySelector('.viewer > .camera-health-panel'),side=document.querySelector('.side');
  if(health&&side)side.append(health);
  window.CameraViewerState=()=>({page:'portal',camera:document.querySelector('#photo')?.dataset.cameraId&&document.querySelector('#photo').dataset.cameraId!=='t-camera'?'primary':liveSource==='imx'?'primary':'t-camera',
   mode:live?'live':(selected||document.querySelector('#photo')?.naturalWidth)?'still':'paused'});
  const params=new URLSearchParams(location.search),photo=document.querySelector('#photo');
  async function initialLocalFrame(){
   if(!photo||live||selected)return;
   try{
    const response=await fetchDeadline('/cameras',{cache:'no-store'},3000);
    if(!response.ok)return;const catalog=await response.json();
    const selectedId=typeof catalog.selected==='string'?catalog.selected:catalog.selected?.id;
    const camera=(catalog.cameras||[]).find(item=>item.id===selectedId&&item.connected);
    if(!camera||!catalog.worker?.healthy||live||selected)return;
    if(params.get('camera')&&params.get('camera')!==camera.id)return;
    const label=String(camera.model||camera.label||'Camera').slice(0,80);
    const heading=document.querySelector('.title h1');if(heading)heading.textContent=label.toUpperCase()+' · CAMERA CONTROLS';
    const caption=document.querySelector('.title p');if(caption)caption.textContent='Local camera · live preview and saved event history';
    document.title=label.toUpperCase()+' · Camera controls';
    const loaded=await verifiedImage('/imx/preview.jpg?camera='+encodeURIComponent(camera.id)+'&t='+Date.now(),100,5000);
    if(live||selected)return;
    if(!await commitViewerImage({loaded,cameraId:camera.id}))return;
    const mode=document.querySelector('#mode');if(mode){mode.textContent='CAMERA SNAPSHOT';mode.disabled=true}
    document.querySelector('#position').textContent='Current camera snapshot · live preview is off';
    const details=document.querySelector('#details');
    if(details&&!selected){details.replaceChildren();const note=document.createElement('p');note.className='portal-empty-note';
     note.textContent='No new event is selected. Capture an image or open Capture Archive to view saved images and their metadata. Motion recording settings have not been changed.';details.append(note)}
    const events=document.querySelector('#events .empty');if(events)events.textContent='No recent events for the selected motion source. Saved history remains in Capture Archive.';
    window.dispatchEvent(new Event('tcamera-view-source'));
   }catch(_){/* Existing live/manual controls remain the recovery path. */}
  }
  if(params.get('device-view')==='1'||!selected)setTimeout(initialLocalFrame,800);
 });
})();
