module.exports=()=>{
  let timer=null, choices=0, reading=790;
  const send=WebSocket.prototype.send;
  let stalled=false;
  const pending=[];
  WebSocket.prototype.send=function(payload){
    if (stalled && this.url.endsWith('/api/civet/ws') && typeof payload!=='string') {
      pending.push([this,payload]);
      return;
    }
    send.call(this,payload);
  };
  const writes=[];
  const notifications=new EventTarget();
  notifications.startNotifications=async()=>notifications;
  const reader={readValue:async()=>new DataView(Uint8Array.of(72).buffer)};
  const device=new EventTarget();
  const writer={properties:{writeWithoutResponse:true}, async writeValueWithoutResponse(bytes) {
    writes.push(Array.from(bytes));
    if (bytes[0]!==80) return;
    clearInterval(timer);
    if (bytes[2]===208) {
      timer=setInterval(()=>{
        const data=Uint8Array.of(208,1,0,0,0,0,0,0,22,3,0,0,0,0,0,0,0);
        notifications.value=new DataView(data.buffer);
        notifications.value.setInt16(8,reading,true);
        notifications.dispatchEvent(new Event('characteristicvaluechanged'));
      },100);
    }
  }};
  device.id='fixture-web-bluetooth';
  device.gatt={
    connected:false,
    async connect() {this.connected=true;return this;},
    disconnect() {
      clearInterval(timer);
      if (!this.connected) return;
      this.connected=false;
      device.dispatchEvent(new Event('gattserverdisconnected'));
    },
    async getPrimaryService() {
      return {async getCharacteristic(uuid) {
        if (uuid.includes('150a')) return writer;
        if (uuid.includes('150b')) return notifications;
        return reader;
      }};
    },
  };
  Object.defineProperty(navigator,'bluetooth',{value:{async getDevices(){return [device];},async requestDevice(options) {
    if (!options.filters.some(filter=>filter.name==='47L124000')) throw Error('Missing Civet filter');
    choices++;
    return device;
  }},configurable:true});
  globalThis.civetBluetoothFixture={writes,get choices(){return choices;},get connected(){return device.gatt.connected;},
    set(value){reading=value;}, stall(){stalled=true;},
    release(){stalled=false;for(const [ws,data] of pending.splice(0)) send.call(ws,data);},
    stopSamples:()=>clearInterval(timer),drop:()=>device.gatt.disconnect()};
};
