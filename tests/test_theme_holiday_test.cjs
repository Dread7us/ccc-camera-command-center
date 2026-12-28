const web = require('node:path').resolve(__dirname, '../deploy/pi4/web') + '/';
const fs=require('fs'),assert=require('node:assert/strict'),vm=require('node:vm');
process.env.TZ='America/Los_Angeles';
const src=fs.readFileSync(web+'ccc_themes.js','utf8'),ctx={window:{},document:{documentElement:{}},matchMedia:()=>({}),location:{pathname:'/'}};
vm.runInNewContext(src.slice(0,src.indexOf('// Theme controls'))+'globalThis.api={load,dayNumber,calendar,events,holidayAt,cleanSchedule,themeFor,holidayChoices,today};})();',ctx);
const {load,dayNumber:d,calendar,holidayAt,cleanSchedule,themeFor,holidayChoices,today}=ctx.api;
const prefs=load(),schedule=cleanSchedule({enabled:true});
assert.equal(prefs.schedule.enabled,false);
assert.equal(holidayChoices.length,45);
assert.equal(schedule.ids.length,10);
assert.equal(cleanSchedule({enabled:true,ids:['bogus']}).enabled,false);
assert.equal(cleanSchedule({before:32}).before,7);
assert.equal(cleanSchedule({after:0}).after,0);
const at=(day,props)=>holidayAt({...schedule,...props},day)?.id;
const xmas={ids:['christmas']};
assert.equal(at(d(2026,12,17),xmas),undefined);
assert.equal(at(d(2026,12,18),xmas),'christmas');
assert.equal(at(d(2026,12,27),xmas),'christmas');
assert.equal(at(d(2026,12,28),xmas),undefined);
assert.equal(at(d(2026,12,28)),'newyear');
assert.equal(at(d(2027,1,3)),'newyear');
assert.equal(at(d(2027,1,4)),undefined);
assert.equal(at(d(2026,12,28),{after:7}),'newyear');
assert.equal(at(d(2026,12,25),{before:0,after:0}),'christmas');
assert.equal(at(d(2026,12,26),{before:0,after:0}),undefined);
assert.equal(at(d(2026,11,26)),'thanksgiving');
assert.equal(at(d(2027,3,28)),'easter');
assert.equal(today(new Date('2026-12-25T07:59:59Z')),d(2026,12,24));
assert.equal(today(new Date('2026-12-25T08:00:00Z')),d(2026,12,25));
assert.equal(today(new Date(2026,2,9))-today(new Date(2026,2,8)),1);
for(let y=2025;y<=2036;y++){
 const all=calendar(y);
 for(const t of holidayChoices){
  const event=all.find(e=>e.id===t.id);
  assert(event,t.id+' '+y);
  assert.equal(at(event.start,{ids:[t.id],before:0,after:0}),t.id);
  assert(themeFor(prefs,event)?.label);
  if(t.id==='ramadan')assert([29,30].includes(event.end-event.start+1));
 }
}
console.log('PASS 45 holidays in 2025–2036, boundaries, overlap, local midnight, DST and preferences');
