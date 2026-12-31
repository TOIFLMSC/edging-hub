// A planned pause retains control of Handy. A disarmed drive, even while
// paused, must never be armed again by advancing the queue.
export function lostSeriesControl(frame,handy){
  return frame.state?.phase!=='finished' &&
    (frame.control===false || (handy && frame.handy_armed===false) ||
      Boolean(frame.civet_handy_lost || frame.state?.civet_fallback));
}

async function readyForNext(closed,next,check,signal,timeout){
  const watchdog=new AbortController();
  const timer=setTimeout(()=>watchdog.abort(),timeout);
  const waiting=AbortSignal.any([signal,watchdog.signal]);
  const cancelled=new Promise(resolve=>waiting.addEventListener('abort',()=>resolve(false),{once:true}));
  try{
    if(await Promise.race([closed,cancelled])===false || waiting.aborted)return false;
    return await Promise.race([check(next,waiting),cancelled]);
  }catch{
    return false;
  }finally{
    clearTimeout(timer);
    watchdog.abort();
  }
}

// A step owns its reservation and worker. Only its final acknowledgement can advance the list.
export async function runSeries(plan,run,check,signal){
  const reports=[];
  for(const [index,scenario] of plan.items.entries()){
    if(signal.aborted)break;
    const {report,closed}=await run(scenario,index);
    reports.push(report);
    if(report.outcome!=='complete' || !report.stop_confirmed || signal.aborted)break;
    if(index+1===plan.items.length)break;
    if(!await readyForNext(closed,plan.items[index+1],check,signal,10000))break;
  }
  return reports;
}
