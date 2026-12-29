import {LocalWave,waveStates} from './civet-wave.js';

// A link owns its clock, graph and upload queue. No persistence on this computer.
export function civetLocal(ws,changed){
  const samples=[], queue=[], sent=new Map(), wave=new LocalWave();
  let active=false, closed=false, clock=0, lastAck=0, acknowledgedAt=null, server=null;
  let serverAt=null, first=null;
  let scale=null, game=null;
  let ready=0, lastReady=-Infinity, generation=0, last=null, observe=null, sequence=0, flushTimer;
  const reset=()=>{
    samples.length=0;
    generation++;
    last=null;
    lastReady=-Infinity;
    ready=0;
    wave.reset();
  };
  function flush(){
    flushTimer=null;
    if (closed || ws.readyState!==WebSocket.OPEN) return;
    // Bound both the browser queue and each drain. Never re-stamp old data.
    for(let batch=0;queue.length && ws.bufferedAmount<2048 && batch<8;batch++) ws.send(queue.shift());
    if (queue.length) flushTimer=setTimeout(flush,25);
  }
  let sink=null;
  return {
    setSink(callback){
      sink=callback;
      clearTimeout(flushTimer);
      queue.length=0;
    },
    samples,
    get sample(){return last;},
    get scale(){return scale;},
    get active(){return active;},
    get status(){
      if (!last) return 'waiting';
      if (performance.now()-last.at>=500) return 'stale';
      return ready>=5?'streaming':'waiting';
    },
    get network(){
      const now=performance.now();
      if (serverAt===null) return first!==null && now-first>=500?'задержка':'ожидание';
      if (now-serverAt>=500) return 'задержка';
      if (last && now-last.at>=500) return 'на связи';
      if (acknowledgedAt===null) return first!==null && now-first>=500?'задержка':'ожидание';
      if (now-acknowledgedAt>=500 || server.state==='stale') return 'задержка';
      return server.state==='streaming'?'на связи':'проверка';
    },
    update(frame){
      const id=frame.control?frame.state?.id:null;
      if (id!==game || frame.civet_refill) scale=null;
      game=id;
      const reference=frame.civet_motion?.scale;
      if (reference && (!scale || !reference.provisional)) scale=reference;
      if (!scale && id && last && frame.civet_motion && !frame.civet_refill)
        scale={baseline_kpa:last.pressure_kpa,span_kpa:2,provisional:true};
      const info=frame.civet_uplink;
      if (!info) return;
      server=info;
      serverAt=performance.now();
      clock=frame.visual_clock;
      if (info.ack>lastAck){
        acknowledgedAt=sent.get(info.ack)??null;
        lastAck=info.ack;
        for (const n of sent.keys()) if (n<=lastAck) sent.delete(n);
      }
      const next=frame.control && info.observe && frame.state?.phase!=='paused' && !frame.civet_refill
        ? frame.state?.id : null;
      if(next!==observe){wave.reset();observe=next;}
    },
    clear:reset,
    close(){
      closed=true;
      active=false;
      clearTimeout(flushTimer);
      queue.length=0;
      sent.clear();
      reset();
    },
    push(value,now,lag,flags){
      if (closed || value.byteLength!==17 || value.getUint8(0)!==0xd0) return;
      const p=value.getInt16(8,true)/100;
      if (last && (now<=last.at || now-last.at>=500)) reset();
      active=true;
      first??=now;
      if (now-lastReady>=75){lastReady=now;ready++;}
      last={at:now,received_ns:Math.round(now*1e6),local_seq:++sequence,generation,pressure_kpa:p};
      samples.push(last);
      if (samples.length>120) samples.shift();
      let trace;
      if (observe) {
        try {trace=wave.update(now,p,ready>=5);} catch {wave.reset();}
      }
      const bytes=new Uint8Array(31+value.byteLength);
      const header=new DataView(bytes.buffer);
      header.setUint32(0,sequence);
      header.setFloat64(4,now);
      header.setUint32(12,Math.min(0xffffffff,Math.max(0,lag)));
      header.setUint16(16,Math.min(65535,ws.bufferedAmount));
      header.setUint8(18,flags);
      header.setFloat64(19,clock);
      header.setUint8(27,trace?waveStates.indexOf(trace.status):0);
      header.setUint8(28,(trace?.v2?1:0)|(trace?.v21?2:0));
      header.setUint16(29,Math.min(65535,Math.round(trace?.held??0)));
      bytes.set(new Uint8Array(value.buffer,value.byteOffset,value.byteLength),31);
      if (sink) {
        sink(bytes);
        changed();
        return;
      }
      if (queue.length>=300) queue.shift();
      queue.push(bytes);
      sent.set(sequence,now);
      if(sent.size>320) sent.delete(sent.keys().next().value);
      if (flushTimer==null) flushTimer=setTimeout(flush,0);
      changed();
    },
  };
}
