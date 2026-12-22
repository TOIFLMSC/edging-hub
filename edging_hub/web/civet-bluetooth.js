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

export function civetBluetooth(account,getTicket) {
  let selected=null, link=null, expectedLink=null, generation=0;

  function disconnect(current,message) {
    if (!current || link!==current) return;
    link=null;
    clearTimeout(current.timeout);
    clearInterval(current.heartbeat);
    current.device.removeEventListener('gattserverdisconnected',current.onDrop);
    current.pressure?.removeEventListener('characteristicvaluechanged',current.onPressure);
    current.socket.close();
    if (current.device.gatt.connected) current.device.gatt.disconnect();
    current.reject(Error(message ?? 'Связь с Civet прервана'));
  }

  return {
    get expectedLink() {return expectedLink;},
    updateBinding(value) {
      if (value && expectedLink && value.split(':')[0]===expectedLink.split(':')[0]) expectedLink=value;
    },
    close() {
      generation++;
      expectedLink=null;
      disconnect(link);
    },
    async connect({reuse=false}={}) {
      if (!navigator.bluetooth) throw Error('Откройте Edging Hub в Chrome с поддержкой Web Bluetooth');
      const ticket=getTicket(), attempt=++generation;
      if (!ticket) throw Error('Подождите, пока игра восстановит соединение');
      disconnect(link);
      const device=reuse && selected ? selected : await navigator.bluetooth.requestDevice({
        filters:[{services:[service]},{name:'47L124000'}],
        optionalServices:[service,batteryService],
      });
      if (attempt!==generation || ticket!==getTicket()) throw Error('Вкладка уже отключилась от игры');
      selected=device;
      const scheme=location.protocol==='https:'?'wss:':'ws:';
      const url=scheme+'//'+location.host+'/api/civet/ws';
      const ws=account ? new WebSocket(url,'edging-hub.'+account.username) : new WebSocket(url);
      await new Promise((resolve,reject)=>{
        const current={socket:ws,device,reject};
        link=current;
        current.timeout=setTimeout(()=>disconnect(current,'Civet не подтвердил подключение'),18000);
        const live=()=>link===current && ws.readyState===WebSocket.OPEN;
        const dropped=()=>disconnect(current);
        current.onDrop=dropped;
        device.addEventListener('gattserverdisconnected',dropped);
        ws.onclose=dropped;
        ws.onerror=dropped;
        ws.onopen=()=>ws.send(JSON.stringify({ticket,device:device.id,timing:true}));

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
          // Only a diagnostic clock. The server still owns freshness and safety.
          const indicator=document.querySelector('[data-civet-motion]');
          let sequence=0, tick=performance.now(), lag=0;
          current.heartbeat=setInterval(()=>{
            const now=performance.now();
            lag=Math.max(lag,now-tick-100);
            tick=now;
          },100);
          current.onPressure=event=>{
            const now=performance.now();
            if (!live()) return;
            const queued=ws.bufferedAmount;
            // Same maximum of seven buffered 17-byte D0 packets, now with headers.
            if (queued>7*(17+19)) {
              disconnect(current,'Поток Civet задерживается');
              return;
            }
            const value=event.target.value;
            // Network byte order, paired with TIMING in civet/browser.py.
            const bytes=new Uint8Array(19+value.byteLength);
            const header=new DataView(bytes.buffer);
            header.setUint32(0,++sequence);
            header.setFloat64(4,now);
            header.setUint32(12,Math.min(0xffffffff,Math.max(lag,now-tick-100)));
            lag=0;
            header.setUint16(16,queued);
            const visible=indicator && !indicator.hidden;
            header.setUint8(18,(document.hidden?1:0) |
              (visible ? (indicator.classList.contains('fresh') ? 4 : 2) : 0));
            bytes.set(new Uint8Array(value.buffer,value.byteOffset,value.byteLength),19);
            ws.send(bytes);
          };
          notifications.addEventListener('characteristicvaluechanged',current.onPressure);
          await notifications.startNotifications();
          return readBattery(gatt);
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
