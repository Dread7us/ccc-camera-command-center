/* Portal live transport bridge. Existing still/event/record controls stay owned
 * by the portal; only its live rendering surface changes while H.264 is on. */
(()=>{'use strict';
 if(typeof liveFrame!=='function'||typeof stopLive!=='function'||!window.CCCLiveStream)return;
 const photo=document.getElementById('photo');if(!photo)return;
 const canvas=document.createElement('canvas');canvas.id='efficientLiveCanvas';canvas.hidden=true;canvas.style.pointerEvents='none';photo.after(canvas);
 let player=null,signature='',rateAt=0;
 function geometry(){if(canvas.hidden)return;canvas.style.cssText=photo.style.cssText;canvas.style.removeProperty('visibility');canvas.style.pointerEvents='none';canvas.style.zIndex='1'}
 new MutationObserver(geometry).observe(photo,{attributes:true,attributeFilter:['style','class']});
 function finish(){player?.stop();player=null;signature='';canvas.hidden=true;photo.style.removeProperty('visibility');window.CCCLiveSurface=null;window.CCCLiveDimensions=null}
 const originalFrame=liveFrame,originalStop=stopLive;
 liveFrame=function(){const options=window.CCCLiveTransport;if(!live||liveSource!=='imx'||!options?.enabled||!options.available){finish();return originalFrame()}
  clearTimeout(timer);const key=options.cameraId+':'+options.path;if(player&&signature===key)return;
  finish();signature=key;photo.dataset.cameraId=options.cameraId;photo.classList.add('pi-live');window.dispatchEvent(new CustomEvent('tcamera-view-source'));
  player=new window.CCCLiveStream(canvas,{onState:kind=>{if(kind==='reconnecting'){const badge=document.getElementById('mode');if(badge)badge.textContent='RECONNECTING · LAST FRAME'}},onFrame:frame=>{
   if(!live||liveSource!=='imx')return;canvas.hidden=false;photo.style.visibility='hidden';window.CCCLiveSurface=canvas;window.CCCLiveDimensions={width:frame.width,height:frame.height};window.tcameraLiveGeometry?.(frame.width,frame.height);geometry();
   const badge=document.getElementById('mode');if(badge&&Date.now()-rateAt>500){badge.textContent=(frame.fps===null?'LIVE':frame.fps.toFixed(1)+' FPS')+' · '+frame.codec;rateAt=Date.now()}
  }});player.start('/controls/stream.mjpg',options.path);
 };
 stopLive=function(){finish();return originalStop()};
 window.addEventListener('ccc-live-transport',event=>{const value=event.detail,key=value.cameraId+':'+value.enabled+':'+value.available;if(canvas.dataset.preference===key)return;canvas.dataset.preference=key;if(live&&liveSource==='imx'&&!document.hidden){finish();clearTimeout(timer);liveFrame()}});
 document.addEventListener('visibilitychange',()=>{if(document.hidden)finish();else if(live&&liveSource==='imx')liveFrame()});window.addEventListener('pagehide',finish);
})();
