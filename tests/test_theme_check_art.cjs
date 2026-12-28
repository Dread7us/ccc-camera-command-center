const web = require('node:path').resolve(__dirname, '../deploy/pi4/web') + '/';
const fs=require('fs'),assert=require('node:assert/strict'),vm=require('node:vm');
const src=fs.readFileSync(web+'ccc_themes.js','utf8');
const ctx={window:{},document:{documentElement:{}},matchMedia:()=>({}),location:{pathname:'/'}};
vm.runInNewContext(src.slice(0,src.indexOf('function paint(s'))+'globalThis.art={entries,scenes,sceneFor,forms};})();',ctx);
const {entries,scenes,sceneFor,forms}=ctx.art;
const seen=new Set();
for(const t of entries){
 assert(scenes[t.id],t.id);assert(forms[scenes[t.id].family]);
 for(const page of ['home','library','coral','workflows']){
  let id=sceneFor(t,page);if(id==='none'){assert.equal(t.id,'mono');continue}
  seen.add(id);
  const data=fs.readFileSync(web+'ccc_scene_'+id+'.css','utf8');
  assert(data.includes('--cc-img-'+id+':url("data:image/webp;base64,'));
 }
}
assert.equal(seen.size,28);assert.equal(new Set(entries.filter(t=>t.group==='Christmas').map(t=>sceneFor(t))).size,9);
console.log('PASS',entries.length,'themes and',seen.size,'scenes')
