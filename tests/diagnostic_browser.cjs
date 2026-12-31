const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const {mkdirSync,mkdtempSync,readFileSync}=require('node:fs');
const {once}=require('node:events');
const {join,resolve}=require('node:path');
const {createServer}=require('node:net');
const {chromium}=require('playwright');
const {runDiagnostic}=require('../tools/diagnostic_lab.cjs');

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
    const page=await browser.newPage({viewport:{width:1280,height:800}});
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
