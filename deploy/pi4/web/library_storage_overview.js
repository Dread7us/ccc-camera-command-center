/* Read-only, shared storage dashboard. Cloud capacity comes from a cached endpoint. */
(()=>{'use strict';
 const bytes=n=>{if(!Number.isFinite(n)||n<0)return 'Not reported';let value=n,i=0;const units=['B','KiB','MiB','GiB','TiB'];while(value>=1024&&i<units.length-1){value/=1024;i++}return `${value.toLocaleString(undefined,{maximumFractionDigits:i?1:0})} ${units[i]}`};
 const count=n=>Number(n||0).toLocaleString();
 const percent=n=>Number.isFinite(n)?`${n.toLocaleString(undefined,{maximumFractionDigits:1})}%`:'Not reported';
 const date=n=>n?new Date(n*1000).toLocaleString(undefined,{dateStyle:'medium',timeStyle:'short'}):'Not run yet';
 function el(tag,text,cls){const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node}
 function link(text,href){const a=el('a',text,'sd-link');a.href=href;return a}
 function card(label){const node=el('article',undefined,'sd-card');node.append(el('h3',label));return node}
 const reconnectLabel=q=>`Reconnect ${q.providerName||(q.provider==='drive'?'Google Drive':'cloud account')}`;
 function reconnectLink(q,style){
  const id=q.destinations?.[0]?.id,query=id?'?'+new URLSearchParams({reconnect:id}):'';
  const action=link(`${reconnectLabel(q)} →`, `/library-workflows${query}#cloud`);
  action.className+=` ${style}`;return action;
 }
 function capacityCard(label,value,cloud=false){
  const node=card(label),known=Number.isFinite(value.totalBytes)&&Number.isFinite(value.usedPercent),stale=cloud&&value.stale;
  const main=el('div',undefined,'sd-number');main.append(el('strong',known?percent(value.usedPercent):bytes(value.usedBytes)),el('span',stale?'used · last reported':known?'used':cloud?'used · reported by provider':'capacity unavailable'));node.append(main);
  if(known){const bar=el('progress');bar.max=100;bar.value=Math.min(100,Math.max(0,value.usedPercent));bar.setAttribute('aria-label',`${label}: ${percent(value.usedPercent)} used`);node.append(bar)}
  const facts=el('dl',undefined,'sd-capacity');for(const [label,key]of [['Used','usedBytes'],['Total','totalBytes'],['Free','freeBytes']]){const row=el('div');row.append(el('dt',label),el('dd',bytes(value[key])));facts.append(row)}node.append(facts);return node;
 }
 function render(data,host){
  const a=data.automation,archives=data.archives,cloud=data.cloud||[],grid=host.querySelector('.sd-grid'),badges=host.querySelector('.sd-badges');
  grid.replaceChildren();badges.replaceChildren();
  const cloudBadge=cloud.length===1?`Cloud ${percent(cloud[0].usedPercent)}${Number.isFinite(cloud[0].usedPercent)?' used':''}`:`${cloud.length} cloud accounts`;
  const reconnect=cloud.filter(q=>q.state==='authorization-required');
  badges.append(el('span',`DVR ${data.dvr.available?percent(data.dvr.usedPercent)+' used':'offline'}`,'sd-pill'),
                ...(reconnect.length?reconnect.map(q=>reconnectLink(q,'sd-pill')):[el('span',cloudBadge,'sd-pill')]),
                el('span',a.enabled?'Automation on':'Automation off','sd-pill'));
  const dvr=capacityCard('DVR storage',data.dvr);dvr.append(el('p',data.dvr.available?'Mounted DVR drive · all files':'DVR drive unavailable; capacity is not reported.','sd-note'));grid.append(dvr);
  if(!cloud.length){const node=card('Cloud storage');node.append(el('strong','No destination saved','sd-empty'),el('p','Connect an account to see its storage capacity.','sd-note'),link('Set up cloud storage →','/library-workflows#cloud'));grid.append(node)}
  for(const q of cloud){
   const title=q.providerName||q.destinations[0]?.name||'Cloud storage',needsAuthorization=q.state==='authorization-required';
   const node=needsAuthorization&&!q.checkedEpoch?card(title):capacityCard(title,q,true);
   if(needsAuthorization)node.append(reconnectLink(q,'sd-status'));
   let note=needsAuthorization?'Renew account access to see current storage use.':q.state==='checking'?'Checking account capacity…':q.state==='unavailable'?(q.checkedEpoch?'Last known capacity · connection check will retry':'Capacity unavailable or not supported by this provider.'):'Account-wide capacity · includes other files and services';
   if(q.state==='ready'&&!Number.isFinite(q.totalBytes))note='Provider does not report a storage limit.';
   node.append(el('p',note,'sd-note'));
   if(q.checkedEpoch)node.append(el('p',`${q.stale?'Last reported':'Checked'} ${date(q.checkedEpoch)}`,'sd-note sd-checked'));
   if(q.provider==='drive'&&!needsAuthorization)for(const d of q.destinations){const row=el('div',undefined,'sd-folder');row.append(link(`Open ${d.name||d.folder} ↗`,'/storage/lifecycle/folder?'+new URLSearchParams({id:d.id})));row.firstChild.target='_blank';row.firstChild.rel='noopener';node.append(row)}grid.append(node);
  }
  const workflows=card('Workflow activity');workflows.append(el('strong',a.enabled?'Automation enabled':'Automation off','sd-status'));
  const statusLine=el('p',`${count(a.enabled?a.enabledWorkflows:0)} active / ${count(a.workflows)} saved workflows`,'sd-note');workflows.append(statusLine);
  const queue=el('div',undefined,'sd-queue');for(const [n,label]of [[a.running,'running'],[a.waiting,'queued'],[a.needsApproval,'need approval']]){const item=el('span');item.append(el('b',count(n)),document.createTextNode(' '+label));queue.append(item)}workflows.append(queue);
  if(a.enabled&&a.dailyTime)workflows.append(el('p',`Daily review ${a.dailyTime} · ${a.timezone}`,'sd-note'));workflows.append(link('View batches & reports →','/library-workflows#reports'));grid.append(workflows);
  const archiveCard=card('Verified archives'),archiveNumber=el('div',undefined,'sd-number');archiveNumber.append(el('strong',count(archives.cloudCount+archives.localCount)),el('span','archives'));archiveCard.append(archiveNumber);
  archiveCard.append(el('p',`Cloud: ${count(archives.cloudCount)} · ${bytes(archives.cloudBytes)}`,'sd-archive-line'),el('p',`DVR: ${count(archives.localCount)} · ${bytes(archives.localBytes)}`,'sd-archive-line'),el('p','Verified backup records. Cloud capacity above covers your entire account.','sd-note'));grid.append(archiveCard);
  const secondary=host.querySelector('.sd-secondary');secondary.replaceChildren();
  for(const [label,value]of [['Space actually freed',bytes(data.freedBytes)],['Recoverable Trash',bytes(data.trashBytes)],['Protected items',count(data.protectedItems)]]){const item=el('div');item.append(el('span',label),el('strong',value));secondary.append(item)}
  const last=el('div',undefined,'sd-last-run');last.append(el('span','Last batch activity'),el('strong',date(a.lastRun?.updated)));
  if(a.lastRun)last.append(el('small',`${a.lastRun.state.replaceAll('_',' ')} · ${count(a.lastRun.completed)} completed${a.lastRun.issues?' · '+count(a.lastRun.issues)+' need attention':''}`));secondary.append(last);
  host.querySelector('.sd-activity').textContent=data.activity||'No workflow is currently processing.';
  const workers=host.querySelector('.sd-workers');if(workers){const p=data.processing||{},list=p.workers||[];workers.replaceChildren();const label=el('summary',`Shared processing · ${list.filter(w=>w.ready).length} of ${list.length} workers available`);workers.append(label);for(const w of list)workers.append(el('p',`${w.name}: ${w.ready?'Available':(w.reasons||['Unavailable']).join(' · ')}`,'sd-note'));if(!list.length)workers.append(el('p',p.message||'Workers are checked when an approved archive is ready.','sd-note'))}
  host.querySelector('.sd-feedback').textContent='';
 }
 function mount(host){
  const key='camera-storage-overview-open-v1:'+host.dataset.storageDashboard,details=el('details',undefined,'sd-details'),summary=el('summary'),heading=el('span',undefined,'sd-heading');
  host.classList.add('storage-dashboard');heading.append(el('strong','Storage & automation'),el('span','DVR, cloud and recent workflow activity'));const badges=el('span','Checking storage…','sd-badges');summary.append(heading,badges);details.append(summary);
  const body=el('div',undefined,'sd-body');body.append(el('div',undefined,'sd-grid'),el('div',undefined,'sd-secondary'),el('p',undefined,'sd-activity'));
  if(host.dataset.storageDashboard==='library')body.append(el('details',undefined,'sd-workers'));
  const footer=el('div',undefined,'sd-footer'),feedback=el('span',undefined,'sd-feedback');feedback.setAttribute('role','status');footer.append(feedback);
  if(host.dataset.storageDashboard==='library')footer.append(link('Manage storage workflows →','/library-workflows'));
  const refresh=el('button','↻ Refresh','sd-refresh');refresh.type='button';refresh.setAttribute('aria-label','Refresh storage overview');if(host.dataset.storageDashboard!=='workflows')footer.append(refresh);body.append(footer);details.append(body);host.append(details);
  const defaultOpen=host.dataset.storageDefaultOpen!=='false';
  try{const saved=localStorage.getItem(key);details.open=saved===null?defaultOpen:saved!=='closed'}catch(_){details.open=defaultOpen}
  details.addEventListener('toggle',()=>{try{localStorage.setItem(key,details.open?'open':'closed')}catch(_){}});
  let busy=false,timer;
  async function update(){if(busy||document.hidden)return;busy=true;refresh.disabled=true;try{const r=await fetch('/storage/lifecycle/overview',{cache:'no-store',signal:AbortSignal.timeout(8000)});if(!r.ok)throw Error();const d=await r.json();render(d,host);window.CCCAppearance?.pageStep?.('overview');clearTimeout(timer);timer=setTimeout(update,d.cloud?.some(q=>q.state==='checking')?3000:20000)}catch(_){window.CCCAppearance?.endPage?.();feedback.textContent='Storage status is reconnecting. Last readings remain visible.';clearTimeout(timer);timer=setTimeout(update,20000)}finally{busy=false;refresh.disabled=false}}
  refresh.onclick=update;document.addEventListener('visibilitychange',()=>{if(!document.hidden)update()});update();return {refresh:update};
 }
 window.LibraryStorageOverview={mount,render,bytes,percent};
 for(const host of document.querySelectorAll('[data-storage-dashboard]'))host.storageOverview=mount(host);
})();
