'use strict';
const root = document.documentElement;
const row = document.querySelector('footer');
const title = document.getElementById('current');
document.getElementById('choose').onclick = () => window.CCCAppearance.open();
for(const [id,label] of Object.entries({
  lagoon:'Coastal Glass', twilight:'Blue Hour', aurora:'Aurora', desert:'Desert Sun',
  halloween:'Halloween', frost:'Snowfall', santa:'Santa’s Delivery'
})){
  const button = document.createElement('button');
  button.type = 'button';
  button.dataset.id = id;
  button.textContent = label;
  button.onclick = () => window.CCCAppearance.tryPreset(id);
  row.append(button);
}
function showSelection(){
  title.textContent = root.dataset.previewLabel || 'Theme preview';
  for (const button of row.children){
    button.setAttribute('aria-pressed',String(button.dataset.id === root.dataset.palette));
  }
}
showSelection();
new MutationObserver(showSelection).observe(root,{attributeFilter:['data-palette','data-preview-label']});
