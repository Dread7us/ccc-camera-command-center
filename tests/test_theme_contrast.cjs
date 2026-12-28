const web = require('node:path').resolve(__dirname, '../deploy/pi4/web') + '/';
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const src=fs.readFileSync(web+'ccc_themes.js','utf8');
const ctx={window:{},document:{documentElement:{}},matchMedia:()=>({}),location:{pathname:'/'}};
vm.runInNewContext(src.slice(0,src.indexOf('function paint(s'))+'globalThis.colors={palette,entries,contrast};})();',ctx);
const {palette,entries,contrast}=ctx.colors;
const count=entries.length;
let min=21;
assert.equal(new Set(entries.map(t=>t.id)).size,count);
for(const t of [...entries,...['#000000','#ffffff','#808080','#00ff00','#ff0000','#0000ff','#ffff00'].map(c=>({primary:c,secondary:c}))]){
 for(const dark of [true,false]){
 const p=palette(t,dark);
 for(const k of ['ink','muted','accent','trim','danger','warn','violet','stroke'])for(const b of ['panel','soft','bg']){
   const r=contrast(p[k],p[b]);assert(r>=(k==='stroke'?3:4.5),t.id+k+b+r);
 }
 for(const [a,b] of [['accent','on'],['accent','tint'],['danger','rose'],['warn','gold'],['trim','secondary'],['violet','iris'],['ink','tint'],['muted','soft']]){
  let v=contrast(p[a],p[b]);assert(v>=4.5,t.id+a+b+v);min=Math.min(v,min);
 }
 }
}
console.log(count,'themes',entries.filter(x=>x.group==='Christmas').length,'Christmas. Minimum paired ratio',min);
