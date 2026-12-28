'use strict';
// No API adapter. Everything except applied appearance preferences lives in this tab's memory.
(() => {
const $ = q => document.querySelector(q);
const app=$('#experience'),panel=$('#panel'),sheet=$('#sheet');
const icons={
 wall:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
 library:'M4 4h16v16H4z M4 16l5-6 4 5 3-3 4 4 M15 8h1',
 coral:'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3',
 storage:'M3 12l3-8h12l3 8v7H3z M3 12h18m-5 3h1',
 devices:'M3 14V4h18v12H3z M12 16v4m-5 0h10',
 settings:'M4 7h9m4 0h3M4 17h3m4 0h9 M13 5h4v4h-4z M7 15h4v4H7z',
 zoom:'M16 16l5 5M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M7 10h6m-3-3v6',
 full:'M3 9V3h6m6 0h6v6M3 15v6h6m6 0h6v-6',
 photo:'M2 7h5l2-3h6l2 3h5v13H2z M16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0',
 record:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0',
 pause:'M8 5v14m8-14v14',play:'M6 4l13 8-13 8z',back:'M10 5l-7 7 7 7M3 12h18',
 close:'M5 5l14 14M5 19L19 5',bell:'M4 17h16l-2-4V9a6 6 0 0 0-12 0v4z M10 20h4',
};
const icon=k=>k?'<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="'+icons[k]+'"/></svg>':'';
const button=(act,label,id='',cls='',symbol='',extra='')=>
  `<button data-act="${act}" data-id="${id}" class="${cls}" title="${label}" aria-label="${label}" ${extra}>${icon(symbol)}<span class="caption">${label}</span></button>`;
const chip=(text,cls='')=>`<span class="chip ${cls}">${text}</span>`;
const options=(list,value)=>list.map(([id,label])=>`<option value="${id}" ${String(value)===String(id)?'selected':''}>${label}</option>`).join('');
const time=ms=>new Date(ms).toLocaleString(undefined,{month:'short',day:'numeric',year:'numeric',hour:'numeric',minute:'2-digit',second:'2-digit'});
const clock=ms=>new Date(ms).toLocaleTimeString();
const row=(left,right)=>`<div class="row divider"><div>${left}</div><div class="tools">${right}</div></div>`;
const bar=(title,actions)=>`<div class="bar"><h2>${title}</h2><div class="tools">${actions}</div></div>`;
const box=html=>`<section class="box stack">${html}</section>`;
const canvas=(id,t='live',width=800)=>`<canvas data-camera="${id}" data-t="${t}" width="${width}" height="${width*9/16}" role="img" aria-label="Simulated ${cams[id].name} view"></canvas>`;
const cams=['Ridge Road','Sunset Marina','Pine Trail','Alpine Rail'].map((name,i)=>({
  name,id:i,host:['CM5','Pi 4','Camera hub','Coordinator'][i],sensor:['IMX415','IMX708','IMX219','OV5647'][i],
  zone:['Driveway','Pier','Footpath','Platform'][i],rect:[[15,63,70,21],[20,47,55,34],[31,52,41,34],[15,58,68,26]][i],
  included:true,paused:null,zoom:1,pan:[0,0],online:true,offset:[3,7,5,8][i],modes:[false,true,false,true],alerts:true
}));
const pages={wall:'Camera wall',library:'Library',coral:'Coral analysis',storage:'Storage',devices:'Devices',settings:'Settings'};
const modes=['Interval photos','Motion photos','Continuous video','Motion video'];
const media=[],selected=new Set(),jobs=[],reports=[];
let view='wall',focus=-1,full=false,order=[0,1,2,3],next=0,filter={},active=null,batch=null,playing=false;
let reserve=50,auto=true,transfersPaused=false,freed=0,timer,idle,frameTime=0,clipStart=0,pos=0,overlay=false,clipZoom=1;
let feeds=[],running=true;
const find=id=>media.find(m=>m.id===id);
const now=()=>performance.now()/1000;
const frame=c=>c.paused??(now()+c.offset)%12;
const hasZone=m=>m.reason==='Person alert'||m.reason==='Zone motion';
const inBatch=m=>batch?.ids.includes(m.id);
const queued=m=>jobs.some(j=>j.id===m.id);
function capture(cam,video,reason='Manual',t=frame(cams[cam]),date=Date.now()){
  const m={id:++next,cam,video,reason,t,date,size:video?84+cam*12:1,cloud:false,locked:false,analyzed:false};
  media.unshift(m);return m;
}
for(let i=23;i>=0;i--){
  const c=i%4,video=(i+Math.floor(i/4))%3!==0;
  const m=capture(c,video,c===2?'Person alert':i%5===0?'Manual':'Zone motion',3+i%6,Date.now()-(i*i*9+2)*60000);
  m.cloud=i>=19;m.analyzed=i!==4&&i!==9;m.locked=i===3;
}
function notice(text){
  clearTimeout(timer);$('#notice').textContent=text;timer=setTimeout(()=>$('#notice').textContent='',3600);
}
function modal(title,content,wide=false){
  sheet.classList.toggle('wide',wide);
  sheet.innerHTML=`<div class="sheethead"><h2 id="sheetTitle">${title}</h2>${button('close','Close','','','close')}</div><div class="content">${content}</div>`;
  if(!sheet.open)sheet.showModal();sheet.scrollTop=0;
}
function close(){playing=false;active=null;sheet.close();sheet.replaceChildren()}
sheet.addEventListener('cancel',e=>{e.preventDefault();close()});
function go(page){
  close();view=page;focus=-1;full=false;filter={};selected.clear();render();window.scrollTo(0,0);
}
function render(){
  app.classList.toggle('immersive',full||focus!==-1);
  $('nav').innerHTML=Object.entries(pages).map(([id,label])=>button('page',label,id,'',id,view===id?'aria-current="page"':'')).join('');
  feeds=[];
  ({wall,library,coral,storage,devices,settings})[view]();
}
function attachPan(el,c){
  if(c.zoom===1)return;
  el.style.touchAction='none';el.style.cursor='grab';el.title='Drag to pan';
  let start;
  el.onpointerdown=e=>{
    el.setPointerCapture(e.pointerId);
    start=[e.clientX,e.clientY,...c.pan];
  };
  el.onpointermove=e=>{
    if(!start||!el.hasPointerCapture(e.pointerId))return;
    const scale=Math.min(el.clientWidth/640,el.clientHeight/360);
    const limit=(n,max)=>Math.min(max*(c.zoom-1),Math.max(-max*(c.zoom-1),n));
    c.pan=[limit(start[2]+(e.clientX-start[0])/scale,320),limit(start[3]+(e.clientY-start[1])/scale,180)];
    Scenes.draw(el,c.id,frame(c),false,c.zoom,c.pan);
  };
}
function wall(){
  const ids=focus!==-1?[focus]:order.filter(i=>!full||cams[i].included);
  const action=focus!==-1?button('back','Back to wall','','main','back'):
    button('full',full?'Exit full screen':'Full screen','','main','full');
  panel.innerHTML=bar(focus!==-1?cams[focus].name:full?'Simulated feeds':'Camera wall',
    (!full&&focus===-1?button('alert','Try person alert',2,'','bell')+button('arrange','Layout'):'')+action)+
    '<div class="wall '+(ids.length===1?'single':'')+'">'+ids.map(id=>{
      const c=cams[id],pause=c.paused!==null;
      return `<article class="feed" aria-label="${c.name}">
        <div class="lens">${canvas(id,'live',focus===id?1280:800)}
        <div class="float"><span class="tag"><i class="dot"></i>${c.name}</span>${focus===-1?button('focus','Maximize',id,'','full'):''}</div>
        <span class="stamp">${pause?'Paused':''}</span>
        ${c.online?'':'<div class="disabledFeed">Simulated disconnect'+button('restart','Reconnect',id)+'</div>'}</div>
        <div class="commands">${button('pause',pause?'Resume':'Pause',id,'',pause?'play':'pause')}
        ${button('photo','Photo',id,'snap','photo')}${button('record','Save clip',id,'rec','record')}
        ${button('zoom',c.zoom===1?'Zoom':c.zoom+'×',id,'','zoom')}
        ${button('controls','Controls',id,'last','settings')}</div>
      </article>`;
    }).join('')+'</div>';
  feeds=Array.from(panel.querySelectorAll('.feed')).map((el,i)=>{
    const c=cams[ids[i]];
    if(!c.online)el.querySelectorAll('.commands button').forEach(b=>b.disabled=true);
    const lens=el.querySelector('canvas');
    attachPan(lens,c);
    return {canvas:lens,c,stamp:el.querySelector('.stamp')};
  });
  wake();paint();
}
function wake(){
  if(!app.classList.contains('immersive'))return;
  app.classList.remove('idle');clearTimeout(idle);
  idle=setTimeout(()=>app.classList.add('idle'),3000);
}
app.addEventListener('pointermove',wake);app.addEventListener('pointerdown',wake);
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&!document.querySelector('dialog[open]')&&(focus!==-1||full)){
    if(focus!==-1)focus=-1;else full=false;render();
  }
});
function arrange(){
  modal('Full-screen layout','<p>Choose which feeds appear in full screen. Move a camera up to change its position on both walls.</p>'+
    order.map((id,i)=>row(`<label><input type="checkbox" data-include="${id}" ${cams[id].included?'checked':''}>${cams[id].name}</label>`,
    button('up','Move up',i,'','',i?'':'disabled'))).join('')+button('close','Done','','main'));
}
function controls(c){
  modal(c.name+' · Controls',row('<b>'+c.sensor+' · '+c.host+'</b>',chip('Simulated'))+
    '<div class="lens">'+canvas(c.id,frame(c))+'<div class="zone"><span>'+c.zone+'</span></div></div>'+
    '<div class="split">'+['Left','Top','Width','Height'].map((s,i)=>`<label>${s} <input type="range" data-axis="${i}" min="${i>1?10:0}" max="100" value="${c.rect[i]}"><output></output></label>`).join('')+'</div>'+
    '<h3>DVR recording modes</h3><div class="split">'+modes.concat('Confirm people for alerts').map((s,i)=>`<label><input type="checkbox" data-mode="${i}" ${(i===4?c.alerts:c.modes[i])?'checked':''}>${s}</label>`).join('')+'</div>'+
    '<small>Simulate motion to test your zone. Use a 12-second sample to test interval photos and continuous video. Nothing runs in the background.</small>'+
    '<div class="end">'+button('event','Simulate motion',c.id,'main')+button('sample','Run 12 s sample',c.id)+button('close','Done')+'</div>');
  Scenes.draw(sheet.querySelector('canvas'),c.id,frame(c));
  const sliders=sheet.querySelectorAll('[data-axis]');
  function update(){
    sliders.forEach((el,i)=>{
      el.max=100-c.rect[(i+2)%4];el.value=c.rect[i];el.nextElementSibling.value=c.rect[i]+'%';
    });
    const [left,top,width,height]=c.rect;
    Object.assign(sheet.querySelector('.zone').style,{left:left+'%',top:top+'%',width:width+'%',height:height+'%'});
  }
  sliders.forEach((el,i)=>el.oninput=()=>{c.rect[i]=+el.value;update()});update();
  sheet.querySelectorAll('[data-mode]').forEach((el,i)=>el.onchange=()=>{if(i===4)c.alerts=el.checked;else c.modes[i]=el.checked});
}
function simulate(c,motion){
  if(!c.online){modal('Camera disconnected','Reconnect '+c.name+' in Devices to simulate an event.');return}
  const [x,y,w,h]=c.rect,cy=[75,67,65,68][c.id];
  if(motion&&(x>50||x+w<50||y>cy||y+h<cy)){
    modal('Outside the zone','The sample '+Scenes.objects[c.id]+' passed outside your selected zone. No media was added.'+button('controls','Adjust zone',c.id));return;
  }
  const person=motion&&c.id===2&&c.alerts,reason=person?'Person alert':'Zone motion';
  const added=[];
  for(const video of [false,true])if(c.modes[(video?2:0)+(motion?1:0)]){
    const m=capture(c.id,video,motion?reason:video?'Continuous':'Interval',video?2:6);m.analyzed=motion;added.push(m);
  }
  modal(motion?(person?'Person alert':'Motion')+' · '+c.zone:'12-second sample',
    '<div class="lens">'+canvas(c.id,6)+'</div><b>'+c.name+' · '+time(Date.now())+'</b>'+
    '<p>'+(motion?'Simulated '+Scenes.objects[c.id]+' detected. ':'')+(added.length?'Saved to the sample Library.':motion?'Motion recording is off.':'Enable interval photos or continuous video to save a sample.')+' No notification was sent.</p><div class="tools">'+
    added.map(m=>button('open',m.video?'View clip':'View photo',m.id,'main')).join('')+button('controls','Zone settings',c.id)+'</div>');
  Scenes.draw(sheet.querySelector('canvas'),c.id,6,motion);
}
function library(){
  panel.innerHTML=bar('Library',button('clear','Clear filters'))+
    '<div class="filters"><input aria-label="Search recordings" type="search" placeholder="Search cameras, zones or objects">'+
    '<select aria-label="Camera" id="cam">'+options([['','All cameras'],...cams.map(c=>[c.id,c.name])],filter.cam??'')+'</select>'+
    '<select aria-label="Filter" id="kind">'+options(['All media','Photos','Videos','Person alerts','Protected','Cloud','DVR','Awaiting analysis'].map(k=>[k,k]),filter.kind)+'</select>'+
    '<select aria-label="Sort" id="sort">'+options([['new','Newest first'],['old','Oldest first']],filter.sort)+'</select></div><div id="results"></div>';
  const input=panel.querySelector('input');input.value=filter.q||'';
  input.oninput=()=>{filter.q=input.value;selected.clear();results()};
  for(const id of ['cam','kind','sort'])$('#'+id).onchange=e=>{filter[id]=e.target.value;selected.clear();results()};
  results();
}
function results(){
  const rows=media.filter(m=>{
    const c=cams[m.cam],match=[c.name,c.host,c.sensor,m.reason,hasZone(m)?c.zone:'',m.analyzed?Scenes.objects[m.cam]:''].join(' ').toLowerCase();
    return (!filter.cam||m.cam===+filter.cam)&&match.includes((filter.q||'').toLowerCase().trim())&&
      ({Photos:!m.video,Videos:m.video,'Person alerts':m.reason==='Person alert',Protected:m.locked,Cloud:m.cloud,DVR:!m.cloud,'Awaiting analysis':!m.analyzed}[filter.kind]??true);
  });
  if(filter.sort==='old')rows.reverse();
  $('#results').innerHTML=bar(rows.length+' items',selected.size?button('protect','Protect selected')+button('delete','Delete selected ('+selected.size+')','','danger'):'')+
  '<div class="results">'+rows.map(m=>`<article class="tile">
  <button class="thumb" data-act="open" data-id="${m.id}" aria-label="Open ${cams[m.cam].name} ${m.video?'video':'photo'}">
  ${canvas(m.cam,m.t,400)}<span class="stamp">${m.video?'▶ 0:12':'Photo'}</span></button>
  <div class="stack"><div class="row"><strong>${cams[m.cam].name}</strong>${chip(m.cloud?'Cloud':'DVR')}</div>
  <small>${time(m.date)}</small>
  <div class="tools">${chip(m.reason)}${m.analyzed?chip(Scenes.objects[m.cam],'ai'):chip(queued(m)?'Queued':'Unanalyzed','ai')}${m.locked?chip('Protected'):''}</div>
  <div class="tools"><label><input type="checkbox" data-select="${m.id}" ${selected.has(m.id)?'checked':''}>Select</label>
  ${button('open','Preview',m.id)}${button('lock',m.locked?'Unprotect':'Protect',m.id,'','',inBatch(m)?'disabled':'')}</div></div></article>`).join('')+'</div>'+
  (rows.length?'':'<p>No matching items. Try another filter.</p>');
  panel.querySelectorAll('canvas').forEach(el=>Scenes.draw(el,+el.dataset.camera,+el.dataset.t));
}
function preview(m){
  active=m;pos=0;clipZoom=1;playing=false;overlay=m.analyzed;
  const c=cams[m.cam];
  modal(c.name+' · '+(m.video?'Video':'Photo'),'<div class="row"><b>'+time(m.date)+'</b>'+chip(m.reason+(hasZone(m)?' · '+c.zone:''))+'</div>'+
    '<div class="lens">'+canvas(c.id,m.t,960)+'</div>'+
    (m.video?'<div class="tools">'+button('play','Play','','main')+'<input aria-label="Clip position" id="seek" type="range" step=".01" value="0" min="0" max="12"><output id="elapsed"></output></div>':'')+
    '<div class="tools">'+button('magnify','Zoom · 1×')+(m.analyzed?button('overlay','Hide detections'):'')+
    button('analyze',queued(m)?'In queue':m.analyzed?'Reanalyze':'Analyze with Coral',m.id,'','coral',queued(m)?'disabled':'')+'</div>'+
    (m.analyzed&&m.video?'<label>Detected moments <select id="moments"><option value="">Jump to…</option>'+
    [1,4,7,10].filter(s=>visibleAt(c.id,m.t+s)).map(s=>'<option value="'+s+'">0:'+String(s).padStart(2,'0')+' · '+Scenes.objects[c.id]+'</option>').join('')+'</select></label>':'')+
    '<details><summary>Details</summary>'+c.sensor+' · '+(m.cloud?'Cloud':'DVR')+' · '+m.size+' MiB simulated · '+(m.video?'12 seconds':'Still image')+' · '+(m.locked?'Protected':'Unprotected')+'</details>',true);
  if(m.video){
    $('#seek').oninput=e=>{pos=+e.target.value;clipStart=now()-pos;drawClip()};
    if($('#moments'))$('#moments').onchange=e=>{if(e.target.value){pos=+e.target.value;clipStart=now()-pos;drawClip()}};
  }
  drawClip();
}
function visibleAt(cam,t){
  const s=t%12;
  return cam===2||(cam===3?s>1&&s<11:s>1.2&&s<10.8);
}
function drawClip(){
  if(!active)return;
  if(playing){pos=Math.min(12,now()-clipStart);if(pos>=12){playing=false;setLabel('play','Replay')}}
  Scenes.draw(sheet.querySelector('canvas'),active.cam,active.t+pos,overlay,clipZoom);
  if(active.video){$('#seek').value=pos;$('#elapsed').value=pos.toFixed(1)+' / 12 s'}
}
function setLabel(action,text){
  const b=sheet.querySelector('[data-act="'+action+'"]');b.textContent=text;b.setAttribute('aria-label',text);b.title=text;
}
function coral(){
  const waiting=media.filter(m=>!m.analyzed&&!queued(m));
  panel.innerHTML=bar('Coral analysis',button('queue','Analyze pending ('+waiting.length+')','','main','coral',waiting.length?'':'disabled'))+
    '<div class="split">'+box('<div class="kicker">Sample analysis queue</div><h3>'+jobs.length+' queued · '+waiting.length+' pending</h3>'+
    (jobs.length?jobs.map((j,i)=>row(cams[find(j.id).cam].name+' · '+(i?'Waiting':'Analyzing'),'<progress max="100" value="0" data-job="'+j.id+'"></progress>')).join(''):'<p>Choose a recording in the Library to prioritize it or analyze all pending items.</p>')+
    '<small>Progress simulates sampled analysis. Labels come from the illustrated scenes.</small>')+
    box('<div class="kicker">Detected objects</div>'+cams.map(c=>row('<b>'+Scenes.objects[c.id]+'</b> · '+media.filter(m=>m.cam===c.id&&m.analyzed).length+' items',button('label','Find in Library',c.id))).join(''))+'</div>'+
    bar('Recent results','')+box(media.filter(m=>m.analyzed).sort((a,b)=>(b.checked||b.date)-(a.checked||a.date)).slice(0,6).map(m=>row('<b>'+cams[m.cam].name+'</b> · '+time(m.date),chip(Scenes.objects[m.cam],'ai')+button('open','Inspect',m.id))).join('')||'No results yet.');
}
function queue(m,priority=false){
  if(queued(m)||inBatch(m))return;
  jobs.splice(priority?Math.min(1,jobs.length):jobs.length,0,{id:m.id,start:null});
}
function eligible(m){return !m.cloud&&!m.locked&&!queued(m)&&m.analyzed&&m.reason!=='Person alert'}
function storage(){
  const local=media.filter(m=>!m.cloud),free=48+ (1270-local.reduce((s,m)=>s+m.size,0))/1024;
  panel.innerHTML=bar('Storage workflows',button('pauseTransfers',transfersPaused?'Resume workflows':'Pause workflows'))+
   '<div class="split">'+box('<div class="kicker">Simulated DVR · 1 TiB</div><div class="stat">'+free.toFixed(2)+' GiB free</div>'+
    '<progress aria-label="DVR space used" value="'+(1024-free)+'" max="1024"></progress><div>'+local.length+' sample items on DVR · '+(media.length-local.length)+' in cloud</div>'+
    '<small>Includes other simulated recordings outside this sample. '+freed+' MiB released by verified moves.</small>')+
    box('<div class="kicker">Space protection preview</div><label><input type="checkbox" id="auto" '+(auto?'checked':'')+'>Automatic space protection</label>'+
    '<label>Reserve <select id="reserve">'+options([25,50,75,100].map(n=>[n,n+' GiB']),reserve)+'</select></label>'+
    '<p>'+(!auto?'Automatic protection off.':free<reserve?'Below reserve. Review a simulated offload.':'Reserve met.')+'</p><small>This demo runs batches only when you confirm them.</small>')+'</div>'+
    bar('Google Drive · Simulation',button('review','Review offload','','main','storage',batch||transfersPaused||!media.some(eligible)?'disabled':''))+
    box(batch?'<h3 id="phase">Preparing</h3><progress id="transfer" max="100" value="0"></progress><small>'+batch.ids.length+' clips and photos · Simulated transfer</small>':
      '<p>Move the oldest eligible items first. Protected media, person alerts and pending analysis stay on the DVR. No account or upload is involved.</p>')+
    bar('Batch history','')+box(reports.map(r=>row(time(r.date),chip(r.n+' verified · '+r.size+' MiB freed'))).join('')||'No batches yet.');
  $('#reserve').onchange=e=>{reserve=+e.target.value;storage()};$('#auto').onchange=e=>{auto=e.target.checked;storage()};
  updateTransfer();
}
function updateTransfer(){
  if(!batch||!$('#transfer'))return;
  $('#transfer').value=batch.progress;
  const phase=transfersPaused?'Paused':batch.progress<65?'Uploading':'Verifying';
  $('#phase').textContent=phase+' · '+batch.progress+'%';
}
function review(){
  const list=media.filter(eligible).slice(-6).reverse();
  modal('Review simulated offload','<p>Only checked items will move to the sample cloud after simulated verification.</p>'+
    list.map(m=>row(`<label><input type="checkbox" data-move="${m.id}" checked>${cams[m.cam].name} · ${m.video?'Video':'Photo'}</label><br><small>${time(m.date)}</small>`,m.size+' MiB')).join('')+
    '<div class="end">'+button('close','Cancel')+button('move','Move to cloud','','main')+'</div>');
}
function devices(){
  panel.innerHTML=bar('Devices',chip('Simulated health'))+'<div class="split">'+cams.map(c=>box(row('<h3>'+c.name+'</h3>',chip(c.online?'Online':'Disconnected'))+
   '<div>'+c.host+' · '+c.sensor+'</div><small>'+(c.online?['Wi-Fi 84%','Wi-Fi 91%','Wi-Fi 79%','Ethernet'][c.id]+' · '+[45,48,41,52][c.id]+' °C · '+[32,28,42,39][c.id]+'% CPU':'Feed unavailable')+'</small>'+
   '<div class="tools">'+button(c.online?'disconnect':'restart',c.online?'Simulate disconnect':'Reconnect',c.id)+button('reboot','Simulate reboot',c.id,'','',c.online?'':'disabled')+'</div>')).join('')+'</div>';
}
function settings(){
  panel.innerHTML=bar('Settings','')+'<div class="split">'+
   box('<div class="kicker">Appearance</div><h3 id="currentTheme"></h3><p>65 themes, 28 panoramas, custom colors and automatic holiday changes.</p>'+button('themes','Open Themes','','main')+
    '<small>Applied appearance settings are saved in this browser.</small>')+
   box('<div class="kicker">Demo controls</div><label><input type="checkbox" id="motion" '+(running?'checked':'')+'>Animate sample feeds</label><p>Reset restores the four cameras, example media and simulated devices. Your applied theme stays saved.</p>'+button('reset','Reset sample data'))+'</div>'+
   bar('Recording and motion zones','')+box(cams.map(c=>row('<b>'+c.name+'</b> · '+c.zone,button('controls','Controls',c.id))).join(''));
  updateTheme();$('#motion').onchange=e=>{running=e.target.checked;for(const c of cams)c.paused=running?null:frame(c)};
}
function updateTheme(){if($('#currentTheme'))$('#currentTheme').textContent=document.documentElement.dataset.previewLabel}
new MutationObserver(updateTheme).observe(document.documentElement,{attributeFilter:['data-preview-label']});
function paint(){
  const ms=Date.now(),stamp=clock(ms);
  for(const f of feeds){
    if(!f.c.online)continue;
    if(f.c.paused!==null&&f.still)continue;
    Scenes.draw(f.canvas,f.c.id,frame(f.c),false,f.c.zoom,f.c.pan);
    f.still=f.c.paused!==null;f.stamp.textContent=f.still?'Paused':stamp;
  }
}
function tick(ms){
  if(ms-frameTime>65){
    frameTime=ms;
    if(!sheet.open&&feeds.length)paint();
    if(playing)drawClip();
  }
  requestAnimationFrame(tick);
}
setInterval(()=>{
  const job=jobs[0];
  if(job){
    job.start??=now();
    const pct=(now()-job.start)*25;
    const progress=panel.querySelector('[data-job="'+job.id+'"]');
    if(progress)progress.value=pct;
    if(pct>=100){
      const m=find(job.id);m.analyzed=true;m.checked=Date.now();jobs.shift();
      if(view==='coral')coral();
      if(view==='library')results();
      if(view==='storage')storage();
      if(active===m)preview(m);
    }
  }
  if(batch&&!transfersPaused){
    batch.progress+=2;
    updateTransfer();
    if(batch.progress>=100){
      const done=batch.ids.map(find).filter(eligible);
      done.forEach(m=>m.cloud=true);
      const size=done.reduce((s,m)=>s+m.size,0);
      freed+=size;reports.unshift({date:Date.now(),n:done.length,size});batch=null;
      if(view==='storage')storage();
      if(view==='library')results();
      notice('Simulation complete · '+size+' MiB freed');
    }
  }
},110);
function protect(m){
  if(!inBatch(m))m.locked=true;
}
function guide(){
  modal('Explore Camera Command Center',
  '<p>This is a self-contained simulation. All scenes are drawn in your browser. No accounts, camera permissions or device connections are needed.</p>'+
  row('<b>1 · Follow a person alert</b><br>See the event and its saved photo and clip.',button('alert','Try alert',2,'main'))+
  row('<b>2 · Review your captures</b><br>Filter by zone or object and inspect a clip.',button('page','Library','library'))+
  row('<b>3 · Run a sample analysis</b><br>Watch the queue and inspect the results.',button('page','Coral','coral'))+
  row('<b>4 · Make room on the DVR</b><br>Review a batch and move it to simulated cloud storage.',button('page','Storage','storage'))+
  row('<b>5 · Make it yours</b><br>Change the theme or draw attention to a holiday.',button('themes','Themes')));
}
document.addEventListener('change',e=>{
  const el=e.target;
  if(el.hasAttribute('data-include')){
    const c=cams[+el.dataset.include];c.included=el.checked;
    if(!cams.some(v=>v.included)){c.included=el.checked=true;el.parentElement.title='Keep at least one feed selected'}
  }
  if(el.hasAttribute('data-select')){
    const id=+el.dataset.select;
    if(el.checked)selected.add(id);else selected.delete(id);
    results();panel.querySelector('[data-select="'+id+'"]').focus({preventScroll:true});
  }
});
document.addEventListener('click',e=>{
  const b=e.target.closest('button[data-act]');if(!b||(!app.contains(b)&&!sheet.contains(b)))return;
  const a=b.dataset.act,id=+b.dataset.id,c=cams[id],m=find(id);
  switch(a){
    case 'page':return go(b.dataset.id);
    case 'guide':return guide();
    case 'themes':close();return window.CCCAppearance.open();
    case 'close':return close();
    case 'focus':focus=id;render();window.scrollTo(0,0);break;
    case 'full':full=!full;render();window.scrollTo(0,0);break;
    case 'back':focus=-1;render();break;
    case 'pause':c.paused=c.paused===null?frame(c):null;wall();break;
    case 'arrange':return arrange();
    case 'up':[order[id],order[id-1]]=[order[id-1],order[id]];wall();return arrange();
    case 'zoom':c.zoom=c.zoom===1?1.5:c.zoom===1.5?2:1;c.pan=[0,0];wall();if(c.zoom>1)notice('Drag inside the feed to pan');break;
    case 'controls':return controls(c);
    case 'alert':case 'event':case 'sample':return simulate(c,a!=='sample');
    case 'photo':case 'record':{
      const video=a==='record',item=capture(id,video);
      modal(video?'Sample clip saved':'Sample photo saved','<div class="lens">'+canvas(id,item.t)+'</div><p>'+c.name+' · '+time(item.date)+'<br>'+(video?'12-second simulated clip':'Simulated photo')+' saved in this tab.</p><div class="tools">'+button('open','Preview',item.id,'main')+button('page','Go to Library','library')+'</div>');
      Scenes.draw(sheet.querySelector('canvas'),id,item.t);break;
    }
    case 'open':return preview(m);
    case 'play':
      if(pos>=12)pos=0;playing=!playing;clipStart=now()-pos;setLabel('play',playing?'Pause':'Play');break;
    case 'magnify':clipZoom=clipZoom===1?1.5:clipZoom===1.5?2:1;setLabel(a,'Zoom · '+clipZoom+'×');drawClip();break;
    case 'overlay':overlay=!overlay;setLabel(a,overlay?'Hide detections':'Show detections');drawClip();break;
    case 'clear':filter={};selected.clear();library();break;
    case 'lock':m.locked=!m.locked;results();break;
    case 'protect':selected.forEach(i=>protect(find(i)));selected.clear();results();break;
    case 'delete':{
      const count=[...selected].map(find).filter(v=>!v.locked&&!inBatch(v)&&!queued(v)&&!v.cloud).length;
      return modal('Remove sample media?','<p>'+count+' eligible DVR items will be removed from this tab. Protected, cloud and queued items stay in the Library.</p><div class="end">'+button('close','Cancel')+button('remove','Remove '+count,'','danger','',count?'':'disabled')+'</div>');
    }
    case 'remove':
      for(const i of selected){
        const v=find(i);if(!v.locked&&!inBatch(v)&&!queued(v)&&!v.cloud)media.splice(media.indexOf(v),1);
      }
      selected.clear();close();results();break;
    case 'analyze':
      if(inBatch(m))return modal('Transfer in progress','Finish the simulated offload before analyzing this item.'+button('page','Storage','storage'));
      queue(m,true);return go('coral');
    case 'queue':media.filter(v=>!v.analyzed).forEach(v=>queue(v));coral();break;
    case 'label':go('library');filter.q=Scenes.objects[id];library();break;
    case 'pauseTransfers':transfersPaused=!transfersPaused;storage();break;
    case 'review':return review();
    case 'move':{
      const ids=Array.from(sheet.querySelectorAll('[data-move]:checked'),v=>+v.dataset.move);
      if(!ids.length){b.textContent='Select at least one item';return}
      batch={ids,progress:0};close();storage();break;
    }
    case 'disconnect':c.online=false;devices();break;
    case 'reboot':return modal('Simulate restart?','<p>'+c.name+' will briefly go offline in this demo. This sends no device command.</p>'+button('confirm','Simulate restart',id,'main'));
    case 'confirm':close();c.online=false;devices();setTimeout(()=>{c.online=true;if(view==='devices'||view==='wall')render();notice(c.name+' reconnected')},2300);break;
    case 'restart':c.online=true;render();notice(c.name+' reconnected');break;
    case 'reset':return modal('Restore sample data?','<p>This clears the clips and changes made in this demo session. Your applied theme stays saved.</p>'+button('restore','Reset sample data','','main'));
    case 'restore':location.reload();break;
  }
});
document.addEventListener('DOMContentLoaded',()=>{
  try{if(!localStorage.getItem('ccc-demo-studio-v1'))window.CCCAppearance.tryPreset('aurora')}catch{}
  if(matchMedia('(prefers-reduced-motion: reduce)').matches){
    running=false;cams.forEach(c=>c.paused=c.offset);
  }
  render();requestAnimationFrame(tick);
  if(location.hash==='#themes')window.CCCAppearance.open();
});
})();
