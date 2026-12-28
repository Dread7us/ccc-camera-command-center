// All artwork and motion are drawn locally. No camera, image or video input.
'use strict';
const Scenes = (() => {
  const backgrounds = [];
  const objects = ['car', 'boat', 'person', 'train'];
  const palettes = [
    ['#407ca5','#f8deb0','#d6a07b','#876d6e','#465855','#1c3935','#f5d384'],
    ['#4864a4','#ffbf96','#d49389','#8c657d','#584861','#282c49','#ffe1af'],
    ['#4b9cc3','#f7efc8','#9eb6af','#6d9293','#466e62','#143f37','#fff4bb'],
    ['#325988','#ffdfc0','#bfc4da','#6477a0','#47577a','#1c304a','#ffd2ac']
  ];
  function tools(c) {
    function box(x,y,w,h,color) {c.fillStyle=color;c.fillRect(x,y,w,h)}
    function path(points,fill,stroke,width=1) {
      c.beginPath(); c.moveTo(...points[0]);
      for (let i=1;i<points.length;i++) c.lineTo(...points[i]);
      if(fill){c.fillStyle=fill;c.fill()}
      if(stroke){c.strokeStyle=stroke;c.lineWidth=width;c.stroke()}
    }
    function oval(x,y,rx,ry,color) {
      c.beginPath();c.ellipse(x,y,rx,ry,0,0,Math.PI*2);c.fillStyle=color;c.fill();
    }
    function fade(start,end,...colors) {
      const g=c.createLinearGradient(0,start,0,end);
      colors.forEach((v,i)=>g.addColorStop(i/(colors.length-1),v));return g;
    }
    return {box,path,oval,fade};
  }
  function landscape(id) {
    const canvas=document.createElement('canvas');canvas.width=960;canvas.height=540;
    const c=canvas.getContext('2d',{alpha:false});
    c.scale(1.5,1.5);
    const {box,path,oval,fade}=tools(c);
    let seed=3277+id*399;
    function rand(){seed=(Math.imul(seed,1664525)+1013904223)>>>0;return seed/4294967296}
    const [sky,haze,far,mid,hill,near,sun]=palettes[id];
    const sx=[476,442,205,156][id],sy=[84,137,87,104][id];
    box(0,0,640,360,fade(0,195,sky,haze));
    const glow=c.createRadialGradient(sx,sy,14,sx,sy,161);
    glow.addColorStop(0,sun+'a6');glow.addColorStop(1,sun+'00');
    box(0,0,640,230,glow);oval(sx,sy,21,21,sun);
    for(let i=0;i<26;i++){
      const x=rand()*640,y=rand()*128;
      oval(x,y,rand()*90+12,rand()*3+.4,'#fff9ee24');
    }
    for(let j=0;j<3;j++){
      const ridge=[[0,300]], base=[156,184,209][j];
      for(let x=0;x<=640;x+=2){
        const y=base-23*Math.sin(x*.019+id+j*2)-13*Math.cos(x*.031+j)
          -Math.abs(320-x)*.22+rand()*4;
        ridge.push([x,y]);
      }
      ridge.push([640,300]);path(ridge,[far,mid,hill][j]);
      if(!j && id!==1){
        const x=[232,0,448,378][id], y=[58,0,73,41][id];
        path([[x-199,185],[x-55,y+40],[x-39,y+42],[x,y],[x+40,y+32],[x+53,y+27],[x+166,185]],mid);
        path([[x,y],[x-40,y+42],[x-22,y+33],[x-62,y+99],[x+19,y+55],[x+16,y+39],[x+59,y+84],[x+30,y+27]],'#dcdfe2');
        path([[x,y],[x+42,y+33],[x+53,y+27],[x+112,y+99],[x+52,y+51],[x+39,y+58],[x+15,y+24]],sun);
      }
    }
    function pine(x,y,h,color){
      box(x-h*.018,y-h*.72,h*.036,h*.74,color);
      for(let i=1;i<=6;i++){
        const w=h*(.025+i*.028),top=y-h+i*h*.119;
        path([[x-w,top+h*.12],[x,top-h*.13],[x+w,top+h*.14],[x,top+h*.08]],color);
      }
    }
    for(let i=0;i<270;i++){
      const x=rand()*640;
      pine(x,203+rand()*11,rand()*30+Math.abs(x-305)*.18,rand()>.5?near:hill);
    }
    const lake=id===1, snow=id===3;
    box(0,204,640,156,lake?fade(204,360,'#dc9284','#764f76','#202b51'):snow?fade(204,360,'#cee0f6','#778fb6'):fade(204,360,id===2?'#aabe73':'#d59f61',near));
    for(let i=0;i<1800;i++){
      const x=rand()*640,y=204+rand()*156;
      box(x,y,rand()*(lake?24:6),rand()*1.7,lake&&Math.abs(x-sx)<(y-200)*.4+rand()*25?'#ffdca977':rand()>.5?'#ffe7c23d':'#192a4530');
    }
    function cabin(x,y,s){
      c.save();c.translate(x,y);c.scale(s,s);
      box(0,-33,67,33,'#713d32');box(0,-32,24,32,'#a85b42');
      path([[-4,-32],[12,-51],[29,-32]],'#dc8962');
      path([[11,-51],[55,-51],[72,-32],[27,-32]],snow?'#fef0e5':'#272d38');
      box(44,-57,6,11,'#523339');box(9,-20,8,20,'#362e37');
      for(let i=0;i<3;i++)box(31+i*12,-23,7,10,sun);
      c.restore();
    }
    if(lake){
      cabin(85,218,.86); cabin(151,212,.56);
      for(let i=0;i<5;i++)box(i*36,219,4,21,near);
      box(0,219,161,6,near);
      box(543,151,16,60,'#f2dbbc');box(540,150,22,6,near);box(543,140,16,10,sun);
      path([[538,140],[551,129],[564,140]],'#a64641');
      box(543,173,16,11,'#a64641');
      path([[481,218],[527,201],[640,187],[640,223]],near);
      for(let i=0;i<13;i++)box(0,308+i*5,145-i*5,4,'#302539');
      box(117,283,9,41,near);
    } else if(id===0){
      cabin(413,213,1.15);cabin(499,215,.8);
      box(0,237,640,67,'#debe87');box(0,241,640,58,fade(241,299,'#474952','#67646a'));
      for(let i=0;i<20;i++)box(37*i,268,19,2,'#ffe199');
      for(const y of [245,294])box(0,y,640,1.5,'#efe6d8');
      for(let i=0;i<22;i++)box(i*33,309,4,31,near);
      box(0,315,640,4,near);box(0,329,640,3,near);
    } else if(snow){
      cabin(107,211,.89); cabin(206,213,.57);
      box(0,272,640,15,'#263048');box(0,272,640,3,'#efd9bf');
      for(let i=0;i<6;i++){
        const x=i*125;
        path([[x,282],[x+60,343],[x+120,282]],null,near,5);
        box(x,283,9,87,near);
      }
      box(0,319,640,5,near);
    } else {
      path([[0,272],[640,254],[640,277],[0,302]],'#c79559');
      path([[0,278],[640,256],[640,271],[0,296]],'#e8bd7e');
      for(let i=0;i<420;i++)box(rand()*640,308+rand()*52,2,2,rand()>.5?'#fec24b':'#f7e0bd');
      box(489,172,6,73,'#493b2c');box(462,178,61,19,'#885325');
      c.font='bold 10px sans-serif';c.fillStyle='#fff7d2';c.fillText('TRAIL  →',469,191);
    }
    for(const x of [0,640]){
      for(let i=0;i<6;i++)pine(x+(x?-1:1)*rand()*77,215+rand()*16,60+rand()*146,rand()>.4?near:hill);
      for(let i=0;i<13;i++)pine(x+(x?-1:1)*rand()*88,380,37+rand()*82,near);
    }
    return canvas;
  }
  function draw(canvas,id,seconds,annotation=false,zoom=1,pan=[0,0]){
    const c=canvas.getContext('2d',{alpha:false});
    const {box,path,oval}=tools(c);
    c.save();c.scale(canvas.width/640,canvas.height/360);
    c.translate(320+pan[0],180+pan[1]);c.scale(zoom,zoom);c.translate(-320,-180);
    c.drawImage(backgrounds[id]??=landscape(id),0,0,640,360);
    const t=((seconds%12)+12)%12;
    for(let i=0;i<3;i++){
      const x=(t*20+176+i*16)%240+84,y=51+i*6+Math.sin(t+i)*4;
      const b=Math.sin(t*4+i)*3;
      path([[x-5,y+b],[x,y+2],[x+5,y+b]],null,'#192d43',1.5);
    }
    let x=t/12*800-80,y=265,w=80,h=40;
    if(id===0){
      y=285;w=98;h=41;
      oval(x,y,50,5,'#10142570');
      path([[x-44,y-7],[x-42,y-26],[x-30,y-37],[x+14,y-37],[x+30,y-24],[x+46,y-20],[x+46,y-6],[x-44,y-6]],'#d75232');
      path([[x-38,y-24],[x-29,y-34],[x+12,y-34],[x+25,y-24]],'#22374c');
      box(x-7,y-35,3,12,'#e45c34');box(x-41,y-22,83,2,'#ff9c57');box(x+39,y-18,7,4,'#fff6cf');
      for(const d of [-27,28]){oval(x+d,y-8,8,8,'#171d28');oval(x+d,y-8,4,4,'#989dab')}
    }else if(id===1){
      y=277+Math.sin(t*2)*2;w=91;h=99;
      for(let i=0;i<14;i++)box(x-61+Math.cos(i+t*3)*8,y+i*1.8,89-i*5,1,'#ffdec677');
      path([[x-42,y-13],[x+44,y-13],[x+30,y],[x-33,y]],'#213049');
      box(x-43,y-14,87,3,'#f6b489');box(x,y-94,2,82,'#43334f');
      path([[x-3,y-92],[x-3,y-18],[x-38,y-18]],'#fff2d1');
      path([[x+5,y-78],[x+6,y-18],[x+37,y-18]],'#ffc292');
    }else if(id===2){
      x=226+t*16;y=286-x*.04;w=44;h=77;
      const d=Math.sin(t*5)*11;
      oval(x,y,23,4,'#10281755');
      for(const side of [-1,1]){
        path([[x,y-30],[x+d*side*.58+3,y-15],[x+d*side,y-3]],null,'#202d42',6);
        box(x+d*side-3,y-5,10,5,'#122232');
      }
      oval(x-10,y-45,10,15,'#334d60');box(x-7,y-57,16,29,'#f37232');
      oval(x+2,y-65,8,9,'#b56845');oval(x+1,y-70,9,5,'#193044');box(x,y-71,14,3,'#193044');
      path([[x+2,y-53],[x-d*.5,y-41],[x+5-d,y-33]],null,'#ffac53',5);
    }else{
      x=860-t*90;y=272;w=350;h=54;
      for(let i=-1;i<=1;i++){
        const k=x+i*115;
        box(k-51,261,102,11,'#161e32');box(k-56,224,112,41,'#bd3e42');
        box(k-54,222,108,4,'#f3e2c8');box(k-56,247,112,5,'#f1b64d');
        for(let j=0;j<6;j++)box(k-49+j*17,231,13,12,'#ffe3a9');
        if(i===-1){box(k-56,228,23,16,'#27344d');box(k-54,254,9,5,'#fff6ce')}
      }
    }
    if(annotation&&x+w/2>0&&x-w/2<640){
      const left=Math.max(2,Math.min(510,x-w/2)),top=y-h-5;
      c.lineWidth=2.5;c.strokeStyle='#63ffe1';c.strokeRect(x-w/2,top,w,h+8);
      box(left,top-24,111,24,'#63ffe1');c.fillStyle='#092638';c.font='bold 15px system-ui';
      c.fillText(objects[id]+'  96%',left+7,top-7);
    }
    c.restore();
  }
  return {draw,objects};
})();
