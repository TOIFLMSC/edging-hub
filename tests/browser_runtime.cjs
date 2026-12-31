const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {mkdirSync,mkdtempSync}=require('node:fs');
const {createServer}=require('node:net');
const {join,resolve}=require('node:path');
const {chromium}=require('playwright');
const {execFileSync}=require('node:child_process');
const {existsSync}=require('node:fs');

async function until(check,timeout=5000) {
  const end=Date.now()+timeout;
  do {
    if (await check()) return;
    await new Promise(resolve=>setTimeout(resolve,150));
  } while (Date.now()<end);
  assert.fail('Civet browser check timed out');
}

async function run() {
  if(!existsSync('edging_hub/web/engine/pyodide.asm.wasm'))
    execFileSync(resolve('.venv/Scripts/python.exe'),['browser_assets.py']);
  const audit=resolve('audit');
  mkdirSync(audit,{recursive:true});
  const profile=mkdtempSync(join(audit,'civet-web-'));
  const listener=createServer();
  await new Promise(resolve=>listener.listen(0,'127.0.0.1',resolve));
  const port=listener.address().port;
  await new Promise(resolve=>listener.close(resolve));
  const url='http://127.0.0.1:'+port;
  const server=spawn(resolve('.venv/Scripts/python.exe'),['-m','tests.worker_fixture',profile,String(port),'web'],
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
    await page.addInitScript(require('./civet_mock.cjs'));
    await page.addInitScript(()=>{
      const WorkerClass=globalThis.Worker;
      globalThis.handyDiagnostics=[];
      globalThis.Worker=class extends WorkerClass{
        constructor(...args){
          super(...args);
          this.addEventListener('message',({data})=>{
            if(data.diagnostic?.component==='handy')globalThis.handyDiagnostics.push(data.diagnostic);
          });
        }
      };
    });
    const pageErrors=[];
    page.on('pageerror',error=>pageErrors.push(error.message));
    const button=name=>page.getByRole('button',{name,exact:true});
    await page.context().route('**/*',route=>route.request().url().startsWith(url+'/')?route.continue():route.abort());
    const cloud=await require('./mock_handy_cloud.cjs')(page,{interrupt:true});
    let outage=false,attempts=0;
    const accepted=[];
    await page.route('**/api/browser/sync',async route=>{
      if(outage){attempts++;return route.abort();}
      const response=await route.fetch();
      const body=route.request().postDataJSON();
      assert.equal(response.status(),200);
      accepted.push(body);
      if(accepted.length===1)return route.abort(); // Receipt lost after commit
      await route.fulfill({response});
    });
    page.setDefaultTimeout(16000);
    page.on('console',m=>{if(m.type()==='error' && !m.text().includes('resource'))console.error(m.text());});
    await page.addInitScript(()=>{
      const Socket=WebSocket;
      globalThis.WebSocket=class extends Socket{
        constructor(...args){
          super(...args);
          if(this.url.endsWith('/live/ws')) globalThis.liveSocket=this;
        }
      };
    });
    await page.goto(url);
    await button('Запустить').click();
    await button('Перейти в игру').click();
    await button('Civet').click();
    await button('Подключить Civet по Bluetooth').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    await page.getByLabel('Записывать давление Civet',{exact:true}).check();
    await page.getByLabel('Сервисная сессия Civet',{exact:true}).check();
    await button('Civet').click();
    await button('Handy').click();
    await page.locator('#game-handy input[type=checkbox]').check();
    await button('Handy').click();
    await button('Начать сессию').click();
    await until(()=>cloud.paths.includes('/hsp/add') && accepted.length>=2,19000);
    const diagnostics=await page.evaluate(()=>globalThis.handyDiagnostics);
    assert.ok(diagnostics.some(d=>d.operation==='settings_slider' && d.outcome==='network'));
    assert.ok(diagnostics.some(d=>d.operation==='profile_retry' && d.outcome==='network'));
    assert.ok(diagnostics.some(d=>d.operation==='buffer' && d.outcome==='confirmed' && d.value>0));
    assert.ok(!JSON.stringify(diagnostics).includes('fixture-'));
    assert.equal(cloud.paths.filter(path=>path==='/hsp/play').length,1);
    assert.ok(!cloud.paths.includes('/hsp/stop'));
    assert.deepEqual(accepted[0],accepted[1]);
    const additions=()=>cloud.paths.filter(path=>path==='/hsp/add').length;
    const before=additions();
    outage=true;
    await page.evaluate(()=>globalThis.liveSocket.close());
    await button('Покой').click();
    for(const ms of [500,2500,7000,20000]){
      await page.waitForTimeout(ms);
      assert.equal(cloud.playing,true);
      assert.ok(!cloud.paths.includes('/hsp/stop'));
    }
    assert.ok(attempts>=2 && additions()>before+4);
    assert.ok(cloud.playing);
    await button('P · Пауза').click();
    await until(()=>!cloud.playing && !cloud.points);
    await button('P · Продолжить').click();
    await until(()=>cloud.playing,6000);
    await page.evaluate(()=>globalThis.civetBluetoothFixture.drop());
    await until(()=>!cloud.playing && !cloud.points);
    await button('P · Продолжить').waitFor();
    await button('Civet').click();
    await button('Подключить Civet по Bluetooth').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    assert.equal(await page.evaluate(()=>globalThis.civetBluetoothFixture.choices),1);
    assert.equal(cloud.playing,false);
    await button('Civet').click();
    outage=false;
    await until(()=>accepted.some(item=>item.rows.some(row=>row.kind==='calibration_marker')));
    await button('Завершить').click();
    await page.getByText('Запись завершена',{exact:true}).waitFor();
    assert.ok(accepted.some(item=>item.rows.some(row=>row.kind==='pressure')));
    await page.goto(url);
    await button('Запустить').first().click();
    await button('Перейти в игру').click();
    await button('Handy').click();
    await page.locator('#game-handy input[type=checkbox]').check();
    await button('Handy').click();
    await button('Начать сессию').click();
    await until(()=>cloud.playing,12000);
    const calls=cloud.paths.length;
    cloud.down=true;
    await button('P · Продолжить').waitFor();
    await until(()=>cloud.paths.slice(calls).includes('/hsp/stop'),10000);
    cloud.down=false;
    await until(()=>!cloud.playing && !cloud.points,12000);
    assert.equal(await button('P · Продолжить').isVisible(),true);
    await button('Завершить').click();
    await page.getByText('Game over · выбор игрока',{exact:true}).waitFor();
    // A blind service run has no sensor menu. Restore its existing BLE link
    // without showing values, choosing another device or unpausing the game.
    await page.goto(url);
    await button('Запустить').first().click();
    await button('Перейти в игру').click();
    await button('Civet').click();
    await button('Подключить Civet по Bluetooth').click();
    await page.getByText('Поток активен',{exact:true}).waitFor();
    await page.getByLabel('Записывать давление Civet',{exact:true}).check();
    await page.getByLabel('Сервисная сессия Civet',{exact:true}).check();
    await page.getByLabel('Слепой контрольный прогон').check();
    await button('Civet').click();
    await button('Начать сессию').click();
    await button('P · Пауза').click();
    await button('P · Продолжить').waitFor();
    assert.equal(await button('Civet').isVisible(),false);
    assert.equal(await button('Handy').isVisible(),false);
    await page.evaluate(()=>globalThis.civetBluetoothFixture.drop());
    await button('Переподключить Civet').click({timeout:6000});
    await until(()=>button('P · Продолжить').isEnabled());
    assert.equal(await page.evaluate(()=>globalThis.civetBluetoothFixture.choices),1);
    assert.equal(await button('Civet').isVisible(),false);
    assert.equal(cloud.playing,false);
    await button('P · Продолжить').click();
    await button('P · Пауза').waitFor({timeout:6000});
    await button('Завершить').click();
    await page.getByText('Запись завершена',{exact:true}).waitFor();
    const serverState=await (await page.request.get(url+'/fixture/handy-cloud')).json();
    assert.ok(!serverState.paths.some(path=>['/hsp/play','/hsp/add'].includes(path)));
    assert.deepEqual(pageErrors,[]);
    console.log('PASS Chrome: local clock, Cloud mock, journal retry, VPS interruption, BLE loss and reconnect.');
  }catch(error){
    console.error(errors.slice(-550));
    for(const context of browser?.contexts()??[]) for(const p of context.pages()){
      console.error(await p.evaluate(()=>globalThis.handyDiagnostics?.slice(-16)));
      console.error((await p.locator('body').innerText()).slice(-450));
    }
    throw error;
  } finally {
    await browser?.close();
    if (server.exitCode===null && server.signalCode===null) server.kill();
  }
}

run().catch(error=>{console.error(error);process.exitCode=1;});
