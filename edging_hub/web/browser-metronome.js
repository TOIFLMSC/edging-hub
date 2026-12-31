const clickSeconds=0.012;
const lookahead=0.06;
const maxRoundTrip=1000;
const clockSampleLifetime=6000;

export class ServerClock {
  samples=[];
  offset=null;
  lastProbe=null;

  observe(sent, server, received) {
    if (!Number.isFinite(sent) || !Number.isFinite(received)) return;
    const rtt=received-sent;
    const valid=Number.isFinite(server) && rtt>=0 && rtt<=maxRoundTrip;
    if (this.lastProbe===null || sent>=this.lastProbe.sent) {
      this.lastProbe={sent,server,received,rtt:valid?rtt:null};
    }
    if (!valid) return;
    this.samples.push({rtt,offset:server-(sent+received)/2000});
    if (this.samples.length>8) this.samples.shift();
    // Shortest round trip in the recent window minimizes queueing error.
    this.offset=this.samples.reduce((best,sample)=>sample.rtt<best.rtt ? sample : best).offset;
  }

  noticeDelay(now) {
    const probe=this.lastProbe;
    if (!probe || probe.rtt===null || now-probe.received>=clockSampleLifetime) return null;
    // Budget for the arrival time on the same clock we use to schedule the click.
    const downstream=this.frameAge(probe.server,probe.received)*1000;
    const delay=Math.max(probe.rtt/2,downstream);
    return delay<=maxRoundTrip ? delay : null;
  }

  inputEstimate(at) {
    const probe=this.lastProbe;
    if (!probe || probe.rtt===null || !Number.isFinite(at) ||
        Math.abs(at-probe.received)>=clockSampleLifetime) return null;
    const midpoint=(probe.sent+probe.received)/2;
    return {at:probe.server+(at-midpoint)/1000,uncertainty_ms:probe.rtt/2};
  }

  frameAge(sent, now) {
    if (this.offset===null || !Number.isFinite(sent)) return null;
    return Math.max(0,now/1000+this.offset-sent);
  }
}

export class BrowserMetronome {
  constructor(createContext=()=>new AudioContext({latencyHint:'interactive'})) {
    this.createContext=createContext;
    this.volume=.65;
    this.pending=new Map();
    this.played=-1;
    this.retryAt=0;
    this.closed=false;
  }

  get ready() {return this.context?.state==='running';}

  async arm() {
    if (this.closed) return false;
    let context=this.context;
    try {
      if (!context || context.state==='closed') {
        this.silence();
        context=this.createContext();
        const output=context.createGain();
        output.connect(context.destination);
        output.gain.value=this.volume;
        const rate=context.sampleRate;
        const click=context.createBuffer(1,Math.ceil(clickSeconds*rate),rate);
        const samples=click.getChannelData(0);
        for (let index=0; index<samples.length; index++) {
          const time=index/rate;
          samples[index]=.37*Math.sin(2*Math.PI*1300*time)*Math.exp(-time/.003);
        }
        this.output=output;
        this.click=click;
        this.context=context;
        context.addEventListener?.('statechange',()=>{
          if (context!==this.context || this.closed) return;
          console.debug('Metronome audio:',context.state);
          if (!this.ready) this.silence();
          else this.recovery=null;
        });
      }
      if (!this.ready) await context.resume();
      return this.ready;
    } catch {
      if (context && !this.context) await context.close().catch(()=>{});
      return false;
    }
  }

  async recover(now) {
    if (this.closed || !['suspended','interrupted'].includes(this.context?.state) ||
        this.recovery || now<this.retryAt) return;
    this.silence();
    this.retryAt=now+1000;
    const recovery=this.arm();
    this.recovery=recovery;
    await recovery;
    if (this.recovery===recovery) this.recovery=null;
  }

  level(value) {
    this.volume=value;
    if (this.output) this.output.gain.value=value;
  }

  update(ticks, clock, now, delay=0, horizon=lookahead) {
    if (!this.ready) return;
    const context=this.context;
    const current=context.currentTime;
    const timestamp=context.getOutputTimestamp?.();
    const playhead=timestamp?.performanceTime>0 ?
      timestamp.contextTime+(now-timestamp.performanceTime)/1000 : current;
    const startAt=Math.min(current,playhead)+delay;
    const eligible=new Map(ticks.filter(tick=>tick[2]).map(([id, when])=>[id,when]));
    for (const [id, entry] of this.pending) {
      if (entry.at<=current) {
        // Record only clicks the audio clock has reached. A future click may be cancelled.
        if (this.onBeat && !entry.reported) {
          entry.reported=true;
          this.onBeat(now+(entry.at-playhead)*1000);
        }
        this.played=Math.max(this.played,id);
        if (entry.at+clickSeconds<=current) this.pending.delete(id);
      } else if (eligible.get(id)!==entry.when) {
        entry.source.stop();
        this.pending.delete(id);
      }
    }
    for (const [id, when] of eligible) {
      const time=startAt+when-clock;
      if (id<=this.played || this.pending.has(id) || time<current-.025 || time>current+horizon) continue;
      const source=context.createBufferSource();
      source.buffer=this.click;
      source.connect(this.output);
      const at=Math.max(current,time);
      source.start(at);
      this.pending.set(id,{at,when,source});
    }
  }

  silence(reset=false) {
    for (const [id, entry] of this.pending) {
      if (entry.at<=this.context.currentTime) this.played=Math.max(this.played,id);
      entry.source.stop();
    }
    this.pending.clear();
    if (reset) this.played=-1;
  }

  close() {
    this.closed=true;
    this.silence(true);
    this.context?.close().catch(()=>{});
  }
}
