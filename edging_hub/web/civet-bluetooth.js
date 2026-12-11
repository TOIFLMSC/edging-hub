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
        ws.onopen=()=>ws.send(JSON.stringify({ticket,device:device.id}));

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
          current.onPressure=event=>{
            if (!live()) return;
            if (ws.bufferedAmount>128) {
              disconnect(current,'Поток Civet задерживается');
              return;
            }
            const value=event.target.value;
            ws.send(value.buffer.slice(value.byteOffset,value.byteOffset+value.byteLength));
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
