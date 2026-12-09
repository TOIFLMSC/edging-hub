const {chromium} = require('playwright');
const {spawn,execFileSync} = require('node:child_process');
const {mkdirSync,mkdtempSync,readFileSync} = require('node:fs');
const {resolve,join,relative} = require('node:path');
const {createServer} = require('node:net');
const assert = require('node:assert/strict');
const delay = ms => new Promise(ok=>setTimeout(ok,ms));
mkdirSync(resolve('audit'),{recursive:true});
const profile = mkdtempSync(resolve('audit','browser-stage1-'));
let server,browser,url,port;
async function start() {
  server=spawn('cmd.exe',['/d','/c','launch.cmd','--no-browser','--port',String(port),'--data-dir',relative(process.cwd(),profile)],
    {windowsHide:true,stdio:'ignore'});
  let lastError;
  const deadline=Date.now()+60000;
  while(Date.now()<deadline){
    if(server.exitCode!==null) throw Error('server exited '+server.exitCode);
    try {
      if ((await fetch(url+'/api/health')).ok) return;
    } catch (error) {
      lastError = error;
    }
    await delay(100);
  }
  throw Error('start timeout', {cause:lastError});
}
function stop(){
  if(server && server.exitCode===null) execFileSync('taskkill',['/PID',String(server.pid),'/T','/F'],{stdio:'pipe',windowsHide:true});
  server=undefined;
}
(async()=>{
  const allocation=createServer();
  await new Promise(ok=>allocation.listen(0,'127.0.0.1',ok));
  port=allocation.address().port;
  await new Promise(ok=>allocation.close(ok));
  url='http://127.0.0.1:'+port;
  await start();
  browser=await chromium.launch({channel:'chrome',headless:true});
  const context=await browser.newContext({viewport:{width:1366,height:880}});
  const code=readFileSync(join(profile,'admin-setup.code'),'utf8').trim();
  const activated=await context.request.post(url+'/api/auth/activate',{
    headers:{Origin:url},data:{username:'admin',code,password:'stage one fixture password'}
  });
  assert.equal(activated.status(),200);
  await context.addInitScript(()=>{
    globalThis.metronomeStarts=[];
    const start=globalThis.AudioBufferSourceNode.prototype.start;
    globalThis.AudioBufferSourceNode.prototype.start=function(at,...rest) {
      const stamp=this.context.getOutputTimestamp();
      const rendered=stamp.performanceTime>0?stamp.performanceTime+(at-stamp.contextTime)*1000:globalThis.performance.now();
      globalThis.metronomeStarts.push({at,rendered});
      return start.call(this,at,...rest);
    };
  });
  const page=await context.newPage();
  page.setDefaultTimeout(5000);
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  const click=(name,root=page)=>root.getByRole('button',{name,exact:true}).click();
  const spin=name=>page.getByRole('spinbutton',{name,exact:true});
  const write=(method,path,data)=>context.request[method](url+path,{headers:{Origin:url},data});
  await page.goto(url);
  await click('Настройки');
  await spin('Глобальный максимум BPM').fill('240');
  await click('Сохранить');
  await page.getByText('Настройки сохранены').waitFor();
  await click('Генераторы');
  await click('Создать генератор');
  await page.getByLabel('Название',{exact:true}).fill('Серии с паузами');
  await spin('Длительность минимум').fill('21');
  await click('Сохранить');
  assert.equal(await page.getByText('Минимум больше максимума').isVisible(),true);
  await spin('Длительность минимум').fill('5');
  await spin('Длительность максимум').fill('10');
  await spin('Предел от максимального BPM, %').fill('50');
  await spin('Длительность разминки, с').fill('12');
  await spin('Базовый темп минимум').fill('34');
  await spin('Базовый темп максимум').fill('48');
  await click('Паттерны');
  await spin('Длительность · Двойная скорость минимум').fill('9');
  await spin('Длительность · Двойная скорость максимум').fill('16');
  const slider=name=>page.getByRole('slider',{name,exact:true});
  const lower=slider('Интервал между Edge минимум'), upper=slider('Интервал между Edge максимум');
  await click('События и финал');
  await lower.scrollIntoViewIfNeeded();
  const box=await lower.boundingBox();
  const locate=value=>box.x+8+(box.width-16)*value/300;
  await page.mouse.move(locate(30),box.y+box.height/2);
  await page.mouse.down();
  await page.mouse.move(locate(16),box.y+box.height/2,{steps:10});
  await page.mouse.up();
  assert.ok(Number(await spin('Интервал между Edge минимум').inputValue())<30);
  await upper.press('ArrowRight');
  assert.equal(await spin('Интервал между Edge максимум').inputValue(),'41');
  await page.screenshot({path:join(profile,'editor.png')});
  await page.getByText('Финал',{exact:true}).click();
  await page.getByRole('slider',{name:/Full orgasm/}).press('ArrowLeft');
  await click('Сохранить');
  await page.getByRole('heading',{name:'Серии с паузами'}).waitFor();
  await click('Создать генератор');
  await page.getByLabel('Название',{exact:true}).fill('Короткий пресет');
  await page.getByRole('checkbox',{name:'Разминка',exact:true}).uncheck();
  await page.getByRole('checkbox',{name:'Скрывать счётчики E/R/O в игре',exact:true}).check();
  assert.equal(await spin('Длительность разминки, с').isVisible(),false);
  await spin('Длительность минимум').fill('2');
  await spin('Длительность максимум').fill('2');
  await page.getByRole('button',{name:'Медиа и источники',exact:true}).click();
  await spin('Минимальный показ GIF, с').fill('6');
  await page.getByLabel('Показ GIF',{exact:true}).selectOption('fixed');
  await spin('Фиксированный показ GIF, с').fill('');
  await page.getByLabel('Показ GIF',{exact:true}).selectOption('auto');
  await click('События и финал');
  await spin('Интервал между Edge минимум').fill('100');
  await page.getByLabel('Включить Edge',{exact:true}).uncheck();
  const rail=lower.locator('..');
  await rail.click({position:{x:70,y:14}});
  await click('Сохранить');
  await page.getByRole('heading',{name:'Короткий пресет'}).waitFor();
  await click('Редактор');
  assert.equal(await page.getByLabel('Название',{exact:true}).inputValue(),'Короткий пресет');
  await click('Генераторы');
  const card=name=>page.locator('article').filter({has:page.getByRole('heading',{name,exact:true})});
  await click('Редактировать',card('Короткий пресет'));
  assert.equal(await page.getByRole('checkbox',{name:'Разминка',exact:true}).isChecked(),false);
  await page.getByLabel('Краткое описание').fill('Фиксированная длительность');
  await click('Сохранить');
  await page.getByText('Фиксированная длительность').waitFor();
  stop();
  await start();
  await page.reload();
  await click('Запустить',card('Серии с паузами'));
  for(const name of ['34–48 BPM','120 BPM','12 с · входит в длительность'])
    await page.getByText(name,{exact:true}).waitFor();
  for(const name of ['Временные паттерны','События','Финал'])
    assert.equal(await page.locator('.preview').getByText(name,{exact:true}).count(),0);
  const estimate=page.locator('[data-duration-estimate]').filter({hasText:/\d+–\d+ мин/});
  await estimate.waitFor();
  const minutes=await estimate.innerText();
  await page.screenshot({path:join(profile,'launch-summary.png')});
  await click('Перейти в игру');
  await page.locator('time').waitFor();
  await page.getByText('Примерная длительность · '+minutes,{exact:true}).waitFor();
  await delay(1100);
  assert.equal(await page.locator('time').innerText(),'00:00');
  assert.equal(await page.getByRole('button',{name:'Начать сессию',exact:true}).isEnabled(),true);
  await click('К карточке запуска');
  await click('Генераторы');
  const fixed=await (await page.request.get(url+'/api/defaults')).json();
  Object.assign(fixed,{name:'Ровно две минуты',duration:[1,1],warmup_enabled:false,patterns:['steady'],
    edge:{...fixed.edge,enabled:false,countdown:[24,24],phase:[0,0]},ruin:{...fixed.ruin,enabled:false},
    final:{full:100,ruin:0,denial:0}});
  const fixedSaved=await write('post','/api/presets',fixed);
  assert.ok(fixedSaved.ok());
  await click('Генераторы');
  await click('Запустить',card(fixed.name));
  await page.locator('[data-duration-estimate]').filter({hasText:/^2–3 мин$/}).waitFor();
  await click('Перейти в игру');
  await page.getByText('Примерная длительность · 2–3 мин',{exact:true}).waitFor();
  await click('К карточке запуска');
  await click('Генераторы');
  await click('Редактировать',card('Короткий пресет'));
  assert.equal(await spin('Длительность минимум').inputValue(),'2');
  assert.equal(await spin('Длительность максимум').inputValue(),'2');
  assert.ok(await page.getByRole('checkbox',{name:'Скрывать счётчики E/R/O в игре',exact:true}).isChecked());
  assert.equal(await page.getByLabel('Краткое описание').inputValue(),'Фиксированная длительность');
  await page.getByRole('button',{name:'Медиа и источники',exact:true}).click();
  assert.equal(await spin('Минимальный показ GIF, с').inputValue(),'6');
  await click('События и финал');
  assert.equal(await spin('Интервал между Edge минимум').inputValue(),'30');
  assert.equal(await spin('Интервал между Edge максимум').inputValue(),'40');
  const prepared=await (await page.request.get(url+'/api/defaults')).json();
  prepared.name='Проверка ручной игры';
  prepared.patterns=['three'];
  prepared.interval=[2,2];
  prepared.warmup_seconds=3;
  prepared.standard_bpm=[30,30];
  prepared.pattern_seconds.three=[16,16];
  prepared.tempo_percent=50;
  prepared.final={full:100,ruin:0,denial:0};
  // This scenario drives E/R by hand. The dedicated Edge and Ruin scenarios
  // cover automatic scheduling independently of the running track assertions.
  prepared.edge.count=prepared.ruin.count=[0,0];
  for (const kind of ['edge','ruin','full']) {
    prepared[kind].rest=[1,1];
    prepared[kind].gap=[1,1];
  }
  assert.equal((await write('post','/api/presets',prepared)).status(),201);
  await click('Генераторы');
  await click('Запустить',card(prepared.name));
  await click('Перейти в игру');
  const play=page.getByRole('button',{name:'Начать сессию',exact:true});
  const commandUrl=url+'/api/live';
  const sendLegacyPlay=async route=>{
    const request=route.request();
    if(request.method()==='POST' && request.postDataJSON().action==='play'){
      const command=request.postDataJSON();
      delete command.ui_protocol;
      await route.continue({postData:JSON.stringify(command)});
      return;
    }
    await route.continue();
  };
  await page.route(commandUrl,sendLegacyPlay);
  await play.click();
  await page.getByText(/Обновите вкладку/).waitFor();
  assert.equal((await (await page.request.get(commandUrl)).json()).preset,null);
  await page.unroute(commandUrl,sendLegacyPlay);
  await play.click();
  const phase=page.locator('[data-phase]');
  const atPhase=value=>phase.filter({hasText:value}).waitFor({timeout:8000});
  await atPhase('Вступление');
  await page.locator('[data-bpm]').filter({hasText:/^30 BPM$/}).waitFor();
  const hand = page.locator('.motion-scene[data-mode="manual"]');
  await hand.waitFor();
  const initialHand = await hand.evaluate(canvas=>canvas.toDataURL());
  await page.waitForFunction(drawing=>globalThis.document.querySelector('.motion-scene').toDataURL()!==drawing,initialHand);
  await page.screenshot({path:join(profile,'warmup.png')});
  await atPhase('Игра');
  assert.equal(await page.locator('[data-pattern]').textContent(),'Ровный');
  await page.locator('[data-pattern]').filter({hasText:'Серия 3 / пауза 3'}).waitFor();
  await page.locator('.beats i.quiet:not([hidden])').first().waitFor({timeout:8000});
  const mark=page.locator('.beats i.hit:not([hidden])').first();
  await mark.waitFor();
  const position=await mark.evaluate(e=>e.style.transform);
  await delay(150);
  assert.notEqual(await mark.evaluate(e=>e.style.transform),position);
  await page.getByRole('button',{name:'Звук и медиа',exact:true}).click();
  await page.locator('[data-volume]').focus();
  await page.keyboard.press('ArrowLeft');
  await click('Готово');
  await page.keyboard.press('p');
  await atPhase('Пауза');
  await delay(120);
  const frozen=await mark.evaluate(e=>e.style.transform);
  await delay(350);
  assert.equal(await mark.evaluate(e=>e.style.transform),frozen);
  const resumeReply=page.waitForResponse(response=>response.url()===commandUrl &&
    response.request().method()==='POST' && response.request().postDataJSON().action==='resume');
  await click('P · Продолжить');
  const resumed=await resumeReply;
  assert.ok(resumed.ok());
  await resumed.finished();
  await atPhase('Игра');
  await page.evaluate(()=>new Promise(done=>globalThis.requestAnimationFrame(done)));
  await page.keyboard.press('e');
  await atPhase('Отдых');
  assert.equal(await page.locator('.beats i:visible').count(),0);
  await atPhase('Игра');
  await click('R · Ruin');
  await phase.filter({hasText:'Отдых'}).waitFor({timeout:16000});
  await page.locator('[data-action="O"]:enabled').waitFor({timeout:13000});
  await page.keyboard.press('o');
  await page.getByRole('heading',{name:'Продолжить игру?'}).waitFor();
  await click('Продолжить');
  await atPhase('Игра');
  await click('O · Premature orgasm');
  await click('Завершить');
  await page.getByRole('heading',{name:'Game over · выбор игрока'}).waitFor();
  await page.getByText('Журнал сессии',{exact:true}).click();
  assert.equal(await page.getByText(/Ранний O без зачёта/).count(),2);
  assert.equal(await page.getByText(/Зачтено · Edge · вручную/).count(),2);
  assert.equal(await page.getByText(/Зачтено · Ruin · вручную/).count(),1);
  await click('К генераторам');
  prepared.name='Удвоенный темп';
  prepared.patterns=['double'];
  prepared.warmup_enabled=false;
  prepared.hide_event_counts=true;
  prepared.pattern_seconds.double=[16,16];
  prepared.tempo_percent=50;
  const secondGame=await write('post','/api/presets',prepared);
  assert.equal(secondGame.status(),201);
  await click('Генераторы');
  await click('Запустить',card(prepared.name));
  await click('Перейти в игру');
  await play.click();
  await atPhase('Игра');
  assert.ok(await page.locator('[data-counts]').isHidden());
  assert.equal(await page.locator('[data-counts]').textContent(),'');
  assert.ok(await page.locator('[data-duration-estimate]').isHidden());
  await page.locator('[data-bpm]').filter({hasText:/^60 BPM$/}).waitFor();
  await page.getByText('Предел 120 BPM',{exact:true}).waitFor();
  await page.getByRole('button',{name:'Звук и медиа',exact:true}).click();
  await page.locator('[data-file]').setInputFiles({name:'invalid.png',mimeType:'image/png',buffer:Buffer.from('invalid image')});
  await page.getByText('Не удалось открыть файл. Выберите другое медиа.',{exact:true}).waitFor();
  await page.locator('[data-file]').setInputFiles(resolve('docs/research/fap-instructor-ui/study.jpg'));
  const geometry=await page.locator('.game-stage img').evaluate(async img=>{
    await img.decode();
    const view=img.ownerDocument.defaultView;
    return {portrait:img.naturalHeight>img.naturalWidth,fit:view.getComputedStyle(img).objectFit,
      width:img.clientWidth,height:img.clientHeight,viewport:[view.innerWidth,view.innerHeight]};
  });
  assert.ok(geometry.portrait);
  assert.equal(geometry.fit,'contain');
  assert.deepEqual([geometry.width,geometry.height],geometry.viewport);
  await click('Готово');
  await page.screenshot({path:join(profile,'live-game.png')});
  const viewer=await page.context().newPage();
  let delayResume=false;
  let staleCountdownFrame=false;
  await viewer.exposeFunction('armStaleCountdownFrame',()=>{
    staleCountdownFrame=true;
  });
  await viewer.routeWebSocket('**/api/live/ws', socket=>{
    const server=socket.connectToServer();
    let suppressUntil=0;
    server.onMessage(message=>{
      if (Date.now()<suppressUntil) return;
      const data=JSON.parse(message);
      if (delayResume && data.state?.phase==='play' && data.beat?.moving) {
        // Model silence already queued at the DAC before resume.
        delayResume=false;
        data.beat.delay=.45;
        suppressUntil=Date.now()+400;
        socket.send(JSON.stringify(data));
      } else if (staleCountdownFrame && data.state?.phase==='countdown' && data.beat?.moving) {
        staleCountdownFrame=false;
        data.beat.clock-=.32;
        socket.send(JSON.stringify(data));
      } else socket.send(message);
    });
  });
  viewer.on('pageerror',e=>errors.push(e.message));
  await viewer.goto(url);
  await click('Вернуться к сессии · Удвоенный темп',viewer);
  await viewer.getByText('Просмотр сессии',{exact:true}).waitFor();
  assert.ok(await viewer.locator('[data-counts]').isHidden());
  assert.ok(await viewer.locator('[data-duration-estimate]').isHidden());
  assert.equal(await viewer.locator('.game-center').isVisible(),false);
  assert.ok(await viewer.getByRole('button',{name:'R · Ruin',exact:true}).isDisabled());
  await page.close();
  await click('Вернуть управление',viewer);
  await click('P · Продолжить',viewer);
  await click('E · Edge',viewer);
  await viewer.locator('[data-phase]').filter({hasText:'Отдых'}).waitFor();
  assert.ok(await viewer.locator('[data-counts]').isHidden());
  await click('К карточке запуска',viewer);
  await click('Генераторы',viewer);
  const activeGame=(await (await viewer.request.get(commandUrl)).json()).id;
  const staleLibrary=await viewer.context().newPage();
  await staleLibrary.goto(url);
  const staleResume=staleLibrary.getByRole('button',{name:'Вернуться к сессии · Удвоенный темп',exact:true});
  await staleResume.waitFor();
  const cancelFinish=async dialog=>{
    assert.match(dialog.message(),/Удвоенный темп/);
    await dialog.dismiss();
  };
  viewer.once('dialog',cancelFinish);
  await click('Завершить сессию',viewer);
  assert.equal((await (await viewer.request.get(commandUrl)).json()).id,activeGame);
  viewer.once('dialog',dialog=>dialog.accept());
  await click('Завершить сессию',viewer);
  await viewer.getByText('Сессия завершена',{exact:true}).waitFor();
  assert.equal(await viewer.getByRole('button',{name:/Вернуться к сессии/}).count(),0);
  const stopped=await (await viewer.request.get(url+'/api/history/'+activeGame)).json();
  assert.equal(stopped.reason,'player_stopped');
  assert.equal(stopped.counts.edge,1);
  assert.equal(stopped.journal.at(-1).kind,'finished');
  await staleResume.click();
  await staleLibrary.locator('[data-duration-estimate]').filter({hasText:/\d+.*мин/}).waitFor();
  await staleLibrary.close();
  prepared.name='Переход рисунка';
  prepared.hide_event_counts=false;
  prepared.patterns=['triple'];
  prepared.interval=[2,2];
  prepared.pattern_seconds.triple=[2,2];
  prepared.standard_bpm=[120,120];
  prepared.tempo_percent=100;
  prepared.edge.enabled=prepared.ruin.enabled=false;
  prepared.full.count=[1,1];
  assert.equal((await write('put','/api/settings',{max_bpm:480})).status(),200);
  async function launchPrepared() {
    assert.equal((await write('post','/api/presets',prepared)).status(),201);
    await click('Генераторы',viewer);
    const entry=viewer.locator('article').filter({has:viewer.getByRole('heading',{name:prepared.name,exact:true})});
    await click('Запустить',entry);
    await click('Перейти в игру',viewer);
    await viewer.getByRole('button',{name:'Начать сессию',exact:true}).click();
  }
  async function measureTrack(expectedBpm) {
    await viewer.locator('[data-bpm]').filter({hasText:new RegExp(`^${expectedBpm} BPM$`)}).waitFor();
    const measured=await viewer.locator('.beat-track').evaluate(async track=>{
      const view=track.ownerDocument.defaultView, center=track.clientWidth/2;
      const x=mark=>new view.DOMMatrixReadOnly(mark.style.transform).m41;
      const marks=[...track.querySelectorAll('i[data-beat]')].sort((a,b)=>x(a)-x(b));
      const future=marks.filter(mark=>x(mark)>center);
      if (future.length<2) throw Error('Missing upcoming ticks');
      const spacing=x(future[1])-x(future[0]);
      const mark=future[0], left=x(mark), start=performance.now();
      let end=start;
      while(end-start<160) end=await new Promise(ok=>view.requestAnimationFrame(ok));
      return {spacing,speed:(left-x(mark))*1000/(end-start)};
    });
    assert.ok(Math.abs(measured.spacing-372*60/expectedBpm)<1,JSON.stringify(measured));
    assert.ok(Math.abs(measured.speed-372)<70,JSON.stringify(measured));
    console.log(`Chrome ${expectedBpm} BPM: ${measured.spacing.toFixed(1)} px; ${measured.speed.toFixed(1)} px/s`);
  }
  await launchPrepared();
  await viewer.locator('[data-pattern]').filter({hasText:'Ровный · 3×'}).waitFor();
  await viewer.screenshot({path:join(profile,'pattern-track.png')});
  const transitions=await viewer.locator('.beat-track').evaluate(async track=>{
    const view=track.ownerDocument.defaultView;
    const bpm=track.ownerDocument.querySelector('[data-bpm]');
    const center=track.clientWidth/2;
    const x=mark=>new view.DOMMatrixReadOnly(mark.style.transform).m41;
    const observed=[], past=new Map();
    let previous=new Map(), time=performance.now(), lastProgress=time;
    const deadline=time+8500;
    while(time<deadline && observed.length<4) {
      const nextTime=await new Promise(ok=>view.requestAnimationFrame(ok));
      const all=[...track.querySelectorAll('.beats i:not([hidden])')];
      const visible=all.filter(mark=>mark.hasAttribute('data-beat'));
      if (!visible.length) throw Error('All ticks disappeared during play');
      const sample=visible.find(mark=>x(mark)<center-10 && previous.has(mark));
      for (const mark of all) {
        if (!previous.has(mark)) {
          if (previous.size && x(mark)>center+48 && x(mark)<track.clientWidth-48 && mark.style.opacity==='') {
            throw Error('A new tick popped into the middle of the track');
          }
          continue;
        }
        const before=previous.get(mark);
        if (before.kind!==mark.className) throw Error('A visible tick changed its mask in place');
        const advance=before.x-x(mark);
        if (advance<-.01 || advance>372*(nextTime-time)/1000+24) throw Error('A visible tick jumped at a pattern switch');
      }
      if (sample) {
        const advance=previous.get(sample).x-x(sample);
        if (advance < -.01 || advance > 372*(nextTime-time)/1000+24) throw Error('The track jumped');
        if (advance>.0001 || nextTime-time>75) lastProgress=nextTime;
        if (nextTime-lastProgress>150) throw Error('The track stalled');
      }
      for (const mark of visible) {
        const ordinal=Number(mark.dataset.beat);
        if (x(mark)>=center-10 || x(mark)<0) continue;
        const earlier=past.get(ordinal);
        if (earlier && (earlier.mark!==mark || earlier.className!==mark.className)) throw Error('A past tick was replaced');
        past.set(ordinal,{mark,className:mark.className});
      }
      previous=new Map(all.map(mark=>[mark,{x:x(mark),kind:mark.className}]));
      time=nextTime;
      if (observed.at(-1)!==bpm.textContent) observed.push(bpm.textContent);
    }
    return observed;
  });
  assert.deepEqual(transitions,transitions[0]==='120 BPM' ? ['120 BPM','360 BPM','120 BPM','360 BPM'] : ['360 BPM','120 BPM','360 BPM','120 BPM']);
  console.log('Chrome track transitions: '+transitions.join(' → '));
  await click('O · Premature orgasm',viewer);
  await click('Завершить',viewer);
  await click('К генераторам',viewer);
  for (const [expected, cap] of [[90,360],[180,360],[360,480]]) {
    prepared.name=`Временная шкала ${expected} BPM`;
    prepared.patterns=['steady'];
    prepared.standard_bpm=[expected,expected];
    prepared.interval=[2,2];
    assert.equal((await write('put','/api/settings',{max_bpm:cap})).status(),200);
    await launchPrepared();
    await viewer.locator('[data-phase]').filter({hasText:'Игра'}).waitFor();
    await viewer.evaluate(()=>{globalThis.metronomeStarts.length=0;});
    await measureTrack(expected);
    await viewer.waitForFunction(()=>globalThis.metronomeStarts.length>=4);
    const timings=await viewer.evaluate(()=>globalThis.metronomeStarts.slice(0,4).map(click=>click.rendered));
    for (let index=1; index<timings.length; index++) {
      assert.ok(Math.abs(timings[index]-timings[index-1]-60000/expected)<70,
        `Unexpected browser audio cadence at ${expected} BPM: ${timings}`);
    }
    await viewer.screenshot({path:join(profile,`timeline-${expected}.png`)});
    await viewer.keyboard.press('p');
    await viewer.getByRole('button',{name:'P · Продолжить',exact:true}).waitFor();
    const geometry=()=>viewer.locator('.beat-track').evaluate(async track=>{
      const view=track.ownerDocument.defaultView;
      await new Promise(resolve=>view.requestAnimationFrame(()=>view.requestAnimationFrame(resolve)));
      return [...track.querySelectorAll('i[data-beat]')].map(mark=>
        [mark.dataset.beat,new view.DOMMatrixReadOnly(mark.style.transform).m41]
      ).filter(([,x])=>x>24 && x<track.clientWidth-24);
    });
    const frozen=await geometry();
    const pausedClicks=await viewer.evaluate(()=>globalThis.metronomeStarts.length);
    await delay(200);
    assert.ok(frozen.length>0);
    assert.deepEqual(await geometry(),frozen);
    assert.equal(await viewer.evaluate(()=>globalThis.metronomeStarts.length),pausedClicks);
    for (const [button,action] of [['P · Продолжить','resume'],['O · Premature orgasm','O']]) {
      if (expected===90 && action==='resume') delayResume=true;
      const response=viewer.waitForResponse(reply=>reply.url()===url+'/api/live' &&
        reply.request().method()==='POST' && reply.request().postDataJSON().action===action);
      await click(button,viewer);
      const reply=await response;
      assert.ok(reply.ok());
      await reply.finished();
      // The socket can re-enable the next button before the current POST has settled.
      await viewer.evaluate(()=>new Promise(resolve=>globalThis.requestAnimationFrame(()=>
        globalThis.requestAnimationFrame(resolve))));
      if (expected===90 && action==='resume') {
        await viewer.locator('[data-phase]').filter({hasText:'Игра'}).waitFor();
        assert.equal(delayResume,false);
        const silent=await geometry();
        await delay(90);
        assert.deepEqual(await geometry(),silent,'Track moved during queued silence after resume');
        await delay(400);
      }
    }
    await click('Завершить',viewer);
    await click('К генераторам',viewer);
  }
  prepared.name='Полный цикл Edge';
  prepared.standard_bpm=[90,90];
  assert.equal((await write('put','/api/settings',{max_bpm:360})).status(),200);
  prepared.tempo_percent=100;
  prepared.duration=[1,1];
  prepared.interval=[7,7];
  prepared.edge={...prepared.edge,enabled:true,count:[1,1],countdown:[5,5],phase:[6,6],rest:[2,2],auto_confirm:true};
  prepared.patterns=['relaxed'];
  prepared.pattern_seconds.relaxed=[4,4];
  await launchPrepared();
  await viewer.getByRole('button',{name:'Звук и медиа',exact:true}).click();
  await viewer.locator('[data-file]').setInputFiles(resolve('docs/research/fap-instructor-ui/study.jpg'));
  await viewer.locator('.game-stage img:visible').evaluate(img=>img.decode());
  await click('Готово',viewer);
  const hud=viewer.locator('[data-phase]');
  const task=viewer.getByRole('complementary',{name:'Текущее задание'});
  const taskProgress=task.getByRole('progressbar',{name:'Ход фазы'});
  const countdown=viewer.locator('[data-edge-countdown]');
  await countdown.waitFor({timeout:100000});
  await task.getByText('Edge',{exact:true}).waitFor();
  await taskProgress.waitFor();
  const firstNumber=await countdown.locator('strong').innerText();
  assert.ok(Number(firstNumber)>1);
  assert.equal(await countdown.evaluate(node=>{
    const rect=node.getBoundingClientRect();
    const x=rect.left+rect.width/2, y=rect.top+rect.height/2;
    const view=node.ownerDocument.defaultView;
    const media=node.ownerDocument.querySelector('.game-stage img');
    return Math.abs(x-view.innerWidth/2)<2 && Math.abs(y-view.innerHeight/2)<2 && !media.hidden;
  }),true);
  await viewer.screenshot({path:join(profile,'edge-countdown-over-media.png')});
  const ramp=await viewer.locator('.beat-track').evaluate(async track=>{
    const view=track.ownerDocument.defaultView;
    const x=mark=>new view.DOMMatrixReadOnly(mark.style.transform).m41;
    const readout=track.ownerDocument.querySelector('[data-bpm]');
    const start=view.performance.now();
    let previous=new Map(), time=start, worst=0, armed=false;
    const initial=Number.parseInt(readout.textContent,10);
    const intervals=[];
    while(time-start<2100) {
      const next=await new Promise(ok=>view.requestAnimationFrame(ok));
      const marks=[...track.querySelectorAll('.beats i')];
      for (const mark of marks) {
        if (!previous.has(mark) || next-time>75) continue;
        const error=Math.abs(previous.get(mark)-x(mark)-372*(next-time)/1000);
        worst=Math.max(worst,error);
      }
      const future=marks.filter(mark=>mark.hasAttribute('data-beat') && x(mark)>=track.clientWidth/2)
        .map(x).sort((a,b)=>a-b);
      if (future.length>1) intervals.push(future[1]-future[0]);
      previous=new Map(marks.map(mark=>[mark,x(mark)]));
      time=next;
      if (!armed && previous.size) {
        armed=true;
        await view.armStaleCountdownFrame();
      }
    }
    return {initial,final:Number.parseInt(readout.textContent,10),worst,first:intervals[0],last:intervals.at(-1)};
  });
  assert.equal(staleCountdownFrame,false,'Expected one stale countdown clock sample');
  assert.ok(ramp.worst<24 && ramp.final>ramp.initial+60 && ramp.last<ramp.first,JSON.stringify(ramp));
  console.log('Chrome countdown ramp: '+JSON.stringify(ramp));
  const pauseReply=viewer.waitForResponse(reply=>reply.url()===url+'/api/live' &&
    reply.request().method()==='POST' && reply.request().postDataJSON().action==='pause');
  await viewer.keyboard.press('p');
  await (await pauseReply).finished();
  await hud.filter({hasText:'Пауза'}).waitFor();
  await viewer.evaluate(()=>new Promise(resolve=>globalThis.requestAnimationFrame(()=>
    globalThis.requestAnimationFrame(resolve))));
  await viewer.keyboard.press('p');
  await countdown.waitFor();
  await countdown.locator('strong').filter({hasNotText:firstNumber}).waitFor();
  await viewer.getByRole('heading',{name:'Ты уже на краю?'}).waitFor();
  await task.getByText('Ожидание подтверждения',{exact:true}).waitFor();
  assert.ok(await taskProgress.isVisible());
  const anchored=await task.evaluate(card=>{
    const bounds=card.getBoundingClientRect();
    const prompt=card.ownerDocument.querySelector('.game-center').getBoundingClientRect();
    const readout=card.ownerDocument.querySelector('[data-beat-readout]').getBoundingClientRect();
    const track=card.ownerDocument.querySelector('.beat-track').getBoundingClientRect();
    const controls=card.ownerDocument.querySelector('.bottom-left').getBoundingClientRect();
    return bounds.right<prompt.left && bounds.bottom<controls.top && Math.abs(readout.bottom-track.top)<3;
  });
  assert.ok(anchored,'Task and question must be separated and BPM must sit by the track');
  for (const [width,height] of [[768,432],[400,400]]) {
    await viewer.setViewportSize({width,height});
    const distinct=await task.evaluate(card=>{
      const rect=selector=>card.ownerDocument.querySelector(selector).getBoundingClientRect();
      const bounds=card.getBoundingClientRect(), prompt=rect('.game-center');
      const left=rect('.bottom-left'), right=rect('.bottom-right');
      const clear=(a,b)=>a.right<=b.left || b.right<=a.left || a.bottom<=b.top || b.bottom<=a.top;
      return clear(bounds,left) && clear(bounds,prompt) && clear(prompt,left) && clear(prompt,right);
    });
    assert.ok(distinct,'Task, question and controls must fit '+width+'×'+height);
  }
  await viewer.keyboard.press('p');
  await hud.filter({hasText:'Пауза'}).waitFor();
  await viewer.keyboard.press('z');
  const pausedProgress=await taskProgress.evaluate(bar=>bar.value);
  await delay(200);
  assert.equal(await taskProgress.evaluate(bar=>bar.value),pausedProgress);
  await viewer.keyboard.press('p');
  await viewer.getByRole('heading',{name:'Ты уже на краю?'}).waitFor();
  await viewer.setViewportSize({width:1366,height:880});
  const auto=viewer.getByRole('checkbox',{name:'Автоподтверждение Edge'});
  assert.ok(await auto.isChecked());
  await viewer.screenshot({path:join(profile,'edge-confirmation.png')});
  await auto.uncheck();
  await viewer.getByText('Автоподтверждение',{exact:true}).waitFor();
  await viewer.route(url+'/api/live',async route=>{
    const req=route.request();
    if (req.method()==='POST' && req.postDataJSON().action==='enable_edge_timer') await delay(500);
    await route.continue();
  });
  await auto.check();
  // The socket can publish several old states before the delayed POST reaches the server.
  await delay(200);
  assert.ok(await auto.isChecked(),'A stale socket frame reverted the checkbox');
  await viewer.getByText(/Автоподтверждение через/).waitFor();
  await viewer.unroute(url+'/api/live');
  await auto.uncheck();
  await viewer.getByText('Автоподтверждение',{exact:true}).waitFor();
  assert.equal(await taskProgress.isVisible(),false);
  await viewer.getByRole('button',{name:'Да (Z)',exact:true}).waitFor();
  await viewer.keyboard.press('z');
  await task.getByText('Удержание',{exact:true}).waitFor();
  assert.equal(await viewer.locator('.game-center').isVisible(),false);
  assert.ok(await taskProgress.isVisible());
  await viewer.getByText('E 0  ·  R 0  ·  O 0',{exact:true}).waitFor();
  const bpm=viewer.locator('[data-bpm]');
  await bpm.filter({hasText:/^2[0-8]\d BPM$/}).waitFor();
  await viewer.screenshot({path:join(profile,'edge-hold.png')});
  await bpm.filter({hasText:/^1[4-7]\d BPM$/}).waitFor();
  await viewer.getByText('E 0  ·  R 0  ·  O 0',{exact:true}).waitFor();
  await hud.filter({hasText:'Отдых'}).waitFor();
  await task.getByText('Перерыв',{exact:true}).waitFor();
  assert.ok(await taskProgress.isVisible());
  await viewer.getByText('E 1  ·  R 0  ·  O 0',{exact:true}).waitFor();
  assert.equal(await viewer.locator('[data-bpm]').innerText(),'0 BPM');
  await viewer.getByRole('heading',{name:'Ты уже на краю?'}).waitFor({timeout:70000});
  assert.deepEqual(await viewer.locator('[data-pause], [data-action]').evaluateAll(items=>items.map(el=>el.disabled)),
    [false,true,true,true]);
  assert.ok(await viewer.getByRole('button',{name:'Репост в Telegram'}).isDisabled());
  await viewer.getByRole('button',{name:'Да (Z)',exact:true}).waitFor();
  await viewer.getByText('Автоподтверждение',{exact:true}).waitFor();
  assert.equal(await auto.isChecked(),false);
  await delay(10200);
  assert.ok(await viewer.getByRole('heading',{name:'Ты уже на краю?'}).isVisible());
  await auto.check();
  await viewer.getByText(/Автоподтверждение через/).waitFor();
  await task.getByText('Удержание',{exact:true}).waitFor({timeout:12000});
  const completion=viewer.getByRole('heading',{name:'Давай, кончай',exact:true});
  await completion.waitFor({timeout:70000});
  await task.getByText('Full orgasm',{exact:true}).waitFor();
  await task.getByText('Ожидание подтверждения',{exact:true}).waitFor();
  await viewer.locator('[data-bpm]').filter({hasText:'360 BPM'}).waitFor();
  assert.ok(await viewer.getByRole('button',{name:'O · Premature orgasm',exact:true}).isDisabled());
  await viewer.keyboard.press('z');
  assert.ok(await completion.isVisible());
  assert.ok(await taskProgress.isHidden());
  await viewer.getByText('E 2  ·  R 0  ·  O 0',{exact:true}).waitFor();
  await viewer.locator('.beats i.hit:visible').first().waitFor();
  await viewer.screenshot({path:join(profile,'full-finale-active.png')});
  await delay(6200);
  assert.ok(await completion.isVisible());
  assert.equal(await viewer.locator('[data-bpm]').innerText(),'360 BPM');
  assert.ok(await viewer.locator('.beats i:visible').count()>0);
  await click('Я кончил',viewer);
  await viewer.locator('[data-bpm]').filter({hasText:/^180 BPM$/}).waitFor();
  await viewer.locator('[data-bpm]').filter({hasText:/^18 BPM$/}).waitFor({timeout:14000});
  await viewer.getByRole('heading',{name:'Штатный финал',exact:true}).waitFor({timeout:9000});
  await viewer.getByRole('heading',{name:'Full orgasm',exact:true}).waitFor();
  await viewer.getByText('Журнал сессии',{exact:true}).click();
  assert.ok(await viewer.getByText(/Временный паттерн · Расслабляющие фрикции · 45 BPM · 4 с/).count());
  assert.equal(await viewer.getByText(/Зачтено · Edge · финал/).count(),1);
  assert.equal(await viewer.getByText(/Зачтено · Full orgasm · финал/).count(),1);
  assert.ok(await viewer.getByText(/Реплика №/).count()>0);
  await viewer.getByRole('checkbox',{name:'Задачи',exact:true}).check();
  assert.equal(await viewer.getByText(/Реплика №/).count(),0);
  assert.equal(await viewer.getByText(/Зачтено · Full orgasm · финал/).count(),1);
  await click('Журнал',viewer);
  await viewer.getByRole('button',{name:'Открыть сессию',exact:true}).first().click();
  await viewer.getByText('Журнал сессии',{exact:true}).click();
  await viewer.getByRole('checkbox',{name:'Задачи',exact:true}).check();
  await viewer.getByText(/Зачтено · Full orgasm · финал/).waitFor();
  assert.deepEqual(errors,[]);
  console.log('PASS: Chrome, preset persistence, live controls, track, Edge, Full orgasm, results and media. '+profile);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{await browser?.close();stop();});
