/* Shared, browser-local CCC appearance. No camera requests or media changes. */
(()=>{
'use strict';
if(window.CCCAppearance)return;
const root=document.documentElement, preview=root.hasAttribute?.('data-theme-preview');
const prefix=preview?'ccc-demo-':'camera-overview-',key=prefix+'studio-v1',modeKey=prefix+'theme-v1';
const entries=[],groups=['Everyday','Christmas','Holidays'];
function collection(group,lines){
 for(const row of lines.trim().split('\n')){
  const [id,label,primary,secondary,art,keywords='']=row.split('|');
  entries.push({id,label,primary:'#'+primary,secondary:'#'+secondary,art,keywords,group});
 }
}
collection('Everyday',`
lagoon|Coastal Glass|007970|2489c2|wave|classic teal ocean
alpine|Alpine Pine|14734e|7ca54b|pine|forest green
twilight|Blue Hour|3659c9|9163dc|moon|midnight indigo
orchid|Wild Orchid|8846bc|d35b94|flower|purple pink
desert|Desert Sun|ba511d|eda733|sun|copper orange
bloom|Rosewater|bd3d69|9858a8|flower|pink
slate|Graphite|465869|758293|peak|neutral gray grey
aurora|Aurora|087d8e|8747ed|star|northern lights
reef|Coral Reef|ca404a|058889|wave|turquoise red
gold|Brass & Ink|9a6d12|34517e|star|gold navy
blueprint|Blueprint|116ac4|0aa1ae|peak|blue
mono|High Contrast|000000|444444|moon|black white accessibility
`);
collection('Christmas',`
santa|Santa’s Delivery|a81034|007856|gift|christmas village reindeer sleigh santa claus
evergreen|Evergreen & Holly|00623c|cb243f|tree|traditional red green
cranberry|Cranberry Velvet|a51637|e4a537|gift|gold red
frost|Snowfall|146ead|65bada|snow|winter blue
gingerbread|Gingerbread|91421d|c97927|house|cookie copper
mint|Candy Cane|c52647|149579|cane|peppermint
north|North Pole|385498|258569|tree|santa night
plum|Sugar Plum|81368c|e477aa|snow|pink purple nutcracker
champagne|Golden Noel|977020|b53241|star|gold nativity
`);
collection('Holidays',`
newyear|New Year’s Eve & Day|6652bf|e4a928|fire|new years midnight
kings|Three Kings Day|71368d|cd952e|star|epiphany
mlk|Martin Luther King Jr. Day|264569|b68641|sun|mlk
lunar|Lunar New Year|b71d24|ecae24|fire|chinese lantern spring festival
groundhog|Groundhog Day|8a5a30|627d49|sun|february
valentine|Valentine’s Day|c21852|da6181|heart|love
presidents|Presidents’ Day|243f8b|b73548|star|washington birthday
mardi|Mardi Gras|7032ac|078453|mask|carnival
ramadan|Ramadan|14655f|d9ad53|moon|islam
fitr|Eid al-Fitr|067958|8667cf|moon|eid
holi|Holi|bc2177|ec8c0d|flower|color
patrick|St. Patrick’s Day|098044|d2a12f|clover|irish shamrock
nowruz|Nowruz|197a51|cc3e52|flower|persian new year
purim|Purim|7745a7|d87739|mask|jewish
passover|Passover|235ca7|bf923f|star|pesach
fools|April Fools’ Day|ae4c27|7654cc|mask|joke
friday|Good Friday|604c80|a88856|sun|lent
easter|Easter|8953b8|35a399|egg|spring
earth|Earth Day|177560|267dc4|wave|planet
cinco|Cinco de Mayo|12804b|db4437|flower|may
mothers|Mother’s Day|b93b72|ac69c5|flower|mom
memorial|Memorial Day|243e68|bb3545|star|remembrance
adha|Eid al-Adha|276149|bd8d28|moon|eid
pride|Pride|983a98|0d8884|rainbow|june rainbow
flag|Flag Day|204e9f|d32b45|star|usa
fathers|Father’s Day|28648e|bc753a|peak|dad
juneteenth|Juneteenth|ad223e|244dad|star|freedom
canada|Canada Day|bf1e33|aa5928|leaf|maple
fourth|Independence Day|1e42a2|d32b48|fire|usa fourth 4th of july
labor|Labor Day|275983|b85928|peak|labour
autumn|Mid-Autumn Festival|af481c|e4aa3c|moon|moon festival
rosh|Rosh Hashanah|a44a1a|bd932e|sun|jewish new year
yom|Yom Kippur|3d5892|7a91bd|star|jewish
indigenous|Indigenous Peoples’ Day|97522d|007571|sun|october
columbus|Columbus Day|23638b|955033|wave|october
halloween|Halloween|c4510d|693dad|pumpkin|spooky october
dead|Día de los Muertos|993797|e98d26|flower|day of the dead
diwali|Diwali|96358a|e6901c|flame|deepavali lights
veterans|Veterans Day|304c77|b0323d|star|armistice
thanksgiving|Thanksgiving|a84d13|a48628|leaf|harvest
hanukkah|Hanukkah|244fab|7ba6cc|candle|chanukah jewish
solstice|Winter Solstice|245482|5982a1|snow|yule
box|Boxing Day|a4283a|00814b|gift|december
kwanzaa|Kwanzaa|187441|bf2338|candle|december
`);
const paths={
 wave:'M2 9q5-5 10 0t10 0M2 14q5-5 10 0t10 0M2 19q5-5 10 0t10 0',
 peak:'m1 20 8-15 5 9 3-5 6 11zM6 11l3 2 2-2',
 pine:'M12 2 5 12h3l-5 7h18l-5-7h3zM12 19v4',
 tree:'m12 3-6 7h3l-5 5h3l-5 5h20l-5-5h3l-5-5h3zM12 20v3m-2-9 5-2',
 moon:'M20 16A9 9 0 0 1 8 3a9.5 9.5 0 1 0 12 13ZM17 3v7m-3-3.5h6',
 star:'m12 2 3 6 7 1-5 5 1 7-6-3-6 3 1-7-5-5 7-1z',
 sun:'M18 12a6 6 0 1 1-12 0 6 6 0 1 1 12 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1',
 flower:'M12 8C4-5 0 9 8 12c-14 7 2 14 4 4 8 14 14-1 4-4 14-7-2-14-4-4ZM14 12a2 2 0 1 0-4 0 2 2 0 1 0 4 0',
 heart:'M12 21 3 12C-2 5 7 0 12 7c5-7 14-2 9 5z',
 snow:'M12 1v22M3 7l18 10M3 17 21 7M9 4l3 3 3-3M9 20l3-3 3 3M3 11l4-1-1-5m12 14-1-5 4-1M3 13l4 1-1 5M18 5l-1 5 4 1',
 gift:'M2 8h20v5H2zM4 13v8h16v-8M12 8v13M12 8C1 8 5-4 12 8c11 0 7-12 0 0',
 house:'M2 11 12 2l10 9M5 9v12h14V9M10 21v-7h4v7M6 9q3 4 6 0 3 4 6 0',
 cane:'M6 20 14 6c1-2 4-1 3 2l-1 2 3 2 1-2C24 3 15-2 11 5L3 19l3 1ZM6 14l4 1M9 9l3 1',
 fire:'M12 7V2m0 14v6M7 12H1m16 0h6M8 8 4 4m12 12 4 4M8 16l-4 4M16 8l4-4M11 12h2',
 clover:'M12 12C-3 12 4-1 9 4c2-6 11-1 3 8 11-10 14 3 9 4 1 7-10 7-9-4-2 14-18 3 0 0Zm0 0 2 10',
 pumpkin:'M12 6C-1 1-3 24 12 21 27 24 25 1 12 6ZM12 6q-1-4 3-4M7 11l2 1m8-1-2 1m-7 4q4 3 8 0',
 mask:'M2 6q5-2 10 2 5-4 10-2c0 15-7 14-10 9C9 20 2 21 2 6Zm4 5 2 1m10-1-2 1',
 egg:'M20 14a8 8 0 1 1-16 0C4 8 9 2 12 2s8 6 8 12ZM5 11l4 2 3-2 3 2 4-2M5 17h14',
 leaf:'M4 18Q0 5 21 3q0 21-17 15Zm-2 4L15 9',
 flame:'M12 2c1 6-9 8-6 15 3 7 15 5 12-6l-3 3q2-8-3-12Z',
 candle:'M10 7q-1-2 2-5 4 5 0 6zM8 11h8v10H8zM4 21h16M4 11v6h4m12-6v6h-4',
 rainbow:'M1 17a11 11 0 0 1 22 0M5 17a7 7 0 0 1 14 0M9 17a3 3 0 0 1 6 0',
 settings:'M4 6h4m4 0h8M4 12h9m4 0h3M4 18h2m4 0h10M12 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0m5 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0m-7 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
 camera:'M2 7h5l2-3h6l2 3h5v13H2zM16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0',
 library:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
 close:'m6 6 12 12M18 6 6 18',check:'m4 12 5 5L20 6'
};
function icon(name){
 const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
 svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');
 svg.innerHTML='<path d="'+(paths[name]||paths.star)+'" stroke="currentColor" stroke-width="1.85" fill="none" stroke-linecap="round" stroke-linejoin="round"/>';
 return svg;
}
const system=matchMedia('(prefers-color-scheme:dark)');
const get=k=>{try{return localStorage.getItem(k)}catch{return null}};
// Use civil days for comparisons so a short or long daylight-saving day counts once.
const dayMs=86400000;
const dayNumber=(y,m,d)=>Date.UTC(y,m-1,d)/dayMs;
const today=(now=new Date())=>dayNumber(now.getFullYear(),now.getMonth()+1,now.getDate());
const yearOf=n=>new Date(n*dayMs).getUTCFullYear();
const holidayChoices=[{id:'christmas',label:'Christmas'},...entries.filter(t=>t.group==='Holidays')];
const christmasThemes=entries.filter(t=>t.group==='Christmas');
const starters=['newyear','valentine','patrick','easter','mothers','fathers','fourth','halloween','thanksgiving','christmas'];
function cleanSchedule(input){
 const s=input||{};
 const days=(v,fallback)=>Number.isInteger(v)&&v>=0&&v<=30?v:fallback;
 const ids=Array.isArray(s.ids)?s.ids:starters;
 const selected=holidayChoices.filter(t=>ids.includes(t.id)).map(t=>t.id);
 return {enabled:s.enabled===true&&selected.length>0,before:days(s.before,7),after:days(s.after,2),ids:selected,
  christmas:christmasThemes.some(t=>t.id===s.christmas)?s.christmas:'evergreen'};
}
function easterSunday(y){
 // Gregorian computus.
 const a=y%19,b=Math.floor(y/100),c=y%100;
 const h=(19*a+b-Math.floor(b/4)-Math.floor((b-Math.floor((b+8)/25)+1)/3)+15)%30;
 const l=(32+2*(b%4)+2*Math.floor(c/4)-h-c%4)%7;
 const n=h+l-7*Math.floor((a+11*h+22*l)/451)+114;
 return dayNumber(y,Math.floor(n/31),n%31+1);
}
const calendars=new Map();
function calendar(y){
 if(calendars.has(y))return calendars.get(y);
 const list=[],first=dayNumber(y,1,1),end=dayNumber(y+1,1,1);
 const add=(id,start,length=1)=>list.push({id,start,end:start+length-1});
 const nth=(month,weekday,n)=>{
  const d=dayNumber(y,month,1);
  return d+(weekday-new Date(d*dayMs).getUTCDay()+7)%7+7*(n-1);
 };
 const fixed={kings:106,groundhog:202,valentine:214,patrick:317,fools:401,earth:422,cinco:505,
  pride:601,flag:614,juneteenth:619,canada:701,fourth:704,halloween:1031,veterans:1111,solstice:1221,christmas:1225,box:1226};
 for(const [id,md] of Object.entries(fixed))add(id,dayNumber(y,Math.floor(md/100),md%100));
 add('newyear',end-1,2);add('kwanzaa',end-6,7);add('dead',dayNumber(y,11,1),2);
 add('mlk',nth(1,1,3));add('presidents',nth(2,1,3));add('mothers',nth(5,0,2));
 add('memorial',nth(6,1,1)-7);add('fathers',nth(6,0,3));add('labor',nth(9,1,1));
 add('indigenous',nth(10,1,2));add('columbus',nth(10,1,2));
 const easter=easterSunday(y);
 add('mardi',easter-47);add('friday',easter-2);add('easter',easter);add('thanksgiving',nth(11,4,4));
 // Festival dates in India, 2025–2036. See README for references.
 for(const [id,dates] of Object.entries({holi:[314,304,322,311,301,320,309,327,316,305,324,312],
   diwali:[1020,1108,1029,1017,1105,1026,1114,1102,1022,1110,1030,1018]})){
  const md=dates[y-2025];if(md)add(id,dayNumber(y,Math.floor(md/100),md%100));
 }
 // Sample each month once rather than formatting every day of the year.
 const rules={chinese:{1:['lunar',1],8:['autumn',15]},persian:{1:['nowruz',1]},
  'islamic-umalqura':{9:['ramadan',1],10:['fitr',1],12:['adha',10]},
  hebrew:{Adar:['purim',14],'Adar II':['purim',14],Nisan:['passover',15,8],Tishri:['rosh',1,2],Kislev:['hanukkah',25,8]}};
 for(const [name,months] of Object.entries(rules)){
  try{
   const fmt=new Intl.DateTimeFormat('en-US',{calendar:name,timeZone:'UTC',month:'numeric',day:'numeric'});
   if(fmt.resolvedOptions().calendar!==name)continue;
   const seen=new Set();
   for(let probe=first-28;probe<=end+28;probe+=27){
    const fields=Object.fromEntries(fmt.formatToParts(probe*dayMs).map(p=>[p.type,p.value]));
    const start=probe-Number(fields.day)+1;
    if(seen.has(start))continue;
    seen.add(start);
    const rule=months[fields.month];
    if(!rule)continue;
    const [id,offset,length]=rule;
    function insert(key,date,len){if(date>=first&&date<end)add(key,date,len)}
    const duration=id==='ramadan'?(fmt.formatToParts((start+29)*dayMs).some(p=>p.type==='day'&&p.value==='30')?30:29):length;
    insert(id,start+offset-1,duration);
    if(id==='rosh')insert('yom',start+9);
   }
  }catch{/* A missing optional calendar must not disable other holidays. */}
 }
 calendars.set(y,list);return list;
}
function events(day){
 const y=yearOf(day);
 return [...calendar(y-1),...calendar(y),...calendar(y+1)].sort((a,b)=>a.start-b.start);
}
function holidayAt(s,day,dates){
 if(!s.enabled)return null;
 let best=null,score=Infinity;
 for(const e of dates||events(day)){
  if(day<e.start-s.before||day>e.end+s.after||!s.ids.includes(e.id))continue;
  // Favor the nearest actual holiday, then an upcoming one on an equal gap.
  const distance=Math.max(0,e.start-day,day-e.end);
  const rank=distance*2+Number(day>e.end);
  if(rank<score||(rank===score&&e.start>best.start)){best=e;score=rank}
 }
 return best;
}
function themeFor(s,event){
 return event?entries.find(t=>t.id===(event.id==='christmas'?s.schedule.christmas:event.id)):find(s);
}
function load(){
 let value={};try{value=JSON.parse(get(key))||{}}catch{}
 const mode=get(modeKey);
 return {id:entries.some(t=>t.id===value.id)||value.id==='custom'?value.id:entries[0].id,
 mode:['dark','light'].includes(mode)?mode:'auto',schedule:cleanSchedule(value.schedule),scenery:['rotate','compact'].includes(value.scenery)?value.scenery:'page',
 custom:{id:'custom',label:String(value.custom?.label||'My holiday').slice(0,36),
 primary:/^#[0-9a-f]{6}$/i.test(value.custom?.primary)?value.custom.primary:'#087969',
 secondary:/^#[0-9a-f]{6}$/i.test(value.custom?.secondary)?value.custom.secondary:'#a0428f',
 art:Object.hasOwn(paths,value.custom?.art)?value.custom.art:'star'}};
}
const find=s=>entries.find(t=>t.id===s.id)||s.custom;
const rgb=h=>h.match(/[\da-f]{2}/gi).map(n=>parseInt(n,16));
function mix(a,b,f){const j=rgb(b);return '#'+rgb(a).map((n,i)=>Math.round(n+(j[i]-n)*f).toString(16).padStart(2,'0')).join('')}
function lum(h){return rgb(h).reduce((l,n,i)=>{let v=n/255;return l+[.2126,.7152,.0722][i]*(v<=.04045?v/12.92:((v+.055)/1.055)**2.4)},0)}
function contrast(a,b){const x=lum(a)+.05,y=lum(b)+.05;return Math.max(x/y,y/x)}
function palette(t,dark){
 const white='#ffffff',black='#000000',end=dark?white:black,base=dark?'#10151f':'#ffffff';
 const mono=t.id==='mono', main=t.primary,side=t.secondary;
 const panel=mono?(dark?black:white):dark?mix(base,main,.105):white;
 const bg=mono?panel:dark?mix('#070b13',main,.055):mix('#f6f8fc',main,.055);
 const soft=mono?panel:mix(panel,main,dark?.062:.048);
 function legible(c,ratio=5.3){
  for(let i=0;i<=40;i++){const v=mix(c,end,i/40);if([bg,panel,soft].every(b=>contrast(v,b)>=ratio))return v}
  return end;
 }
 const accent=mono?end:legible(main,dark?7.8:5.3),trim=mono?end:legible(side,dark?7:5.3),ink=legible(dark?'#ecf1fa':'#172338',10);
 const danger=legible('#c52c49',dark?7.2:5.5),warn=legible('#ab6100',dark?7.2:5.5),violet=legible('#8053cd',dark?7.2:5.5);
 function wash(c){
   for(const f of [.13,.09,.06,.025,0]){const v=mix(panel,c,f);if(contrast(c,v)>=4.65)return v}
   return panel;
 }
 const muted=legible(dark?'#abb8cd':'#526178',5.6);
 return {panel,bg,soft,ink:mono?end:ink,muted:mono?end:muted,accent,trim,danger,warn,violet,
 on:dark?black:white,tint:wash(accent),rose:wash(danger),gold:wash(warn),iris:wash(violet),secondary:wash(trim),
 edge:mono?end:mix(panel,muted,dark?.35:.22),stroke:legible(mix(panel,muted,.42),3.15)};
}
// Scenes are local. The common sheet contains only small gallery previews.
const scenes={};
for(const line of `
coast breeze lagoon🌊 earth🌍 columbus⛵
lake lodge alpine🌲 fathers🏔️ canada🍁 labor⚒️
city signal twilight🌃 slate🌒 blueprint📐
garden petals orchid🌸 bloom🌷 mothers💐 nowruz🌱
canyon mesa desert🌵 gold☀️ indigenous🌄 cinco🌺
polar signal aurora🌌
ocean breeze reef🐠
snow crystal frost❄️ solstice☃️ groundhog🐾
spooky gothic halloween🎃 dead💀
harvest lodge thanksgiving🍂
fireworks signal newyear🎆 fourth🇺🇸
hearts petals valentine💗
spring petals easter🐰
emerald lodge patrick☘️
lights royal diwali🪔
lanterns royal lunar🧧
flight story santa🎅
bears crystal north🛷
holly story evergreen🎄
biscuit mesa gingerbread🍪
gifts royal cranberry🎁
candy ribbon mint🍬
fairy petals plum🩰
noel royal champagne🌟
polar royal kings👑 hanukkah🕎 yom🕯️
lake classic mlk🕊️ presidents🏛️ memorial🕊️ veterans🎖️ flag🇺🇸
garden royal mardi🎭 holi🎨 purim🎭
crescent royal ramadan🌙 fitr🌙 adha🌙
canyon classic passover🍷 friday✝️ juneteenth☀️
garden breeze fools🃏 pride🌈
polar crystal autumn🌕
harvest classic rosh🍎 kwanzaa🕯️
village ribbon box🎁
none signal mono◐
`.trim().split('\n')){
 const [scene,family,...pairs]=line.split(' ');
 for(const pair of pairs){const [,id,emoji]=pair.match(/^([a-z]+)(.+)$/u);scenes[id]={scene,family,emoji}}
}
const forms={
 breeze:['24px','99px','"Trebuchet MS",Verdana,sans-serif'],
 lodge:['6px 24px','6px 13px','Cambria,Georgia,serif'],
 signal:['6px','5px','Consolas,"Courier New",monospace'],
 petals:['30px 8px','24px 6px','Georgia,serif'],
 mesa:['18px 18px 4px 4px','7px','"Franklin Gothic Medium",Arial,sans-serif'],
 crystal:['18px 4px','13px 4px','"Century Gothic","Trebuchet MS",sans-serif'],
 gothic:['30px 30px 8px 8px','15px 15px 4px 4px','Georgia,serif'],
 royal:['5px 28px','16px 3px','Palatino,"Book Antiqua",Georgia,serif'],
 story:['22px 22px 9px 9px','99px','Georgia,"Times New Roman",serif'],
 ribbon:['22px 7px','8px 18px','"Trebuchet MS",sans-serif'],
 classic:['10px','7px','Cambria,Georgia,serif']
};
const santaStops=['flight','chimney','workshop','village'];
function styleFor(t){
 if(scenes[t.id])return scenes[t.id];
 const id=({wave:'lagoon',pine:'alpine',peak:'alpine',star:'aurora',moon:'twilight',sun:'desert',flower:'orchid',heart:'valentine',snow:'frost',gift:'cranberry',tree:'evergreen',house:'gingerbread',cane:'mint',fire:'newyear',clover:'patrick',pumpkin:'halloween',mask:'mardi',egg:'easter',leaf:'thanksgiving',flame:'diwali',candle:'hanukkah',rainbow:'pride'})[t.art];
 return scenes[id]||scenes.aurora;
}
function sceneFor(t,page=scope){
 const {scene}=styleFor(t);
 if(!santaStops.includes(scene))return scene;
 return santaStops[(santaStops.indexOf(scene)+['home','library','coral','workflows'].indexOf(page)+4)%4];
}
const sheets=new Map();
function sheet(id){
 if(sheets.has(id))return;
 const base=preview?'./deploy/pi4/web/':'/';
 const link=el('link');link.rel='stylesheet';link.href=base+'ccc_scene_'+id+'.css?v=1';
 link.onerror=()=>{sheets.delete(id);link.remove()};
 document.head.append(link);sheets.set(id,link);
}
let sceneTimer;
function decorate(s,t,dark){
 const {family,emoji}=styleFor(t),[shape,radius,font]=forms[family],scene=sceneFor(t);
 const set=(key,v)=>root.style.setProperty('--cc-'+key,v);
 root.dataset.family=family;
 root.dataset.scenery=s.scenery==='compact'||scene==='none'?'compact':'illustrated';
 set('curve',shape);set('radius',radius);set('display',font);set('emblem',JSON.stringify(emoji));
 set('radius-small',radius==='99px'?'16px':radius);
 set('base',t.primary);set('second',t.secondary);
 set('deep',mix(t.primary,'#040a1c',.65));set('dusk',mix(t.secondary,'#0b1222',.66));
 set('paper',mix(dark?'#0b111d':'#fefdfb',t.primary,dark?.23:.16));
 set('paper2',mix(dark?'#0b111d':'#fefdfb',t.secondary,dark?.21:.14));
 const path=Object.hasOwn(paths,t.art)?paths[t.art]:paths.star;
 const stamp='<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96" viewBox="0 0 96 96"><g fill="none" stroke="'+(dark?'white':t.primary)+'" opacity="'+(dark?'.09':'.13')+'" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path transform="translate(8 10) rotate(-12 12 12)" d="'+path+'"/><path transform="translate(58 56) scale(.8)" d="'+path+'"/><path d="M74 14v10m-5-5h10M21 64v7m-3.5-3.5h7"/></g></svg>';
 set('pattern',scene==='none'?'none':'url("data:image/svg+xml,'+encodeURIComponent(stamp)+'")');
 clearInterval(sceneTimer);
 if(root.dataset.scenery==='compact'){set('scene','none');delete root.dataset.artwork;return}
 let index=santaStops.indexOf(scene);
 function show(id){
  sheet(id);set('scene','var(--cc-img-'+id+',var(--cc-mini-'+id+',none))');
  root.dataset.artwork=id;set('position',(({holly:30,gifts:85,biscuit:33,candy:66,bears:84,fairy:33,noel:60,crescent:24,flight:68,chimney:66,workshop:52,village:57,coast:77,spooky:70,lanterns:76})[id]||65)+'%');
 }
 show(scene);
 if(s.scenery==='rotate'&&index>=0&&!draft)sceneTimer=setInterval(()=>{
  if(!document.hidden&&!home?.classList.contains('overview-wall'))show(santaStops[++index%4]);
 },180000);
}
function prepareArt(){
 const head=document.querySelector(({home:'.overview-title',library:'main>header>div:first-child',workflows:'.workflows-header>div:first-child',coral:'.topbar .brand'})[scope]);
 if(head)head.classList.add('cc-landscape');
}

// Theme controls
const el=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text)n.textContent=text;return n};
const btn=(text,run,cls='')=>{const b=el('button',cls,text);b.type='button';b.onclick=run;return b};
let saved=load(),draft=null,modal,home,quickPreset;
const scope=location.pathname==='/'?'home':location.pathname==='/recordings'?'library':location.pathname==='/coral-queue'?'coral':'workflows';
let colorFrame,midnightTimer,refreshDraft;
function scheduleClock(){
 clearTimeout(midnightTimer);
 if(!saved.schedule.enabled&&!draft?.schedule.enabled)return;
 const now=new Date(),next=new Date(now.getFullYear(),now.getMonth(),now.getDate()+1);
 midnightTimer=setTimeout(refreshClock,Math.max(1000,next-now+100));
}
function refreshClock(){
 if(draft)refreshDraft?.();else paint(saved);
 scheduleClock();
}
function paint(s,t=themeFor(s,holidayAt(s.schedule,today()))){
 // Apply foregrounds and surfaces in the same frame, including during rapid previews.
 root.setAttribute('data-cc-paint','');
 cancelAnimationFrame(colorFrame);
 colorFrame=requestAnimationFrame(()=>{colorFrame=requestAnimationFrame(()=>root.removeAttribute('data-cc-paint'))});
 const dark=s.mode==='dark'||(s.mode==='auto'&&system.matches),p=palette(t,dark);
 for(const [k,v]of Object.entries(p))root.style.setProperty('--cc-'+k,v);
 decorate(s,t,dark);root.dataset.cc=scope;root.dataset.scheme=dark?'night':'day';root.dataset.theme=s.mode;root.dataset.palette=t.id;
 let meta=document.querySelector('meta[name="theme-color"]');
 if(!meta){meta=el('meta');meta.name='theme-color';document.head.append(meta)}
 meta.content=p.bg;
 paintControls(s,t);
}
function paintControls(s,t){
 if(root.hasAttribute('data-theme-preview'))root.dataset.previewLabel=t.label;
 if(home)home.dataset.theme=s.mode;
 for(const selector of ['#theme','#appearance','.camera-appearance-setting select']){
  const n=document.querySelector(selector);if(n)n.value=s.mode;
 }
 for(const n of document.querySelectorAll('.cc-mark'))n.replaceChildren(icon(t.art));
 for(const n of document.querySelectorAll('.cc-motif'))n.replaceChildren(...[0,1,2].map(i=>icon(i===1?t.art:'star')));
 for(const b of document.querySelectorAll('.cc-launch'))b.title='Themes · '+t.label;
}
function sync(){
 saved=load();if(!draft)paint(saved);
 scheduleClock();
 window.dispatchEvent(new CustomEvent('ccc-appearance',{detail:saved.mode}));
}
function paintSample(n,t){
 const info=styleFor(t),id=sceneFor(t);
 n.style.setProperty('--cc-thumb','var(--cc-mini-'+id+',none)');
 n.style.setProperty('--cc-emblem',JSON.stringify(info.emoji));
 n.dataset.scene=id;
 n.style.borderRadius=forms[info.family][1];
 const a=t.primary,b=t.secondary;
 n.style.setProperty('--a',mix(a,'#071020',.32));n.style.setProperty('--b',mix(b,'#080e1a',.32));
 n.style.setProperty('--sky',mix(a,b,.52));
 n.replaceChildren(icon(t.art));
}
function openSettings(){
 if(modal?.open)return;
 draft={...saved,custom:{...saved.custom},schedule:cleanSchedule(saved.schedule)};
 const fromQuick=preview&&quickPreset&&root.dataset.palette===quickPreset.id;
 if(fromQuick){draft.id=quickPreset.id;draft.scenery='page'}
 quickPreset=null;
 sheet('gallery');
 const previous=document.activeElement;
 modal=el('dialog','cc-settings');
 modal.setAttribute('aria-labelledby','cc-heading');
 modal.innerHTML=`<div class="cc-pane">
 <div class="cc-head"><div><div class="cc-kicker">Settings</div><h2 id="cc-heading">Themes</h2></div><button type="button" class="cc-exit" aria-label="Close without saving"></button></div>
 <div class="cc-scroll">
 <div class="cc-preview"><div class="cc-art"></div><div><small>Live preview</small><strong></strong><div class="cc-swatches"></div></div></div>
 <div class="cc-mode"><strong>Appearance</strong><div role="group" aria-label="Appearance"></div></div>
 <label class="cc-scenes">Background artwork<select id="cc-scenes"><option value="page">Illustrated</option><option value="rotate">Illustrated · rotate Santa every 3 min</option><option value="compact">Compact · hide scenery</option></select></label>
 <section class="cc-holidays">
  <div class="cc-auto-head">
   <label for="cc-auto"><strong>Automatic holiday themes</strong><span class="cc-now"></span></label>
   <input id="cc-auto" type="checkbox" role="switch" aria-label="Automatic holiday themes" aria-controls="cc-plan">
  </div>
  <div id="cc-plan" hidden>
   <div class="cc-window">
    <label>Days before<input id="cc-before" type="number" min="0" max="30" step="1" required></label>
    <label>Days after<input id="cc-after" type="number" min="0" max="30" step="1" required></label>
    <label>Christmas theme<select id="cc-xmas"></select></label>
   </div>
   <div class="cc-when" role="status"></div>
   <details class="cc-pick"><summary>Choose holidays <span></span></summary>
    <p>Dates use your local calendar and U.S. holidays. Some traditions vary by region. For overlaps, the nearest holiday wins. Ties favor the upcoming holiday.</p>
    <div class="cc-shortcuts"></div>
    <div class="cc-holiday-list"></div>
   </details>
  </div>
 </section>
 <strong class="cc-base" hidden></strong>
 <div class="cc-browse"><div class="cc-categories" role="group" aria-label="Theme collections"></div><input type="search" class="cc-search" placeholder="Find a theme or holiday" aria-label="Find a theme or holiday"></div>
 <div class="cc-grid" role="group" aria-label="Themes"></div>
 <div class="cc-custom" hidden><label>Holiday or theme name<input type="text" maxlength="36"></label>
 <div class="cc-pair"><label>Primary color<input type="color"></label><label>Accent color<input type="color"></label></div>
 <label>Emblem<select></select></label><p>CCC adjusts text and icon colors for contrast.</p></div>
 </div>
 <div class="cc-bottom"><span class="cc-msg" role="status">Saved in this browser</span><button class="cc-cancel" type="button">Cancel</button><button class="cc-apply" type="button">Apply theme</button></div>
 </div>`;
 const $=q=>modal.querySelector(q);
 let collection=draft.id==='custom'?'Custom':find(draft).group;
 const list=$('.cc-grid'),search=$('.cc-search'),custom=$('.cc-custom');
 const plan=draft.schedule,enable=$('#cc-auto'),before=$('#cc-before'),after=$('#cc-after'),xmas=$('#cc-xmas');
 const pretty=new Intl.DateTimeFormat(undefined,{timeZone:'UTC',month:'short',day:'numeric'});
 const date=n=>pretty.format(n*dayMs);
 const choices=$('.cc-holiday-list');
 const holidayLabel=e=>holidayChoices.find(t=>t.id===e.id).label;
 let regularPreview=Boolean(fromQuick);
 $('#cc-scenes').value=draft.scenery;
 $('#cc-scenes').onchange=()=>{draft.scenery=$('#cc-scenes').value;update()};
 function drawChoices(){
  if(!$('.cc-pick').open)return;
  const day=today(),dates=events(day);
  choices.replaceChildren();
  const options=holidayChoices.map(t=>({t,e:dates.find(d=>d.id===t.id&&d.end+plan.after>=day)}));
  options.sort((a,b)=>(a.e?.start??Infinity)-(b.e?.start??Infinity));
  for(const {t,e}of options){
   const row=el('label'),box=el('input');
   box.type='checkbox';box.value=t.id;box.checked=plan.ids.includes(t.id);
   const when=!e?'Unavailable':date(e.start)+(e.end>e.start?' – '+date(e.end):'');
   row.append(box,el('span','',t.label),el('small','',when));choices.append(row);
  }
 }
 function scheduleChange(){
  regularPreview=false;
  plan.enabled=enable.checked;
  if(before.validity.valid)plan.before=before.valueAsNumber;
  if(after.validity.valid)plan.after=after.valueAsNumber;
  plan.christmas=xmas.value;
  update();scheduleClock();
 }
 enable.checked=plan.enabled;before.value=plan.before;after.value=plan.after;
 for(const t of christmasThemes)xmas.add(new Option(t.label,t.id));
 xmas.value=plan.christmas;
 enable.onchange=before.oninput=after.oninput=xmas.onchange=scheduleChange;
 $('.cc-pick').ontoggle=drawChoices;
 choices.onchange=()=>{
  plan.ids=Array.from(choices.querySelectorAll('input:checked'),input=>input.value);
  scheduleChange();
 };
 for(const [name,ids] of [['Suggested',starters],['Select all',holidayChoices.map(t=>t.id)],['Clear all',[]]]){
  $('.cc-shortcuts').append(btn(name,()=>{plan.ids=[...ids];drawChoices();scheduleChange()}));
 }
 function scheduleSummary(){
  $('#cc-plan').hidden=!plan.enabled;
  $('.cc-base').hidden=!plan.enabled;
  $('.cc-base').textContent='Regular theme · '+find(draft).label;
  $('.cc-pick summary span').textContent=plan.ids.length+' selected';
  xmas.disabled=!plan.ids.includes('christmas');
  const valid=!plan.enabled||(before.validity.valid&&after.validity.valid&&plan.ids.length>0);
  $('.cc-apply').disabled=!valid;
  $('.cc-now').textContent=plan.enabled?'Switches at local midnight · 0–30 days on either side':'Use a seasonal theme, then return to your regular look.';
  if(!plan.enabled)return null;
  const info=$('.cc-when');
  if(!valid){
   info.textContent=plan.ids.length?'Enter whole numbers from 0 to 30.':'Select at least one holiday or turn off automatic themes.';
   return null;
  }
  const day=today(),dates=events(day),active=holidayAt(plan,day,dates);
  let next=day+1;
  while(next-day<=400&&holidayAt(plan,next,dates)===active)next++;
  const upcoming=holidayAt(plan,next,dates);
  const describe=e=>holidayLabel(e)+(e.id==='christmas'?' · '+themeFor(draft,e).label:'');
  const start='Today · '+(active?describe(active):find(draft).label);
  let change='';
  if(next-day<=400)change=date(next)+' · '+(upcoming?describe(upcoming):'Back to '+find(draft).label);
  info.replaceChildren(el('strong','',start),el('span','',change||'No upcoming dates available.'));
  return active;
 }
 function update(){
   const active=scheduleSummary(),t=regularPreview?find(draft):themeFor(draft,active);
   $('.cc-preview small').textContent=active?(regularPreview?'Regular theme preview':'Holiday preview'):'Live preview';
   paint(draft,t);
   paintSample($('.cc-art'),t);$('.cc-preview strong').textContent=t.label;
   $('.cc-swatches').replaceChildren(...['accent','trim','tint','panel','ink'].map(k=>{const i=el('i');i.style.background='var(--cc-'+k+')';return i}));
   for(const b of modal.querySelectorAll('.cc-grid button'))b.setAttribute('aria-pressed',String(b.dataset.id===draft.id));
   for(const b of modal.querySelectorAll('.cc-mode button'))b.setAttribute('aria-pressed',String(b.value===draft.mode));
   for(const b of modal.querySelectorAll('.cc-categories button'))b.setAttribute('aria-pressed',String(!search.value&&b.value===collection));
 }
 function draw(){
  const q=search.value.trim().toLowerCase().replace(/[’']/g,'');
  list.replaceChildren();custom.hidden=collection!=='Custom'||!!q;list.hidden=!custom.hidden;
  if(custom.hidden){
   const matches=entries.filter(t=>q?[t.label,t.keywords,t.group,t.id].join(' ').toLowerCase().replace(/[’']/g,'').includes(q):t.group===collection);
   for(const t of matches){
    const b=btn(t.label,()=>{draft.id=t.id;regularPreview=true;update()},'cc-option');b.dataset.id=t.id;
    const art=el('span','cc-art');paintSample(art,t);
    const tick=el('span','cc-tick');tick.append(icon('check'));b.prepend(art);b.append(tick);list.append(b);
   }
   if(!matches.length)list.append(el('p','cc-none','No matching themes. Choose Custom to make your own.'));
  }
  update();
 }
 for(const [id,name] of [['auto','System'],['light','Light'],['dark','Dark']]){
  const b=btn(name,()=>{draft.mode=id;update()});b.value=id;$('.cc-mode>div').append(b);
 }
 for(const name of [...groups,'Custom']){
  const b=btn(name,()=>{collection=name;search.value='';if(name==='Custom'){draft.id='custom';regularPreview=true}draw()});
  b.value=name;$('.cc-categories').append(b);
 }
 const inputs=custom.querySelectorAll('input,select');
 for(const art of Object.keys(paths).slice(0,-4))inputs[3].add(new Option(art[0].toUpperCase()+art.slice(1),art));
 ['label','primary','secondary','art'].forEach((k,i)=>{
  inputs[i].value=draft.custom[k];
  inputs[i].oninput=()=>{draft.custom[k]=inputs[i].value.trim()||'My holiday';draft.id='custom';regularPreview=true;update()};
 });
 search.oninput=draw;
 $('.cc-exit').append(icon('close'));
 $('.cc-exit').onclick=$('.cc-cancel').onclick=()=>modal.close();
 $('.cc-apply').onclick=()=>{
  try{
   localStorage.setItem(key,JSON.stringify(draft));localStorage.setItem(modeKey,draft.mode);
   saved=draft;window.dispatchEvent(new CustomEvent('ccc-appearance',{detail:saved.mode}));modal.close();
  }catch{$('.cc-msg').textContent='Browser storage is unavailable. Enable it to save.'}
 };
 let shownDay=today();
 refreshDraft=()=>{update();if(today()!==shownDay){shownDay=today();drawChoices()}};
 modal.addEventListener('close',()=>{draft=null;refreshDraft=null;paint(saved);scheduleClock();modal.remove();previous?.focus({preventScroll:true})},{once:true});
 modal.addEventListener('keydown',e=>e.stopPropagation());
 document.body.append(modal);draw();modal.showModal();
}
function launcher(text){
 const b=btn(text,openSettings,'cc-launch');b.prepend(icon('settings'));b.setAttribute('aria-haspopup','dialog');return b;
}
let headerReady=false;
function prepareHeader(){
 if(headerReady)return;
 prepareArt();
 home=document.querySelector('.camera-overview');
 const top=home?.querySelector('.overview-top');
 if(top){
   top.insertBefore(launcher('Settings'),top.querySelector('.overview-close'));
   document.querySelector('.overview-title')?.prepend(el('span','cc-mark'));
 }else{
   const old=document.querySelector('.top-actions .theme-control,.workflows-header .appearance-setting');
   if(old){old.hidden=true;old.after(launcher('Themes'))}
   const heading=document.querySelector('main>header h1');
   if(heading)heading.prepend(el('span','cc-mark'));
 }
 headerReady=true;
 paintControls(saved,themeFor(saved,holidayAt(saved.schedule,today())));
}
function init(){
 prepareHeader();
 const heading=document.querySelector('.library-search h2');
 if(heading&&!heading.querySelector('.cc-motif'))heading.append(el('span','cc-motif'));
 document.addEventListener('change',e=>{
   if(!e.target.matches('#theme,#appearance,.camera-appearance-setting select'))return;
   saved.mode=e.target.value;paint(saved);
 });
 if(!draft)paint(saved);
 scheduleClock();
}
// This file runs in the head before any page content. Only binding controls needs the DOM.
paint(saved);
// Read only the existing preview lifecycle. The splash never starts a stream or a scan.
let loading;
function makeSplash(){
 const node=el('div','cc-loading');
 node.innerHTML=`<div class="cc-load-card">
  <div class="cc-load-scene" aria-hidden="true"></div>
  <div class="cc-load-body">
   <div class="cc-load-heading"><div class="cc-lens" aria-hidden="true"><svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linejoin="round"><circle cx="24" cy="24" r="20"/><path d="M25 4 14 23m27-10H19m22 22L30 16M23 44l11-19M7 35h22M7 13l11 19"/></svg></div>
    <span class="cc-load-name"></span></div>
   <div class="cc-load-title">Camera Command Center</div>
   <div class="cc-load-status" role="status" aria-atomic="true"><span>Finding cameras…</span><strong></strong></div>
   <div class="cc-load-track" role="progressbar" aria-label="Camera previews ready" aria-valuemin="0"><div></div></div>
   <div class="cc-load-list"></div>
   <button type="button" class="cc-load-skip" hidden>Show cameras</button>
  </div></div>`;
 const get=q=>node.querySelector(q),btn=get('button'),status=get('.cc-load-status span'),amount=get('.cc-load-status strong'),bar=get('.cc-load-track'),list=get('.cc-load-list');
 get('.cc-load-name').textContent=themeFor(saved,holidayAt(saved.schedule,today())).label;
 return {node,get,btn,status,amount,bar,list};
}
// Initial document load only. Completion comes from the existing requests and renderers.
const pageProfiles={
 library:['Camera Library','Show library','M6 13h36v27H6zM11 7h26M12 34l8-10 6 6 4-4 6 8M32 20h.1',
  {layout:'Page layout',inventory:'Camera list',health:'DVR status',overview:'Cloud & automation',results:'Photos & videos'}],
 coral:['Coral Analysis','Show queue','M12 12h24v24H12zM19 19h10v10H19zM19 5v7m10-7v7M19 36v7m10-7v7M5 19h7m-7 10h7m24-10h7m-7 10h7',
  {layout:'Page layout',queue:'Queue status',analysis:'Worker & settings'}],
 workflows:['Storage Workflows','Show workflows','M5 7h14v12H5zM29 29h14v12H29zM19 13h11q6 0 6 6v10M10 29v10h10m-5-5 5 5-5 5',
  {layout:'Page layout',overview:'Storage & cloud',inventory:'Camera list',policy:'Workflow status',rules:'Rules & batches'}],
 controls:['Camera Controls','Show controls','M6 12h36M6 24h36M6 36h36M15 7v10m16 2v10M19 31v10',
  {layout:'Page layout',device:'Camera selection',panel:'Control panel'}]
};
let initialPage;
function startPage(kind=scope){
 if(initialPage||!Object.hasOwn(pageProfiles,kind))return;
 const [title,action,path,steps]=pageProfiles[kind];
 const {node,get,btn,status,amount,bar,list}=makeSplash();
 node.classList.add('cc-page-start');
 get('.cc-load-title').textContent=title;
 const lens=get('.cc-lens svg');
 lens.querySelector('circle').remove();
 lens.querySelector('path').setAttribute('d',path);
 lens.setAttribute('stroke-linecap','round');
 btn.hidden=false;btn.textContent=action;
 bar.setAttribute('aria-label',title+' loading progress');
 const keys=Object.keys(steps),pending=new Set(keys),rows=new Map();
 for(const id of keys){
  const row=el('span','cc-load-camera');
  row.dataset.step='waiting';
  const icon=el('i','','…');icon.setAttribute('aria-hidden','true');
  row.append(icon,el('span','',steps[id]));rows.set(id,row);list.append(row);
 }
 const compact=()=>{
  if(node.classList.contains('cc-small'))return;
  node.classList.add('cc-small');btn.textContent='×';btn.setAttribute('aria-label','Dismiss loading progress');
 };
 function update(){
  const done=keys.length-pending.size;
  const active=pending.values().next().value;
  status.textContent=active==='health'?'Checking DVR status…':'Loading '+steps[active].toLowerCase()+'…';
  amount.textContent=done+' of '+keys.length+' ready';
  bar.setAttribute('aria-valuemax',String(keys.length));bar.setAttribute('aria-valuenow',String(done));
  bar.setAttribute('aria-valuetext',amount.textContent);bar.firstElementChild.style.width=100*done/keys.length+'%';
 }
 function close(){
  if(initialPage?.node!==node)return;
  clearTimeout(shrink);clearTimeout(expiry);
  document.removeEventListener('DOMContentLoaded',layout);
  window.removeEventListener('pagehide',close);
  node.remove();initialPage=null;
 }
 function mark(id){
  if(!pending.delete(id))return;
  const row=rows.get(id);
  row.dataset.step='ready';row.firstChild.textContent='✓';
  if(!pending.size)return close();
  update();
  // Never hold back the main view for a slower secondary status panel.
  if(['results','analysis','rules','panel'].includes(id))compact();
 }
 const layout=()=>mark('layout');
 const shrink=setTimeout(compact,1600),expiry=setTimeout(close,15000);
 initialPage={node,mark,close};
 btn.onclick=close;window.addEventListener('pagehide',close,{once:true});
 update();document.body.append(node);
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',layout,{once:true});else layout();
}
function pageStep(id){initialPage?.mark(id)}
function endPage(){initialPage?.close()}
function attachControls(container){if(initialPage&&scope==='home')container.append(initialPage.node)}

function startCameras(){
 if(scope==='home'&&root.classList.contains('boot-overview')&&new URLSearchParams(location.search).get('controls'))return startPage('controls');
 if(scope!=='home'||loading||!root.classList.contains('boot-overview')||new URLSearchParams(location.search).has('controls'))return;
 const {node,get,btn,status,amount,bar,list}=makeSplash();
 let timer,deadline,previous='';
 function finish(){
  clearTimeout(timer);clearTimeout(deadline);node.remove();loading=null;
 }
 function compact(){
  node.classList.add('cc-small');btn.textContent='×';btn.setAttribute('aria-label','Dismiss camera progress');
 }
 function attach(container,read){
  clearTimeout(deadline);
  const dialog=container.closest('dialog');
  container.append(node);
  btn.hidden=false;
  const opened=performance.now();
  deadline=setTimeout(finish,12000);
  function check(){
   if(!dialog.open||!node.isConnected)return finish();
   const group=read();
   if(!group)return finish();
   const elapsed=performance.now()-opened;
   const previews=group.filter(x=>x.state!=='paused'),total=previews.length;
   const ready=previews.filter(x=>x.state==='ready').length;
   const failed=previews.filter(x=>x.state==='retry').length;
   if(group.length&&!total)return finish();
   if(ready===total&&total)return finish();
   if(!node.classList.contains('cc-small')&&(elapsed>=1600||ready>0&&elapsed>800))compact();
   const key=JSON.stringify(group);
   if(key!==previous){
    previous=key;
    status.textContent=total?(failed&&failed===total-ready?'Retrying previews':'Connecting cameras'):'Finding cameras…';
    amount.textContent=total?ready+' of '+total+' ready':'';
    if(total){
     bar.setAttribute('aria-valuemax',String(total));bar.setAttribute('aria-valuenow',String(ready));
     bar.setAttribute('aria-valuetext',amount.textContent);
     bar.firstElementChild.style.width=100*ready/total+'%';
    }else{
     for(const a of ['aria-valuemax','aria-valuenow','aria-valuetext'])bar.removeAttribute(a);
     bar.firstElementChild.style.removeProperty('width');
    }
    const rows=group.slice(0,6).map(item=>{
     const row=el('span','cc-load-camera'),label=el('span','',item.name);
     row.dataset.step=item.state;
     const icon=el('i','',({ready:'✓',retry:'↻',paused:'Ⅱ',waiting:'…'})[item.state]);
     icon.setAttribute('aria-hidden','true');row.append(icon,label);
     row.title=item.name+' · '+item.state;row.setAttribute('aria-label',row.title);
     return row;
    });
    if(group.length>6)rows.push(el('span','cc-load-more','+'+(group.length-6)));
    list.replaceChildren(...rows);
   }
   timer=setTimeout(check,140);
  }
  timer=setTimeout(check,0);
 }
 btn.onclick=finish;
 document.body.append(node);
 // Keep a slow or failed startup from leaving an overlay on the dashboard.
 deadline=setTimeout(finish,12000);
 loading={attach,finish};
}
function showCameraProgress(container,read){loading?.attach(container,read)}

window.CCCAppearance={open:openSettings,prepareHeader,startCameras,showCameraProgress,startPage,pageStep,endPage,attachControls};
if(root.hasAttribute('data-theme-preview')){
 window.CCCAppearance.tryPreset=id=>{
  const t=entries.find(item=>item.id===id);
  if(t&&!draft){quickPreset=t;paint({...saved,scenery:'page'},t)}
 };
}
system.addEventListener('change',refreshClock);
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&(saved.schedule.enabled||draft?.schedule.enabled))refreshClock()});
window.addEventListener('focus',()=>{if(saved.schedule.enabled||draft?.schedule.enabled)refreshClock()});
window.addEventListener('storage',e=>{if([key,modeKey,null].includes(e.key))sync()});
window.addEventListener('pageshow',e=>{if(e.persisted)sync()});
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init,{once:true});else init();
})();
