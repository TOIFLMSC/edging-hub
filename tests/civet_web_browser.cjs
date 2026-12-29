const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {mkdirSync,mkdtempSync}=require('node:fs');
const {createServer}=require('node:net');
const {join,resolve}=require('node:path');
const {chromium}=require('playwright');

async function until(check,timeout=5000) {
  const end=Date.now()+timeout;
  do {
    if (await check()) return;
    await new Promise(resolve=>setTimeout(resolve,150));
  } while (Date.now()<end);
  assert.fail('Civet browser check timed out');
}

async function run() {
  const audit=resolve('audit');
  mkdirSync(audit,{recursive:true});
  const profile=mkdtempSync(join(audit,'civet-web-'));
  const listener=createServer();
  await new Promise(resolve=>listener.listen(0,'127.0.0.1',resolve));
  const port=listener.address().port;
  await new Promise(resolve=>listener.close(resolve));
  const url='http://127.0.0.1:'+port;
  const server=spawn(resolve('.venv/Scripts/python.exe'),['-m','tests.civet_fixture',profile,String(port),'web'],
    {stdio:['ignore','ignore','pipe']});
  let browser,errors='';
  server.stderr.on('data',chunk=>{errors+=chunk;});
  try {
    let ready=false;
    for (let attempt=0;attempt<80;attempt++) {
      if ((await fetch(url+'/api/health').catch(()=>null))?.ok) {ready=true;break;}
      if (server.exitCode!==null) break;
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    assert.ok(ready,errors);
    browser=await chromium.launch({channel:'chrome',headless:true});
    const page=await browser.newPage({viewport:{width:1280,height:800}});
    await page.addInitScript(()=>{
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
      Object.defineProperty(navigator,'bluetooth',{value:{async requestDevice(options) {
        if (!options.filters.some(filter=>filter.name==='47L124000')) throw Error('Missing Civet filter');
        choices++;
        return device;
      }},configurable:true});
      globalThis.civetBluetoothFixture={writes,get choices(){return choices;},
        set(value){reading=value;}, stall(){stalled=true;},
        release(){stalled=false;for(const [ws,data] of pending.splice(0)) send.call(ws,data);},
        stopSamples:()=>clearInterval(timer),drop:()=>device.gatt.disconnect()};
    });
    const pageErrors=[];
    page.on('pageerror',error=>pageErrors.push(error.message));
    const button=name=>page.getByRole('button',{name,exact:true});
    await page.goto(url);
    await button('Запустить').click();
    await button('Перейти в игру').click();
    await button('Civet').click();
    await button('Подключить Civet по Bluetooth').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    assert.equal(await page.evaluate(()=>globalThis.civetBluetoothFixture.choices),1);
    const status=await (await page.request.get(url+'/api/civet')).json();
    assert.equal(status.battery,72);
    assert.equal(status.source,'web-bluetooth');
    const graph=page.locator('#game-civet canvas');
    const capture=page.getByLabel('Записывать давление Civet',{exact:true});
    await graph.waitFor();
    const {y:recordingY}=await capture.boundingBox();
    let responses=0;
    const delayPanel=async route=>{
      const response=await route.fetch();
      await new Promise(resolve=>setTimeout(resolve,240));
      await route.fulfill({response});
      responses++;
    };
    const unstablePanel=[];
    await page.exposeFunction('trackCivetPanelChange',value=>unstablePanel.push(value));
    await page.locator('#game-civet').evaluate(panel=>{
      const graph=panel.querySelector('canvas'), status=panel.querySelector('[data-civet-status]');
      const check=()=>{
        if (graph.hidden || status.textContent!=='Поток активен') {
          globalThis.trackCivetPanelChange({hidden:graph.hidden,status:status.textContent});
        }
      };
      const observer=new globalThis.MutationObserver(check);
      observer.observe(graph,{attributes:true,attributeFilter:['hidden']});
      observer.observe(status,{childList:true});
      globalThis.stopCivetPanelTracking=()=>observer.disconnect();
    });
    const pollRoute='**/api/civet?summary=true';
    await page.route(pollRoute,delayPanel);
    await until(()=>responses>=4,8000);
    await page.evaluate(()=>globalThis.stopCivetPanelTracking());
    await page.unroute(pollRoute,delayPanel);
    assert.deepEqual(unstablePanel,[],'Polling latency must not hide a healthy Civet stream');
    let snapshotState, snapshotDelivered=false;
    const {promise:releaseSnapshot,resolve:release}=Promise.withResolvers();
    await page.route(pollRoute,async route=>{
      const response=await route.fetch();
      snapshotState=(await response.json()).state;
      await releaseSnapshot;
      await route.fulfill({response});
      snapshotDelivered=true;
    },{times:1});
    await until(()=>snapshotState!==undefined);
    assert.equal(snapshotState,'streaming');
    await page.evaluate(()=>globalThis.civetBluetoothFixture.set(812));
    await page.waitForTimeout(1350);
    assert.match(await page.locator('[data-civet-pressure]').innerText(),/8,12/);
    assert.equal(await page.locator('[data-civet-status]').innerText(),'Поток активен');
    assert.ok(await graph.isVisible());
    await page.evaluate(()=>globalThis.civetBluetoothFixture.set(790));
    const expireSnapshot=new Promise(resolve=>setTimeout(resolve,1100));
    await page.evaluate(()=>globalThis.civetBluetoothFixture.stopSamples());
    await page.getByText('Нет актуального давления',{exact:true}).waitFor();
    assert.ok(await graph.isVisible(),'The last trace should remain visible while stale');
    assert.equal((await capture.boundingBox()).y,recordingY,'Recording controls must stay in place');
    await expireSnapshot;
    release();
    await until(()=>snapshotDelivered);
    const freshStatus=page.getByText('Поток активен',{exact:true});
    assert.equal(await freshStatus.waitFor({timeout:200}).then(()=>true,()=>false),false,
      'An expired streaming response must not restore the fresh status');
    await button('Переподключить Civet').waitFor();
    await button('Переподключить Civet').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    await page.getByLabel('Сервисная сессия Civet',{exact:true}).check();
    await until(async()=>(await page.request.get(url+'/api/civet/calibration/reference')).ok(),30000);
    const [saved]=await Promise.all([
      page.waitForResponse(response=>response.url().endsWith('/api/civet/calibration/profiles')
        && response.request().method()==='POST'),
      button('Снять фон и сохранить').click(),
    ]);
    assert.ok(saved.ok(),await saved.text());
    const profileBody=await saved.json();
    assert.equal(profileBody.parameters.baseline_kpa,7.9);
    assert.equal(profileBody.source,'web-bluetooth');
    await button('Handy').click();
    await page.getByRole('checkbox',{name:'Включить Handy в этой сессии'}).check();
    const delayedPlay=async route=>{
      if (route.request().method()==='POST' && route.request().postDataJSON().action==='play') {
        assert.ok(route.request().postDataJSON().civet_browser_link);
        await page.evaluate(()=>globalThis.civetBluetoothFixture.drop());
        await until(async()=>(await (await page.request.get(url+'/api/civet')).json()).state==='disconnected');
      }
      await route.continue();
    };
    await page.route('**/api/live',delayedPlay);
    const [rejected]=await Promise.all([
      page.waitForResponse(response=>response.url().endsWith('/api/live') && response.request().method()==='POST'),
      button('Начать сессию').click(),
    ]);
    assert.equal(rejected.status(),409);
    assert.equal((await (await page.request.get(url+'/fixture/handy')).json()).position,null);
    await page.unroute('**/api/live',delayedPlay);
    await button('Civet').click();
    await button('Подключить Civet по Bluetooth').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    await page.getByLabel('Сервисная сессия Civet',{exact:true}).check();
    await page.getByText(/Wave v2 и v2.1 · Только запись/).waitFor();
    await button('Начать сессию').click();
    await until(async()=>(await (await page.request.get(url+'/fixture/handy')).json()).position!==null);
    const recording=(await (await page.request.get(url+'/api/civet')).json()).recording;
    assert.ok(recording);
    await until(async()=>{
      const timeline=await (await page.request.get(url+'/api/civet/calibration/observe/'+recording)).json();
      const pressure=timeline.events.filter(e=>e.kind==='pressure');
      if (pressure.length<5) return false;
      assert.deepEqual(timeline.events[0].observers,['wave_v2','wave_v2_1']);
      assert.equal(timeline.events[0].parameters.civet_handy_wait_s,500);
      assert.ok(timeline.events.some(e=>e.kind==='game_state' && e.handy_motion?.armed));
      assert.ok(pressure.every(e=>e.browser.callback_ms>0 && e.browser.seq_delta===1 &&
        e.browser.interval_ms>0 && e.browser.server_interval_ms>0 && e.wave_trace.status==='warmup'));
      assert.ok(pressure.some(e=>e.browser.wave?.status==='warmup'));
      return pressure.some(e=>e.browser.indicator==='fresh');
    });
    await page.evaluate(()=>globalThis.civetBluetoothFixture.stall());
    await page.getByText('Связь с Civet потеряна. Управление Handy отключено.',{exact:true}).waitFor();
    await button('P · Продолжить').waitFor();
    const halted=await (await page.request.get(url+'/fixture/handy')).json();
    assert.equal(halted.position,null);
    assert.ok(halted.stops>0);
    await button('Civet').click();
    await page.evaluate(()=>globalThis.civetBluetoothFixture.set(805));
    await page.getByText('Поток активен',{exact:true}).waitFor({timeout:3000});
    await until(async()=>/8,05/.test(await page.locator('[data-civet-pressure]').innerText()));
    const motion=page.locator('[data-civet-motion]');
    assert.ok(await motion.evaluate(el=>Number(el.style.getPropertyValue('--civet-compression'))>0));
    assert.match(await motion.innerText(),/8,05/);
    await until(async()=>/задержка/.test(await page.locator('[data-civet-network]').innerText()));
    await page.waitForTimeout(1100);
    await page.evaluate(()=>globalThis.civetBluetoothFixture.release());
    await until(async()=>(await (await page.request.get(url+'/api/civet')).json()).state==='streaming');
    await until(async()=>{
      const timeline=await (await page.request.get(url+'/api/civet/calibration/observe/'+recording)).json();
      return timeline.events.some(e=>e.kind==='browser_backlog' && e.browser.age_bound_ms>=500);
    });
    assert.equal((await (await page.request.get(url+'/fixture/handy')).json()).position,null);
    await page.evaluate(()=>globalThis.civetBluetoothFixture.drop());
    await button('Подключить Civet по Bluetooth').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    assert.ok(await button('P · Продолжить').isVisible());
    assert.equal((await (await page.request.get(url+'/fixture/handy')).json()).position,null);
    assert.deepEqual(pageErrors,[]);
    console.log('PASS Chrome: Web Bluetooth Civet chooser, GATT signal, saved reference, Handy pause and recovery.');
  } finally {
    await browser?.close();
    if (server.exitCode===null && server.signalCode===null) server.kill();
  }
}

run().catch(error=>{console.error(error);process.exitCode=1;});
