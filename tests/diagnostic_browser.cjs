const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {mkdirSync,mkdtempSync,readFileSync}=require('node:fs');
const {once}=require('node:events');
const {join,resolve}=require('node:path');
const {createServer}=require('node:net');
const {chromium}=require('playwright');
const {runDiagnostic}=require('../tools/diagnostic_lab.cjs');

async function testConnectedLab(page,dir,libraryRequests) {
  const button=name=>page.getByRole('button',{name,exact:true});
  const tile=page.locator('[data-device="civet"]');
  const state=()=>page.evaluate(()=>{
    const {connected,choices,writes}=globalThis.civetBluetoothFixture;
    return {connected,choices,starts:writes.filter(row=>row[0]===80 && row[2]===208).length};
  });
  const cloud=await require('./mock_handy_cloud.cjs')(page);
  await Promise.all([page.waitForResponse('**/api/telegram/status'),button('Настройки').click()]);
  assert.deepEqual(libraryRequests.splice(0),['/api/telegram/status']);
  await button('Открыть устройства').click();
  await page.locator('[data-device]').filter({hasText:'Handy 2 Pro'}).click();
  await button('Подключить Handy').click();
  await page.locator('dialog[open]').waitFor({state:'detached'});
  await page.locator('[data-device="add"]').click();
  assert.equal(await button('Handy').isEnabled(),true);
  await page.screenshot({path:join(dir,'picker.png')});
  await button('Civet').click();
  await tile.getByText('Подключён',{exact:true}).waitFor();
  assert.deepEqual(await state(),{connected:true,choices:1,starts:0});
  await button('Генераторы').click();
  await button('Запустить').click();
  const select=page.getByLabel('Использовать Civet');
  await select.uncheck();
  await button('Перейти в игру').click();
  await page.locator('[data-primary]:enabled').waitFor();
  assert.equal((await state()).starts,0);
  await button('К карточке запуска').click();
  // A server-driven profile may still publish the previous, finished game.
  await page.evaluate(()=>{
    const Native=WebSocket;
    globalThis.previousFrames=0;
    globalThis.WebSocket=class extends Native {
      constructor(...args){
        super(...args);
        if(!this.url.endsWith('/live/ws'))return;
        globalThis.WebSocket=Native;
        this.addEventListener('message',event=>{
          const frame=JSON.parse(event.data);
          if(frame.available && !frame.state){
            globalThis.previousFrames++;
            frame.state={id:'previous',phase:'finished'};
            Object.defineProperty(event,'data',{value:JSON.stringify(frame)});
          }
        });
      }
    };
  });
  await select.check();
  await button('Перейти в игру').click();
  await page.getByText('Civet · поток активен',{exact:true}).waitFor();
  assert.ok(await page.evaluate(()=>globalThis.previousFrames>0));
  await button('К карточке запуска').click();
  await button('Генераторы').click();
  await button('Диагностика Stage').click();
  await page.locator('[name=handy]').check();
  assert.equal(await page.locator('[name=civet]').isChecked(),true);
  await page.locator('[data-lab-all]').click();
  await page.screenshot({path:join(dir,'suite.png')});
  const arm=async()=>{
    await page.locator('[data-lab-consent]').check();
    await page.locator('[data-primary]').click();
  };
  await page.locator('[data-lab-prepare]').click();
  await arm();
  const summary=page.locator('[data-lab-summary]');
  await summary.waitFor({timeout:165000});
  const reports=await summary.locator('[data-diagnostic-report]').evaluateAll(nodes=>nodes.map(n=>JSON.parse(n.textContent)));
  assert.equal(reports.length,5,JSON.stringify(reports.map(r=>[r.scenario,r.outcome,r.failure_stage,r.transition])));
  assert.deepEqual(reports.map(report=>report.scenario),['smoke','pause','media','tempo','history']);
  assert.equal(reports[3].browser['browser.stroke.ok']?.count,1);
  assert.equal(reports[4].browser['browser.back.ok']?.count,1);
  assert.equal(reports[4].browser['browser.forward.ok']?.count,1);
  assert.equal(reports[1].browser['browser.pause.ok']?.count,1);
  for (const report of reports) {
    assert.equal(report.outcome,'complete',JSON.stringify(report));
    assert.ok(report.stop_confirmed && report.browser['civet.sample.ok'].count>8);
  }
  const plays=cloud.paths.filter(path=>path==='/hsp/play').length;
  assert.ok(plays>=5);
  for(const report of reports)assert.ok(report.browser['handy.profile_write.ok']?.count>0);
  assert.equal(cloud.playing,false);
  assert.deepEqual(await state(),{connected:true,choices:1,starts:6});
  await page.locator('[data-lab-repeat]').click();
  const playing=page.waitForResponse('**/hsp/play');
  await arm();
  await page.locator('[data-stop-session]').waitFor();
  await playing;
  await button('Handy').click();
  await button('Стоп Handy').click();
  await summary.waitFor({timeout:25000});
  assert.equal(await summary.locator('[data-diagnostic-report]').count(),1);
  assert.equal(cloud.paths.filter(path=>path==='/hsp/play').length,plays+1);
  assert.equal(cloud.playing,false);
  await page.locator('[data-lab-repeat]').click();
  let lateAck=false;
  const delayFinal=async route=>{
    if(route.request().postDataJSON().state?.phase!=='finished')return route.fallback();
    lateAck=true;
    await new Promise(resolve=>setTimeout(resolve,1800));
    await route.fallback();
  };
  await page.route('**/api/browser/sync',delayFinal);
  await arm();
  await page.locator('[data-stop-session]').waitFor();
  await page.waitForTimeout(3700);
  await page.locator('[data-stop-session]').click();
  await summary.waitFor({timeout:25000});
  await page.unroute('**/api/browser/sync',delayFinal);
  assert.equal(lateAck,true);
  const stopped=summary.locator('[data-diagnostic-report]');
  assert.equal(await stopped.count(),1);
  assert.equal(JSON.parse(await stopped.textContent()).outcome,'stopped');
  assert.equal(cloud.playing,false);
  await page.locator('[data-lab-repeat]').click();
  await arm();
  await page.locator('[data-stop-session]').waitFor();
  await page.waitForResponse(r=>r.url().endsWith('/api/browser/sync') && r.ok());
  await page.evaluate(()=>globalThis.civetBluetoothFixture.drop());
  await summary.waitFor({timeout:22000});
  assert.equal(await summary.locator('[data-diagnostic-report]').count(),1);
  assert.equal(cloud.playing,false);
  assert.equal((await state()).connected,false);
  await button('Аккаунт').click();
  await tile.getByText('Связь потеряна').waitFor();
  // A retired worker holds the server reservation through its Stop/readback window.
  await tile.click();
  await page.locator('[data-pair-civet]:enabled').waitFor({timeout:35000});
  await button('Готово').click();
  await page.reload();
  await tile.getByText('Подключён',{exact:true}).waitFor();
  assert.deepEqual(await state(),{connected:true,choices:0,starts:0});
  await tile.click();
  await button('Отключить Civet').click();
  await tile.getByText('Не подключён').waitFor();
  await page.reload();
  await tile.getByText('Не подключён').waitFor();
  assert.equal((await state()).connected,false);
  await tile.click();
  await button('Подключить Civet').click();
  await tile.getByText('Подключён',{exact:true}).waitFor();
  const other=await page.context().newPage();
  await other.addInitScript(require('./civet_mock.cjs'));
  await other.goto(page.url());
  await other.locator('[data-device="civet"]').click();
  await other.getByRole('button',{name:'Удалить устройство',exact:true}).click();
  await other.getByRole('button',{name:'Удалить',exact:true}).click();
  await other.locator('[data-device="civet"]').waitFor({state:'detached'});
  await other.close();
  await page.waitForFunction(()=>!globalThis.civetBluetoothFixture.connected);
  await page.reload();
  await page.locator('[data-device="add"]').waitFor();
  await tile.waitFor({state:'detached'});
  const handyTile=page.locator('[data-device]').filter({hasText:'Handy 2 Pro'});
  if(await handyTile.getByText('Не подключён',{exact:true}).count()){
    await handyTile.click();
    await button('Подключить Handy').click();
    await handyTile.getByText('Подключён',{exact:true}).waitFor();
  }
  // Exit between reservation and the first local frame. A delayed Cloud result
  // must not start the motor or consume the next permit.
  const before=cloud.paths.filter(path=>path==='/hsp/play').length;
  await button('Генераторы').click();
  await button('Диагностика Stage').click();
  await page.locator('[name=handy]').check();
  await page.locator('[data-lab-add]').click();
  await page.locator('[data-lab-add]').click();
  await page.locator('[data-lab-prepare]').click();
  const hold=Promise.withResolvers();
  await page.route('**/v3/connected',async route=>{await hold.promise;await route.fallback();},{times:1});
  const configuring=page.waitForRequest('**/v3/connected');
  await arm();
  await configuring;
  try{await page.locator('[data-exit]').click();}finally{hold.resolve();}
  await summary.waitFor({timeout:22000});
  assert.equal(await summary.locator('[data-diagnostic-report]').count(),1);
  assert.equal(cloud.paths.filter(path=>path==='/hsp/play').length,before);
  const deadline=Date.now()+33000;
  while(!(await (await page.request.get(new URL('/api/diagnostic',page.url()).href)).json()).available){
    assert.ok(Date.now()<deadline,'Queued run still owns the stand after exit');
    await new Promise(resolve=>setTimeout(resolve,750));
  }
  await button('Генераторы').click();
  console.log('Global Civet: one chooser, five runs, interruption, restore, disconnect and removal passed.');
}

async function run(){
  mkdirSync('audit',{recursive:true});
  const dir=mkdtempSync(join(resolve('audit'),'lab-'));
  const listener=createServer();
  await new Promise(resolve=>listener.listen(0,'127.0.0.1',resolve));
  const port=listener.address().port;
  await new Promise(resolve=>listener.close(resolve));
  const url='http://127.0.0.1:'+port;
  const server=spawn(process.env.LAB_PYTHON||resolve('.venv/Scripts/python.exe'),
    ['-B','-m','tests.diagnostic_fixture',dir,String(port)],{windowsHide:true,stdio:['pipe','ignore','inherit']});
  const stopped=once(server,'exit');
  let browser;
  try{
    for(let i=0;i<100;i++){
      if((await fetch(url+'/api/health').catch(()=>null))?.ok)break;
      if(server.exitCode!==null)throw Error('Fixture failed');
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    browser=await chromium.launch({channel:'chrome',headless:true});
    const context=await browser.newContext({viewport:{width:1280,height:800}});
    const page=await context.newPage();
    await page.addInitScript(require('./civet_mock.cjs'));
    const errors=[],batches=[],libraryRequests=[];
    let grants=0,failSync=false;
    page.on('pageerror',err=>errors.push(err.message));
    page.setDefaultTimeout(15000);
    await page.route('**/*',route=>{
      const request=route.request(),uri=new URL(request.url());
      if(uri.origin!==url)return route.abort();
      if(uri.pathname.startsWith('/api/telegram/') &&
          !/^\/api\/telegram\/(next|ready|shown|release|replay\/\d+)$/.test(uri.pathname)){
        libraryRequests.push(uri.pathname);
      }
      if(uri.pathname==='/api/diagnostic/permit')grants++;
      if(uri.pathname==='/api/browser/sync'){
        const {rows,events,state}=request.postDataJSON();
        batches.push({rows,events,state});
        if(failSync)return route.abort();
      }
      return route.continue();
    });
    await page.goto(url);
    await page.locator('[name=username]').fill('admin');
    await page.locator('[name=password]').fill('synthetic diagnostic login');
    await page.getByRole('button',{name:'Войти',exact:true}).click();
    await testConnectedLab(page,dir,libraryRequests);
    assert.equal(grants,9);
    grants=0;
    await page.getByText('Диагностика Stage',{exact:true}).click();
    await page.evaluate(async()=>{
      const {telemetry}=await import('/diagnostic_lab.js');
      const log=telemetry();
      const player=(operation,outcome)=>log.metric({component:'player',operation,outcome});
      log.navigate(true);
      player('replay','error');
      player('frame','ok');
      const frame={handy_armed:true,handy_waiting:true,beat:{moving:true},handy_motion:{}};
      log.motion(frame);
      if(log.snapshot()['browser.forward.ok'] || log.snapshot()['browser.handy_motion.ok'])
        throw Error('Unconfirmed action reported as successful');
      log.navigate(true);
      player('replay','ok');
      player('frame','ok');
      log.motion({...frame,handy_waiting:false});
      if(!log.snapshot()['browser.forward.ok'] || !log.snapshot()['browser.handy_motion.ok'])
        throw Error('Confirmed event missing');
      for(let i=0;i<300;i++)log.metric({component:'player',operation:'ready',outcome:'ok',elapsed_ms:i});
      player('untrusted','ok');
      const metrics=log.snapshot();
      if(metrics['player.untrusted.ok'] || metrics['player.ready.ok'].p95_ms!==287 ||
         metrics['player.ready.ok'].samples!==256 || metrics['player.ready.ok'].count!==300)
        throw Error('Metric filtering or quantiles failed');
    });
    const start=page.locator('[data-primary]'),consent=page.locator('[data-lab-consent]');
    for(const device of ['handy','civet']){
      await assert.rejects(runDiagnostic(page,{unattended:true,[device]:true}),/operator must confirm/);
    }
    for(const scenario of ['history','pause','tempo','smoke','smoke','smoke']){
      const count=grants;
      const unexpectedPause=count===3,manualStop=count===4;
      const result=runDiagnostic(page,{scenario,civet:manualStop,timeout:50000,unattended:scenario==='history'});
      if(scenario!=='history'){
        await consent.waitFor();
        if(manualStop){
          const button=name=>page.getByRole('button',{name,exact:true});
          await button('Civet').click();
          await button('Подключить Civet по Bluetooth').click();
          await page.getByText('Поток активен',{exact:true}).waitFor();
          await button('Civet').click();
        }
        await start.click();
        await page.locator('[data-error]').filter({hasText:'Подтвердите'}).waitFor();
        await consent.evaluate(input=>input.click());
        assert.equal(await consent.isChecked(),false);
        await consent.check();
        await start.click();
        if(unexpectedPause){
          await page.locator('[data-pause]:enabled').waitFor();
          await page.keyboard.press('KeyP');
        }
        if(manualStop){
          await Promise.race([page.locator('[data-stop-session]').waitFor(),result.then(r=>{
            throw Error('Civet did not start: '+r.outcome);
          })]);
          await page.waitForResponse(response=>response.url().endsWith('/api/browser/sync') && response.ok());
          await page.locator('.lab-stop').click();
        }
      }
      const report=await result;
      assert.equal(grants,count+1);
      assert.equal(report.scenario,scenario);
      const expected=failSync?'interrupted':manualStop?'stopped':unexpectedPause?'incomplete':'complete';
      assert.equal(report.outcome,expected,JSON.stringify(report));
      if(unexpectedPause)assert.equal(report.browser['browser.pause.unexpected'].count,1);
      if(manualStop){
        assert.ok(report.browser['civet.sample.ok'].count>0);
        assert.ok(report.stop_confirmed);
        assert.ok((await (await page.request.get(url+'/api/diagnostic')).json()).available);
      }
      assert.ok(!/admin|ticket|https?:|access|permit|device|password/.test(JSON.stringify(report)));
      assert.deepEqual(await (await page.request.get(url+'/api/history')).json(),[]);
      if(scenario==='history'){
        for(const key of ['player.frame.ok','player.replay.ok','browser.forward.ok']){
          assert.ok(report.browser[key]?.count>0,key);
        }
        for(const key of ['telegram.next.ok','telegram.replay.ok','telegram.ready.ok']){
          assert.ok(report.server[key]?.count>0,key);
        }
        assert.ok(report.beats_ms.length>1 && report.beats_ms.every(Number.isSafeInteger));
      }
      if(!failSync){
        assert.ok(report.browser['browser.sync.ok'].count>1);
        if(scenario==='pause')assert.ok(batches.some(b=>b.state?.phase==='paused'));
        await page.getByText('Новый запуск').click();
        failSync=manualStop;
      }
    }
    assert.ok(batches.every(b=>b.rows.length===0 && b.events.length===0));
    assert.equal(grants,6);
    assert.deepEqual(errors,[]);
    assert.deepEqual(libraryRequests,[]);
  }catch(error){
    if(browser?.contexts()[0]?.pages()[0])console.error((await browser.contexts()[0].pages()[0].locator('body').innerText()).slice(-800));
    throw error;
  }finally{
    await browser?.close();
    server.stdin.end();
    assert.equal((await stopped)[0],0);
  }
  const {rows,calls,channel}=JSON.parse(readFileSync(join(dir,'isolation.json'),'utf8'));
  assert.ok(Object.values(rows).every(count=>count===0),JSON.stringify(rows));
  assert.ok(calls.some(([action])=>action==='download'));
  assert.ok(calls.every(([action,peer])=>peer===channel &&
    ['messages','attachment','download'].includes(action)),JSON.stringify(calls));
  console.log('Diagnostics Lab: Chrome / Pyodide, Telegram history, consent, pause, tempo, Civet, Stop, dropped sync, isolation passed.');
}
run().catch(error=>{console.error(error);process.exitCode=1;});
