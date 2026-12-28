/* Workflow editing, batch history and confirmations. No automatic approval. */
(()=>{'use strict';
 const key='ccc-library-batch-filter-v1',active=new Set(['pending_review','waiting','running']);
 const labels={draft:'Draft · not approved',pending_review:'Needs approval',waiting:'Queued / scheduled',running:'Processing',complete:'Finished',cancelled:'Cancelled'};
 function readFilter(){try{const value=localStorage.getItem(key);return ['all','active','inactive','removed'].includes(value)?value:'all'}catch(_){return'all'}}
 function matches(plan,filter){if(filter==='removed')return Boolean(plan.hiddenEpoch);if(plan.hiddenEpoch)return false;return filter==='all'||(filter==='active'?active.has(plan.state):!active.has(plan.state))}
 function sameRule(a,b){const clean=r=>JSON.stringify(Object.fromEntries(Object.entries(r).filter(([k])=>!['id','name','enabled'].includes(k)).sort(([a],[b])=>a.localeCompare(b)).map(([k,v])=>[k,Array.isArray(v)?[...v].sort():v])));return clean(a)===clean(b)}
 function mount(o){
  const {$,node,task,api,refresh,review,date,formatBytes}=o;
  let latest=null,pending=null,filter=readFilter(),visibleOrder='',cards=new Map();
  const count=n=>n.toLocaleString();
  $('batchFilter').value=filter;
  function confirm(title,copy,label,action){pending=action;$('manageTitle').textContent=title;$('manageCopy').textContent=copy;$('manageConfirm').textContent=label;$('manageError').textContent='';$('manageConfirm').disabled=false;$('manageDialog').showModal();}
  $('manageCancel').onclick=()=>{$('manageDialog').close();pending=null};
  $('manageConfirm').onclick=()=>task(async()=>{if(!pending)return;const action=pending;$('manageConfirm').disabled=true;try{await action();pending=null;$('manageDialog').close()}catch(error){$('manageError').textContent=error.message;throw error}finally{$('manageConfirm').disabled=false}});
  $('manageDialog').addEventListener('cancel',()=>{pending=null});
  function action(label,fn,danger=false){const b=node('button',label,danger?'danger':'');b.type='button';b.onclick=fn;return b}
  function makeCard(id){
   const card=node('article',undefined,'batch-card'),head=node('div',undefined,'batch-heading'),copy=node('div'),title=node('strong'),badge=node('span',undefined,'batch-state');
   copy.append(title,node('small','Batch '+id.slice(-8)));head.append(copy,badge);
   const reason=node('p',undefined,'batch-status-reason'),reasonText=node('span'),reconnect=node('a','Reconnect account');
   const meter=node('div',undefined,'batch-meter'),meterHead=node('div',undefined,'batch-meter-head');
   const fraction=node('span'),percentage=node('span'),progress=node('progress'),facts=node('div',undefined,'batch-progress');
   reason.append(reasonText,reconnect);progress.setAttribute('aria-label','Batch items handled');meterHead.append(fraction,percentage);meter.append(meterHead,progress);
   const buttons=node('div',undefined,'actions'),view=action('Open files & report',()=>task(()=>review(id)));
   const start=action('Start this batch now',()=>confirm('Start this approved batch now?', 'Skip the remaining warning delay for this exact, previously approved file list. Future schedules and approval preferences stay unchanged. Daily limits, spare-capacity checks and full cloud verification still apply.', 'Start batch now',async()=>{await api('start-now',{planId:id,confirmed:true,immediateConfirmed:true});await refresh()}));
   const stop=action('Stop this batch',()=>confirm('Stop this batch?', 'Stops further work in this exact batch. Completed uploads stay intact. Your recurring workflows remain enabled; use Pause all workflows to stop future schedules too.', 'Stop batch',async()=>{await api('cancel',{planId:id});await refresh()}),true);
   const restore=action('Restore report to list',()=>task(async()=>{await api('history',{planId:id,hidden:false,confirmed:true});await refresh()}));
   const remove=action('Remove report',()=>confirm('Remove this report from the list?', 'This only removes the report from the normal list. Recordings, cloud files, backup receipts and recovery records are kept. Find it again under Removed reports.', 'Remove report',async()=>{await api('history',{planId:id,hidden:true,confirmed:true});await refresh()}),true);
   buttons.append(view,start,stop,restore,remove);card.append(head,reason,meter,facts,buttons);
   return{card,title,badge,reason,reasonText,reconnect,meter,fraction,percentage,progress,facts,start,stop,restore,remove};
  }
  function updateCard(c,p,now){
   const isActive=active.has(p.state),running=isActive&&p.activeNow===true,scheduled=!running&&p.state==='waiting'&&p.not_before>now;
   c.title.textContent=`${p.mode==='space_guard'?'Space protection':p.mode==='once'?'One-time':p.mode==='review'?'Draft':'Scheduled'} batch · ${date(p.created)}`;
   c.badge.textContent=running?'Processing':p.waitTitle||(scheduled?'Scheduled':labels[p.state]||p.state);
   c.badge.dataset.active=String(isActive);
   const reasons={draft:'Review the exact files to approve this batch.',pending_review:'Waiting for your approval.',waiting:scheduled?'Waiting for the scheduled start.':'Queued for the next available processing slot.',running:'Processing the approved file list.'};
   const description=running?reasons.running:p.reason||reasons[p.state]||p.message||'';
   const needsConnection=isActive&&!running&&Boolean(p.destination);
   c.reasonText.textContent=description+(needsConnection?' ':'');
   c.reason.hidden=!description&&!needsConnection;
   c.reconnect.hidden=!needsConnection;
   if(needsConnection)c.reconnect.href='/library-workflows?'+new URLSearchParams({reconnect:p.destination})+'#cloud';
   const completed=p.completed||0,skipped=p.skipped||0,failed=p.failed||0,handled=completed+skipped+failed;
   const hasTotal=Number.isInteger(p.total)&&p.total>=handled;
   c.meter.hidden=!hasTotal;
   c.fraction.textContent=p.total===0?'No matching items':`${count(handled)} of ${count(p.total??0)} items handled`;
   c.percentage.textContent=p.total?`${Math.floor(handled*100/p.total)}%`:'';
   c.progress.hidden=!p.total;
   c.progress.max=p.total||1;c.progress.value=handled;
   const values=[`${count(completed)} completed`];
   if(hasTotal)values.push(`${count(p.total-handled)} ${p.state==='cancelled'?'unprocessed':'pending'}`,`${count(skipped)} skipped`,`${count(failed)} failed`);
   if(p.retrying)values.push(`${count(p.retrying)} retrying`);
   values.push(`${formatBytes(p.freed||0)} freed`);
   const next=p.nextEligibleEpoch||(scheduled?p.not_before:null);
   if(isActive&&!running&&next>now)values.push('Next eligible '+date(next));
   c.facts.replaceChildren(...values.map(value=>node('span',value)));
   c.start.hidden=!scheduled;c.stop.hidden=!isActive;c.restore.hidden=isActive||!p.hiddenEpoch;c.remove.hidden=isActive||Boolean(p.hiddenEpoch);
  }
  function renderReports(){
   if(!latest)return;
   const plans=latest.plans||[],shown=plans.filter(p=>matches(p,filter)),now=Date.now()/1000,root=$('plans');
   const order=JSON.stringify([filter,...shown.map(p=>p.id)]),nextCards=new Map();
   $('batchCount').textContent=`${shown.length} shown · ${plans.filter(p=>active.has(p.state)&&!p.hiddenEpoch).length} active · ${plans.filter(p=>!active.has(p.state)&&!p.hiddenEpoch).length} inactive`;
   for(const p of shown){
    const card=cards.get(p.id)||makeCard(p.id);
    updateCard(card,p,now);nextCards.set(p.id,card);
   }
   if(order!==visibleOrder){
    const focused=document.activeElement;
    const children=[...nextCards.values()].map(c=>c.card);
    if(!children.length)children.push(node('p',filter==='all'?'No batches yet. Add a workflow, then review the matching files.':'No batches match this filter. Choose All batches to see the normal list.','empty'));
    root.replaceChildren(...children);
    if(focused&&root.contains(focused)&&!focused.hidden&&document.activeElement!==focused)focused.focus({preventScroll:true});
    visibleOrder=order;
   }
   cards=nextCards;
  }
  $('batchFilter').onchange=()=>{filter=$('batchFilter').value;try{localStorage.setItem(key,filter)}catch(_){}renderReports()};
  function countRules(){const cfg=o.getConfig(),rules=cfg?.rules||[],max=latest?.limits?.maxWorkflows||64,duplicates=rules.filter((r,i)=>r.enabled&&rules.slice(0,i).some(x=>x.enabled&&sameRule(x,r))).length;
   $('workflowCount').textContent=`${rules.filter(r=>r.enabled).length} enabled · ${rules.length} total · limit ${max}`;
   $('addRule').disabled=rules.length>=max;$('workflowOverlap').hidden=!duplicates;$('workflowOverlap').textContent=`${duplicates} duplicate workflow${duplicates===1?'':'s'} found in this editor. Keep the one you need, then remove the duplicate before reviewing. Files follow the first eligible workflow from top to bottom.`;
  }
  function render(value){latest=value;countRules();renderReports();$('scheduleSummary').textContent=value.enabled?`Enabled workflows: ${value.config.rules.filter(r=>r.enabled).length} · daily at ${value.config.runTime} (${value.config.timezone}). Editing below does not change the running settings until you review and approve them.`:'Future scheduling is off. You can run a reviewed batch once or enable recurring workflows after review.';}
  function removeRule(id){const cfg=o.getConfig(),rule=cfg.rules.find(r=>r.id===id);if(!rule)return;confirm('Remove this workflow from the editor?',`“${rule.name}” will be removed from this draft. No media or batch reports are deleted. Review and approve the edited collection to update future automation, or save it as a paused draft.`, 'Remove workflow',async()=>o.removeRule(id));}
  function summary(rule){const cameras=rule.cameras.includes('*')?'All devices':rule.cameras.map(id=>o.getInventory().cameras.find(c=>c.id===id)?.label||id).join(', '),media=rule.kinds.length===2?'photos and videos':rule.kinds[0],destination=latest?.destinations?.find(d=>d.id===rule.destination)?.name;return`${cameras} · ${media} older than ${rule.ageDays} day${rule.ageDays===1?'':'s'} → ${o.actions[rule.action]}${destination?' · '+destination:''}`}
  return{render,countRules,removeRule,summary};
 }
 window.CCCWorkflowManager={mount,matches,sameRule,readFilter};
})();
