// One worker owns the clocks, BLE input and Cloud sender. The VPS only acknowledges batches.
const now=()=>performance.timeOrigin+performance.now();
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function deadline(seconds,at,wall){
  return {until:at+seconds*1000,wall:wall+seconds*1000};
}

export function browserSession(remote,account,ticket,audio,civet,draw,notice,leave) {
  const lab=account?.diagnostic;
  let worker,boot,serial=0,scope,handy,active=false,disposed=false,failed=false;
  let interval,flushing=false,pending=null,sequence=0,closing=false,abandon=false;
  let lastAck,finished,resolveFinish,problem='',sensor=false;
  let retiring=false,shutdownTimer,retryAt=0,preparingLab=false;
  const waiting=new Map(),chunks=[];
  const post=data=>worker?.postMessage(data);
  function request(type,data={}){
    if (!worker) return Promise.reject(Error('Игровой движок остановлен'));
    return new Promise((resolve,reject)=>{
      const id=++serial;
      waiting.set(id,{resolve,reject});
      post({id,type,...data});
    });
  }
  function terminate(){
    lab?.cancel();
    clearInterval(interval);
    clearTimeout(shutdownTimer);
    worker?.terminate();
    worker=boot=null;
    scope=pending=null;
    chunks.length=0;
    for (const call of waiting.values()) call.reject(Error('Игра остановлена'));
    waiting.clear();
  }
  // A revoked profile cannot use its old transport, even for the last batch.
  // Keep the worker only for the bounded Stop/Flush/readback window.
  async function retire(message){
    if(retiring)return;
    retiring=failed=true;
    lab?.cancel();
    problem=message;
    clearInterval(interval);
    if(!disposed)notice(message);
    let quiet=false,timer;
    try{
      const timeout=new Promise(resolve=>{timer=setTimeout(()=>resolve(false),12000);});
      quiet=await Promise.race([request('retire'),timeout]);
    }catch{ /* A crashed worker cannot confirm Stop. */ }
    clearTimeout(timer);
    terminate();
    resolveFinish?.(false);
    if(!disposed){
      if(lab)lab.end('interrupted',quiet);
      else leave(message+(quiet?'':' Проверьте остановку Handy.'));
    }
  }
  function pulse(){
    post({type:'pulse',visible:!disposed && !document.hidden,at:now(),sound:audio()});
  }
  function bootFailed(){
    if(!active && !disposed && !retiring)lab?.fail('engine_boot');
    terminate();
  }
  function warm(){
    if (!boot) {
      worker=new Worker('/session-worker.js');
      worker.onerror=()=>{
        problem='Движок остановлен. Проверьте остановку Handy перед новым запуском.';
        failed=true;
        notice(problem);
        if(active)void retire(problem);
        else bootFailed();
      };
      worker.onmessage=({data})=>{
        if(data.diagnostic){
          lab?.metric(data.diagnostic);
        }else if(data.id){
          const call=waiting.get(data.id);
          waiting.delete(data.id);
          if(data.error)call?.reject(Error(data.error));
          else call?.resolve(data.value);
        } else if(data.expired || data.fatal){
          void retire(data.expired?'Истёк срок управления. Последние данные могли не сохраниться.':
            'Ошибка движка. Последние данные могли не сохраниться.');
        } else if (data.frame && !disposed && !retiring){
          const f=data.frame;
          lab?.frame(f);
          f.browser_local=true;
          f.browser_network=now()-lastAck;
          f.storage_message=problem || (f.browser_network>4000?'Игра идёт локально · ждём сохранения на сервере':f.storage_message);
          draw(f,data.at-performance.timeOrigin);
        }
      };
      boot=request('boot',{username:account?.username});
      boot.catch(()=>{if(worker)bootFailed();});
    }
    return boot;
  }
  async function flush(){
    if(flushing || !scope || retiring || now()<retryAt) return;
    flushing=true;
    try{
      do{
        if(!pending) {
          if(!chunks.length){
            // A snapshot from a prior pause cannot attest to a later stop.
            const interrupted=abandon;
            const {rows,events,...snapshot}=await request('snapshot');
            if(retiring || !scope)return;
            if(lab){
              lab.batch(rows.length,events.length);
              rows.length=events.length=0;
              delete snapshot.stroke;
              if(snapshot.state){
                const {id,phase,elapsed}=snapshot.state;
                snapshot.state={id,phase,elapsed,counts:{}};
              }
            }
            // Large BLE backlogs must fit through the reverse proxy, including after a lost ACK.
            do{
              const batch={...snapshot,rows:rows.splice(0,100),events:events.splice(0,100)};
              chunks.push({...batch,abandon:interrupted,more:Boolean(rows.length || events.length)});
            }while(rows.length || events.length);
          }
          pending={...chunks.shift(),...scope,seq:++sequence,ticket:ticket()};
        }
        const at=now(), wall=Date.now();
        const ack=await remote('browser/sync','POST',pending,undefined,AbortSignal.timeout(lab?3000:10000));
        if(retiring || !scope)return;
        if(ack.seq!==pending.seq) throw Error('Неверный номер пакета');
        lab?.ack(ack,now()-at);
        const unconfirmed=pending.unconfirmed;
        pending=null;
        if(ack.closed) {
          scope=null;
          terminate();
          resolveFinish(true);
          if(unconfirmed && !disposed && !lab)window.alert('Облако не подтвердило остановку Handy. Проверьте устройство перед следующей игрой.');
          if(abandon) active=false;
          return;
        }
        lastAck=at;
        post({type:'lease',...deadline(ack.lease,at,wall)});
        if(closing && !abandon) await delay(200);
      }while(chunks.length || (closing && scope && !abandon && now()-lastAck<2000));
    }catch(err){
      retryAt=now()+1000;
      if(lab || disposed || [401,403,409,413,422].includes(err.status)){
        lab?.captureFailure('sync');
        void retire('Сервер отклонил запись. Последние данные могли не сохраниться.');
      }else if(closing) notice('Ждём подтверждение сохранения. Оставьте вкладку открытой.');
    }finally{flushing=false;}
  }
  async function start(body){
    if(active || disposed)throw Error('Сессия уже запущена');
    lab?.authorize(body);
    // game.js must still deliver the server clock to Civet until the BLE handoff.
    preparingLab=Boolean(lab);
    active=true;
    sequence=retryAt=0;
    abandon=closing=failed=false;
    problem='';
    finished=new Promise(resolve=>{resolveFinish=resolve;});
    try{
      notice('Подготовка игры в браузере…');
      lab?.stage('engine_boot');
      await warm();
      if(disposed || retiring) throw Error('Запуск отменён');
      if(lab)await lab.permit(body);
      if(disposed || retiring || (lab && document.hidden))throw Error('Запуск отменён');
      const at=now(),wall=Date.now();
      lab?.stage('reservation');
      const spec=await remote('browser/start','POST',body);
      if(disposed || retiring)throw Error('Запуск отменён');
      if(lab && !spec.diagnostic)throw Error('Режим недоступен');
      scope={game:spec.game,access:spec.access};
      preparingLab=false;
      sensor=Boolean(spec.sensor);
      lastAck=at;
      lab?.stage('worker_start');
      await request('reserve',{spec,...deadline(spec.lease,at,wall),tokenEnd:at+spec.token_seconds*1000-30000});
      if(disposed) throw Error('Запуск отменён');
      pulse();
      interval=setInterval(()=>{
        pulse();
        if(now()-lastAck>=1000) void flush();
      },100);
      if(sensor)lab?.stage('civet_handoff');
      if(sensor) civet.handoff(bytes=>{lab?.sample();post({type:'sample',bytes,at:now()});},
        ()=>{
          if(lab){lab.captureFailure('gone');void retire('Потеряна связь с Civet');}
          else post({type:'lost'});
        },()=>post({type:'attach'}));
      lab?.stage('prepare');
      await request('prepare');
      if(disposed || document.hidden || failed || (lab && !lab.current())) throw Error('Запуск отменён');
      pulse();
      const result=await request('command',{body});
      if(lab && !disposed && !retiring)lab.started(async()=>{
        if(!scope || !spec.device || closing || retiring || disposed)return false;
        const {lower,upper}=spec.device.stroke;
        const step=Math.floor((upper-lower)/10);
        if(!step)return false;
        const stroke={lower:lower+step,upper:upper-step};
        const result=await request('stroke',{stroke});
        return result.stroke.lower===stroke.lower && result.stroke.upper===stroke.upper;
      });
      return result;
    }catch(err){
      if(retiring)throw err;
      if(lab){
        lab.captureFailure();
        if(scope)void retire('Запуск диагностики прерван');
        else {
          active=false;
          terminate();
          if(!disposed)lab.end('rejected',true);
        }
        throw err;
      }
      if(scope){
        notice(err.message);
        abandon=closing=true;
        if(sensor)civet.close();
        post({type:'halt'});
        clearInterval(interval);
        interval=setInterval(flush,1200);
        shutdownTimer=setTimeout(()=>retire('Запуск отменён. Сервер не подтвердил завершение.'),15000);
        void flush();
      }else{
        active=false;
        terminate();
      }
      throw err;
    }
  }
  async function api(path,method='GET',data,...args){
    if(retiring || disposed)throw Error(problem || 'Игра закрыта');
    if(!active){
      const result=await remote(path,method,data,...args);
      if(path==='handy' && method==='GET') handy=result;
      return result;
    }
    if(path==='live') {
      if(lab && !['pause','handy_stop','stop_session'].includes(data.action))throw Error('Команда вне сценария');
      if(failed && data.action!=='stop_session') throw Error(problem);
      return request('command',{body:data});
    }
    if(path==='handy'){
      if(lab && method==='PUT')throw Error('Ход задаётся только сценарием');
      if(method==='PUT') Object.assign(handy,await request('stroke',{stroke:data.stroke}));
      return handy;
    }
    if(path==='handy/cloud/reconnect'){
      if(lab)throw Error('Повторное подключение требует нового запуска');
      handy.connection_id=await request('reconnect',{version:data.version});
      handy.ready=true;
      return handy;
    }
    if(path==='civet/calibration/marker') return request('marker',{body:data});
    if(method==='GET' && path.startsWith('civet/calibration/')) return remote(path,method,data,...args);
    if(path.startsWith('civet')){
      if(path==='civet/disconnect') await request('lost');
      else if(method!=='GET') throw Error('Измените настройки Civet перед запуском игры');
      return request('sensor');
    }
    if(path==='settings/audio') post({type:'volume',field:data.field,value:data.value});
    return remote(path,method,data,...args);
  }
  lab?.onLoss(()=>{if(active && !disposed && !retiring)void retire('Диагностика остановлена');});
  return {get active(){return active && !preparingLab;},api,warm,start,pulse,diagnostic:lab?.metric,
    revoked(){return retire('Доступ к аккаунту отозван. Последние данные могли не сохраниться.');},
    finish(){
      closing=true;
      void flush();
      return finished;
    },
    hide(){post({type:'halt'});},
    dispose(){
      disposed=true;
      if(lab && scope){void retire('Диагностика остановлена');return;}
      if(retiring)return;
      if(!scope) terminate();
      else {
        pulse();
        post({type:'halt'});
        abandon=closing=true;
        clearTimeout(shutdownTimer);
        shutdownTimer=setTimeout(()=>retire('Вкладка закрыта'),3000);
        void flush();
      }
    }
  };
}
