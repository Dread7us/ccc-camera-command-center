/* The physical camera kiosk must not decode invisible video with its panel off.
 * Existing control polls provide power observations; no extra polling is added.
 * Remote Controls, embedded pages and normal browser tabs keep their own live
 * preferences and are never governed by the camera computer's display. */
(()=>{'use strict';
 const local=['127.0.0.1','localhost','[::1]'].includes(location.hostname);
 if(!local||window.self!==window.top||!new URLSearchParams(location.search).has('kiosk-build')||typeof liveFrame!=='function')return;
 let physical=null,paused=false,visibility=null;
 function recording(){return Boolean(window.CameraKioskRecordingActive?.())}
 function renderBody(){
  const style=document.body?.style;if(!style)return;
  if(paused){
   if(visibility===null)visibility={value:style.getPropertyValue('content-visibility'),priority:style.getPropertyPriority('content-visibility')};
   style.setProperty('content-visibility','hidden','important');
  }else if(visibility!==null){
   if(visibility.value)style.setProperty('content-visibility',visibility.value,visibility.priority);
   else style.removeProperty('content-visibility');
   visibility=null;
  }
 }
 const readStatus=typeof status==='function'?status:null;
 const render=typeof renderStatus==='function'?renderStatus:null;
 if(readStatus)status=function(...args){if(!paused)return readStatus.apply(this,args)};
 if(render)renderStatus=function(...args){if(!paused)return render.apply(this,args)};
 function refresh(){
  const next=physical===false&&!recording();
  if(next===paused)return;
  paused=next;
  renderBody();
  if(paused)clearTimeout(timer);
  window.dispatchEvent(new CustomEvent('tcamera-kiosk-power',{detail:{paused}}));
  if(!paused&&!document.hidden){
   if(render)renderStatus();
   if(readStatus)status();
   if(live)liveFrame();
  }
 }
 const frame=liveFrame;
 liveFrame=function(...args){if(paused){clearTimeout(timer);return}return frame.apply(this,args)};
 window.CameraKioskPower={get paused(){return paused},refresh,update(value){
  // Missing or unknown observations fail open; old backends remain compatible.
  physical=value==='off'?false:value==='on'?true:null;refresh();
 }};
})();
