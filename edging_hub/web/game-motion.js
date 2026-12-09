const width=112, height=144;
const durations={ruin:.8,full:1.1};
const railY=position=>121-.93*position;

export function manualPosition(ticks, clock, stopAt=Infinity) {
  if (clock>=stopAt) return null;
  if (!ticks) return 0;
  for (let i=1;i<ticks.length;i++) {
    const [,start,hit]=ticks[i-1], end=ticks[i][1];
    if (start<=clock && clock<end) {
      return hit ? 50*(1-Math.cos(2*Math.PI*(clock-start)/(end-start))) : 0;
    }
  }
  return 0;
}

export function plannedPosition(motion, clock) {
  if (!motion || clock>=motion.until) return null;
  const {points}=motion;
  if (clock<points[0][0]) return null;
  for (let i=1;i<points.length;i++) {
    const [end,target]=points[i];
    const [start,position]=points[i-1];
    if (clock<=end) return position+(target-position)*(clock-start)/(end-start);
  }
  return null;
}

function rounded(ctx,x,y,w,h,r,fill,outline) {
  ctx.beginPath();
  ctx.roundRect(x,y,w,h,r);
  ctx.fillStyle=fill;
  ctx.fill();
  if (outline) {ctx.strokeStyle=outline;ctx.stroke();}
}

function hand(ctx,y) {
  ctx.save();
  ctx.translate(56,y);
  ctx.rotate(Math.PI/2);
  ctx.scale(.75,1);
  const shape=new Path2D('M -27 7 C -29 3 -29 -2 -26 -6 L -18 -15 Q -13 -20 -7 -15 Q -1 -20 5 -15 Q 11 -19 16 -13 Q 24 -14 27 -7 L 28 3 Q 28 11 19 14 L 2 16 L -13 13 L -24 13 Z');
  ctx.fillStyle='#dbad70';ctx.fill(shape);
  ctx.strokeStyle='#694d33';ctx.lineWidth=1.35;ctx.stroke(shape);
  ctx.stroke(new Path2D('M -7 -14 L -5 -5 M 5 -14 L 7 -5 M 16 -12 L 18 -4 M -25 3 Q -14 -7 -6 -5 Q 0 -3 -5 3 L -15 8 M 3 12 Q 15 10 23 5'));
  ctx.restore();
}

function paintScene(ctx,mode,position,stroke) {
  ctx.clearRect(0,0,width,height);
  ctx.lineWidth=1;
  if (mode!=='manual') {
    const pro=mode==='handy-2-pro';
    const rail=pro?58:53, axis=rail+3.5;
    rounded(ctx,25,10,pro?38:34,124,pro?12:16,pro?'#263f44':'#29332f','#687c76');
    rounded(ctx,rail,17,7,111,3,'#838f88','#a6b5a8');
    rounded(ctx,axis-1,20,2,105,1,'#dfe6dc');
    if (pro) rounded(ctx,32,98,13,21,3,'#182929','#638f85');
    else rounded(ctx,34,40,4,52,2,'#40514b');
    for (const bound of stroke ? [stroke.lower,stroke.upper] : []) {
      const y=railY(bound);
      rounded(ctx,93,y-1,10,2,1,'#efc888');
    }
    const y=railY(position);
    rounded(ctx,axis-11,y-12,22,24,5,pro?'#7eaaab':'#9ba79c','#d8e0d8');
    rounded(ctx,axis-9,y-11,18,4,2,'#bacbc1');
    rounded(ctx,axis-9,y+8,18,3,1.5,'#55736d');
    rounded(ctx,axis+5,y-3,3,6,1,'#efc888');
  } else {
    rounded(ctx,52,18,8,112,4,'#9ca9a1','#bac4bb');
    rounded(ctx,53,20,2,106,1,'#ebeee6');
    hand(ctx,railY(position));
  }
}

const drops=[[-5,1.1,2.2],[1,.8,2.6],[7,1.2,1.9],[-2,.9,1.6],[4,1,1.7]];
const spray=Array.from({length:16},(_,i)=>({
  angle:Math.PI*(.08+.84*((i*7)%16)/15), reach:.43+.57*((i*11)%16)/15, size:2+(i*5)%4,
}));

function droplet(ctx,x,y,r,stretch=1.5) {
  ctx.beginPath();
  ctx.ellipse(x,y,r,r*stretch,0,0,Math.PI*2);
  ctx.fill();ctx.stroke();
}

function paintEffect(ctx,kind,progress,x,y,reach,reduced) {
  ctx.fillStyle='#fff9ee';ctx.strokeStyle='#655f52';ctx.lineWidth=.65;
  ctx.globalAlpha=reduced?.72:.83*(1-progress);
  if (reduced) {
    const n=kind==='full'?5:3;
    for (let i=0;i<n;i++) droplet(ctx,x+(i-(n-1)/2)*6,y-8,2);
  } else if (kind==='ruin') {
    for (const [dx,rate,size] of drops) droplet(ctx,x+dx,y+reach*.31*progress*rate,size);
  } else {
    for (const {angle,reach:spread,size} of spray) {
      const distance=reach*spread*progress;
      droplet(ctx,x+Math.cos(angle)*distance,y-Math.sin(angle)*distance+reach*.29*progress**2,size,1.25);
    }
  }
  ctx.globalAlpha=1;
}

export function gameMotion(stage,scene,effects) {
  const sceneCtx=scene.getContext('2d'), effectCtx=effects.getContext('2d');
  const preference=matchMedia('(prefers-reduced-motion: reduce)');
  const seen=new Set(), active=new Map();
  let currentGame,position=0,stroke,painted='';

  function update({game,handy,model,motion,ticks,clock,stopAt,serverNow,live,moving,cues}) {
    scene.hidden=!game;
    if (game!==currentGame) {currentGame=game;position=0;stroke=null;seen.clear();active.clear();}
    if (game) {
      const mode=handy ? (['H02_pro','H02P'].includes(model) ? 'handy-2-pro' : 'handy') : 'manual';
      if (scene.dataset.mode!==mode) {scene.dataset.mode=mode;position=0;stroke=null;}
      if (motion) stroke=motion.stroke;
      if (live && !preference.matches) {
        const next=handy ? plannedPosition(motion,serverNow) : moving ? manualPosition(ticks,clock,stopAt) : null;
        if (next!==null) position=next;
      }
      const shown=preference.matches ? stroke?.lower ?? 0 : Math.round(position*10)/10;
      const key=`${mode}:${shown}:${stroke?.lower}:${stroke?.upper}`;
      if (key!==painted) {paintScene(sceneCtx,mode,shown,stroke);painted=key;}
    }
    for (const cue of cues) {
      if (seen.has(cue.id)) continue;
      seen.add(cue.id);
      if (live && serverNow < cue.at+durations[cue.kind]) active.set(cue.id,cue);
    }
    if (!live) active.clear();
    for (const [id,cue] of active) if (serverNow-cue.at>=durations[cue.kind]) active.delete(id);
    if (!active.size || !scene.getClientRects().length) {effects.hidden=true;return;}
    effects.hidden=false;
    const bounds=stage.getBoundingClientRect(), view=scene.getBoundingClientRect();
    const pixelRatio=Math.min(2,devicePixelRatio);
    const w=Math.round(bounds.width*pixelRatio), h=Math.round(bounds.height*pixelRatio);
    if (effects.width!==w) effects.width=w;
    if (effects.height!==h) effects.height=h;
    effectCtx.setTransform(pixelRatio,0,0,pixelRatio,0,0);
    effectCtx.clearRect(0,0,bounds.width,bounds.height);
    const x=view.left-bounds.left+view.width/2, y=view.top-bounds.top+view.height/8;
    for (const cue of active.values()) {
      const progress=Math.max(0,serverNow-cue.at)/durations[cue.kind];
      const reach=cue.kind==='full' ? Math.min(420,bounds.width*.46,bounds.height*.53) : view.height;
      paintEffect(effectCtx,cue.kind,progress,x,y,reach,preference.matches);
    }
  }

  return update;
}
