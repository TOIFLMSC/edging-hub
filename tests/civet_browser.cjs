const { spawn }=require('node:child_process');
const { mkdirSync,mkdtempSync }=require('node:fs');
const { createServer }=require('node:net');
const { join,resolve }=require('node:path');
const assert=require('node:assert/strict');
const { chromium }=require('playwright');

const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const audit=resolve('audit');
mkdirSync(audit,{recursive:true});
const profile=mkdtempSync(join(audit,'browser-civet-'));

async function portNumber() {
  const socket=createServer();
  await new Promise(resolve=>socket.listen(0,'127.0.0.1',resolve));
  const port=socket.address().port;
  await new Promise(resolve=>socket.close(resolve));
  return port;
}

async function check() {
  const port=await portNumber();
  const url='http://127.0.0.1:'+port;
  const server=spawn(resolve('.venv/Scripts/python.exe'),['-m','tests.civet_fixture',profile,String(port)],
    {stdio:['ignore','ignore','pipe']});
  let errors='',browser;
  server.stderr.on('data',chunk=>{errors+=chunk;});
  try {
    let healthy=false;
    for (let attempt=0; attempt<70; attempt++) {
      try { if ((await fetch(url+'/api/health')).ok) {healthy=true;break;} } catch { /* server starting */ }
      if (server.exitCode!==null) break;
      await pause(100);
    }
    assert.ok(healthy,errors);
    browser=await chromium.launch({channel:'chrome',headless:true});
    const page=await browser.newPage({viewport:{width:1300,height:850}});
    const button=name=>page.getByRole('button',{name,exact:true});
    await page.goto(url);
    await button('Запустить').click();
    await button('Перейти в игру').click();
    await button('Civet').click();
    await button('Найти Civet').click();
    const devices=page.getByRole('combobox',{name:'Датчик Civet'});
    await devices.waitFor();
    assert.equal(await button('Подключить').isDisabled(),true);
    await devices.selectOption('simulated-b');
    const rescan=page.waitForResponse('**/api/civet/scan');
    await button('Найти Civet').click();
    await rescan;
    assert.equal(await devices.inputValue(),'simulated-b');
    await button('Подключить').click();
    const fixture=action=>page.request.post(url+'/fixture/civet',{data:{action}});
    assert.ok((await fixture('buffered')).ok());
    await page.getByText(/Ожидание данных.*Диагностический отсчёт/).waitFor();
    assert.equal(await page.locator('#game-civet canvas').isHidden(),true);
    assert.ok((await fixture('replay')).ok());
    await page.getByText(/Поток активен.*7,90 кПа/).waitFor();
    await page.locator('#game-civet canvas').waitFor();
    assert.ok((await fixture('reference')).ok());
    const marks=page.getByRole('group',{name:'Калибровочные метки'});
    assert.equal(await marks.isVisible(),false);
    await page.getByLabel('Сервисная сессия Civet',{exact:true}).check();
    assert.equal(await page.getByLabel('Верхний порог, кПа',{exact:true}).isVisible(),false);
    await page.getByText(/Wave v2 и v2.1 · Только запись/).waitFor();
    const [savedResponse]=await Promise.all([
      page.waitForResponse(response=>response.url().endsWith('/api/civet/calibration/profiles')
        && response.request().method()==='POST'),
      button('Снять фон и сохранить').click({timeout:5000}),
    ]);
    assert.ok(savedResponse.ok());
    const calibrated=await savedResponse.json();
    assert.equal(calibrated.parameters.baseline_kpa,7.9);
    assert.equal(calibrated.parameters.noise_kpa,.148);
    await page.getByText(/Фон сохранён · 7,90 кПа/).waitFor();
    const profiles=await (await page.request.get(url+'/api/civet/calibration/profiles')).json();
    assert.equal(profiles.active.edge,undefined);
    await page.setViewportSize({width:375,height:740});
    await button('Начать сессию').click({trial:true,timeout:5000});
    await page.setViewportSize({width:1300,height:850});
    await page.getByText('Настройки Civet',{exact:true}).click();
    await button('Применить для новых сессий').click();
    await page.getByText('Профиль выбран для следующих сессий',{exact:true}).waitFor();
    await page.getByText('Параметры профиля',{exact:true}).click();
    const algorithm=page.getByRole('combobox',{name:'Алгоритм'});
    await algorithm.selectOption('local');
    await page.getByLabel('Скорость подъёма, кПа/с',{exact:true}).fill('0.12');
    const [localResponse]=await Promise.all([
      page.waitForResponse(response=>response.url().endsWith('/api/civet/calibration/profiles')
        && response.request().method()==='POST'),
      button('Сохранить ревизию').click(),
    ]);
    assert.ok(localResponse.ok(),await localResponse.text());
    const localProfile=await localResponse.json();
    assert.equal(localProfile.algorithm,'local');
    assert.equal(localProfile.parameters.local_speed_kpa_s,.12);
    await page.getByLabel('Скорость подъёма, кПа/с',{exact:true}).fill('');
    await page.getByRole('combobox',{name:/^Назначение/}).selectOption('early');
    assert.equal(await algorithm.evaluate(node=>node.value),'fast');
    await page.getByLabel('Верхний порог, кПа',{exact:true}).fill('1.31');
    assert.ok((await fixture('reference')).ok());
    const profileRoute='**/api/civet/calibration/profiles';
    let releaseSave;
    const holdSave=new Promise(resolve=>{releaseSave=resolve;});
    await page.route(profileRoute,async route=>{
      if (route.request().method()==='POST') await holdSave;
      await route.continue();
    });
    const saveEarlyResponse=page.waitForResponse(response=>response.url().endsWith('/api/civet/calibration/profiles')
      && response.request().method()==='POST');
    try {
      await button('Снять фон и сохранить').click();
      assert.equal(await page.getByLabel('Верхний порог, кПа',{exact:true}).isDisabled(),true);
      assert.equal(await button('Сохранить ревизию').isDisabled(),true);
    } finally {releaseSave();}
    const earlyResponse=await saveEarlyResponse;
    await page.unroute(profileRoute);
    assert.ok(earlyResponse.ok());
    const early=await earlyResponse.json();
    assert.equal(early.purpose,'early');
    assert.equal(early.parameters.threshold_kpa,1.31);
    assert.equal(early.parameters.noise_kpa,.148);
    await page.getByText('Настройки Civet',{exact:true}).click();
    await button('Handy').click();
    await page.getByRole('checkbox',{name:'Включить Handy в этой сессии'}).check();
    await button('Civet').click();
    await button('Начать сессию').click();
    await marks.waitFor();
    assert.equal(await button('Civet').getAttribute('aria-expanded'),'false');
    await button('Civet').click();
    await page.getByText('Идёт запись',{exact:true}).waitFor();
    assert.equal(await button('Снять фон и сохранить').isVisible(),false);
    const game=(await (await page.request.get(url+'/api/live')).json()).id;
    assert.ok(game);
    assert.ok((await fixture('replay')).ok());
    const motion=page.getByRole('group',{name:'Давление Civet'});
    await motion.waitFor();
    await page.locator('.motion-pair .motion-scene').waitFor();
    assert.ok((await fixture('high')).ok());
    await motion.getByText('17,04 кПа',{exact:true}).waitFor();
    const upper=await motion.evaluate(node=>Number(node.style.getPropertyValue('--civet-compression')));
    assert.ok((await fixture('low')).ok());
    await motion.getByText('0,00 кПа',{exact:true}).waitFor();
    assert.ok(await motion.evaluate(node=>Number(node.style.getPropertyValue('--civet-compression')))<upper);
    assert.ok((await fixture('drop')).ok());
    await motion.getByText('Нет данных',{exact:true}).waitFor();
    await page.locator('.motion-pair .motion-scene').waitFor();
    assert.notEqual((await (await page.request.get(url+'/fixture/handy')).json()).position,null);
    await page.getByText('Симулятор · Не подключён',{exact:true}).waitFor();
    await page.setViewportSize({width:375,height:530});
    await marks.getByRole('button',{name:'Движение',exact:true}).click({trial:true,timeout:5000});
    await button('Завершить').click({trial:true,timeout:5000});
    await page.setViewportSize({width:1300,height:850});
    let releaseRest;
    const restResponse=new Promise(resolve=>{releaseRest=resolve;});
    const markerRoute='**/api/civet/calibration/marker';
    await page.route(markerRoute,async route=>{
      const response=await route.fetch();
      if (route.request().postDataJSON().kind==='rest') await restResponse;
      await route.fulfill({response});
    });
    try {
      await marks.getByRole('button',{name:'Покой',exact:true}).click();
      await marks.getByRole('button',{name:'Движение',exact:true}).click();
      await marks.getByText('Записано: движение',{exact:true}).waitFor();
    } finally {releaseRest();}
    await page.unrouteAll({behavior:'wait'});
    await marks.getByText('Записано: движение',{exact:true}).waitFor();
    for (const name of ['Остановился','Продолжил']) {
      await marks.getByRole('button',{name,exact:true}).click();
      await marks.getByText('Записано: '+name.toLowerCase(),{exact:true}).waitFor();
    }
    const edge=page.waitForRequest(request=>request.method()==='POST' && request.url().endsWith('/api/live')
      && request.postDataJSON()?.action==='E');
    await page.keyboard.press('e');
    await edge;
    await page.evaluate(()=>globalThis.dispatchEvent(new globalThis.PageTransitionEvent('pagehide',{persisted:true})));
    await marks.waitFor({state:'hidden'});
    await page.evaluate(()=>globalThis.dispatchEvent(new globalThis.PageTransitionEvent('pageshow',{persisted:true})));
    const reclaim=button('Вернуть управление');
    await marks.or(reclaim).first().waitFor();
    if (await reclaim.isVisible()) {
      // The returning owner can claim automatically between the visibility check and the click.
      try { await reclaim.click({timeout:2000}); }
      catch (error) {
        if (error.name!=='TimeoutError' || !await marks.isVisible() || await reclaim.isVisible()) throw error;
      }
    }
    await marks.waitFor();
    await reclaim.waitFor({state:'hidden'});
    assert.equal((await (await page.request.get(url+'/api/live')).json()).id,game);
    await button('Завершить').click();
    const download=page.getByRole('link',{name:'Скачать JSONL'});
    await download.waitFor();
    const response=await page.request.get(url+await download.getAttribute('href'));
    const rows=(await response.text()).trim().split('\n').map(line=>JSON.parse(line));
    assert.equal(rows[0].mode,'service');
    assert.equal(rows[0].status,'complete');
    assert.ok(rows.some(row=>row.kind==='pressure' && row.pressure_kpa===-.25));
    assert.ok(rows.some(row=>row.kind==='gap' && row.reason==='disconnect'));
    assert.ok(rows.some(row=>row.kind==='calibration_marker' && row.class==='rest'));
    assert.ok(rows.some(row=>row.kind==='calibration_marker' && row.class==='movement'));
    assert.ok(rows.some(row=>row.kind==='recording_end'));
    assert.ok(rows.some(row=>row.kind==='context' && row.observer==='wave_v2'));
    assert.deepEqual(rows.filter(r=>r.kind==='motion_marker').map(r=>r.class),['motion_stop','motion_resume']);
    await page.goto(url);
    await button('Запустить').click();
    await button('Перейти в игру').click();
    await button('Civet').click();
    await button('Найти Civet').click();
    await button('Подключить').click();
    assert.ok((await fixture('replay')).ok());
    await page.getByLabel('Сервисная сессия Civet',{exact:true}).check();
    await page.getByLabel('Слепой контрольный прогон',{exact:true}).check();
    await button('Начать сессию').click();
    await button('Завершить').waitFor();
    assert.ok((await fixture('replay')).ok());
    assert.equal(await motion.isHidden(),true);
    assert.equal(await marks.isVisible(),false);
    assert.equal(await button('Civet').isVisible(),false);
    await button('Пометить помеху').click();
    await page.getByText('Метка помехи записана',{exact:true}).waitFor();
    const blindId=(await (await page.request.get(url+'/api/live')).json()).id;
    const blindStream=await (await page.request.get(url+'/api/civet')).json();
    assert.equal(blindStream.sample,null);
    assert.equal(blindStream.recording,blindId);
    const observed=await (await page.request.get(url+'/api/civet/calibration/observe/'+blindId)).json();
    assert.ok(observed.events.some(event=>event.kind==='pressure'));
    assert.ok(observed.events.some(event=>event.kind==='calibration_marker'));
    assert.equal('ticket' in observed,false);
    await page.setViewportSize({width:375,height:667});
    assert.ok((await fixture('refill_trigger')).ok());
    const keepLow=fixture('refill_keep_low');
    await page.getByRole('heading',{name:'Подкачай пробку'}).waitFor();
    const refill=button('Подкачал');
    await refill.focus();
    await page.waitForTimeout(300);
    assert.ok(await refill.evaluate(element=>element===element.ownerDocument.activeElement));
    await page.keyboard.press('p');
    assert.ok(await refill.isVisible());
    await page.keyboard.press('Enter');
    await page.getByRole('heading',{name:'Проверяем давление'}).waitFor();
    assert.ok((await keepLow).ok());
    assert.ok((await fixture('drop')).ok());
    await page.getByRole('heading',{name:'Нет связи с Civet'}).waitFor();
    const [reconnected]=await Promise.all([
      page.waitForResponse('**/api/civet/refill/reconnect'),
      button('Переподключить Civet').click(),
    ]);
    assert.ok(reconnected.ok(),await reconnected.text());
    const afterReconnect=fixture('refill_stable');
    await refill.click();
    assert.ok((await afterReconnect).ok());
    assert.ok((await fixture('refill_stable')).ok());
    await page.getByRole('heading',{name:'Проверяем давление'}).waitFor({state:'hidden'});
    await button('Завершить').click();
    await download.waitFor();
    const refillResponse=await page.request.get(url+await download.getAttribute('href'));
    const refillRows=(await refillResponse.text()).trim().split('\n').map(line=>JSON.parse(line));
    const gap=refillRows.findIndex(row=>row.kind==='gap' && row.reason==='civet_refill');
    const recovered=refillRows.findIndex(row=>row.kind==='refill_recovered');
    assert.ok(gap>=0 && recovered>gap);
    assert.ok(refillRows.slice(gap+1,recovered).every(row=>row.kind!=='pressure'));
    console.log('PASS: Chrome, Civet pairing, calibration, blind recording, refill, reconnect, keyboard and export.');
  } finally {
    await browser?.close();
    server.kill();
  }
}

check().catch(error=>{console.error(error);process.exitCode=1;});
