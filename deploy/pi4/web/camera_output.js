/* CSI output controls shared by local and embedded Pi camera portals. */
(function(root){
  'use strict';
  const sizeKey = mode => `${mode.width}x${mode.height}`;
  function same(a,b){return !!a&&!!b&&['width','height','fps'].every(key=>a[key]===b[key]);}
  function statusText(data){
    if(data.error)return data.error;
    const actual=data.actual||{},measured=Number(actual.fps);
    const live=actual.width&&actual.height?`Live: ${actual.width} × ${actual.height} · ${Number.isFinite(measured)?measured.toFixed(1):'—'} FPS measured.`:'Waiting for a fresh camera frame.';
    return `${data.applied?(data.saved?'Saved and applied.':'Current settings.'): 'Saved; waiting for the camera or an active recording to finish.'} ${live}`;
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={sizeKey,same,statusText};
  if(!root.document)return;
  const doc=root.document,anchor=doc.getElementById('cameraHealth'),open=doc.getElementById('settingsOpen');
  if(!anchor||!open)return;
  const panel=doc.createElement('section');panel.className='camera-output';panel.id='cameraOutput';
  panel.innerHTML=`<div class="camera-output-heading"><h3>Video output</h3><span data-output-badge>Checking…</span></div><p>Choose the actual camera resolution and target frame rate. Smaller output uses less processing and network bandwidth.</p><div class="camera-output-fields"><label>Resolution<select data-output-size aria-label="Camera output resolution"></select></label><label>Target FPS<input data-output-fps type="number" step="any" list="cameraOutputRates" aria-label="Camera target FPS"><datalist id="cameraOutputRates"></datalist></label><button type="button" data-output-maximum>Use camera maximum</button><button type="button" data-output-save>Save video output</button></div><p data-output-limit></p><p data-output-status role="status" aria-live="polite">Open settings to load the current output.</p><p class="camera-output-note">No CCC FPS ceiling. Target FPS is not a delivery guarantee. Applies to live views and new captures/recordings—not existing media. Changes wait for active native recordings to finish.</p>`;
  anchor.after(panel);
  const sizes=panel.querySelector('[data-output-size]'),rates=panel.querySelector('[data-output-fps]'),save=panel.querySelector('[data-output-save]'),status=panel.querySelector('[data-output-status]'),badge=panel.querySelector('[data-output-badge]');
  const presets=panel.querySelector('datalist'),maximum=panel.querySelector('[data-output-maximum]'),limit=panel.querySelector('[data-output-limit]');
  let current=null,dirty=false,busy=false,version=0,poll=null;
  function option(select,value,label){const item=doc.createElement('option');item.value=String(value);item.textContent=label;select.append(item);}
  function selected(){const mode=current?.options?.find(item=>sizeKey(item)===sizes.value);return mode?{width:mode.width,height:mode.height,fps:Number(rates.value)}:null;}
  function updateRates(preferred){presets.replaceChildren();const mode=current?.options?.find(item=>sizeKey(item)===sizes.value);for(const fps of mode?.fps||[])option(presets,fps,`${fps} FPS`);rates.value=String(preferred||current?.desired.fps||'');if(mode?.maxFps){rates.max=String(mode.maxFps);limit.textContent=`Camera-reported maximum for this resolution: ${mode.maxFps} FPS. No additional CCC cap.`;}else{rates.removeAttribute('max');limit.textContent='This camera does not report an FPS maximum. CCC does not impose one.';}}
  function buttons(){const wanted=selected(),mode=current?.options?.find(item=>sizeKey(item)===sizes.value);sizes.disabled=rates.disabled=busy||!current?.available;maximum.disabled=busy||!mode?.maxFps;save.disabled=busy||!current?.available||!dirty||!Number.isFinite(wanted?.fps)||wanted.fps<=0||(mode?.maxFps&&wanted.fps>mode.maxFps);}
  function render(data,force=false){
    const changed=current?.cameraId!==data.cameraId;current=data;
    if(!data.available){badge.textContent='Unavailable';status.textContent=data.error||'Camera output controls unavailable.';buttons();return;}
    if(force||changed||!dirty){sizes.replaceChildren();for(const mode of data.options)option(sizes,sizeKey(mode),`${mode.width} × ${mode.height} · ${(mode.width*mode.height/1e6).toFixed(2)} MP`);sizes.value=sizeKey(data.desired);updateRates(data.desired.fps);dirty=false;}
    badge.textContent=dirty?'Unsaved':data.error?'Restored':data.applied?(data.saved?'Saved':'Current'):'Pending';
    status.textContent=(dirty?'Unsaved changes — click Save video output to apply. ':'')+statusText(data);panel.dataset.outputState=data.error?'error':data.applied?'ready':'pending';buttons();
  }
  async function request(method='GET',body){
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),8000);
    try{const response=await fetch('/cameras/output',{method,cache:'no-store',signal:controller.signal,...(body?{headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})});const data=await response.json();if(!response.ok)throw Error(data.error||'Camera settings unavailable');return data;}
    finally{clearTimeout(timer);}
  }
  function schedule(){clearTimeout(poll);if(doc.getElementById('settingsDialog')?.open&&!doc.hidden)poll=setTimeout(load,2500);}
  async function load(){const token=++version;try{const data=await request();if(token===version)render(data);}catch(error){if(token===version){status.textContent=`Could not refresh camera settings: ${error.message}. Your saved settings are unchanged.`;}}finally{schedule();}}
  sizes.addEventListener('change',()=>{const old=rates.value;updateRates(old);dirty=!same(selected(),current?.desired);buttons();});
  rates.addEventListener('input',()=>{dirty=!same(selected(),current?.desired);buttons();});
  maximum.addEventListener('click',()=>{const mode=current?.options?.find(item=>sizeKey(item)===sizes.value);if(mode?.maxFps){rates.value=String(mode.maxFps);dirty=!same(selected(),current?.desired);buttons();}});
  save.addEventListener('click',async()=>{
    if(busy||!current?.available||!dirty)return;
    const wanted=selected(),cameraId=current.cameraId;if(!wanted)return;
    busy=true;++version;clearTimeout(poll);buttons();status.textContent='Saving output; preview pauses briefly when the camera switches…';
    try{const data=await request('POST',{cameraId,...wanted});dirty=false;render(data,true);}
    catch(error){status.textContent=`Could not confirm the change: ${error.message}. Refreshing the camera's saved settings…`;}
    finally{busy=false;buttons();load();}
  });
  open.addEventListener('click',load);
  root.addEventListener('tcamera-catalog',()=>{if(doc.getElementById('settingsDialog')?.open&&!busy)load();});
  doc.getElementById('settingsDialog')?.addEventListener('close',()=>{clearTimeout(poll);++version;});
  doc.addEventListener('visibilitychange',()=>{if(doc.hidden){clearTimeout(poll);++version;}else if(doc.getElementById('settingsDialog')?.open)load();});
})(globalThis);
