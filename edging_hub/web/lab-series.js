// A planned pause retains control of Handy. A disarmed drive, even while
// paused, must never be armed again by advancing the queue.
export function lostSeriesControl(frame,handy){
  return frame.state?.phase!=='finished' &&
    (frame.control===false || (handy && frame.handy_armed===false) ||
      Boolean(frame.civet_handy_lost || frame.state?.civet_fallback));
}

async function readyForNext(closed,next,check,signal,timeout,failed){
  const watchdog=new AbortController();
  const timer=setTimeout(()=>watchdog.abort(),timeout);
  const waiting=AbortSignal.any([signal,watchdog.signal]);
  const cancelled=new Promise(resolve=>waiting.addEventListener('abort',()=>resolve(false),{once:true}));
  let phase='closure',ok=false;
  try{
    // Even a disconnect that aborts the series must not mask a failed BLE
    // unsubscribe. Wait for teardown itself, bounded by the same watchdog.
    const expired=new Promise(resolve=>watchdog.signal.addEventListener('abort',()=>resolve(false),{once:true}));
    if(await Promise.race([closed,expired])===false)return false;
    if(!next || waiting.aborted){
      ok=true;
      return false;
    }
    phase='availability';
    ok=await Promise.race([check(next,waiting),cancelled]);
    return ok;
  }catch{
    return false;
  }finally{
    if(!ok && (phase==='closure' || !signal.aborted))failed(phase);
    clearTimeout(timer);
    watchdog.abort();
  }
}

// A step owns its reservation and worker. Only its final acknowledgement can advance the list.
export async function runSeries(plan,run,check,signal,onFailure=()=>{}){
  const reports=[];
  for(const [index,scenario] of plan.items.entries()){
    if(signal.aborted)break;
    const {report,closed}=await run(scenario,index);
    reports.push(report);
    const next=report.outcome==='complete' && report.stop_confirmed && plan.items[index+1];
    if(!await readyForNext(closed,next,check,signal,10000,reason=>onFailure(report,reason)))break;
  }
  return reports;
}
