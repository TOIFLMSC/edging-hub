const service='0000180c-0000-1000-8000-00805f9b34fb';
const command='0000150a-0000-1000-8000-00805f9b34fb';
const pressure='0000150b-0000-1000-8000-00805f9b34fb';
const batteryService='0000180a-0000-1000-8000-00805f9b34fb';
const batteryCharacteristic='00001500-0000-1000-8000-00805f9b34fb';

function chooseDevice() {
  if (!navigator.bluetooth) throw Error('Откройте Edging Hub в Chrome с поддержкой Web Bluetooth');
  return navigator.bluetooth.requestDevice({
    filters:[{services:[service]},{name:'47L124000'}],
    optionalServices:[service,batteryService],
  });
}

async function readBattery(gatt) {
  try {
    const deviceInfo=await gatt.getPrimaryService(batteryService);
    const characteristic=await deviceInfo.getCharacteristic(batteryCharacteristic);
    const data=await characteristic.readValue();
    if (data.byteLength===1 && data.getUint8(0)<=100) return data.getUint8(0);
  } catch { /* Optional on some devices. */ }
  return null;
}

// An account owns the GATT connection. Only one scenario at a time owns the
// pressure stream, and its stop must finish before the next subscription.
const releases=new WeakMap();
function lockDevice(device) {
  if (!navigator.locks) return null;
  const held=Promise.withResolvers();
  const released=Promise.withResolvers();
  const done=navigator.locks.request('edging-hub-civet:'+device.id,{mode:'exclusive',ifAvailable:true},lock=>{
    if (!lock) {
      held.reject(Error('Civet уже подключён в другой вкладке'));
      return;
    }
    held.resolve();
    return released.promise;
  }).catch(held.reject);
  return {ready:held.promise,release(){
    released.resolve();
    releases.set(device,done);
    done.then(()=>{if (releases.get(device)===done) releases.delete(device);});
  }};
}

function connection(device,onLoss) {
  let writer, notifications, owner, closed=false, lock, ownsGatt=false;
  let queue=Promise.resolve();
  const enqueue=action=>{
    const result=queue.then(action);
    queue=result.catch(()=>{});
    return result;
  };
  const write=value=>writer.properties.writeWithoutResponse
    ? writer.writeValueWithoutResponse(value) : writer.writeValueWithResponse(value);
  const dropped=()=>close(true);
  const disconnected=()=>{if (!device.gatt.connected) dropped();};
  function close(lost=false) {
    if (closed) return;
    closed=true;
    device.removeEventListener('gattserverdisconnected',disconnected);
    owner?.release();
    if (ownsGatt && device.gatt.connected) device.gatt.disconnect();
    lock?.release();
    if (lost) onLoss?.();
  }
  async function open() {
    await releases.get(device);
    if (closed) return;
    lock=lockDevice(device);
    await lock?.ready;
    if (closed) return;
    ownsGatt=true;
    device.addEventListener('gattserverdisconnected',disconnected);
    const gatt=await device.gatt.connect();
    if (closed) {
      gatt.disconnect();
      throw Error('Подключение отменено');
    }
    const civet=await gatt.getPrimaryService(service);
    writer=await civet.getCharacteristic(command);
    if (!writer.properties.writeWithoutResponse && !writer.properties.write)
      throw Error('Civet не поддерживает запись команд');
    notifications=await civet.getCharacteristic(pressure);
    if (closed || !gatt.connected) throw Error('Связь с Civet прервана');
  }
  function claim(onDrop) {
    if (closed || owner) throw Error('Civet уже используется или отключён');
    let listener, reporting=false;
    const current={
      start(onPressure) {
        return enqueue(async()=>{
          if (owner!==current) return;
          if (!writer) await open();
          if (owner!==current) return;
          listener=event=>{if (reporting && owner===current) onPressure(event);};
          notifications.addEventListener('characteristicvaluechanged',listener);
          await notifications.startNotifications();
          if (owner===current) return readBattery(device.gatt);
        });
      },
      write(value) {
        return enqueue(async()=>{
          if (owner!==current) return;
          if (value[0]===0x50) reporting=value[2]===0xd0;
          await write(value);
        });
      },
      release() {
        if (owner!==current) return;
        owner=null;
        if (listener) notifications.removeEventListener('characteristicvaluechanged',listener);
        if (!onLoss) close();
        else if (listener && !closed) {
          return enqueue(async()=>{
            if (closed) return false;
            if (reporting) {
              const stop=new Uint8Array(17);
              stop.set([0x50,1,0]);
              await write(stop);
            }
            await notifications.stopNotifications?.();
            return !closed;
          }).catch(()=>{dropped();return false;});
        }
        if (closed) onDrop();
      },
    };
    owner=current;
    return current;
  }
  return {device,open,claim,close};
}

let username=null, remembered=null, active=null, pending=null;
let state='disconnected', message='';
const subscribers=new Set();
const storageKey=()=> 'edging-hub.civet.'+username;
if (typeof window!=='undefined') window.addEventListener('storage',event=>{
  if (!username || (event.key!==null && event.key!==storageKey())) return;
  if (event.newValue!==remembered) {
    remembered=event.newValue;
    disconnect();
  }
});
function notify(next,detail='') {
  state=next;
  message=detail;
  for (const callback of subscribers) callback({state,message});
}
function remember(id) {
  remembered=id;
  try {
    if (id) localStorage.setItem(storageKey(),id);
    else localStorage.removeItem(storageKey());
  } catch { /* Storage may be unavailable. Keep the selection in this tab. */ }
}
function disconnect() {
  pending?.close?.();
  pending=null;
  active?.close();
  active=null;
  notify('disconnected');
}
async function connect(restore,selected=null) {
  if (!username || pending || (restore && !remembered)) return false;
  if (active) return true;
  const attempt={};
  pending=attempt;
  notify('connecting');
  let timeout;
  try {
    let device=selected;
    if (restore && !device) {
      const devices=await navigator.bluetooth?.getDevices?.();
      device=devices?.find(item=>item.id===remembered);
      if (!device) throw Error('Выберите Civet заново в этом браузере');
    } else if (!device) {
      device=await chooseDevice();
    }
    if (pending!==attempt) return false;
    const link=connection(device,()=>{
      if (active!==link) return;
      active=null;
      notify('lost','Связь с Civet прервана');
    });
    attempt.close=link.close;
    await Promise.race([link.open(),new Promise((_,reject)=>{
      timeout=setTimeout(()=>reject(Error('Civet не подтвердил подключение')),18000);
    })]);
    if (pending!==attempt) return false;
    pending=null;
    active=link;
    remember(device.id);
    notify('connected');
    return true;
  } catch (error) {
    if (pending!==attempt) return false;
    attempt.close?.();
    pending=null;
    if (error.name==='NotFoundError') notify('disconnected','Выбор Civet отменён');
    else notify('error',error.message || 'Не удалось подключить Civet');
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

export const civetDevice={
  setAccount(account) {
    const next=account?.username ?? null;
    if (username===next) return;
    username=next;
    remembered=null;
    if (username) {
      try { remembered=localStorage.getItem(storageKey()); } catch { /* Private browser. */ }
    }
    disconnect();
  },
  get state(){return state;},
  get remembered(){return Boolean(remembered);},
  subscribe(callback) {
    subscribers.add(callback);
    callback({state,message});
    return ()=>subscribers.delete(callback);
  },
  connect:()=>connect(false),
  restore:()=>connect(true),
  disconnect,
  forget() {
    if (username) remember(null);
    disconnect();
  },
};

export async function selectCivet(account,selected,automatic) {
  const matches=username && account?.username===username;
  if (matches && active) return active;
  if (automatic) return null;
  if (matches && pending) throw Error('Дождитесь подключения Civet');
  if (matches && state==='lost' && selected?.id===remembered) {
    if (await connect(true,selected)) return active;
    throw Error(message || 'Связь с Civet прервана');
  }
  return connection(selected ?? await chooseDevice());
}
