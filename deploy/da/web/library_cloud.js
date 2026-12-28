/* Guided cloud backup/offload. Account secrets never enter this page. */
(()=>{'use strict';
 const $=id=>document.getElementById(id),make=(tag,text,className)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(className)e.className=className;return e};
 const friendly=error=>error?.name==='TimeoutError'||error?.name==='AbortError'?'The check took too long. Your files are unchanged. Try again; if it repeats, check that CCC is online and sign in again if needed.':error?.message||'The request could not finish. Your files are unchanged; please try again.';
 const signature=d=>JSON.stringify([d.remote,d.folder]);
 function validate(d,remotes){
  if(!d.name.trim()||d.name.length>80)throw Error('Give this backup a display name (up to 80 characters).');
  if(!remotes.some(r=>r.id===d.remote))throw Error('Choose a cloud account already connected to CCC.');
  if(!d.folder||d.folder.length>180||/^[\/\\-]/.test(d.folder)||!/^[A-Za-z0-9_ ./-]+$/.test(d.folder)||d.folder.includes('..')||d.folder.split('/').some(p=>!p||p==='.'||p==='..'))throw Error('Enter a relative folder such as Camera-Library. Use letters, numbers, spaces, hyphens or underscores; no leading slash or ..');
  return d;
 }
 function copyRule({id,name,remote,folder},choices,ruleId){
  const days=Number(choices.ageDays);
  if(!Number.isInteger(days)||days<1||days>3650)throw Error('Choose a capture age from 1 to 3650 days.');
  if(!choices.cameras.length)throw Error('Choose at least one camera, or All devices.');
  if(!['videos','photos','both'].includes(choices.media)||!['all','exclude_manual','motion','manual','interval'].includes(choices.capture))throw Error('Choose the media and capture stream for your backup.');
  if(choices.action&&!['cloud_copy','cloud_offload'].includes(choices.action))throw Error('Choose Keep DVR originals or Free DVR space after verification.');
  const offload=choices.action==='cloud_offload';
  return{id:ruleId,name:(offload?'Cloud offload · ':'Cloud backup · ')+name,enabled:true,cameras:choices.cameras,kinds:choices.media==='both'?['photos','videos']:[choices.media],ageDays:days,fromDate:'',toDate:'',capture:choices.capture,keepNewest:0,action:offload?'cloud_offload':'cloud_copy',format:'zip',destination:id,removeOriginal:false,requireCloud:false};
 }
 function notify(message,tone='success'){
  $('status').textContent=message;
  $('workflowToastText').textContent=message;$('workflowToast').dataset.state=tone;$('workflowToast').hidden=false;
 }
 function feedback(target,message,tone){target.textContent=message;target.dataset.state=tone;target.hidden=false;}
 function mount(options){
  let latest=null,step=0,checked='',savedId='',ruleId='',saving=false,testing=false,rendered='',sequence=0;
  const results=new Map(),steps=['Account','Folder','Connection','Backup choices','Review'];
  const remotes=()=>latest?.cloud?.remotes||[];
  const reconnectId=new URLSearchParams(window.location?.search||'').get('reconnect');
  const reconnectGuide=reconnectId?make('section',undefined,'cloud-safety'):null;
  let reconnectRendered='';
  if(reconnectGuide){reconnectGuide.setAttribute('aria-labelledby','cloudReconnectTitle');$('cloudSetup').before(reconnectGuide);}
  const newId=prefix=>{const bytes=new Uint8Array(12);crypto.getRandomValues(bytes);return prefix+[...bytes].map(x=>x.toString(16).padStart(2,'0')).join('')};
  const destination=()=>({id:savedId||newId('cloud-'),name:$('setupName').value.trim(),remote:$('setupRemote').value,folder:$('setupFolder').value.trim()});
  async function testConnection(d,button,target,onSuccess,{inlineOnly=false}={}){
   if(button.disabled)return false;
   const label=button.textContent;button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='Checking connection…';
   target.setAttribute('aria-busy','true');feedback(target,'Checking the account and folder. This is read-only; no recordings are uploaded.','loading');
   let validated=false;
   try{
    validate(d,remotes());validated=true;
    const result=await options.api('destination-test',{destination:d});
    const message='Connection successful · account and folder are readable. No recordings uploaded. Upload permission and a full checksum read-back are verified during each actual backup.';
    feedback(target,message,'success');results.set(signature(d),{message,state:'success'});if(!inlineOnly)notify('Cloud connection check succeeded. No recordings uploaded.');onSuccess?.(result);return true;
   }catch(error){const expired=/authorization (?:expired|was revoked)|invalid_grant/i.test(friendly(error));
    const message=inlineOnly&&expired?'Google Drive still needs you to sign in. Open the reconnect app and use the Google account that holds this backup.':friendly(error)+(validated&&!inlineOnly?' Check the selected account, folder spelling and authorization; then retry.':'');feedback(target,message,'error');results.set(signature(d),{message,state:'error'});if(!inlineOnly)notify(message,'error');return false;
   }finally{button.disabled=false;button.removeAttribute('aria-busy');target.removeAttribute('aria-busy');button.textContent=label;}
  }
  function fillAccounts(select,selected){
   select.replaceChildren(new Option(remotes().length?'Choose an account…':'No cloud account connected to CCC',''));
   for(const r of remotes())select.add(new Option(r.name+' · '+r.id,r.id));
   select.value=remotes().some(r=>r.id===selected)?selected:remotes().length===1?remotes()[0].id:'';
  }
  function renderReconnect(){
   if(!reconnectGuide)return;
   const d=latest.destinations.find(item=>item.id===reconnectId),provider=d&&remotes().find(r=>r.id===d.remote);
   const identity=JSON.stringify([d,provider]);
   if(identity===reconnectRendered)return;
   const first=!reconnectRendered;
   reconnectRendered=identity;
   const heading=make('h3',d?'Reconnect '+(provider?.name||'cloud account'):'Saved destination unavailable');
   heading.id='cloudReconnectTitle';heading.tabIndex=-1;
   reconnectGuide.replaceChildren(heading);
   if(d&&/^[A-Za-z0-9_-]{1,48}$/.test(d.remote)){
    reconnectGuide.append(make('p',`${d.name} · ${d.folder}`));
    if(provider?.provider==='drive'){
     const steps=make('ol');
     steps.append(
      make('li','Select Reconnect Google Drive. If your browser asks to open the app, choose Open.'),
      make('li','Choose the Google account you used for this backup and allow access.'),
      make('li','Wait for CCC to verify your saved backup folder.')
     );
     reconnectGuide.append(steps,
      make('p','Already approved backups can resume after Google Drive reconnects.','hint'),
      make('p','Can’t find the reconnect app? Ask the person who set up CCC to install it on this computer.','hint'));
    }else{
     reconnectGuide.append(make('p','Ask your CCC administrator to renew access to this saved cloud destination. You can check the connection here afterward.'));
    }
    const actions=make('div',undefined,'actions'),test=make('button','Check connection','primary'),result=make('p',undefined,'connection-feedback');
    test.type='button';test.setAttribute('aria-label','Check connection for '+d.name);
    result.setAttribute('role','status');result.setAttribute('aria-live','polite');result.hidden=true;
    test.onclick=()=>testConnection(d,test,result,undefined,{inlineOnly:true});
    if(provider?.provider==='drive'&&d.id==='google-drive-backup'){
     const launch=make('a','Reconnect Google Drive','button primary');
     launch.href='ccc-drive-reconnect://signin';
     actions.append(launch);
     test.className='button';
    }
    actions.append(test);reconnectGuide.append(actions,result);

   }else{
    reconnectGuide.append(make('p','Check the saved destinations below to find the account you need to reconnect.'));
   }
   if(first&&window.location?.hash==='#cloud')heading.focus();
  }
  function render(value){
   latest=value;
   renderReconnect();
   const selected=$('destinationRemote').value;fillAccounts($('destinationRemote'),selected);
   if($('cloudWizard').open){const selectedSetup=$('setupRemote').value;fillAccounts($('setupRemote'),selectedSetup);}
   $('cloudSetup').replaceChildren(make('strong',remotes().length?'CCC has a saved cloud account.':'Connect a cloud account to CCC to get started.'),make('p',remotes().length?'Use the guide to keep local copies or free DVR space after verified cloud upload. Nothing runs until you review and approve it.':'The guide explains each step. Passwords, OAuth keys and authorization tokens must never be entered in this unencrypted page.'));
   const advanced=make('details');advanced.append(make('summary','Administrator connection instructions'),make('p',(value.cloud.setup||'').replace('Authorize a cloud remote on the DVR', 'Authorize a cloud account on the CCC coordinator')));$('cloudSetup').append(advanced);
   $('providerList').replaceChildren(...value.cloud.providers.map(p=>make('span',p.name+(p.available?'':' · client update needed'))));
   $('saveDestination').disabled=!remotes().length;
   // Keep inline test feedback and focused controls through periodic status refreshes.
   const identity=JSON.stringify(value.destinations);
   if(identity!==rendered){
    rendered=identity;$('destinations').replaceChildren();
    for(const d of value.destinations){
     const card=make('article',undefined,'cloud-destination'),head=make('div',undefined,'row'),copy=make('div');copy.append(make('strong',d.name),make('small',`${d.remote} · ${d.folder}`));
     const buttons=make('div',undefined,'actions'),test=make('button','Test connection'),guide=make('button','Set up backup','primary'),result=make('p',undefined,'connection-feedback');
     test.type=guide.type='button';test.setAttribute('aria-label','Test connection for '+d.name);result.setAttribute('role','status');result.setAttribute('aria-live','polite');result.hidden=true;
     test.onclick=()=>testConnection(d,test,result);guide.onclick=()=>open(d);buttons.append(test,guide);head.append(copy,buttons);card.append(head,result);$('destinations').append(card);
     if(remotes().some(r=>r.id===d.remote&&r.provider==='drive')){const link=make('a','Open Google Drive folder ↗','button');link.href='/storage/lifecycle/folder?'+new URLSearchParams({id:d.id});link.target='_blank';link.rel='noopener noreferrer';
      const reconnect=make('a','Reconnect Google Drive','button');
      reconnect.href='/library-workflows?'+new URLSearchParams({reconnect:d.id})+'#cloud';
      buttons.append(link,reconnect);}
    }
    if(!value.destinations.length)$('destinations').append(make('p','No backup destinations saved yet. Start the setup guide above.','muted'));
   }
  }
  function choices(){let cameras=[...$('setupCameras').selectedOptions].map(o=>o.value);if(cameras.includes('*'))cameras=['*'];return{cameras,media:$('setupMedia').value,capture:$('setupCapture').value,ageDays:$('setupAge').value,action:$('setupAction').value};}
  function invalidate(){checked='';$('setupNext').disabled=false;$('setupTestResult').hidden=true;}
  function show(index){
   step=index;$('setupProgress').textContent=`Step ${step+1} of ${steps.length} · ${steps[step]}`;
   for(const panel of document.querySelectorAll('[data-setup-step]'))panel.hidden=Number(panel.dataset.setupStep)!==step;
   for(const item of document.querySelectorAll('[data-step-dot]')){item.dataset.current=String(Number(item.dataset.stepDot)===step);item.setAttribute('aria-current',Number(item.dataset.stepDot)===step?'step':'false');}
   $('setupBack').hidden=step===0;$('setupNext').hidden=step===4;$('setupFinish').hidden=step!==4;
   $('setupNext').textContent=step===2?'Continue to backup choices':'Continue →';
   $('setupNext').disabled=testing||step===2&&checked!==signature(destination());
   $('setupError').hidden=true;$('setupStepTitle').textContent=steps[step];$('setupStepTitle').focus();
   if(step===4)summary();
  }
  function open(d){
   if(!latest){notify('Cloud status is still loading. Please try again shortly.','error');return;}
   sequence++;savedId=d?.id||'';ruleId=newId('rule-');checked='';step=0;$('setupAck').checked=false;$('setupTestResult').hidden=true;$('setupError').hidden=true;
   fillAccounts($('setupRemote'),d?.remote||'');$('setupName').value=d?.name||'Camera cloud backup';$('setupFolder').value=d?.folder||'Camera-Library';
   $('setupCameras').replaceChildren(new Option('All devices','*',true,true));for(const c of options.getInventory().cameras)$('setupCameras').add(new Option(c.label+' · '+c.id,c.id));
   $('setupMedia').value='both';$('setupCapture').value='exclude_manual';$('setupAge').value=1;$('setupAction').value='cloud_copy';
   $('setupAccountHelp').hidden=remotes().length>0;$('setupFinish').disabled=false;$('cloudWizard').showModal();show(0);
  }
  function summary(){
   const d=validate(destination(),remotes()),choice=choices(),rule=copyRule(d,choice,ruleId);
   const remote=remotes().find(r=>r.id===d.remote),names=choice.cameras.includes('*')?'All devices':choice.cameras.map(id=>options.getInventory().cameras.find(c=>c.id===id)?.label||id).join(', ');
   const offload=rule.action==='cloud_offload';
   const entries=[['Account',remote.name+' · '+remote.id],['Destination',d.name+' / '+d.folder],['Devices',names],['Media',choice.media==='both'?'Photos and videos':choice.media==='videos'?'Videos':'Photos'],['Capture stream',$('setupCapture').selectedOptions[0].textContent],['Capture age','Older than '+choice.ageDays+' day(s)'],['Action',offload?'Move to cloud and free DVR space':'Copy to cloud; keep DVR originals'],['Local storage',offload?'Remove local originals immediately AFTER full cloud read-back verification. No Trash hold.':'Keep local originals; no DVR space reclaimed.'],['Recovery',offload?'Cloud archive becomes the remaining copy. Recover by downloading and extracting it from your cloud account.':'DVR originals remain available.'],['Quality','Original bytes in verified ZIP · no lossy compression'],['Activation','OFF until you explicitly approve the exact file list']];
   $('setupSummary').replaceChildren();for(const [label,value]of entries){const row=make('div');row.append(make('dt',label),make('dd',value));$('setupSummary').append(row);}
   const rules=options.getConfig().rules,existing=rules.filter(r=>r.id!==ruleId).length,duplicate=rules.find(r=>window.CCCWorkflowManager.sameRule(r,rule));$('setupExisting').textContent=(offload?'Cloud offload bypasses recoverable Trash; the Trash-days setting does not apply. ':'Copy-only backup keeps DVR originals. ')+(duplicate?'This matches an existing workflow; the guide will update it instead of adding a duplicate.':existing?`Your ${existing} existing draft workflow(s) remain in the preview. The first matching workflow wins; check for overlap.`:'This creates a draft only. Review the exact files before activation.');
   return rule;
  }
  $('workflowToastClose').onclick=()=>$('workflowToast').hidden=true;
  $('startCloudSetup').onclick=()=>open(latest?.destinations?.length===1?latest.destinations[0]:undefined);$('setupClose').onclick=()=>{if(!saving)$('cloudWizard').close();};
  $('cloudWizard').addEventListener('cancel',e=>{if(saving)e.preventDefault();});
  $('setupBack').onclick=()=>{if(!saving&&!testing)show(Math.max(0,step-1));};
  $('setupNext').onclick=()=>{try{if(step===0&&!remotes().some(r=>r.id===$('setupRemote').value))throw Error('Choose an authorized account. If none is listed, follow the secure account-connection instructions below.');if(step===1)validate(destination(),remotes());if(step===2&&checked!==signature(destination()))throw Error('Run the connection check successfully before continuing.');if(step===3)copyRule(destination(),choices(),'preview');show(Math.min(4,step+1));}catch(e){feedback($('setupError'),friendly(e),'error');}};
  for(const id of ['setupName','setupFolder','setupRemote'])$(id).addEventListener('input',invalidate);
  $('setupRefresh').onclick=async()=>{const b=$('setupRefresh');b.disabled=true;b.textContent='Refreshing…';try{await options.refresh();$('setupAccountHelp').hidden=remotes().length>0;feedback($('setupError'),remotes().length?'Connected DVR accounts refreshed.':'No authorized account found yet. Complete the secure DVR authorization, then refresh again.',remotes().length?'success':'error');}catch(e){feedback($('setupError'),friendly(e),'error');}finally{b.disabled=false;b.textContent='Refresh connected accounts';}};
  $('setupTest').onclick=async()=>{const token=sequence,d=destination(),key=signature(d);testing=true;$('setupNext').disabled=true;$('setupBack').disabled=true;await testConnection(d,$('setupTest'),$('setupTestResult'),()=>{if(sequence===token&&signature(destination())===key)checked=key;});testing=false;$('setupBack').disabled=false;$('setupNext').disabled=checked!==signature(destination());};
  $('setupFinish').onclick=async()=>{
   if(saving)return;
   try{
    if(!$('setupAck').checked)throw Error('Confirm the selected workflow draft below before saving setup.');
    const d=validate(destination(),remotes());if(checked!==signature(d))throw Error('The account or folder changed. Go back and run the connection check again.');
    const rule=summary(),config=options.getConfig(),max=latest?.limits?.maxWorkflows||64;if(config.rules.length>=max&&!config.rules.some(r=>r.id===ruleId||window.CCCWorkflowManager.sameRule(r,rule)))throw Error(`This collection supports up to ${max} workflows. Remove an unused workflow in the editor first.`);saving=true;$('setupFinish').disabled=true;$('setupClose').disabled=true;$('setupBack').disabled=true;feedback($('setupError'),'Saving your destination and preparing a file list. No uploads or deletions are being started.','loading');
    // Saving an endpoint never activates a rule, changes account access or uploads media.
    const saved=await options.api('destination',{destination:d});savedId=saved.destination?.id||d.id;rule.destination=savedId;
    await options.refresh();
    const existing=config.rules.findIndex(r=>r.id===ruleId||window.CCCWorkflowManager.sameRule(r,rule));if(existing>=0){rule.id=config.rules[existing].id;ruleId=rule.id;config.rules[existing]=rule}else config.rules.push(rule);await options.stageBackup(config);
    $('cloudWizard').close();notify('Cloud setup saved. Review the exact file list next; backups remain off until you approve.');
   }catch(e){feedback($('setupError'),friendly(e),'error');notify(friendly(e),'error');}
   finally{saving=false;$('setupFinish').disabled=false;$('setupClose').disabled=false;$('setupBack').disabled=false;}
  };
  const addDestination=()=>({id:newId('cloud-'),name:$('destinationName').value.trim(),remote:$('destinationRemote').value,folder:$('destinationFolder').value.trim()});
  $('testDestination').onclick=()=>testConnection(addDestination(),$('testDestination'),$('newDestinationResult'));
  $('destinationForm').onsubmit=async event=>{event.preventDefault();const b=$('saveDestination');if(b.disabled)return;const d=addDestination();try{validate(d,remotes());b.disabled=true;feedback($('newDestinationResult'),'Saving destination only; no recordings are uploaded.','loading');await options.api('destination',{destination:d});await options.refresh();options.renderRules();feedback($('newDestinationResult'),'Destination saved. Use Set up backup to choose copy-only backup or cloud offload. Nothing has been uploaded.','success');notify('Cloud destination saved. Backups have not been activated.');}catch(e){feedback($('newDestinationResult'),friendly(e),'error');notify(friendly(e),'error');}finally{b.disabled=!remotes().length;}};
  return{render,notify,open,testConnection};
 }
 window.CCCLibraryCloud={mount,validate,copyRule,signature,friendly,notify};
})();
