import {civetLocal} from './civet-local.js';

const service='0000180c-0000-1000-8000-00805f9b34fb';
const command='0000150a-0000-1000-8000-00805f9b34fb';
const pressure='0000150b-0000-1000-8000-00805f9b34fb';
const batteryService='0000180a-0000-1000-8000-00805f9b34fb';
const batteryCharacteristic='00001500-0000-1000-8000-00805f9b34fb';

async function readBattery(gatt) {
  try {
    const deviceInfo=await gatt.getPrimaryService(batteryService);
    const characteristic=await deviceInfo.getCharacteristic(batteryCharacteristic);
    const data=await characteristic.readValue();
    if (data.byteLength===1 && data.getUint8(0)<=100) return data.getUint8(0);
  } catch { /* Optional on some devices. */ }
  return null;
}

export function civetBluetooth(account,getTicket,changed) {
  let selected=null, link=null, expectedLink=null, generation=0;
  let handover=null;

  function disconnect(current,message) {
    if (!current || link!==current) return;
    link=null;
    current.lost?.();
    current.local.close();
    changed();
    clearTimeout(current.timeout);
    clearInterval(current.heartbeat);
    current.device.removeEventListener('gattserverdisconnected',current.onDrop);
    current.pressure?.removeEventListener('characteristicvaluechanged',current.onPressure);
    current.socket.close();
    if (current.device.gatt.connected) current.device.gatt.disconnect();
    current.reject(Error(message ?? 'Связь с Civet прервана'));
  }

  return {
    handoff(sink,lost,attach) {
      if (!link || !link.local.active || link.local.status!=='streaming') throw Error('Дождитесь свежих данных Civet');
      handover={sink,lost,attach};
      link.lost=lost;
      link.local.setSink(sink);
      link.socket.onclose=link.socket.onerror=link.socket.onmessage=null;
      link.socket.close();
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
    },
    reset(){
      handover=null;
      this.close();
    },
    async connect({reuse=false}={}) {
      if (!navigator.bluetooth) throw Error('Откройте Edging Hub в Chrome с поддержкой Web Bluetooth');
      const ticket=getTicket(), attempt=++generation;
      if (!ticket) throw Error('Подождите, пока игра восстановит соединение');
      disconnect(link);
      const device=(reuse || handover) && selected ? selected : await navigator.bluetooth.requestDevice({
        filters:[{services:[service]},{name:'47L124000'}],
        optionalServices:[service,batteryService],
      });
      if (attempt!==generation || ticket!==getTicket()) throw Error('Вкладка уже отключилась от игры');
      selected=device;
      const scheme=location.protocol==='https:'?'wss:':'ws:';
      const url=scheme+'//'+location.host+'/api/civet/ws';
      const ws=handover?{bufferedAmount:0,close(){}}:
        account ? new WebSocket(url,'edging-hub.'+account.username) : new WebSocket(url);
      await new Promise((resolve,reject)=>{
        const current={socket:ws,device,reject,local:civetLocal(ws,changed)};
        link=current;
        current.timeout=setTimeout(()=>disconnect(current,'Civet не подтвердил подключение'),18000);
        const live=()=>link===current && (current.lost || ws.readyState===WebSocket.OPEN);
        const dropped=()=>disconnect(current);
        current.onDrop=dropped;
        device.addEventListener('gattserverdisconnected',dropped);
        ws.onclose=dropped;
        ws.onerror=dropped;
        ws.onopen=()=>ws.send(JSON.stringify({ticket,device:device.id,timing:true,local:true}));

        async function openGatt() {
          const gatt=await device.gatt.connect();
          if (!live()) {
            if (link?.device!==device) gatt.disconnect();
            return null;
          }
          const civet=await gatt.getPrimaryService(service);
          current.writer=await civet.getCharacteristic(command);
          if (!current.writer.properties.writeWithoutResponse && !current.writer.properties.write)
            throw Error('Civet не поддерживает запись команд');
          const notifications=await civet.getCharacteristic(pressure);
          if (!live()) return null;
          current.pressure=notifications;
          // During a local game notifications go straight to the worker.
          const indicator=document.querySelector('[data-civet-motion]');
          let tick=performance.now(), lag=0;
          current.heartbeat=setInterval(()=>{
            const now=performance.now();
            lag=Math.max(lag,now-tick-100);
            tick=now;
            changed();
          },100);
          current.onPressure=event=>{
            const now=performance.now();
            if (!live()) return;
            const visible=indicator && !indicator.hidden;
            current.local.push(event.target.value,now,Math.max(lag,now-tick-100),(document.hidden?1:0) |
              (visible ? (indicator.classList.contains('fresh') ? 4 : 2) : 0));
            lag=0;
          };
          notifications.addEventListener('characteristicvaluechanged',current.onPressure);
          await notifications.startNotifications();
          return readBattery(gatt);
        }
        if(handover){
          current.lost=handover.lost;
          current.local.setSink(handover.sink);
          openGatt().then(async()=>{
            if(!live())return;
            const value=new Uint8Array(17);
            value.set([0x50,1,0xd0]);
            if(current.writer.properties.writeWithoutResponse)await current.writer.writeValueWithoutResponse(value);
            else await current.writer.writeValueWithResponse(value);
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
                reply.battery=await openGatt();
              } else {
                const value=Uint8Array.from(frame.data);
                if (value[0]===0x66) current.local.clear();
                if (current.writer.properties.writeWithoutResponse)
                  await current.writer.writeValueWithoutResponse(value);
                else await current.writer.writeValueWithResponse(value);
              }
              if (live()) ws.send(JSON.stringify(reply));
            } catch (error) {
              disconnect(current,error.message);
            }
          }
        };
      });
    },
  };
}
