/* Frame-aware live delivery. Stable canvas keeps the last complete image while
 * reconnecting. H.264 uses a shared source encoder, with native MJPEG fallback. */
(function(root){'use strict';
 const MAX_BOX=16*1024*1024;
 class Mp4Boxes{
  constructor(emit){this.emit=emit;this.buffer=new Uint8Array(0)}
  push(chunk){if(this.buffer.length+chunk.length>MAX_BOX+65536)throw Error('Live buffer exceeded');const joined=new Uint8Array(this.buffer.length+chunk.length);joined.set(this.buffer);joined.set(chunk,this.buffer.length);this.buffer=joined;
   while(this.buffer.length>=8){const size=new DataView(this.buffer.buffer,this.buffer.byteOffset).getUint32(0);if(size<8||size>MAX_BOX)throw Error('Invalid live MP4 box');if(this.buffer.length<size)return;const box=this.buffer.slice(0,size);this.buffer=this.buffer.slice(size);this.emit(new TextDecoder().decode(box.subarray(4,8)),box)}
  }
 }
 function avcMime(bytes){for(let i=4;i+8<bytes.length;i++)if(bytes[i]===97&&bytes[i+1]===118&&bytes[i+2]===99&&bytes[i+3]===67&&bytes[i+4]===1)return 'video/mp4; codecs="avc1.'+[...bytes.slice(i+5,i+8)].map(n=>n.toString(16).padStart(2,'0')).join('')+'"';throw Error('Missing live H.264 configuration')}
 class LiveStream{
  constructor(canvas,options={}){this.canvas=canvas;this.options=options;this.generation=0;this.running=false;this.failures=0;this.timers=new Set()}
  start(url,h264=''){this.stop();this.running=true;this.url=url;this.h264=h264;this.failures=0;this.presentedFrames=0;this.connect()}
  stop(){this.running=false;this.generation++;this.clear();this.jpeg?.stop();this.jpeg=null}
  clear(){for(const t of this.timers)root.clearTimeout(t);this.timers.clear();this.abort?.abort();this.reader?.cancel().catch(()=>{});this.reader=null;if(this.video){if(this.video.cancelVideoFrameCallback)this.video.cancelVideoFrameCallback(this.videoFrame);else root.cancelAnimationFrame?.(this.videoFrame);this.video.pause();this.video.removeAttribute('src');this.video.load();this.video.remove();this.video=null}if(this.objectUrl){root.URL.revokeObjectURL(this.objectUrl);this.objectUrl=null}this.media=null;this.buffer=null;this.queue=[]}
  later(fn,ms){const id=root.setTimeout(()=>{this.timers.delete(id);fn()},ms);this.timers.add(id)}
  valid(g){return this.running&&g===this.generation}
  report(kind,detail){if(this.canvas.dataset)this.canvas.dataset.liveState=kind;this.options.onState?.(kind,detail)}
  frame(width,height,fps,codec){if(this.canvas.dataset){this.canvas.dataset.liveFrameCount=String(++this.presentedFrames);this.canvas.dataset.liveFrameEpoch=String(Date.now());this.canvas.dataset.liveCodec=codec;this.canvas.dataset.liveState='live';if(Number.isFinite(fps))this.canvas.dataset.livePresentedFps=String(fps)}this.options.onFrame?.({width,height,fps,codec})}
  reconnect(g,reason){if(!this.valid(g))return;this.generation++;this.clear();this.failures++;this.report('reconnecting',reason);this.later(()=>this.connect(),Math.min(5000,400*2**Math.min(this.failures,4)))}
  connect(){if(!this.running)return;const g=++this.generation;this.report('connecting');if(!this.h264||this.failures>=2||!root.MediaSource){
    this.jpeg=new root.TCameraPreview(this.canvas,{frameTimeoutMs:8000,onFrame:value=>{if(this.valid(g))this.frame(value.width,value.height,value.fps,'MJPEG')},onState:(kind,detail)=>{if(this.valid(g))this.report(kind,detail)}});this.jpeg.start(this.url);
    if(this.h264&&root.MediaSource)this.later(()=>{if(!this.valid(g))return;this.generation++;this.jpeg?.stop();this.jpeg=null;this.clear();this.failures=0;this.connect()},60000);
    return;
   }this.mp4(g).catch(error=>this.reconnect(g,error.message));
  }
  async mp4(g){
   this.abort=new AbortController();this.lastFrame=performance.now();this.frameCount=0;this.fpsStart=this.lastFrame;const connectedAt=this.lastFrame;let healthyFrames=0;
   const video=document.createElement('video');this.video=video;video.muted=true;video.playsInline=true;video.autoplay=true;video.setAttribute('aria-hidden','true');Object.assign(video.style,{position:'absolute',inset:'0',width:'100%',height:'100%',objectFit:'contain',pointerEvents:'none'});this.canvas.parentNode.insertBefore(video,this.canvas);
   const media=new root.MediaSource();this.media=media;this.objectUrl=root.URL.createObjectURL(media);video.src=this.objectUrl;
   const opened=new Promise((resolve,reject)=>{media.addEventListener('sourceopen',resolve,{once:true});media.addEventListener('sourceclose',()=>reject(Error('Live media source closed')),{once:true})});
   let clock=-1,progress=this.lastFrame;
   const watch=()=>{if(!this.valid(g))return;const now=performance.now();if(video.currentTime!==clock){clock=video.currentTime;progress=now}if(now-Math.max(this.lastFrame,progress)>8000){this.reconnect(g,'Live video playback stopped advancing');return}this.later(watch,1000)};watch();
   const draw=()=>{if(!this.valid(g))return;try{const w=video.videoWidth,h=video.videoHeight;if(w>0&&h>0&&w*h<=16777216){if(this.canvas.width!==w)this.canvas.width=w;if(this.canvas.height!==h)this.canvas.height=h;this.canvas.getContext('2d',{alpha:false}).drawImage(video,0,0);this.lastFrame=performance.now();this.frameCount++;const elapsed=this.lastFrame-this.fpsStart,fps=elapsed>=1000?this.frameCount*1000/elapsed:null;if(fps!==null){this.frameCount=0;this.fpsStart=this.lastFrame}this.frame(w,h,fps,'H.264');video.style.cssText=this.canvas.style.cssText;Object.assign(video.style,{position:'absolute',pointerEvents:'none',zIndex:'1'})}}catch(error){this.reconnect(g,error.message);return}this.videoFrame=video.requestVideoFrameCallback?video.requestVideoFrameCallback(draw):root.requestAnimationFrame(draw)};
   // Chrome can suspend presentation callbacks on a detached decoder video.
   // Keep the real video in the zoom/orientation layer; the canvas below it
   // retains the last complete frame if the connection/decoder is replaced.
   video.addEventListener('loadeddata',draw,{once:true});
   video.addEventListener('timeupdate',()=>{if(this.valid(g)&&++healthyFrames>=10&&performance.now()-connectedAt>4000)this.failures=0});
   video.addEventListener('error',()=>this.reconnect(g,'Live video decoder unavailable'),{once:true});
   const response=await fetch(this.h264,{cache:'no-store',signal:this.abort.signal,credentials:'omit'});if(!this.valid(g)){response.body?.cancel().catch(()=>{});return}if(!response.ok||!response.body||!/^video\/mp4/i.test(response.headers.get('content-type')||''))throw Error('Hardware live preview temporarily unavailable');await opened;if(!this.valid(g))return;
   this.queue=[];let init=[];
   const pump=()=>{if(!this.valid(g)||!this.buffer||this.buffer.updating||!this.queue.length)return;try{if(this.buffer.buffered.length){const a=this.buffer.buffered.start(0),b=this.buffer.buffered.end(this.buffer.buffered.length-1);if(video.currentTime<a||b-video.currentTime>1.5)video.currentTime=Math.max(a,b-.2);if(video.currentTime-a>8){this.buffer.remove(a,video.currentTime-4);return}}this.buffer.appendBuffer(this.queue.shift())}catch(error){this.reconnect(g,error.message)}};
   const parser=new Mp4Boxes((kind,bytes)=>{if(!this.valid(g))return;if(kind==='ftyp'){init=[bytes];return}if(kind==='moov'){const mime=avcMime(bytes);if(!root.MediaSource.isTypeSupported(mime))throw Error('Browser cannot decode live H.264');this.buffer=media.addSourceBuffer(mime);this.buffer.addEventListener('updateend',()=>{if(!this.valid(g))return;if(video.paused)video.play().catch(()=>{});pump()});this.buffer.addEventListener('error',()=>this.reconnect(g,'Live video buffer error'));this.queue.push(...init,bytes)}else if(kind==='moof'||kind==='mdat')this.queue.push(bytes);if(this.queue.reduce((sum,b)=>sum+b.length,0)>8*1024*1024)throw Error('Live decoder is falling behind');pump()});
   const reader=response.body.getReader();this.reader=reader;while(this.valid(g)){const {done,value}=await reader.read();if(!this.valid(g))return;if(done)throw Error('Live stream interrupted');parser.push(value)}
  }
 }
 LiveStream.Mp4Boxes=Mp4Boxes;LiveStream.avcMime=avcMime;root.CCCLiveStream=LiveStream;
})(typeof window==='undefined'?globalThis:window);
