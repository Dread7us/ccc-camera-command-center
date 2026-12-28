/* Optional browser listening. Capability checks never start microphone capture. */
(function(root){'use strict';
 const doc=root.document,preferenceKey='camera-overview-audio-v1',sources=new Map(),cards=new Set();
 let preferences={};try{const value=JSON.parse(root.localStorage.getItem(preferenceKey)||'{}');if(value&&typeof value==='object'&&!Array.isArray(value))preferences=value}catch(_){}
 const icon=muted=>'<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H3v6h3l5 4Z"/>'+(muted?'<path d="m16 9 5 6m0-6-5 6"/>':'<path d="M15 8a6 6 0 0 1 0 8m3-11a10 10 0 0 1 0 14"/>')+'</svg>';
 const save=()=>{try{root.localStorage.setItem(preferenceKey,JSON.stringify(preferences))}catch(_){}};
 function streamUrl(value){try{const url=new URL(value,root.location.href);return ['http:','https:'].includes(url.protocol)&&!url.username&&!url.password&&url.pathname==='/audio/live.mp3'?url.href:''}catch(_){return ''}}
 class Source{
  constructor(key,url){this.key=key;this.url=url;this.owners=new Set();this.player=doc.createElement('audio');this.player.hidden=true;this.player.preload='none';this.player.setAttribute('aria-hidden','true');doc.body.appendChild(this.player);this.token=0;this.engaged=false;this.running=false;this.blocked=false;this.error='';this.retry=0;this.watch=0;
   this.player.addEventListener('playing',()=>{if(!this.engaged||!this.wanted())return;root.clearTimeout(this.watch);this.running=true;this.error='';this.paint()});
   this.player.addEventListener('waiting',()=>{if(this.engaged){this.running=false;this.armWatch();this.paint()}});
   this.player.addEventListener('error',()=>{if(this.engaged)this.fail('Audio interrupted · tap to retry')});
   this.player.addEventListener('ended',()=>{if(this.engaged)this.fail('Audio ended · reconnecting')});
  }
  wanted(){return [...this.owners].some(card=>card.wanted())}
  paint(){for(const card of this.owners)card.render()}
  reset(){this.token++;const attached=this.engaged||this.player.getAttribute('src');this.engaged=false;this.running=false;root.clearTimeout(this.retry);root.clearTimeout(this.watch);this.retry=this.watch=0;if(attached){this.player.pause();this.player.removeAttribute('src');this.player.load()}}
  armWatch(){root.clearTimeout(this.watch);this.watch=root.setTimeout(()=>this.fail('Audio connection timed out · reconnecting'),15000)}
  fail(message){this.reset();this.error=message;this.paint();if(this.wanted())this.retry=root.setTimeout(()=>{this.retry=0;this.sync()},3000)}
  sync(gesture=false){
   if(!this.wanted()){this.reset();this.blocked=false;this.error='';this.paint();return}
   if(gesture){this.blocked=false;root.clearTimeout(this.retry);this.retry=0}
   if(this.engaged||this.blocked||this.retry){this.paint();return}
   const token=++this.token;this.engaged=true;this.error='';this.player.muted=false;this.player.src=this.url;this.armWatch();this.paint();
   const settle=error=>{if(token!==this.token)return;if(!this.wanted()){this.sync();return}if(error){this.reset();this.blocked=error.name==='NotAllowedError';this.error=this.blocked?'Tap Unmute to allow audio':'Audio unavailable · tap to retry';this.paint();if(!this.blocked)this.retry=root.setTimeout(()=>{this.retry=0;this.sync()},3000)}else{root.clearTimeout(this.watch);this.running=true;this.paint()}};
   try{Promise.resolve(this.player.play()).then(()=>settle(),settle)}catch(error){settle(error)}
  }
  dispose(){this.reset();this.player.remove();sources.delete(this.key)}
 }
 function refresh(){for(const source of sources.values())source.sync();for(const card of cards)card.render()}
 function mount(options){
  const {device,identity,isLive,isVisible}=options,button=doc.createElement('button');button.type='button';button.className='overview-audio';button.hidden=true;
  let disposed=false,available=false,muted=preferences[identity]!==false,source=null,pollTimer=0,request=null,label='';
  const card={button,wanted:()=>!disposed&&available&&device.discovery?.connected===true&&!muted&&isLive()&&isVisible()&&!doc.hidden,
   render(){const connected=device.discovery?.connected===true,enabled=available&&connected&&isLive(),blocked=source?.blocked,action=muted||blocked?'Unmute':'Mute';button.hidden=!available||!connected;button.disabled=!enabled;button.classList.toggle('on',!muted&&!blocked&&enabled);button.innerHTML=icon(muted||blocked)+'<span>'+action+'</span>';button.setAttribute('aria-pressed',String(!muted&&!blocked));button.setAttribute('aria-label',action+' audio: '+device.name);button.title=!enabled?'Start live preview to listen · '+device.name:(source?.error||(!muted&&!source?.running?'Connecting microphone audio…':action+' live audio'))+(label?' · '+label:'');},
   sync(){source?.sync();card.render()},
   refresh:()=>poll(),
   dispose(){disposed=true;root.clearTimeout(pollTimer);request?.abort();detach();cards.delete(card);button.remove()}
  };
  function detach(){if(!source)return;const old=source;source=null;old.owners.delete(card);if(old.owners.size)old.sync();else old.dispose()}
  async function poll(){
   root.clearTimeout(pollTimer);if(disposed||request)return;
   if(doc.hidden||!isVisible()){pollTimer=root.setTimeout(poll,15000);return}
   const page=device.discovery;
   if(!page?.node||!page.cameraId){available=false;detach();card.render();return}
   const controller=new AbortController();request=controller;const timeout=root.setTimeout(()=>controller.abort(),4000);
   try{
    const url='/storage/discovery/audio-status?'+new URLSearchParams({node:page.node,cameraId:page.cameraId});
    const response=await root.fetch(url,{cache:'no-store',credentials:'same-origin',signal:controller.signal});if(!response.ok)throw Error('Audio status unavailable');const value=await response.json();if(disposed||request!==controller)return;
    const path=streamUrl(value.streamUrl);available=value.available===true&&value.node===page.node&&value.cameraId===page.cameraId&&!!path&&typeof value.sourceId==='string'&&!!value.sourceId;
    if(!available){detach();return}
    label=String(value.microphoneLabel||'Microphone').slice(0,120);const key=value.sourceId+'|'+path;
    if(source?.key!==key){detach();source=sources.get(key);if(!source){source=new Source(key,path);sources.set(key,source)}source.owners.add(card)}
    source.sync();
   }catch(_){if(!disposed){available=false;detach()}}
   finally{root.clearTimeout(timeout);if(request===controller)request=null;if(!disposed){card.render();pollTimer=root.setTimeout(poll,15000)}}
  }
  button.addEventListener('click',()=>{if(!available||!isLive())return;if(source?.blocked&&!muted){source.sync(true);return}muted=!muted;preferences[identity]=muted;save();source?.sync(!muted);card.render()});
  cards.add(card);card.render();poll();return card;
 }
 doc.addEventListener('visibilitychange',()=>{refresh();if(!doc.hidden)for(const card of cards)card.refresh()});
 root.addEventListener('pagehide',()=>{for(const card of [...cards])card.dispose()});
 root.CCCOverviewAudio={mount,refresh};
})(window);
