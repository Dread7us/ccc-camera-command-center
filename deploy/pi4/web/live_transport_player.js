/* One frame-aware native connection for Controls in both MJPEG and H.264 mode.
 * The efficient-stream switch selects compression, not serial snapshot delivery.
 * Existing still/event/record controls remain owned by the portal. */
(()=>{'use strict';
 if(typeof liveFrame!=='function'||typeof stopLive!=='function'||!window.CCCLiveStream)return;
 const photo=document.getElementById('photo');if(!photo)return;
 const canvas=document.createElement('canvas');canvas.id='efficientLiveCanvas';canvas.hidden=true;canvas.style.pointerEvents='none';photo.after(canvas);
 let player=null,signature='',rateAt=0,displayedFps=null;
 function geometry(){if(canvas.hidden)return;canvas.style.cssText=photo.style.cssText;canvas.style.removeProperty('visibility');canvas.style.pointerEvents='none';canvas.style.zIndex='1'}
 new MutationObserver(geometry).observe(photo,{attributes:true,attributeFilter:['style','class']});
 function finish(){player?.stop();player=null;signature='';displayedFps=null;canvas.hidden=true;photo.style.removeProperty('visibility');window.CCCLiveSurface=null;window.CCCLiveDimensions=null}
 const originalFrame=liveFrame,originalStop=stopLive;
 liveFrame=function(){const options=window.CCCLiveTransport;if(!live||liveSource!=='imx'||!options?.cameraId||!options.width||!options.height||typeof window.TCameraPreview!=='function'){finish();return originalFrame()}
  const relay=window.CCCSharedPreviewTarget?.cameraId===options.cameraId?window.CCCSharedPreviewTarget:null;
  const h264=options.enabled&&options.available?(window.CCCSharedPreviewUrl?.(relay,'mp4')||options.path):'';
  clearTimeout(timer);const key=options.cameraId+':'+(h264||'native-mjpeg');if(player&&signature===key)return;
  finish();signature=key;photo.dataset.cameraId=options.cameraId;photo.classList.add('pi-live');window.dispatchEvent(new CustomEvent('tcamera-view-source'));
  player=new window.CCCLiveStream(canvas,{onState:kind=>{if(kind==='reconnecting'){const badge=document.getElementById('mode');if(badge)badge.textContent='RECONNECTING · LAST FRAME'}},onFrame:frame=>{
   if(!live||liveSource!=='imx')return;canvas.hidden=false;if(photo.style.visibility!=='hidden'){photo.style.visibility='hidden';geometry()}window.CCCLiveSurface=canvas;window.CCCLiveDimensions={width:frame.width,height:frame.height};
   window.tcameraLiveGeometry?.(frame.width,frame.height);geometry();
   if(Number.isFinite(frame.fps)&&frame.fps>=0)displayedFps=frame.fps;
   if(Date.now()-rateAt>500){const text=displayedFps===null?'— FPS':displayedFps.toFixed(1)+' FPS',badge=document.getElementById('mode'),fps=document.getElementById('fpsBadge');if(badge)badge.textContent=text+' · '+frame.codec;if(fps){fps.textContent=text;fps.hidden=false}rateAt=Date.now()}
  }});player.start(window.CCCSharedPreviewUrl?.(relay,'mjpeg')||'/controls/stream.mjpg?cameraId='+encodeURIComponent(options.cameraId),h264);
 };
 stopLive=function(){finish();return originalStop()};
 window.addEventListener('tcamera-kiosk-power',event=>{if(event.detail?.paused)finish()});
 window.addEventListener('ccc-shared-preview',()=>{if(live&&liveSource==='imx'&&!document.hidden){finish();clearTimeout(timer);liveFrame()}});
 window.addEventListener('ccc-live-transport',event=>{const value=event.detail,key=value.cameraId+':'+value.enabled+':'+value.available;if(canvas.dataset.preference===key)return;canvas.dataset.preference=key;if(live&&liveSource==='imx'&&!document.hidden){finish();clearTimeout(timer);liveFrame()}});
 document.addEventListener('visibilitychange',()=>{if(document.hidden)finish();else if(live&&liveSource==='imx')liveFrame()});window.addEventListener('pagehide',finish);
})();
