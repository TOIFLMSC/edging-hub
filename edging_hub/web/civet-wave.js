// Observation only. Keep aligned with civet/wave.py and civet/wave_zone.py.
// All windows use the monotonic BLE callback clock, never network delivery time.
const median=values=>{
  const sorted=values.slice().sort((a,b)=>a-b), mid=sorted.length>>1;
  return sorted.length%2 ? sorted[mid] : (sorted[mid-1]+sorted[mid])/2;
};
const round=value=>Number(value.toFixed(3));
const precise=value=>Number(value.toFixed(7));
const sum=values=>values.reduce((a,b)=>a+b,0);

// Codes on the wire are stable. Append only (see civet/browser.py).
export const waveStates=['off','stabilizing','warmup','insufficient_samples','cadence','step',
  'flat','returned','rejected','pending','confirmed'];

export class LocalWave {
  constructor(){this.reset();}
  reset(){
    this.history=[];
    this.start=this.stepAt=this.stepReference=this.highSince=null;
    this.pending=this.hold=this.lastHold=null;
  }
  update(t,p,fresh=true){
    if (!fresh || !Number.isFinite(p) || !Number.isFinite(t)){
      this.reset();
      return {status:'stabilizing',v2:false,v21:false,held:0};
    }
    const history=this.history;
    const last=history.at(-1);
    if (last && (t<=last.t || t-last.t>=500)) this.reset();
    const prev=this.pending;
    this.pending=null;
    const status=this.evaluate(t,p);
    if (!status.holding) this.hold=this.lastHold=null;
    else {
      if (this.lastHold===null || t-this.lastHold<50 || t-this.lastHold>250) this.hold=t;
      this.lastHold=t;
    }
    const held=this.hold===null?0:t-this.hold;
    const v2=this.pending!==null && prev!==null && t-prev>=50 && t-prev<=250;
    return {status:v2?'confirmed':status.name,v2,v21:v2 || held>=400,held};
  }
  evaluate(t,p){
    const h=this.history;
    if (h.length>=4){
      const ref=Math.max(h.at(-1).p,median(h.slice(-4).map(x=>x.p)));
      if (this.stepReference!==null && round(p-this.stepReference)>=.16) this.stepAt=t;
      this.stepReference=round(p-ref)>=.16 ? ref : null;
    }
    this.start??=t;
    h.push({p,t});
    while (h.length>150 || h[0].t<=t-9000) h.shift();
    if (t-this.start<9000) return {name:'warmup'};
    const bg=[],leadIn=[],fast=[];
    for(const item of h){
      const age=t-item.t;
      if (age<500) fast.push(item);
      else if(age>=1000){
        bg.push(item.p);
        if (age<3000) leadIn.push(item.p);
      }
    }
    if (h[0].t>t-8500 || bg.length<64 || leadIn.length<16 || fast.length<4)
      return {name:'insufficient_samples'};
    const baseline=median(bg), mean=sum(bg)/bg.length;
    const rise=round(median(fast.map(x=>x.p))-baseline), approach=round(median(leadIn)-baseline);
    const elevated=fast.filter(x=>round(x.p-baseline)>=.15);
    if (rise<.15) this.highSince=null;
    else if (rise>=.19) this.highSince??=t;
    const v1=rise>=.19 && approach>=.03 && Math.sqrt(sum(bg.map(v=>(v-mean)**2))/bg.length)<.08 &&
      elevated.length>=2 && elevated.at(-1).t-elevated[0].t>=100 &&
      (this.stepAt===null || t-this.stepAt>=4000) && this.stepReference===null &&
      this.highSince!==null && t-this.highSince<=500;
    if (h.length<87 || t-h.at(-87).t<8000 || t-h.at(-5).t<250 || t-h.at(-5).t>650)
      return {name:'cadence'};
    const x=h.map(a=>a.p).reverse(), s=[0];
    for (let i=0;i<40;i++)
      if (round(x[i]-x[i+1])>=.16 || round(x[i]-x[i+2])>=.20) return {name:'step'};
    for (const value of x) s.push(s.at(-1)+value);
    let ceiling=-Infinity;
    for (let i=13;i<=72;i++) ceiling=Math.max(ceiling,(s[i+15]-s[i])/15);
    if (precise((s[5]-s[20]+s[15])/5)<.05) return {name:'flat'};
    if (precise(x[0]-ceiling)<.04) return {name:'returned'};
    const roughness=(start,count)=>{
      let total=0;
      for (let i=start;i<start+count;i++) total+=Math.abs(x[i]-2*x[i+1]+x[i+2]);
      return precise(total/count);
    };
    const prominence=precise(s[5]/5-ceiling), lead=precise((s[25]-s[10])/15-(s[80]-s[25])/55);
    const recent=roughness(0,8), background=roughness(12,45);
    const strong=v1 && (prominence>=.18 || lead>=.09);
    const smooth=prominence>=.09 && background>=.03;
    if (strong || (smooth && approach>=.025 && recent<=.6*background)) this.pending=t;
    return {name:this.pending!==null?'pending':'rejected',holding:smooth && recent<=.4*background};
  }
}
