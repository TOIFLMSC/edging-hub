// One worker owns the clocks, BLE input and Cloud sender. The VPS only acknowledges batches.
const now=()=>performance.timeOrigin+performance.now();
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function deadline(seconds,at,wall){
  return {until:at+seconds*1000,wall:wall+seconds*1000};
}

export function browserSession(remote,account,ticket,audio,civet,draw,notice) {
  let worker,boot,serial=0,scope,handy,active=false,disposed=false,failed=false;
  let interval,flushing=false,pending=null,sequence=0,closing=false,abandon=false;
  let lastAck,finished,resolveFinish,problem='',sensor=false;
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
    clearInterval(interval);
    worker?.terminate();
    worker=boot=null;
    for (const call of waiting.values()) call.reject(Error('Игра остановлена'));
    waiting.clear();
  }
  function pulse(){
    post({type:'pulse',visible:!disposed && !document.hidden,at:now(),sound:audio()});
  }
  function warm(){
    if (!boot) {
      worker=new Worker('/session-worker.js');
      worker.onerror=()=>{
        problem='Движок остановлен. Проверьте остановку Handy перед новым запуском.';
        failed=true;
        notice(problem);
        terminate();
      };
      worker.onmessage=({data})=>{
        if(data.id){
          const call=waiting.get(data.id);
          waiting.delete(data.id);
          if(data.error)call?.reject(Error(data.error));
          else call?.resolve(data.value);
        } else if(data.expired || data.fatal){
          failed=true;
          problem=data.expired?'Время подключения истекло. Завершите сессию.':'Ошибка движка. Проверьте остановку Handy.';
          notice(problem);
        } else if (data.frame && !disposed){
          const f=data.frame;
          f.browser_local=true;
          f.browser_network=now()-lastAck;
          f.storage_message=problem || (f.browser_network>4000?'Игра идёт локально · ждём сохранения на сервере':f.storage_message);
          draw(f,data.at-performance.timeOrigin);
        }
      };
      boot=request('boot',{username:account?.username});
      boot.catch(()=>terminate());
    }
    return boot;
  }
  async function flush(){
    if(flushing || !scope) return;
    flushing=true;
    try{
      do{
        if(!pending) {
          if(!chunks.length){
            const {rows,events,...snapshot}=await request('snapshot');
            // Large BLE backlogs must fit through the reverse proxy, including after a lost ACK.
            do{
              const batch={...snapshot,rows:rows.splice(0,100),events:events.splice(0,100)};
              chunks.push({...batch,more:Boolean(rows.length || events.length)});
            }while(rows.length || events.length);
          }
          pending={...chunks.shift(),...scope,seq:++sequence,ticket:ticket(),abandon};
        }
        const at=now(), wall=Date.now();
        const ack=await remote('browser/sync','POST',pending,undefined,AbortSignal.timeout(10000));
        if(ack.seq!==pending.seq) throw Error('Неверный номер пакета');
        const unconfirmed=pending.unconfirmed;
        pending=null;
        if(ack.closed) {
          scope=null;
          terminate();
          resolveFinish();
          if(unconfirmed)window.alert('Облако не подтвердило остановку Handy. Проверьте устройство перед следующей игрой.');
          if(abandon) active=false;
          return;
        }
        lastAck=at;
        post({type:'lease',...deadline(ack.lease,at,wall)});
        if(closing && !abandon) await delay(200);
      }while(chunks.length || (closing && scope && !abandon && now()-lastAck<2000));
    }catch(err){
      if([401,403,409,413,422].includes(err.status)){
        failed=true;
        post({type:'halt'});
        problem='Сохранение отклонено. Игра приостановлена. '+err.message;
        notice(problem);
      }else if(closing) notice('Ждём подтверждение сохранения. Оставьте вкладку открытой.');
    }finally{flushing=false;}
  }
  async function start(body){
    if(active || disposed)throw Error('Сессия уже запущена');
    active=true;
    sequence=0;
    abandon=closing=failed=false;
    problem='';
    finished=new Promise(resolve=>{resolveFinish=resolve;});
    try{
      notice('Подготовка игры в браузере…');
      await warm();
      if(disposed) throw Error('Запуск отменён');
      const at=now(),wall=Date.now();
      const spec=await remote('browser/start','POST',body);
      scope={game:spec.game,access:spec.access};
      sensor=Boolean(spec.sensor);
      lastAck=at;
      await request('reserve',{spec,...deadline(spec.lease,at,wall),tokenEnd:at+spec.token_seconds*1000-30000});
      if(disposed) throw Error('Запуск отменён');
      pulse();
      interval=setInterval(()=>{
        pulse();
        if(now()-lastAck>=1000) void flush();
      },100);
      if(sensor) civet.handoff(bytes=>post({type:'sample',bytes,at:now()}),
        ()=>post({type:'lost'}),()=>post({type:'attach'}));
      await request('prepare');
      if(disposed || document.hidden || failed) throw Error('Запуск отменён');
      pulse();
      return await request('command',{body});
    }catch(err){
      if(scope){
        notice(err.message);
        abandon=closing=true;
        if(sensor)civet.close();
        post({type:'halt'});
        clearInterval(interval);
        interval=setInterval(flush,1200);
        void flush();
      }else{
        active=false;
        terminate();
      }
      throw err;
    }
  }
  async function api(path,method='GET',data,...args){
    if(!active){
      const result=await remote(path,method,data,...args);
      if(path==='handy' && method==='GET') handy=result;
      return result;
    }
    if(path==='live') {
      if(failed && data.action!=='stop_session') throw Error(problem);
      return request('command',{body:data});
    }
    if(path==='handy'){
      if(method==='PUT') Object.assign(handy,await request('stroke',{stroke:data.stroke}));
      return handy;
    }
    if(path==='handy/cloud/reconnect'){
      handy.connection_id=await request('reconnect',{version:data.version});
      handy.ready=true;
      return handy;
    }
    if(path==='civet/calibration/marker') return request('marker',{body:data});
    if(path.startsWith('civet')){
      if(path==='civet/disconnect') await request('lost');
      else if(method!=='GET') throw Error('Измените настройки Civet перед запуском игры');
      return request('sensor');
    }
    if(path==='settings/audio') post({type:'volume',field:data.field,value:data.value});
    return remote(path,method,data,...args);
  }
  return {get active(){return active;},api,warm,start,pulse,
    finish(){
      closing=true;
      void flush();
      return finished;
    },
    hide(){post({type:'halt'});},
    dispose(){
      disposed=true;
      if(!active) terminate();
      else if(scope){
        pulse();
        post({type:'halt'});
        abandon=closing=true;
        void flush();
      }
    }
  };
}
