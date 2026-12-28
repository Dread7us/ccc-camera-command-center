/* Shared portal preference: explicit CCC theme, then this origin, then OS. */
(()=>{'use strict';
 const valid=value=>['auto','light','dark'].includes(value);
 const query=new URLSearchParams(location.search),requested=query.get('theme');
 let saved='auto';try{saved=localStorage.getItem('camera-overview-theme-v1')||'auto'}catch(_){}
 let preference=valid(requested)?requested:valid(saved)?saved:'auto';
 const media=matchMedia('(prefers-color-scheme: light)');
 function apply(value){
  preference=valid(value)?value:'auto';
  document.documentElement.dataset.themePreference=preference;
  document.documentElement.dataset.theme=preference==='auto'?(media.matches?'light':'dark'):preference;
  const meta=document.querySelector('meta[name="theme-color"]');
  if(meta)meta.content=document.documentElement.dataset.theme==='light'?'#eef5f7':'#07110f';
 }
 apply(preference);
 media.addEventListener('change',()=>{if(preference==='auto')apply('auto')});
 window.addEventListener('storage',event=>{
  if(!valid(requested)&&event.key==='camera-overview-theme-v1')apply(valid(event.newValue)?event.newValue:'auto');
 });
 document.addEventListener('DOMContentLoaded',()=>{
  apply(preference);
  if(parent!==window)return; // Embedded pages follow the theme in their CCC URL.
  const target=document.querySelector('.settings-body');if(!target)return;
  const label=document.createElement('label');label.className='portal-appearance';label.textContent='Camera page appearance';
  const picker=document.createElement('select');picker.setAttribute('aria-label','Camera page appearance');
  for(const [value,text] of [['auto','Automatic · follow this device'],['light','Light'],['dark','Dark']])picker.add(new Option(text,value));
  picker.value=preference;picker.addEventListener('change',()=>{
   apply(picker.value);try{localStorage.setItem('camera-overview-theme-v1',preference)}catch(_){}
  });label.append(picker);target.append(label);
 });
})();
