const {test}=require('node:test');
const assert=require('node:assert/strict');
const {getEventListeners}=require('node:events');

const alice={username:'alice'}, bob={username:'bob'};
const tick=()=>new Promise(resolve=>setImmediate(resolve));

function sensor(id) {
  const device=new EventTarget(), pressure=new EventTarget(), writes=[];
  let connections=0,subscriptions=0;
  pressure.startNotifications=async()=>{subscriptions++;};
  pressure.stopNotifications=async()=>{subscriptions--;};
  const writer={properties:{writeWithoutResponse:true},async writeValueWithoutResponse(value){
    writes.push(Array.from(value));
  }};
  const battery={readValue:async()=>new DataView(Uint8Array.of(72).buffer)};
  device.id=id;
  device.gatt={
    connected:false,
    async connect(){connections++;this.connected=true;return this;},
    disconnect(){
      if (!this.connected) return;
      this.connected=false;
      device.dispatchEvent(new Event('gattserverdisconnected'));
    },
    async getPrimaryService(){
      return {getCharacteristic:async uuid=>uuid.includes('150a')?writer:uuid.includes('150b')?pressure:battery};
    },
  };
  return {device,pressure,writes,get connections(){return connections;},get subscriptions(){return subscriptions;},
    sample(){
      pressure.value=new DataView(new ArrayBuffer(17));
      pressure.value.setUint8(0,0xd0);
      pressure.value.setInt16(8,790,true);
      pressure.dispatchEvent(new Event('characteristicvaluechanged'));
    }};
}

async function fixture(t) {
  const {civetDevice}=await import('../edging_hub/web/civet-device.js');
  const {civetBluetooth}=await import('../edging_hub/web/civet-bluetooth.js');
  const first=sensor('first'), other=sensor('other'), storage=new Map(), sockets=[];
  const bluetooth={
    choices:0,
    async requestDevice(){this.choices++;return first.device;},
    async getDevices(){return [other.device,first.device];},
  };
  const mock={
    localStorage:{getItem:key=>storage.get(key),setItem:(key,id)=>storage.set(key,id),removeItem:key=>storage.delete(key)},
    document:{hidden:false,querySelector:()=>null},
    location:{protocol:'https:',host:'test.invalid'},
    WebSocket:class {
      static OPEN=1;
      static CLOSED=3;
      bufferedAmount=0;
      readyState=1;
      sent=[];
      constructor(url,protocol){
        this.protocol=protocol;
        sockets.push(this);
        queueMicrotask(()=>this.onopen?.());
      }
      send(data){
        this.sent.push(data);
        if (typeof data!=='string') return;
        const frame=JSON.parse(data);
        if (frame.ticket) this.receive({type:'open',id:1});
        if (frame.id===1) this.receive({type:'write',id:2,data:[0x50,1,0xd0,...Array(14).fill(0)]});
        if (frame.id===2) this.receive({type:'ready',link_id:'fixture:0'});
      }
      receive(frame){queueMicrotask(()=>this.onmessage?.({data:JSON.stringify(frame)}));}
      close(){this.readyState=3;this.onclose?.();}
    },
  };
  const original=globalThis.WebSocket;
  Object.assign(globalThis,mock);
  Object.defineProperty(navigator,'bluetooth',{value:bluetooth,configurable:true});
  const games=[];
  const game=(account=alice)=>{
    const instance=civetBluetooth(account,()=>'ticket',()=>{});
    games.push(instance);
    return instance;
  };
  t.after(()=>{
    games.forEach(instance=>instance.reset());
    civetDevice.setAccount(null);
    delete navigator.bluetooth;
    for(const key of Object.keys(mock)) delete globalThis[key];
    globalThis.WebSocket=original;
  });
  civetDevice.setAccount(alice);
  return {civetDevice,first,other,bluetooth,sockets,game};
}

test('account connection survives game and diagnostic cleanup, with a fresh stream per run',async t=>{
  const {civetDevice,first,bluetooth,sockets,game}=await fixture(t);
  const states=[];
  const unsubscribe=civetDevice.subscribe(({state})=>states.push(state));
  assert.equal(await civetDevice.connect(),true);
  assert.equal(civetDevice.remembered,true);
  assert.deepEqual(states,['disconnected','connecting','connected']);
  assert.equal(first.subscriptions,0);
  assert.deepEqual(first.writes,[]);
  const play=game();
  await play.connect({automatic:true});
  assert.equal(sockets[0].protocol,'edging-hub.alice');
  assert.equal(JSON.parse(sockets[0].sent[1]).battery,72);
  const local=play.local;
  first.sample();
  assert.equal(local.sample.pressure_kpa,7.9);
  play.close();
  assert.equal(sockets[0].readyState,3);
  assert.equal(local.sample,null);
  assert.equal(local.samples.length,0);
  assert.equal(getEventListeners(first.pressure,'characteristicvaluechanged').length,0);
  first.sample();
  const diagnostic=game();
  await diagnostic.connect();
  assert.equal(diagnostic.local.sample,null);
  assert.equal(diagnostic.local.status,'waiting');
  assert.deepEqual(first.writes.map(value=>value[2]),[0xd0,0,0xd0]);
  assert.deepEqual(first.writes[1],[0x50,1,0,...Array(14).fill(0)]);
  assert.equal(first.subscriptions,1);
  assert.equal(first.connections,1);
  assert.equal(bluetooth.choices,1);
  diagnostic.reset();
  await tick();
  assert.equal(first.subscriptions,0);
  assert.equal(first.device.gatt.connected,true);
  unsubscribe();
  civetDevice.disconnect();
  assert.equal(first.device.gatt.connected,false);
  assert.equal(civetDevice.remembered,true);
  assert.equal(states.at(-1),'connected');
  assert.equal(await game().connect({automatic:true}),false);
});

test('restore requires an exact per-account ID and never opens the chooser',async t=>{
  const {civetDevice,first,other,bluetooth,game}=await fixture(t);
  assert.equal(await civetDevice.connect(),true);
  const play=game();
  await play.connect();
  civetDevice.setAccount(bob);
  assert.equal(play.local,undefined);
  assert.equal(first.device.gatt.connected,false);
  assert.equal(civetDevice.remembered,false);
  assert.equal(await civetDevice.restore(),false);
  assert.equal(await game(bob).connect({automatic:true}),false);
  civetDevice.setAccount(alice);
  assert.equal(civetDevice.remembered,true);
  const getDevices=bluetooth.getDevices;
  delete bluetooth.getDevices;
  assert.equal(await civetDevice.restore(),false);
  bluetooth.getDevices=async()=>[other.device];
  assert.equal(await civetDevice.restore(),false);
  assert.equal(other.connections,0);
  bluetooth.getDevices=getDevices;
  assert.equal(await civetDevice.restore(),true);
  assert.equal(first.connections,2);
  assert.equal(bluetooth.choices,1);
  civetDevice.forget();
  civetDevice.setAccount(null);
  civetDevice.setAccount(alice);
  assert.equal(civetDevice.remembered,false);
  assert.equal(await civetDevice.restore(),false);
});

test('a delayed picker or a pending GATT connection cannot survive logout',async t=>{
  const {civetDevice,first,bluetooth}=await fixture(t);
  const picker=Promise.withResolvers();
  bluetooth.requestDevice=()=>picker.promise;
  const pending=civetDevice.connect();
  civetDevice.setAccount(bob);
  picker.resolve(first.device);
  assert.equal(await pending,false);
  assert.equal(first.connections,0);
  const gate=Promise.withResolvers();
  const connect=first.device.gatt.connect.bind(first.device.gatt);
  first.device.gatt.connect=async()=>{await gate.promise;return connect();};
  const opening=civetDevice.connect();
  await tick();
  civetDevice.setAccount(null);
  gate.resolve();
  assert.equal(await opening,false);
  assert.equal(first.device.gatt.connected,false);
  assert.equal(civetDevice.state,'disconnected');
  assert.equal(civetDevice.remembered,false);
});

test('handoff reports loss and reconnects the selected GATT without a second picker or socket',async t=>{
  const {civetDevice,first,bluetooth,game,sockets}=await fixture(t);
  await civetDevice.connect();
  const play=game(), samples=[];
  await play.connect();
  first.sample();
  assert.throws(()=>play.handoff(),/свежих данных/);
  let lost=0, attached=0;
  const now=performance.now;
  let time=performance.now();
  performance.now=()=>time;
  t.after(()=>{performance.now=now;});
  for (let n=0;n<5;n++){time+=100;first.sample();}
  play.handoff(value=>samples.push(value),()=>lost++,()=>attached++);
  assert.equal(sockets[0].readyState,3);
  first.sample();
  assert.equal(samples.length,1);
  first.device.gatt.disconnect();
  assert.equal(lost,1);
  assert.equal(civetDevice.state,'lost');
  assert.equal(play.local,undefined);
  await play.connect({reuse:true});
  assert.equal(attached,1);
  assert.equal(play.expectedLink,'local:0');
  assert.equal(play.local.sample,null);
  assert.equal(bluetooth.choices,1);
  assert.equal(sockets.length,1);
  assert.equal(civetDevice.state,'connected');
  first.device.dispatchEvent(new Event('gattserverdisconnected'));
  assert.equal(civetDevice.state,'connected');
  first.sample();
  assert.equal(samples.length,2);
  assert.equal(await play.reset(),true);
  await tick();
  assert.equal(first.device.gatt.connected,true);
});

test('ordinary game picker and reconnect still own and close their GATT',async t=>{
  const {civetDevice,first,bluetooth,game}=await fixture(t);
  const play=game();
  assert.equal(await play.connect({automatic:true}),false);
  await play.connect();
  assert.equal(civetDevice.remembered,false);
  first.device.gatt.disconnect();
  assert.equal(play.local,undefined);
  await play.connect({reuse:true});
  assert.equal(bluetooth.choices,1);
  assert.equal(first.connections,2);
  play.close();
  assert.equal(first.device.gatt.connected,false);
});

test('the next subscription waits for a delayed stop and never sees the old listener',async t=>{
  const {civetDevice,first,game}=await fixture(t);
  await civetDevice.connect();
  const play=game(), stop=Promise.withResolvers();
  await play.connect();
  const stopNotifications=first.pressure.stopNotifications;
  first.pressure.stopNotifications=async()=>{await stop.promise;await stopNotifications();};
  play.close();
  const next=game();
  const connecting=next.connect({automatic:true});
  await tick();
  assert.equal(first.subscriptions,1);
  assert.equal(getEventListeners(first.pressure,'characteristicvaluechanged').length,0);
  assert.equal(first.writes.length,2);
  first.sample();
  assert.equal(next.local.sample,null);
  stop.resolve();
  await connecting;
  assert.equal(first.subscriptions,1);
  assert.equal(next.local.sample,null);
  first.sample();
  assert.equal(next.local.sample.pressure_kpa,7.9);
});

test('an exclusive lock protects the device from competing restore and one-shot connections',async t=>{
  const {civetDevice,first,game}=await fixture(t);
  const {civetDevice:tab}=await import('../edging_hub/web/civet-device.js?other-tab');
  t.after(()=>tab.setAccount(null));
  await civetDevice.connect();
  tab.setAccount(alice);
  assert.equal(await tab.restore(),false);
  assert.equal(tab.state,'error');
  assert.equal(first.device.gatt.connected,true);
  await assert.rejects(game(bob).connect(),/в другой вкладке/);
  assert.equal(first.connections,1);
  assert.equal(first.device.gatt.connected,true);
  civetDevice.disconnect();
  await tick();
  assert.equal(await tab.restore(),true);
  first.device.gatt.disconnect();
  await tick();
  const play=game();
  await play.connect();
  assert.equal(await tab.restore(),false);
  assert.equal(first.device.gatt.connected,true);
  await play.close();
  await tick();
  assert.equal(await tab.restore(),true);
});

test('a series waits for the BLE unsubscribe and fails closed on a rejected teardown',async t=>{
  const {civetDevice,first,game}=await fixture(t);
  await civetDevice.connect();
  const play=game();
  await play.connect();
  const stop=Promise.withResolvers();
  first.pressure.stopNotifications=()=>stop.promise;
  let done=false;
  const closed=play.close().then(value=>{done=true;return value;});
  await tick();
  assert.equal(done,false);
  stop.reject(Error('failure'));
  assert.equal(await closed,false);
  assert.equal(civetDevice.state,'lost');
});

test('the close result waits for the socket and reports a failed close after handoff',async t=>{
  const {civetDevice,first,game,sockets}=await fixture(t);
  await civetDevice.connect();
  const play=game();
  await play.connect();
  const ws=sockets[0];
  ws.close=()=>{ws.readyState=2;};
  const now=performance.now;
  let time=performance.now();
  performance.now=()=>time;
  t.after(()=>{performance.now=now;});
  for(let n=0;n<5;n++){time+=100;first.sample();}
  play.handoff(()=>{},()=>{},()=>{});
  let resolved=false;
  const closed=play.reset().then(result=>{resolved=true;return result;});
  await tick();
  assert.equal(resolved,false);
  ws.readyState=3;
  ws.onclose({wasClean:false});
  assert.equal(await closed,false);
  assert.equal(await play.close(),false);
  const next=game();
  await next.connect();
  sockets[1].close=()=>{sockets[1].readyState=3;};
  assert.equal(await next.close(),true);
});
