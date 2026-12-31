import {civetLocal} from './civet-local.js';
import {selectCivet} from './civet-device.js';

export function civetBluetooth(account,getTicket,changed) {
  let selected=null, link=null, expectedLink=null, generation=0;
  let handover=null, closing=Promise.resolve(true);

  function closeSocket(current) {
    if (current.closing) return current.closing;
    const ws=current.socket;
    ws.onmessage=ws.onopen=null;
    if (ws.readyState===undefined || ws.readyState===WebSocket.CLOSED)
      return Promise.resolve(true);
    current.closing=new Promise(resolve=>{
      const timeout=setTimeout(()=>done(false),3000);
      function done(clean) {
        clearTimeout(timeout);
        ws.onclose=ws.onerror=null;
        resolve(clean);
      }
      ws.onclose=event=>done(event?.wasClean!==false);
      ws.onerror=()=>done(false);
      try {
        ws.close();
        if (ws.readyState===WebSocket.CLOSED) done(true);
      } catch { done(false); }
    });
    return current.closing;
  }

  function disconnect(current,message) {
    if (!current || link!==current) return;
    link=null;
    current.lost?.();
    current.local.close();
    changed();
    clearTimeout(current.timeout);
    clearInterval(current.heartbeat);
    const released=current.lease.release();
    closing=Promise.all([closeSocket(current),released]).then(results=>results.every(ok=>ok!==false));
    current.reject(Error(message ?? 'Связь с Civet прервана'));
  }

  return {
    handoff(sink,lost,attach) {
      if (!link || !link.local.active || link.local.status!=='streaming') throw Error('Дождитесь свежих данных Civet');
      handover={sink,lost,attach};
      link.lost=lost;
      link.local.setSink(sink);
      closeSocket(link);
    },
    get local(){return link?.local;},
    get expectedLink() {return expectedLink;},
    updateBinding(value) {
      if (value && expectedLink && value.split(':')[0]===expectedLink.split(':')[0]) expectedLink=value;
    },
    close() {
      generation++;
      expectedLink=null;
      disconnect(link);
      return closing;
    },
    reset(){
      handover=null;
      return this.close();
    },
    async connect({reuse=false,automatic=false}={}) {
      if (automatic && link) return true;
      const ticket=getTicket(), attempt=++generation;
      if (!ticket) throw Error('Подождите, пока игра восстановит соединение');
      disconnect(link);
      const connection=await selectCivet(account,(reuse || handover) ? selected : null,automatic);
      if (!connection) return false;
      if (attempt!==generation || ticket!==getTicket()) throw Error('Вкладка уже отключилась от игры');
      const {device}=connection;
      selected=device;
      const scheme=location.protocol==='https:'?'wss:':'ws:';
      const url=scheme+'//'+location.host+'/api/civet/ws';
      const ws=handover?{bufferedAmount:0,close(){}}:
        account ? new WebSocket(url,'edging-hub.'+account.username) : new WebSocket(url);
      await new Promise((resolve,reject)=>{
        const current={socket:ws,reject,local:civetLocal(ws,changed)};
        if (handover) current.closing=closing;
        const dropped=()=>disconnect(current);
        try {
          current.lease=connection.claim(dropped);
        } catch (error) {
          ws.close();
          reject(error);
          return;
        }
        link=current;
        const stage=name=>{if(link===current)account?.diagnostic?.stage(name);};
        stage('civet_socket');
        current.timeout=setTimeout(()=>disconnect(current,'Не удалось подтвердить запуск потока Civet'),18000);
        const live=()=>link===current && (current.lost || ws.readyState===WebSocket.OPEN);
        ws.onclose=event=>{
          current.closing=Promise.resolve(event?.wasClean!==false);
          dropped();
        };
        ws.onerror=()=>{
          current.closing=Promise.resolve(false);
          ws.onclose=ws.onerror=null;
          ws.close();
          dropped();
        };
        ws.onopen=()=>{
          stage('civet_server');
          ws.send(JSON.stringify({ticket,device:device.id,timing:true,local:true}));
        };

        function openGatt() {
          // During a local game notifications go straight to the worker.
          const indicator=document.querySelector('[data-civet-motion]');
          let tick=performance.now(), lag=0;
          current.heartbeat=setInterval(()=>{
            const now=performance.now();
            lag=Math.max(lag,now-tick-100);
            tick=now;
            changed();
          },100);
          return current.lease.start(event=>{
            const now=performance.now();
            if (!live()) return;
            const visible=indicator && !indicator.hidden;
            current.local.push(event.target.value,now,Math.max(lag,now-tick-100),(document.hidden?1:0) |
              (visible ? (indicator.classList.contains('fresh') ? 4 : 2) : 0));
            lag=0;
          });
        }
        if(handover){
          current.lost=handover.lost;
          current.local.setSink(handover.sink);
          openGatt().then(async()=>{
            if(!live())return;
            const value=new Uint8Array(17);
            value.set([0x50,1,0xd0]);
            await current.lease.write(value);
            if(!live())return;
            handover.attach();
            expectedLink='local:0';
            clearTimeout(current.timeout);
            resolve();
          }).catch(()=>disconnect(current,'Не удалось восстановить поток Civet'));
          return;
        }
        ws.onmessage=async event=>{
          if (!live()) return;
          const frame=JSON.parse(event.data);
          if (frame.type==='ready') {
            expectedLink=frame.link_id;
            clearTimeout(current.timeout);
            resolve();
          } else if (frame.type==='error') {
            disconnect(current,frame.message || 'Не удалось подключить Civet');
          } else if (frame.type==='open' || frame.type==='write') {
            try {
              const reply={id:frame.id,ok:true};
              if (frame.type==='open') {
                stage('civet_notify');
                reply.battery=await openGatt();
              } else {
                stage('civet_write');
                const value=Uint8Array.from(frame.data);
                if (value[0]===0x66) current.local.clear();
                await current.lease.write(value);
              }
              if (live()) {
                stage('civet_server');
                ws.send(JSON.stringify(reply));
              }
            } catch (error) {
              disconnect(current,error.message);
            }
          }
        };
      });
      return true;
    },
  };
}
