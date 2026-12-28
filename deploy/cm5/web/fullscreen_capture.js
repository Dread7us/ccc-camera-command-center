/* Shared geometry stays in the fullscreen subtree (also inside CCC embeds). */
window.CCCFullscreenLayout = {
  placePopover(panel, anchor, stage) {
    const bounds=stage.getBoundingClientRect(),button=anchor.getBoundingClientRect(),gap=8,pad=10;
    const width=stage.clientWidth||bounds.width,height=stage.clientHeight||bounds.height;
    panel.style.maxWidth=Math.max(0,width-pad*2)+'px';panel.style.maxHeight=Math.max(0,height-pad*2)+'px';
    const measured=panel.getBoundingClientRect(),w=Math.min(measured.width,width-pad*2),h=Math.min(measured.height,height-pad*2);
    const below=button.bottom-bounds.top+gap,above=button.top-bounds.top-gap-h;
    const placement=below+h<=height-pad?'below':'above';
    const left=Math.max(pad,Math.min(width-pad-w,button.left-bounds.left+(button.width-w)/2));
    const top=Math.max(pad,Math.min(height-pad-h,placement==='below'?below:above));
    Object.assign(panel.style,{left:left+'px',top:top+'px',right:'auto',bottom:'auto'});
    panel.dataset&&(panel.dataset.placement=placement);
    return {left,top,placement};
  }
};

/* Fullscreen-only capture. The CCC parent owns DVR storage and camera identity. */
window.setupFullscreenCapture = function (stage) {
  'use strict';
  const query = new URLSearchParams(location.search), token = query.get('monitor-token');
  let origin;
  try { origin = new URL(query.get('dvr-origin')).origin; } catch (_) { origin = ''; }
  const embedded = parent !== window && query.get('monitor-embed') === '1' && token && /^https?:\/\//.test(origin);
  const toolbar = stage.querySelector('.full-move-toolbar');
  const photo = document.createElement('button'), record = document.createElement('button'), note = document.createElement('span');
  photo.type = record.type = 'button';
  photo.className = 'fullscreen-photo';record.className = 'fullscreen-record';note.className = 'fullscreen-capture-status';
  photo.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24" width="20" height="20"><path d="M8 5l2-2h4l2 2h4a2 2 0 0 1 2 2v13H2V7a2 2 0 0 1 2-2z" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="12" r="4" fill="none" stroke="currentColor" stroke-width="2"/></svg>';
  photo.setAttribute('aria-label', 'Take photo');photo.title = 'Take photo · save to DVR';
  record.setAttribute('aria-pressed', 'false');
  note.setAttribute('role', 'status');note.setAttribute('aria-live', 'polite');
  toolbar.prepend(photo, record);toolbar.after(note);
  let sequence = 0, epoch = 0, pending = false, active = false, available = false, statusBusy = false;
  let statusKnown = false, suspended = false, pendingAction = '', actionNote = '', statusWarning = '', statusAttempt = 0;
  const requests = new Map();
  function renderNote() { note.textContent = [actionNote, statusWarning].filter(Boolean).join(' · '); }
  function detail(error) {
    const message = String(error?.message || '').trim();
    return /failed to fetch|networkerror|load failed|network request failed|did not confirm the request/i.test(message) ? '' : message.slice(0, 200);
  }
  function actionFailure(action, error) {
    const label = action === 'photo' ? 'Photo save' : action === 'start' ? 'Recording start' : 'Recording stop';
    const reason = detail(error);
    return label + ' not confirmed' + (reason ? ' · ' + reason : '') + ' · check the DVR before trying again.';
  }
  function render() {
    note.setAttribute('aria-busy', String(pending));
    photo.disabled = !embedded || pending || suspended;
    record.disabled = !embedded || pending || suspended || !available || !statusKnown;
    record.setAttribute('aria-pressed', String(active));
    record.innerHTML = active ? '<span aria-hidden="true">■</span> Stop' : '<span aria-hidden="true">●</span> Record';
    record.setAttribute('aria-label', active ? 'Stop video recording' : 'Start video recording');
    record.title = !embedded ? 'Open this camera through CCC to save to DVR' : !statusKnown ? 'Recording status unavailable · checking the DVR before another recording command' : !available ? 'Native video recording is unavailable for this camera' : active ? 'Stop recording and save to DVR' : 'Start recording · rolling 3-minute segments until you stop';
    if (!embedded) photo.title = record.title;
  }
  function request(action) {
    return new Promise((resolve, reject) => {
      const id = ++sequence;
      const timer = setTimeout(() => { requests.delete(id);reject(Error('DVR did not confirm the request; checking recording status…')); }, 25000);
      requests.set(id, {resolve, reject, timer});
      try { parent.postMessage({type: 'camera-fullscreen-capture', token, id, action}, origin); }
      catch (error) { clearTimeout(timer);requests.delete(id);reject(error); }
    });
  }
  window.addEventListener('message', event => {
    const data = event.data;
    if (event.source !== parent || event.origin !== origin || data?.type !== 'camera-fullscreen-capture-result' || data.token !== token) return;
    const waiting = requests.get(data.id);if (!waiting) return;
    requests.delete(data.id);clearTimeout(waiting.timer);
    if (data.error) waiting.reject(Error(data.error));else waiting.resolve(data);
  });
  function accept(data) {
    if (typeof data.active !== 'boolean' || typeof data.available !== 'boolean') throw Error('DVR returned incomplete recording status');
    active = data.active;available = data.available;statusKnown = true;render();
  }
  async function refresh() {
    if (!embedded || suspended || !window.cameraFullscreenActive(stage) || document.hidden || pending || statusBusy) return;
    statusBusy = true;
    const started = epoch, attempt = ++statusAttempt;
    try {
      const data = await request('status');
      if (!suspended && started === epoch) { accept(data);statusWarning = '';renderNote(); }
    } catch (error) {
      if (!suspended && started === epoch) {
        statusKnown = false;
        statusWarning = 'Recording status unavailable · retrying…' + (detail(error) ? ' · ' + detail(error) : '');
        render();renderNote();
      }
    } finally { if (attempt === statusAttempt) statusBusy = false; }
  }
  async function operate(action) {
    if (pending || !embedded || suspended || (action !== 'photo' && !statusKnown)) return;
    pending = true;pendingAction = action;const started = ++epoch;statusWarning = '';render();
    actionNote = action === 'photo' ? 'Saving photo…' : action === 'start' ? 'Starting recording…' : 'Stopping and saving recording…';renderNote();
    try {
      const data = await request(action);
      if (suspended || started !== epoch) return;
      accept(data);
      actionNote = action === 'photo' ? 'Photo saved to DVR' : action === 'start' ? 'Recording · saved in 3-minute segments' : 'Recording stopped · saving to DVR';renderNote();
    } catch (error) {
      if (!suspended && started === epoch) { statusKnown = false;actionNote = actionFailure(action, error);renderNote(); }
    } finally { if (started === epoch) { pending = false;pendingAction = '';render();refresh(); } }
  }
  photo.onclick = () => operate('photo');record.onclick = () => operate(active ? 'stop' : 'start');
  document.addEventListener('fullscreenchange', refresh);
  document.addEventListener('camera-fullscreenchange', refresh);
  let timer = setInterval(refresh, 3000);
  window.addEventListener('pagehide', () => {
    suspended = true;epoch++;statusAttempt++;clearInterval(timer);timer = 0;
    if (pendingAction) actionNote = actionFailure(pendingAction, null);
    pending = false;pendingAction = '';statusKnown = false;statusBusy = false;
    for (const request of requests.values()) { clearTimeout(request.timer);request.reject(Error('Page suspended')); }
    requests.clear();render();renderNote();
  });
  window.addEventListener('pageshow', () => {
    if (!suspended) return;
    suspended = false;if (!timer) timer = setInterval(refresh, 3000);render();refresh();
  });
  render();
};

/* Fullscreen presentation only. Existing camera, movement and DVR handlers
   remain the authority; this does not issue commands on entry or idle. */
window.setupFullscreenToolbar = function (stage) {
  'use strict';
  const overlay=stage.querySelector('.overlay'),row=stage.querySelector('.full-move-toolbar');
  if(!overlay||!row||row.dataset.normalized==='true')return;
  row.dataset.normalized='true';row.setAttribute('role','toolbar');row.setAttribute('aria-label','Fullscreen camera controls');
  const liveSource=document.getElementById('live'),stillSource=document.getElementById('still');
  const liveButton=document.createElement('button'),stillButton=document.createElement('button');
  liveButton.type=stillButton.type='button';liveButton.textContent='Pause live';stillButton.textContent='Refresh still';
  liveButton.setAttribute('aria-label','Pause or resume live video');stillButton.setAttribute('aria-label','Refresh still image');
  const move=row.querySelector('#fullMoveToggle'),exit=row.querySelector('#exit');
  row.insertBefore(liveButton,move||exit);row.insertBefore(stillButton,move||exit);
  liveButton.onclick=()=>{if(!liveButton.disabled)liveSource?.click()};
  stillButton.onclick=()=>{if(!stillButton.disabled)stillSource?.click()};
  function sync(){liveButton.textContent=liveSource?.textContent||'Live unavailable';liveButton.disabled=!liveSource||liveSource.disabled;stillButton.disabled=!stillSource||stillSource.disabled;liveButton.setAttribute('aria-pressed',String(liveButton.textContent==='Pause live'))}
  sync();
  if(typeof MutationObserver!=='undefined'){const observer=new MutationObserver(sync);for(const source of [liveSource,stillSource])if(source)observer.observe(source,{attributes:true,childList:true,characterData:true,subtree:true})}
  const panel=stage.querySelector('#fullMovePanel');
  if(panel)stage.append(panel); // Outside the scrolling command bar, inside native fullscreen.
  function position(){if(panel&&!panel.hidden&&move)window.CCCFullscreenLayout.placePopover(panel,move,stage)}
  if(panel&&typeof MutationObserver!=='undefined')new MutationObserver(position).observe(panel,{attributes:true,attributeFilter:['hidden']});
  if(typeof ResizeObserver!=='undefined'){const resize=new ResizeObserver(position);resize.observe(stage);if(panel)resize.observe(panel)}
  row.addEventListener('scroll',position,{passive:true});window.addEventListener('resize',position);
  for(const event of ['fullscreenchange','camera-fullscreenchange'])document.addEventListener(event,position);
  let timer=0;
  function reveal(){
    if(!window.cameraFullscreenActive(stage))return;
    stage.classList.remove('fullscreen-controls-hidden');clearTimeout(timer);position();
    timer=setTimeout(()=>{
      const panel=stage.querySelector('#fullMovePanel'),note=stage.querySelector('.fullscreen-capture-status');
      if(!stage.classList.contains('ccc-zoom-editing')&&!overlay.matches(':hover,:focus-within')&&(!panel||panel.hidden)&&note?.getAttribute('aria-busy')!=='true')stage.classList.add('fullscreen-controls-hidden');
    },3500);
  }
  for(const event of ['pointermove','pointerdown','touchstart','keydown'])stage.addEventListener(event,reveal,{passive:true});
  for(const event of ['pointerenter','pointerleave','focusin','focusout','click'])overlay.addEventListener(event,reveal);
  document.addEventListener('fullscreenchange',()=>{clearTimeout(timer);stage.classList.remove('fullscreen-controls-hidden');reveal()});
  document.addEventListener('camera-fullscreenchange',()=>{clearTimeout(timer);stage.classList.remove('fullscreen-controls-hidden');reveal()});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!stage.classList.contains('ccc-zoom-editing')&&stage.classList.contains('fullscreen-fallback')){event.preventDefault();event.stopPropagation();window.exitCameraFullscreen(stage)}},true);
  const note=stage.querySelector('.fullscreen-capture-status');
  if(note&&typeof MutationObserver!=='undefined')new MutationObserver(reveal).observe(note,{attributes:true,childList:true,characterData:true,subtree:true});
  window.addEventListener('pagehide',()=>clearTimeout(timer));
};

window.cameraFullscreenActive = stage => document.fullscreenElement===stage||stage.classList?.contains('fullscreen-fallback')===true;
window.enterCameraFullscreen = async function(stage){
  try{if(stage.requestFullscreen){await stage.requestFullscreen();return}}catch(_){}
  stage.classList.add('fullscreen-fallback');document.body.classList.add('cm5-fullscreen-lock');
  document.dispatchEvent(new Event('camera-fullscreenchange'));
};
window.exitCameraFullscreen = async function(stage){
  if(document.fullscreenElement===stage)try{await document.exitFullscreen()}catch(_){}
  stage.classList.remove('fullscreen-fallback','fullscreen-controls-hidden');document.body.classList.remove('cm5-fullscreen-lock');
  document.dispatchEvent(new Event('camera-fullscreenchange'));document.getElementById('full')?.focus({preventScroll:true});
};

/* Reuse the same saved, resolution-independent zoom as the CCC wall and Library. */
window.setupFullscreenZoom = function(stage, options) {
  if(!window.CCCMediaZoom)return null;
  const row=stage.querySelector('.full-move-toolbar'),move=stage.querySelector('#fullMoveToggle');
  const controller=window.CCCMediaZoom.mount(stage,{...options,controlsHost:row,controlsBefore:move||stage.querySelector('#exit'),contain:true});
  const zoomToggle=stage.querySelector('.ccc-zoom-toggle'),zoomPanel=stage.querySelector('.ccc-zoom-panel');
  function positionZoom(){if(zoomPanel&&!zoomPanel.hidden&&zoomToggle){zoomPanel.style.width=Math.min(520,stage.clientWidth-20)+'px';window.CCCFullscreenLayout.placePopover(zoomPanel,zoomToggle,stage)}}
  if(zoomPanel&&typeof MutationObserver!=='undefined')new MutationObserver(positionZoom).observe(zoomPanel,{attributes:true,attributeFilter:['hidden']});
  if(typeof ResizeObserver!=='undefined'){const resize=new ResizeObserver(positionZoom);resize.observe(stage);if(zoomPanel)resize.observe(zoomPanel)}
  row.addEventListener('scroll',positionZoom,{passive:true});window.addEventListener('resize',positionZoom);
  zoomToggle?.addEventListener('click',()=>{positionZoom();
    options.onCloseMovement?.();const panel=stage.querySelector('#fullMovePanel');if(panel)panel.hidden=true;
    move?.setAttribute('aria-expanded','false');
  });
  move?.addEventListener('click',()=>{if(stage.classList.contains('ccc-zoom-editing'))controller.setOpen(false)});
  const active=()=>{if(!window.cameraFullscreenActive(stage)&&stage.classList.contains('ccc-zoom-editing'))controller.setOpen(false);controller.refresh();positionZoom()};
  document.addEventListener('fullscreenchange',active);document.addEventListener('camera-fullscreenchange',active);
  window.addEventListener('pagehide',event=>{controller.setOpen(false);if(!event.persisted)controller.dispose()});
  return controller;
};
