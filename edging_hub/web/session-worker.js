/* global importScripts, loadPyodide */
// This worker owns the only device sender for the lifetime of one browser reservation.
let runtime, engine, lastError, timer, initialized=false, running=false, stopped=false;
let lease=-Infinity, tokenEnd=-Infinity, lastPulse=-Infinity, visible=false, sound=false;
let wallEnd=-Infinity, lastRender=-Infinity, busy=false, finishedRendered=false;
const now=()=>performance.timeOrigin+performance.now();
const ready=()=>now()<lease && Date.now()<wallEnd && now()<tokenEnd && now()-lastPulse<600 && visible && sound;
self.reportErrorText=error=>{lastError=error;};
self.reportHandyDiagnostic=(operation,outcome,elapsed_ms,value)=>{
  self.postMessage({diagnostic:{component:'handy',operation,outcome,elapsed_ms,value}});
};
self.cloudRequest=async(method,path,headers,body,timeout)=>{
  if(!path.startsWith('/') || path.includes('..')) throw Error('path');
  const motion=method==='PUT' && !['/hsp/stop','/hsp/flush'].includes(path);
  if(motion || (running && path==='/settings/slider')){
    timeout=Math.floor(Math.min(timeout,lease-now(),wallEnd-Date.now(),tokenEnd-now()));
    if(!ready() || stopped || timeout<=0) return {failure:'expired'};
  }
  const signal=AbortSignal.timeout(timeout);
  try{
    const response=await fetch('https://www.handyfeeling.com/api/handy-rest/v3'+path,{
      method,headers:{...JSON.parse(headers),'Content-Type':'application/json'},
      body:body||undefined,credentials:'omit',cache:'no-store',referrerPolicy:'no-referrer',
      redirect:'error',signal
    });
    if(response.status!==200){
      const status=[401,403,429,502,503,504].includes(response.status)?response.status:'other';
      return {failure:'http_'+status};
    }
    const payload=await response.text();
    return payload.length>=65536?{failure:'size'}:{payload,budget:timeout};
  }catch(error){
    if(signal.aborted) return {failure:'timeout',budget:timeout};
    return {failure:error instanceof TypeError?'network':'transport'};
  }
};

async function boot(username) {
  const indexURL=new URL('/engine/',location.href).href;
  importScripts(indexURL+'pyodide.js');
  const code=fetch('/api/browser/engine',{headers:username?{'X-Edging-Hub-Account':username}:{}});
  runtime=await loadPyodide({indexURL});
  await runtime.loadPackage(['pydantic','sqlite3']);
  const response=await code;
  if(!response.ok) throw Error('Войдите в аккаунт заново');
  runtime.unpackArchive(await response.arrayBuffer(),'zip');
  engine=runtime.pyimport('edging_hub.browser_engine');
}
async function call(data){
  const result=await engine.message(JSON.stringify(data));
  if(!result) throw Error(lastError||'Ошибка игрового движка');
  return JSON.parse(result);
}
function fail() {
  if (stopped) return;
  stopped=true;
  if (initialized) engine.halt();
  self.postMessage({fatal:true});
}
function tick(forceRender=false){
  if(busy || !initialized) return;
  busy=true;
  try{
    if(running && (now()>=lease || Date.now()>=wallEnd || now()>=tokenEnd)) {
      stopped=true;
      engine.halt();
      running=false;
      self.postMessage({expired:true});
    }
    if(running && !ready()) engine.guard(false);
    const render=forceRender || performance.now()-lastRender>=53;
    const raw=engine.poll(render);
    if(raw){
      const frame=JSON.parse(raw);
      lastRender=performance.now();
      self.postMessage({frame,at:now()});
      finishedRendered=frame.state?.phase==='finished';
    }
  }catch{fail();}
  finally{busy=false;}
}
self.onmessage=async({data})=>{
  const {id,type}=data;
  try{
    let value;
    if(type==='boot') await boot(data.username);
    else if(type==='reserve') {
      lease=data.until;
      wallEnd=data.wall;
      tokenEnd=data.tokenEnd;
      engine.start(JSON.stringify(data.spec));
      initialized=true;
      finishedRendered=false;
      timer=setInterval(tick,25);
    } else if(type==='lease'){
      if(!stopped && now()<lease && Date.now()<wallEnd){
        lease=data.until;
        wallEnd=data.wall;
      }
    } else if(type==='pulse'){
      lastPulse=data.at;visible=data.visible;sound=data.sound;
      if(initialized && running) engine.guard(ready());
    } else if(type==='sample') {
      if(initialized)engine.sample(data.bytes,now()-data.at);
    } else if(type==='retire') {
      stopped=true;
      running=false;
      clearInterval(timer);
      value=initialized && await call(data);
    } else {
      if(type==='command' && ['play','resume'].includes(data.body.action)) {
        if(stopped || now()>=lease || Date.now()>=wallEnd || (data.body.handy && !ready()))
          throw Error('Вернитесь в активную вкладку и проверьте звук');
      }
      value=await call(data);
      if(type==='command' && data.body.action==='play') running=true;
      // A closed journal acknowledgement can terminate this worker before the next render.
      if(type==='snapshot' && value?.state?.phase==='finished' && !finishedRendered && !stopped)tick(true);
    }
    if(id)self.postMessage({id,value});
  }catch(error){
    if(type==='reserve') console.error('Session initialization',error.message);
    if(type==='boot')console.error('Browser engine initialization',error.message);
    if(id)self.postMessage({id,error:type==='boot'?'Не удалось загрузить игровой движок. Обновите страницу.':error.message});
    else fail();
  }
};
