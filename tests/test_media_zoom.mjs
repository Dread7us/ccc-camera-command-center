import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {readFileSync} from 'node:fs';
import test from 'node:test';
const require=createRequire(import.meta.url),zoom=require('../deploy/pi4/web/media_zoom.js');
const close=(a,b)=>assert.ok(Math.abs(a-b)<1e-7,`${a} ≈ ${b}`);
const box={left:0,top:0,width:800,height:450};
function storage(){const values=new Map();return{getItem:key=>values.get(key)||null,setItem:(key,value)=>values.set(key,String(value)),values}}

test('untrusted saved state cannot create nonfinite, out-of-frame or enormous transforms',()=>{
 for(const value of [null,[],{}, {scale:17,x:.5,y:.5},{scale:2,x:-1,y:.5},{scale:Infinity,x:.5,y:.5},{scale:2,x:.5,y:NaN}])assert.deepEqual(zoom.normalize(value),{scale:1,x:.5,y:.5});
 assert.deepEqual(zoom.normalize({scale:1,x:0,y:0}),{scale:1,x:.5,y:.5});
});
test('square, viewport-ratio and free selections support all drag directions and stay in bounds',()=>{
 for(const [x,y]of [[600,400],[200,400],[600,50],[200,50]]){const rect=zoom.selection({x:400,y:225},{x,y},'square',800,450);close(rect.width,rect.height);assert.ok(rect.left>=0&&rect.top>=0&&rect.left+rect.width<=800&&rect.top+rect.height<=450)}
 const view=zoom.selection({x:100,y:50},{x:300,y:100},'view',800,450);close(view.width/view.height,800/450);
 assert.deepEqual(zoom.selection({x:100,y:50},{x:300,y:100},'free',800,450),{left:100,top:50,width:200,height:50});
});
test('selection zoom accounts for letterboxing and rejects clicks or black-only selections',()=>{
 const original=zoom.normalize(null),wide={left:0,top:175,width:800,height:450};
 assert.equal(zoom.selectedState({left:1,top:1,width:3,height:3},original,wide,800,800),original);
 assert.equal(zoom.selectedState({left:100,top:10,width:200,height:50},original,wide,800,800),original);
 const next=zoom.selectedState({left:200,top:287.5,width:400,height:225},original,wide,800,800);
 close(next.scale,2);close(next.x,.5);close(next.y,.5);
});
test('pan clamps safely at image edges, preserving unavoidable letterboxing',()=>{
 const result=zoom.constrain({scale:4,x:0,y:1},box,800,450);close(result.x,.125);close(result.y,.875);
 const area=zoom.visibleArea(result,box,800,450);close(area.x,0);close(area.y,.75);close(area.width,.25);close(area.height,.25);
 const short={left:0,top:200,width:800,height:50};close(zoom.constrain({scale:2,x:.5,y:0},short,800,450).y,.5);
});
test('normalized crop is resolution independent from 1080p to 8 MP',()=>{
 const state={scale:4,x:.6,y:.4};for(const dimensions of [[1920,1080],[3864,2192],[7680,4320]]){const point=zoom.sourcePoint({x:400,y:225},state,box,800,450);close(point.x,.6);close(point.y,.4);const area=zoom.visibleArea(state,box,800,450);close(area.width,.25);assert.equal(Math.round(area.width*dimensions[0]),Math.round(dimensions[0]/4))}
});
test('per-camera and per-item zoom survives reload; reset removes only its own saved view',()=>{
 const saved=storage(),one={scale:4,x:.6,y:.4},two={scale:2,x:.5,y:.5};assert.ok(zoom.save(saved,'live:cm5',one));zoom.save(saved,'library:photo',two);
 assert.deepEqual(zoom.readSaved(saved,'live:cm5'),one);assert.deepEqual(zoom.readSaved(saved,'library:photo'),two);assert.equal(zoom.readSaved(saved,'live:pi4').scale,1);
 zoom.save(saved,'live:cm5',zoom.normalize(null));assert.equal(zoom.readSaved(saved,'live:cm5').scale,1);assert.deepEqual(zoom.readSaved(saved,'library:photo'),two);
});
test('storage failures are reported and saved history remains bounded',()=>{
 const broken={getItem(){throw Error('private browsing')},setItem(){throw Error('full')}};assert.equal(zoom.readSaved(broken,'a').scale,1);assert.equal(zoom.save(broken,'a',{scale:2,x:.5,y:.5}),false);
 const saved=storage();for(let index=0;index<300;index++)zoom.save(saved,String(index),{scale:2,x:.5,y:.5});assert.equal(Object.keys(JSON.parse(saved.getItem(zoom.STORAGE_KEY))).length,256);assert.equal(zoom.readSaved(saved,'0').scale,1);
});

function harness({kind='img',saved=storage(),key='live:cm5',width=800,height=450,naturalWidth=3864,naturalHeight=2192,mountOptions={}}={}){
 let frames=new Map(),nextFrame=0,paintCount=0;
 class Element{
  constructor(tag){this.tagName=tag;this.children=[];this.style={};this.dataset={};this.attributes={};this.events={};this.hidden=false;this.value='';this.textContent='';this.ownerDocument=doc;this.classList={add(){},remove(){},toggle(){}}}
  append(...children){for(const child of children){child.remove();child.parentElement=this;this.children.push(child)}}
  insertBefore(child,before){child.remove();child.parentElement=this;this.children.splice(this.children.indexOf(before),0,child)}
  remove(){if(this.parentElement){const index=this.parentElement.children.indexOf(this);if(index>=0)this.parentElement.children.splice(index,1);this.parentElement=null}}
  setAttribute(key,value){this.attributes[key]=String(value)}getAttribute(key){return this.attributes[key]}
  addEventListener(type,fn){(this.events[type]??=[]).push(fn)}removeEventListener(type,fn){this.events[type]=(this.events[type]||[]).filter(value=>value!==fn)}
  dispatch(type,event={}){for(const fn of this.events[type]||[])fn({target:this,preventDefault(){},stopPropagation(){},...event})}
  setPointerCapture(){}releasePointerCapture(){}focus(){}
  getBoundingClientRect(){return{left:0,top:0,width:800,height:450}}
 }
 const win={localStorage:saved,requestAnimationFrame:fn=>{frames.set(++nextFrame,fn);return nextFrame},cancelAnimationFrame:id=>frames.delete(id),setTimeout,ResizeObserver:class{constructor(callback){this.callback=callback;observers.push(this)}observe(){}disconnect(){this.disconnected=true}},events:{},addEventListener:Element.prototype.addEventListener,removeEventListener:Element.prototype.removeEventListener};
 const observers=[],doc={defaultView:win,createElement:tag=>new Element(tag)},host=new Element('div'),media=new Element(kind),controls=new Element('div');host.clientWidth=width;host.clientHeight=height;host.getBoundingClientRect=()=>({left:0,top:0,width:host.clientWidth,height:host.clientHeight});media.naturalWidth=naturalWidth;media.naturalHeight=naturalHeight;media.src='original-live-stream';media.style.transform='rotate(180deg)';
 media.getBoundingClientRect=()=>{const matrix=media.parentElement?.style.transform||'',match=matrix.match(/translate\(([-.\d]+)px,([-.\d]+)px\) scale\(([-.\d]+)\)/),scale=match?Number(match[3]):1;return{left:match?Number(match[1]):0,top:match?Number(match[2]):0,width:host.clientWidth*scale,height:host.clientHeight*scale}};
 if(kind==='video')Object.assign(media,{controls:true,duration:15,currentTime:3,volume:1,muted:false,paused:true,playbackRate:1,play(){this.paused=false;return Promise.resolve()},pause(){this.paused=true}});
 host.append(media);const controller=zoom.mount(host,{key,label:'CM5',elements:[media],controlsHost:controls,getMedia:()=>media,contain:true,onChange(){paintCount++},...mountOptions});
 const all=()=>{const visit=node=>[node,...node.children.flatMap(visit)];return[...visit(host),...visit(controls)]},find=label=>all().find(node=>node.attributes['aria-label']===label),cls=name=>all().find(node=>node.className===name);
 function flush(){for(const[id,fn]of [...frames]){frames.delete(id);fn()}}
 flush();return{controller,host,media,controls,find,cls,all,flush,observers,saved,win,get paintCount(){return paintCount},get frameCount(){return frames.size}};
}
test('mount keeps the original element, stream URL, orientation and native video controls intact',()=>{
 const h=harness({kind:'video'});h.controller.zoomTo(4);h.flush();assert.equal(h.media.src,'original-live-stream');assert.equal(h.media.style.transform,'rotate(180deg)');assert.equal(h.media.parentElement.className,'ccc-zoom-content');close(zoom.mediaRect(h.media).width,450*3864/2192);
 h.controller.dispose();assert.equal(h.media.parentElement,h.host);assert.equal(h.media.src,'original-live-stream');assert.equal(zoom.mediaRect(h.media),null);assert.equal(h.controls.children.length,0);assert.ok(h.observers.every(item=>item.disconnected));assert.equal(h.frameCount,0);
});
test('image replacement remains inside the zoom layer and resize preserves normalized state',()=>{
 const h=harness();h.controller.zoomTo(4);h.flush();const before=h.controller.state;h.host.clientWidth=1600;h.host.clientHeight=900;for(const observer of h.observers)observer.callback();h.flush();close(h.controller.state.scale,before.scale);close(h.controller.state.x,before.x);close(h.controller.rect.width,900*3864/2192);h.controller.dispose();
});
test('live canvas zoom uses reported source dimensions without image-only intrinsic fields',()=>{
 const h=harness({kind:'canvas',naturalWidth:0,naturalHeight:0,mountOptions:{getDimensions:()=>({width:3864,height:2192})}});
 assert.ok(h.controller.rect,'the original live canvas must be measurable');h.controller.zoomTo(4);h.flush();
 assert.equal(h.controller.state.scale,4);assert.match(h.media.parentElement.style.transform,/scale\(4\)/);
 assert.equal(h.media.src,'original-live-stream');assert.equal(h.media.style.transform,'rotate(180deg)');h.controller.dispose();
 for(const dimensions of [{width:0,height:2192},{width:3864,height:0},{width:NaN,height:2192}]){
  const empty=harness({kind:'canvas',naturalWidth:0,naturalHeight:0,mountOptions:{getDimensions:()=>dimensions}});
  assert.equal(empty.controller.rect,null,'an unready canvas must not create bogus selection geometry');
  empty.controller.zoomTo(4);empty.flush();assert.equal(empty.controller.state.scale,1);empty.controller.dispose();
 }
});
test('pointer square selection zooms and persists once released; no per-frame repaint loop exists',()=>{
 const h=harness();h.controller.setOpen(true);const input=h.cls('ccc-zoom-interaction');input.dispatch('pointerdown',{pointerId:1,button:0,clientX:200,clientY:100});input.dispatch('pointermove',{pointerId:1,clientX:400,clientY:300});assert.equal(h.cls('ccc-zoom-selection').style.width,'200px');input.dispatch('pointerup',{pointerId:1,clientX:400,clientY:300});h.flush();assert.ok(h.controller.state.scale>1);assert.equal(zoom.readSaved(h.saved,'live:cm5').scale,h.controller.state.scale);assert.match(h.cls('ccc-zoom-badge').textContent,/Saved/);assert.equal(h.frameCount,0);h.controller.dispose();
});
test('pan and keyboard controls are bounded; interrupted gestures revert without moving servos',()=>{
 const h=harness();h.controller.zoomTo(4);h.flush();h.controller.setOpen(true);const input=h.cls('ccc-zoom-interaction'),original=h.controller.state;input.dispatch('pointerdown',{pointerId:1,button:0,clientX:400,clientY:225});input.dispatch('pointermove',{pointerId:1,clientX:500,clientY:300});assert.notEqual(h.controller.state.x,original.x);input.dispatch('pointercancel');close(h.controller.state.x,original.x);
 h.host.dispatch('keydown',{key:'+',target:input});assert.ok(h.controller.state.scale>4);h.host.dispatch('keydown',{key:'0',target:input});assert.equal(h.controller.state.scale,1);h.controller.dispose();
});
test('wheel is opt-in while editing and touch pinch uses the same normalized geometry',()=>{
 const h=harness();const input=h.cls('ccc-zoom-interaction');input.dispatch('wheel',{deltaY:-100,deltaMode:0,clientX:400,clientY:225});assert.equal(h.controller.state.scale,1);h.controller.setOpen(true);input.dispatch('pointerdown',{pointerId:1,pointerType:'touch',clientX:300,clientY:225});input.dispatch('pointerdown',{pointerId:2,pointerType:'touch',clientX:500,clientY:225});input.dispatch('pointermove',{pointerId:2,clientX:700,clientY:225});assert.ok(h.controller.state.scale>1);input.dispatch('pointerup',{pointerId:2,clientX:700,clientY:225});h.flush();assert.equal(zoom.readSaved(h.saved,'live:cm5').scale,h.controller.state.scale);h.controller.dispose();
});
test('storage failures produce an honest unsaved indicator and pan updates coalesce into one frame',()=>{
 const h=harness({saved:{getItem:()=>null,setItem(){throw Error('quota')}}});h.controller.zoomTo(2);h.controller.zoomTo(4);h.controller.zoomTo(8);assert.equal(h.frameCount,1);h.flush();assert.match(h.cls('ccc-zoom-badge').textContent,/Not saved/);assert.match(h.cls('ccc-zoom-details').textContent,/will not survive refresh/);h.controller.dispose();
});
test('both pages load the same engine; library overlays share the transformed content layer',()=>{
 const live=readFileSync(new URL('../deploy/pi4/web/index.html',import.meta.url),'utf8'),library=readFileSync(new URL('../deploy/pi4/web/storage.html',import.meta.url),'utf8');
 for(const html of[live,library]){assert.match(html,/src="\/media_zoom\.js\?v=/);assert.match(html,/href="\/media_zoom\.css\?v=/);assert.match(html,/CCCMediaZoom\.mount/)}assert.match(library,/elements:\[image,video,svg\]/);assert.match(library,/CCCMediaZoom\?\.mediaRect\(media\)/);assert.match(live,/key:'live:'\+identity/);assert.match(library,/key:'library:'\+JSON\.stringify/);
});
test('zoomed videos retain unscaled play, seek, volume and speed controls; reset restores native controls',async()=>{
 const h=harness({kind:'video'});h.controller.zoomTo(4);h.flush();assert.equal(h.media.controls,false);assert.equal(h.cls('ccc-zoom-transport').hidden,false);
 await h.find('Play video').onclick();assert.equal(h.media.paused,false);h.find('Video playback position').value='50';h.find('Video playback position').oninput();assert.equal(h.media.currentTime,7.5);h.find('Video volume').value='.3';h.find('Video volume').oninput();assert.equal(h.media.volume,.3);h.find('Video playback speed').value='2';h.find('Video playback speed').onchange();assert.equal(h.media.playbackRate,2);
 h.controller.zoomTo(1);h.flush();assert.equal(h.media.controls,true);assert.equal(h.cls('ccc-zoom-transport').hidden,true);h.controller.dispose();assert.equal(h.media.controls,true);
});
test('the engine never fetches, restarts, copies or re-encodes media',()=>{
 const source=readFileSync(new URL('../deploy/pi4/web/media_zoom.js',import.meta.url),'utf8');
 assert.doesNotMatch(source,/\bfetch\s*\(|XMLHttpRequest|createImageBitmap|\.getContext\s*\(|requestVideoFrameCallback|\.src\s*=/);
});
test('the viewport clips without becoming a scroll container when playback seeks or browser focus changes',()=>{
 const css=readFileSync(new URL('../deploy/pi4/web/media_zoom.css',import.meta.url),'utf8');assert.match(css,/\.ccc-zoom-host\{[^}]*overflow:clip!important/);assert.match(css,/\.ccc-zoom-host\{[^}]*overflow-anchor:none/);assert.match(css,/\.ccc-zoom-transport input\[type=range\]\{height:20px;min-height:20px;max-height:20px/);
});
test('Escape closes zoom controls even while the magnification slider is focused',()=>{
 const h=harness();h.controller.setOpen(true);h.host.dispatch('keydown',{key:'Escape',target:h.find('Zoom magnification')});assert.equal(h.cls('ccc-zoom-interaction').hidden,true);assert.equal(h.find('Zoom CM5').attributes['aria-expanded'],'false');h.controller.dispose();
});

test('small tiles start compact with Done in the existing toolbar and the entire image selectable',()=>{
 const h=harness({width:640,height:340});h.controller.setOpen(true);h.flush();
 assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.equal(h.cls('ccc-zoom-interaction').hidden,false);assert.equal(h.cls('ccc-zoom-done').hidden,false);assert.equal(h.cls('ccc-zoom-done').parentElement,h.controls);assert.match(h.cls('ccc-zoom-hint').textContent,/Drag to select a square/);
 const input=h.cls('ccc-zoom-interaction');input.dispatch('pointerdown',{pointerId:1,button:0,clientX:100,clientY:100});input.dispatch('pointermove',{pointerId:1,clientX:240,clientY:240});assert.equal(h.cls('ccc-zoom-hint').hidden,true);input.dispatch('pointerup',{pointerId:1,clientX:240,clientY:240});h.flush();
 close(h.controller.state.scale,340/140);assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.match(h.cls('ccc-zoom-hint').textContent,/Drag to pan/);assert.equal(zoom.readSaved(h.saved,'live:cm5').scale,h.controller.state.scale);
 const before=h.controller.state;h.cls('ccc-zoom-done').onclick();h.flush();assert.deepEqual(h.controller.state,before);assert.equal(input.hidden,true);assert.equal(h.cls('ccc-zoom-badge').hidden,false);assert.equal(h.cls('ccc-zoom-done').hidden,true);h.controller.dispose();assert.equal(h.controls.children.length,0);assert.equal(h.cls('ccc-zoom-hint'),undefined);
});

test('compact settings expand on demand and choosing a tool hides them before selection',()=>{
 const h=harness({width:640,height:340});h.controller.setOpen(true);h.flush();h.cls('ccc-zoom-toggle').onclick();h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,false);assert.equal(h.cls('ccc-zoom-done').hidden,true);assert.equal(h.cls('ccc-zoom-toggle').attributes['aria-expanded'],'true');
 const shape=h.find('Zoom selection shape');shape.value='free';shape.onchange();h.find('Draw an area to zoom into').onclick();h.flush();assert.equal(shape.value,'free');assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.match(h.cls('ccc-zoom-hint').textContent,/a rectangle/);assert.equal(h.cls('ccc-zoom-interaction').hidden,false);
 h.controller.refresh();h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,true);h.cls('ccc-zoom-toggle').onclick();h.flush();h.controller.refresh();h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,false,'same-size refresh must not undo a manual expansion');assert.equal(shape.value,'free');h.controller.dispose();
});

test('large views can hide settings, and compact pan/cancel never reopens the panel',()=>{
 const h=harness({width:1200,height:700});h.controller.zoomTo(4);h.flush();const saved=h.saved.getItem(zoom.STORAGE_KEY);h.controller.setOpen(true);h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,false);h.find('Hide zoom settings and keep zoom active').onclick();h.flush();
 const input=h.cls('ccc-zoom-interaction');input.dispatch('pointerdown',{pointerId:1,button:0,clientX:500,clientY:300});input.dispatch('pointermove',{pointerId:1,clientX:600,clientY:350});input.dispatch('pointercancel');h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.equal(h.cls('ccc-zoom-hint').hidden,false);assert.deepEqual(zoom.readSaved(h.saved,'live:cm5'),{scale:4,x:.5,y:.5});
 h.controls.dispatch('keydown',{key:'Escape',target:h.cls('ccc-zoom-done')});h.flush();assert.equal(input.hidden,true);assert.equal(h.cls('ccc-zoom-done').hidden,true);assert.equal(JSON.parse(saved)['live:cm5'].scale,4);h.controller.dispose();
});

test('resizing into a small tile collapses settings without losing a saved crop or shape',()=>{
 const saved=storage(),initial={scale:3.7,x:.6,y:.4};zoom.save(saved,'live:cm5',initial);const h=harness({saved,width:1200,height:700});h.controller.setOpen(true);h.flush();h.find('Zoom selection shape').value='view';
 h.host.clientWidth=650;h.host.clientHeight=360;h.controller.refresh();h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.deepEqual(h.controller.state,initial);assert.deepEqual(zoom.readSaved(saved,'live:cm5'),initial);assert.equal(h.find('Zoom selection shape').value,'view');
 h.host.clientWidth=1200;h.host.clientHeight=700;h.controller.refresh();h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,true,'growing a view must not reopen settings over the image');h.controller.dispose();
});

test('compact UI stays non-blocking and never changes the full-screen wall layout',()=>{
 const css=readFileSync(new URL('../deploy/pi4/web/media_zoom.css',import.meta.url),'utf8');assert.match(css,/\.ccc-zoom-host \.ccc-zoom-hint\{[^}]*pointer-events:none/);assert.match(css,/\.ccc-zoom-done\[hidden\]\{display:none!important/);assert.doesNotMatch(css,/grid-template|grid-area|\border:|:fullscreen/);
});

test('changing shape from a saved pan view stays available and prepares selection without extra clicks',()=>{
 const h=harness({width:787,height:423});h.controller.zoomTo(3);h.flush();h.controller.setOpen(true);h.flush();assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.equal(h.cls('ccc-zoom-interaction').dataset.mode,'pan');h.cls('ccc-zoom-toggle').onclick();
 const shape=h.find('Zoom selection shape');assert.notEqual(shape.disabled,true);shape.value='view';shape.onchange();assert.equal(h.cls('ccc-zoom-interaction').dataset.mode,'select');assert.equal(h.cls('ccc-zoom-panel').hidden,false);h.find('Hide zoom settings and keep zoom active').onclick();assert.equal(h.cls('ccc-zoom-panel').hidden,true);assert.match(h.cls('ccc-zoom-hint').textContent,/a view-shaped area/);assert.equal(h.controller.state.scale,3);h.controller.dispose();
});

test('fullscreen uses the same playback controls at 1x in an external command bar and restores them on exit',async()=>{
 let immersive=false,destination=null;const h=harness({kind:'video',mountOptions:{forceTransport:()=>immersive,transportHost:()=>immersive?destination:null}}),original={src:h.media.src,time:h.media.currentTime};destination=h.controls;
 assert.equal(h.media.controls,true);assert.equal(h.cls('ccc-zoom-transport').hidden,true);immersive=true;h.controller.refresh();h.flush();assert.equal(h.media.controls,false);assert.equal(h.cls('ccc-zoom-transport').hidden,false);assert.equal(h.cls('ccc-zoom-transport').parentElement,destination);assert.equal(h.controller.state.scale,1);
 await h.find('Play video').onclick();assert.equal(h.media.paused,false);h.find('Video playback position').value='50';h.find('Video playback position').oninput();assert.equal(h.media.currentTime,7.5);h.find('Mute video audio').onclick();assert.equal(h.media.muted,true);h.find('Video playback speed').value='1.5';h.find('Video playback speed').onchange();assert.equal(h.media.playbackRate,1.5);
 immersive=false;h.controller.refresh();h.flush();assert.equal(h.media.controls,true);assert.equal(h.cls('ccc-zoom-transport').hidden,true);assert.equal(h.cls('ccc-zoom-transport').parentElement,h.host);assert.equal(h.media.currentTime,7.5);assert.equal(h.media.src,original.src);assert.equal(h.saved.getItem(zoom.STORAGE_KEY),null);
 h.controller.zoomTo(3);h.flush();immersive=true;h.controller.refresh();h.flush();immersive=false;h.controller.refresh();h.flush();assert.equal(h.media.controls,false);assert.equal(h.cls('ccc-zoom-transport').hidden,false);assert.equal(h.cls('ccc-zoom-transport').parentElement,h.host);h.controller.dispose();assert.equal(h.controls.children.length,0);
});
