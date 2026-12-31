const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const {mkdtempSync,mkdirSync,readFileSync,existsSync,writeFileSync}=require('node:fs');
const {resolve,join}=require('node:path');
const {createServer}=require('node:net');
const assert=require('node:assert/strict');

const delay=ms=>new Promise(done=>setTimeout(done,ms));
const python=process.platform==='win32'?'.venv/Scripts/python.exe':'.venv/bin/python';

async function start(profile,overrides,slowHistory=false,invalidGif=false) {
  const listener=createServer();
  await new Promise(done=>listener.listen(0,'127.0.0.1',done));
  const port=listener.address().port;
  await new Promise(done=>listener.close(done));
  const url='http://127.0.0.1:'+port;
  const args=['tests/telegram_fixture.py',profile,String(port),'benchmark'];
  if (overrides) args.push('overrides');
  if (slowHistory) args.push('slow-history');
  if (invalidGif) args.push('invalid-gif');
  const processHandle=spawn(python,args,{
    windowsHide:true,stdio:'inherit',env:{...process.env,PYTHONPATH:process.cwd()}
  });
  const stop=()=>new Promise(done=>{
    if (processHandle.exitCode!==null || processHandle.signalCode!==null) {done();return;}
    processHandle.once('exit',done);
    processHandle.kill();
  });
  const deadline=Date.now()+30000;
  try {
    while (processHandle.exitCode===null && Date.now()<deadline) {
      try {if ((await fetch(url+'/api/health')).ok) return {url,stop};} catch { /* starting */ }
      await delay(100);
    }
    throw Error('Telegram media fixture did not become healthy');
  } catch(error) {
    await stop();
    throw error;
  }
}

function calls(profile,verb) {
  const file=join(profile,'transport.log');
  return existsSync(file)?readFileSync(file,'utf8').split(/\r?\n/).filter(line=>line.startsWith(verb+' '))
    .map(line=>Number(line.split(' ').at(-1))):[];
}

async function configure(page,url,overrides) {
  const data=await (await page.request.get(url+'/api/defaults')).json();
  data.name='Тест предзагрузки';
  data.duration=[2,2];
  data.warmup_enabled=false;
  data.patterns=['steady'];
  data.edge.enabled=false;
  data.ruin.enabled=false;
  data.final={full:100,ruin:0,denial:0};
  Object.assign(data.media,{sources:['tg:41:-100111'],photo_seconds:1,gif_min_seconds:1});
  if (overrides) Object.assign(data.media,{gif_mode:'fixed',gif_seconds:1,video_mode:'limited',video_seconds:1});
  const response=await page.request.post(url+'/api/presets',{data});
  assert.equal(response.status(),201);
  return (await response.json()).id;
}

async function measure(browser,profile,mode) {
  const overrides=mode==='overrides';
  const cold=mode==='cold';
  const count=overrides?9:8;
  let service=await start(profile,overrides);
  let page=await browser.newPage({viewport:{width:1366,height:880}});
  try {
    let {url}=service;
    const id=await configure(page,url,overrides);
    if (!cold) {
      await page.goto(url);
      await page.getByRole('button',{name:'Запустить',exact:true}).click();
      await page.getByText('Готовых вложений: '+count,{exact:false}).waitFor({timeout:20000});
      assert.equal(calls(profile,'read').length,0);
      assert.equal(calls(profile,'download').length,count);
      await page.screenshot({path:join(profile,'warm-preview.png')});
      await page.close();
      await service.stop();
      service=await start(profile,overrides);
      url=service.url;
      page=await browser.newPage({viewport:{width:1366,height:880}});
      const cached=await (await page.request.post(url+'/api/telegram/prepare/'+id,{data:{}})).json();
      assert.equal(cached.ready,count);
    }
    await page.route('**/api/telegram/prepare/**',route=>route.fulfill({json:{ready:cold?0:count,planned:cold?0:count,message:null,playable:!cold}}));
    const errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.addInitScript(()=>{
      const browser=globalThis;
      const doc=browser.document;
      const frames=[];
      browser.mediaMeasurement={frames};
      const request=browser.fetch.bind(browser);
      browser.fetch=(path,init)=>{
        if (path==='/api/live' && init?.method==='POST' && JSON.parse(init.body).action==='play')
          browser.mediaMeasurement.play=performance.now();
        if (typeof path==='string' && path.endsWith('/telegram/shown')) {
          const visible=[...doc.querySelectorAll('[data-telegram-kind]:not([hidden])')].at(-1);
          frames.push({at:performance.now(),kind:visible?.dataset.telegramKind,
            attached:Boolean(visible?.getClientRects().length)});
        }
        return request(path,init);
      };
    });
    await page.goto(url);
    await page.getByRole('button',{name:'Запустить',exact:true}).click();
    await page.getByRole('button',{name:'Перейти в игру',exact:true}).click();
    const before=calls(profile,'download').length;
    assert.equal(before,cold?0:count);
    assert.equal(calls(profile,'read').length,0);
    await page.getByRole('button',{name:'Начать сессию',exact:true}).click();
    await page.waitForFunction(()=>globalThis.mediaMeasurement.frames.length>=4,null,{timeout:16000});
    await page.locator('[data-telegram-kind="video"]:visible').waitFor();
    await page.screenshot({path:join(profile,'video.png')});
    await page.waitForFunction(total=>globalThis.mediaMeasurement.frames.length===total,count,{timeout:35000});
    const {play,frames}=await page.evaluate(()=>globalThis.mediaMeasurement);
    const kinds=['photo','photo','gif','video','photo','gif','photo','video'];
    if (overrides) kinds.push('photo');
    assert.deepEqual(frames.map(frame=>frame.kind),kinds);
    assert.ok(frames.every(frame=>frame.attached));
    assert.equal(await page.locator('[data-phase]').textContent(),'Игра');
    for (let attempt=0;attempt<40 && calls(profile,'read').length<count;attempt++) await delay(50);
    assert.deepEqual(calls(profile,'read'),kinds.map((_,index)=>index+12));
    assert.equal(calls(profile,'download').length-before,cold?count:0);
    const duration=overrides?[1,1,1,1,1,1,1,.534]:[1,1,2,2,1,14,1];
    const excess=frames.slice(1).map((frame,index)=>Math.round(frame.at-frames[index].at-duration[index]*1000));
    assert.ok(excess.every(value=>value>=-150),JSON.stringify(excess));
    const stops=excess.filter(value=>value>200).length;
    if(cold) assert.ok(stops>=1,JSON.stringify(excess));
    else assert.equal(stops,0,JSON.stringify(excess));
    assert.deepEqual(errors,[]);
    return {mode,firstFrameMs:Math.round(frames[0].at-play),stops,excessMs:excess,
      mediaDownloads:calls(profile,'download').length-before,reads:calls(profile,'read'),chrome:browser.version()};
  } finally {
    try {await page.close();} finally {await service.stop();}
  }
}

async function checkReposts(browser,profile) {
  const service=await start(profile,false,true);
  const context=await browser.newContext({viewport:{width:1366,height:880}});
  const page=await context.newPage();
  await page.addInitScript(()=>{
    const native=globalThis.WebSocket;
    globalThis.WebSocket=class extends native {
      get onmessage() {return super.onmessage;}
      set onmessage(handler) {
        super.onmessage=handler && (event=>setTimeout(()=>handler.call(this,event),350));
      }
    };
  });
  let releaseRefusal;
  const refusalGate=new Promise(resolve=>{releaseRefusal=resolve;});
  let releaseVideo;
  const videoGate=new Promise(resolve=>{releaseVideo=resolve;});
  let releaseResultRefusal;
  const resultRefusalGate=new Promise(resolve=>{releaseResultRefusal=resolve;});
  let releaseLocal;
  const localGate=new Promise(resolve=>{releaseLocal=resolve;});
  page.setDefaultTimeout(12000);
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  const click=name=>page.getByRole('button',{name,exact:true}).click();
  try {
    const {url}=service;
    await page.goto(url);
    await click('Настройки');
    await click('Выбрать канал');
    await page.getByRole('searchbox',{name:'Поиск каналов для репостов'}).fill('репостов');
    await click('Канал для репостов');
    const other=await context.newPage();
    try {
      await other.goto(url);
      await other.getByRole('button',{name:'Настройки',exact:true}).click();
      await other.getByLabel('Глобальный максимум BPM').fill('220');
      await other.getByLabel('Кэш медиа Telegram, МиБ').fill('768');
      await other.getByLabel('Максимальный размер файла Telegram, МиБ').fill('256');
      const otherSaved=other.waitForResponse(r=>r.url().endsWith('/api/settings') && r.request().method()==='PUT');
      await other.getByRole('button',{name:'Сохранить',exact:true}).click();
      assert.equal((await otherSaved).status(),200);
    } finally { await other.close(); }
    const saved=page.waitForResponse(r=>r.url().endsWith('/api/settings') && r.request().method()==='PUT');
    await click('Сохранить');
    const settings=await (await saved).json();
    assert.equal(settings.telegram_repost.peer,'-1000000000222');
    assert.equal(settings.max_bpm,220);
    assert.equal(settings.media_cache_mib,768);
    assert.equal(settings.media_file_limit_mib,256);
    assert.equal((await page.request.put(url+'/api/settings',{data:{telegram_repost:null}})).status(),200);
    await page.getByLabel('Глобальный максимум BPM').fill('221');
    await click('Сохранить');
    await page.getByText('Канал не выбран',{exact:true}).waitFor();
    await click('Выбрать канал');
    await page.getByRole('searchbox',{name:'Поиск каналов для репостов'}).fill('репостов');
    await click('Канал для репостов');
    const restored=page.waitForResponse(r=>r.url().endsWith('/api/settings') && r.request().method()==='PUT');
    await click('Сохранить');
    assert.equal((await (await restored).json()).telegram_repost.peer,'-1000000000222');
    const preset=await (await page.request.get(url+'/api/defaults')).json();
    preset.warmup_enabled=false;
    preset.full.enabled=preset.ruin.enabled=false;
    preset.denial_enabled=true;
    preset.final={full:0,ruin:0,denial:100};
    Object.assign(preset.media,{sources:['tg:41:-100111'],photo_seconds:2,gif_mode:'fixed',gif_seconds:4});
    assert.equal((await page.request.post(url+'/api/presets',{data:preset})).status(),201);
    await click('Генераторы');
    await click('Запустить');
    await click('Перейти в игру');
    await page.getByRole('button',{name:'Начать сессию',exact:true}).click();
    const heart=page.getByRole('button',{name:'Репост в Telegram'});
    const ready=kind=>page.waitForFunction(type=>{
      const {document}=globalThis;
      const visible=[...document.querySelectorAll('[data-telegram-kind]:not([hidden])')].at(-1);
      return visible?.dataset.telegramKind===type && !document.querySelector('[data-repost]').disabled;
    },kind);
    const confirmed=()=>page.getByText('Отправлено в «Канал для репостов»',{exact:true}).waitFor();
    await ready('photo');
    await page.keyboard.down('l');
    await page.keyboard.down('l');
    await page.keyboard.up('l');
    await confirmed();
    assert.equal(await heart.getAttribute('aria-pressed'),'true');
    assert.equal(await heart.isDisabled(),true);
    await page.screenshot({path:join(profile,'repost-in-game.png')});
    await ready('photo');
    await page.route('**/api/telegram/repost',async route=>{
      await refusalGate;
      await route.fulfill({status:403,json:{detail:'Источник запретил пересылку этого медиа'}});
    },{times:1});
    const pending=page.waitForRequest('**/api/telegram/repost');
    await heart.click();
    await pending;
    await ready('gif');
    await heart.click();
    await confirmed();
    releaseRefusal();
    await page.getByText('Источник запретил пересылку этого медиа',{exact:true}).waitFor();
    await ready('video');
    await page.route('**/api/telegram/repost',async route=>{
      await videoGate;
      await route.continue();
    },{times:1});
    const videoRequest=page.waitForRequest('**/api/telegram/repost');
    const videoResponse=page.waitForResponse(r=>r.url().endsWith('/api/telegram/repost'));
    await page.keyboard.press('l');
    await videoRequest;
    await ready('photo');
    releaseVideo();
    assert.equal((await videoResponse).status(),204);
    const localRequest=page.waitForRequest(r=>r.url().endsWith('/api/live') && r.method()==='POST' &&
      r.postDataJSON().action==='shown');
    const localFrame=page.waitForResponse(r=>r.url().endsWith('/api/live') && r.request().method()==='POST' &&
      r.request().postDataJSON().action==='shown');
    const delayLocal=async route=>{
      const request=route.request();
      if (request.method()==='POST' && request.postDataJSON()?.action==='shown') await localGate;
      await route.continue();
    };
    await page.route('**/api/live',delayLocal);
    await page.getByRole('button',{name:'Звук и медиа',exact:true}).click();
    await page.locator('[data-file]').setInputFiles(resolve('docs/research/fap-instructor-ui/study.jpg'));
    await localRequest;
    assert.equal(await heart.isDisabled(),true);
    await page.keyboard.press('l');
    assert.deepEqual(calls(profile,'repost'),[12,14,15]);
    await click('Вернуться к Telegram');
    await ready('gif');
    releaseLocal();
    assert.equal((await localFrame).status(),200);
    await page.unroute('**/api/live',delayLocal);
    const returnedRepost=page.waitForResponse(r=>r.url().endsWith('/api/telegram/repost'));
    await page.keyboard.press('l');
    assert.equal((await returnedRepost).status(),204);
    assert.deepEqual(calls(profile,'repost'),[12,14,15,17]);
    await ready('photo');
    await page.route('**/api/telegram/repost',async route=>{
      await resultRefusalGate;
      await route.fulfill({status:403,json:{detail:'Telegram отклонил отправку медиа'}});
    },{times:1});
    const delayed=page.waitForRequest('**/api/telegram/repost');
    await heart.click();
    await delayed;
    const history=page.waitForRequest('**/api/history/*');
    await page.keyboard.press('o');
    await history;
    releaseResultRefusal();
    await page.getByText('Telegram отклонил отправку медиа',{exact:true}).waitFor();
    await page.getByRole('button',{name:'К генераторам',exact:true}).waitFor();
    await page.getByText('Telegram отклонил отправку медиа',{exact:true}).waitFor();
    assert.deepEqual(errors,[]);
    console.log('PASS Chrome Telegram repost: L, heart, photo/GIF/video, one album item, rejected repost. '+profile);
  } finally {
    releaseRefusal();
    releaseVideo();
    releaseResultRefusal();
    releaseLocal();
    try { await context.close(); } finally { await service.stop(); }
  }
}

async function checkNavigation(browser,profile) {
  const service=await start(profile,false);
  const page=await browser.newPage({viewport:{width:1366,height:880}});
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  page.setDefaultTimeout(15000);
  try {
    const {url}=service;
    const data=await (await page.request.get(url+'/api/defaults')).json();
    Object.assign(data,{name:'Проверка медианавигации',duration:[2,2],warmup_enabled:false,
      patterns:['red_green'],interval:[1,1]});
    Object.assign(data.stroking,{light_cycles:[2,2],green_seconds:[3,3],red_seconds:[2,2]});
    Object.assign(data.media,{sources:['tg:41:-100111'],photo_seconds:4,gif_mode:'fixed',gif_seconds:9});
    data.edge.enabled=data.ruin.enabled=false;
    data.final={full:100,ruin:0,denial:0};
    assert.equal((await page.request.post(url+'/api/presets',{data})).status(),201);
    const button=name=>page.getByRole('button',{name,exact:true});
    const go=()=>button('Перейти в игру').click();
    const mediaLink=page.getByRole('link',{name:'Открыть в Telegram'});
    const at=message=>mediaLink.and(page.locator(`[href^="https://t.me/c/111/${message}"]`)).waitFor();
    const skipped=()=>page.waitForResponse(response=>response.url().endsWith('/telegram/skip'));
    const liveResponse=action=>page.waitForResponse(response=>response.url()===url+'/api/live' &&
      response.request().method()==='POST' && response.request().postDataJSON().action===action);
    async function settleCommand(responding) {
      const response=await responding;
      assert.ok(response.ok());
      await response.finished();
      // The WebSocket updates the button before the command's HTTP handler clears its busy flag.
      await page.evaluate(()=>new Promise(resolve=>globalThis.requestAnimationFrame(()=>
        globalThis.requestAnimationFrame(resolve))));
    }
    await page.goto(url);
    await button('Запустить').click();
    await page.getByText('Готовых вложений: 8',{exact:false}).waitFor();
    await go();
    await page.getByRole('button',{name:'Начать сессию',exact:true}).click();
    await at(12);
    await page.locator('[data-pattern]').filter({hasText:'Зелёный свет'}).waitFor();
    await button('Скрыть медиа').click();
    const hidden=page.locator('.game-stage.media-hidden');
    await hidden.waitFor();
    const toGif=page.waitForResponse(r=>r.headers()['x-media-link']==='https://t.me/c/111/14');
    const next=button('Следующее медиа');
    const skipped13=skipped();
    const ready13=page.waitForResponse(r=>r.headers()['x-media-link']==='https://t.me/c/111/13?single');
    await ready13;
    await next.click();
    assert.equal((await skipped13).status(),204);
    await toGif;
    await page.locator('canvas[data-telegram-kind="gif"]:visible').waitFor();
    assert.equal(await mediaLink.isVisible(),false);
    assert.deepEqual(calls(profile,'read'),[12]);
    await page.keyboard.press('p');
    await button('P · Продолжить').waitFor();
    const shownPaused=page.waitForResponse(response=>response.url().endsWith('/telegram/shown'));
    await button('Показать медиа').click();
    await at(14);
    assert.equal((await shownPaused).status(),204);
    const canvas=page.locator('canvas[data-telegram-kind="gif"]:visible');
    const before=await canvas.evaluate(node=>node.toDataURL());
    const time=await page.locator('time').textContent();
    await delay(1250);
    assert.equal(await canvas.evaluate(node=>node.toDataURL()),before);
    assert.equal(await page.locator('time').textContent(),time);
    await page.keyboard.press('p');
    await page.waitForFunction(previous=>{
      const node=globalThis.document.querySelector('canvas[data-telegram-kind="gif"]:not([hidden])');
      return node && node.toDataURL()!==previous;
    },before,{timeout:4000});
    let replayAttempts=0;
    const temporaryConflict=async route=>{
      if (++replayAttempts===1) {
        await route.fulfill({status:409,json:{detail:'Кэш занят. Попробуйте снова'}});
      } else await route.continue();
    };
    await page.route('**/api/telegram/replay/0',temporaryConflict);
    await button('Предыдущее медиа').click();
    await at(12);
    assert.equal(replayAttempts,2);
    await page.unroute('**/api/telegram/replay/0',temporaryConflict);
    await next.click();
    await at(14);
    assert.deepEqual(calls(profile,'read'),[12,14]);
    assert.equal(calls(profile,'download').filter(id=>id===12).length,1);
    const missing=route=>route.fulfill({status:404,json:{detail:'Вложение больше недоступно'}});
    await page.route('**/api/telegram/replay/0',missing);
    await button('Предыдущее медиа').click();
    await page.getByText('Вложение больше недоступно',{exact:true}).waitFor();
    await at(14);
    await page.unroute('**/api/telegram/replay/0',missing);
    await button('Предыдущее медиа').click();
    await at(12);
    await next.click();
    await at(14);
    await button('Скрыть медиа').click();
    await next.click();
    await page.locator('video[data-telegram-kind="video"]:not(.pending-frame):visible').waitFor();
    const shownWhilePausing=page.waitForResponse(response=>response.url().endsWith('/telegram/shown'));
    const stillFramePause=liveResponse('pause');
    await page.evaluate(()=>{
      // Both actions can arrive before the scheduled paint callback.
      globalThis.document.querySelector('[data-hide-media]').click();
      globalThis.document.querySelector('[data-pause]').click();
    });
    await button('P · Продолжить').waitFor();
    assert.equal((await shownWhilePausing).status(),204);
    await at(15);
    await settleCommand(stillFramePause);
    await page.keyboard.press('p');
    await button('Предыдущее медиа').click();
    await at(14);
    await button('Предыдущее медиа').click();
    await at(12);
    await page.route('**/api/telegram/replay/1',missing);
    await next.click();
    await page.getByText('Вложение больше недоступно',{exact:true}).waitFor();
    await page.route('**/api/live',async route=>{
      if (route.request().method()!=='POST' || route.request().postDataJSON().action!=='pause') {
        await route.continue();
        return;
      }
      const response=await route.fetch();
      await delay(400);
      await route.fulfill({response});
    });
    await page.evaluate(()=>{
      const document=globalThis.document;
      const stage=document.querySelector('.game-stage');
      const observer=new globalThis.MutationObserver(()=>{
        const video=stage.querySelector('video[data-telegram-kind="video"]:not([hidden])');
        if (video && video.readyState>=2) {
          observer.disconnect();
          stage.querySelector('[data-pause]').click();
        }
      });
      observer.observe(stage,{subtree:true,childList:true,attributes:true,attributeFilter:['hidden']});
    });
    const prePaintPause=liveResponse('pause');
    await next.click();
    await button('P · Продолжить').waitFor();
    await at(12);
    await settleCommand(prePaintPause);
    const resumed=liveResponse('resume');
    const [videoShown]=await Promise.all([
      page.waitForResponse(response=>response.url().endsWith('/telegram/shown')),
      page.keyboard.press('p')
    ]);
    await at(15);
    assert.equal(videoShown.status(),204);
    await settleCommand(resumed);
    await page.keyboard.press('p');
    await button('P · Продолжить').waitFor();
    assert.deepEqual(calls(profile,'read'),[12,14,15]);
    await page.screenshot({path:join(profile,'replay-video-paused.png')});
    await button('К карточке запуска').click();
    await go();
    await button('Вернуть управление').click();
    await button('P · Продолжить').waitFor();
    assert.deepEqual(errors,[]);
    console.log('PASS Chrome media navigation, hidden skip, GIF pause and Telegram links. '+profile);
  } finally {
    try {await page.close();} finally {await service.stop();}
  }
}

async function checkTabletPlayback(browser,profile) {
  const service=await start(profile,false,false,true);
  const page=await browser.newPage({viewport:{width:1024,height:768},hasTouch:true,isMobile:true});
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  try {
    const {url}=service;
    await page.addInitScript(()=>{
      const AudioContext=globalThis.AudioContext;
      globalThis.tabletClicks=0;
      const sourceStart=globalThis.AudioBufferSourceNode.prototype.start;
      globalThis.AudioBufferSourceNode.prototype.start=function(...args) {
        globalThis.tabletClicks++;
        return sourceStart.apply(this,args);
      };
      globalThis.AudioContext=class extends AudioContext {
        constructor(options) {
          super(options);
          globalThis.tabletContext=this;
        }
      };
      const video=globalThis.HTMLVideoElement.prototype;
      const play=video.play;
      const requestFrame=video.requestVideoFrameCallback;
      video.requestVideoFrameCallback=function(callback) {
        return requestFrame.call(this,(...args)=>{
          if (this.dataset.testVideo==='1') return;
          if (this.dataset.testVideo==='2') {
            Object.defineProperty(this,'readyState',{configurable:true,value:1});
            globalThis.setTimeout(()=>delete this.readyState,120);
          }
          callback(...args);
        });
      };
      let videos=0;
      globalThis.tabletAttempts=[];
      const fetch=globalThis.fetch.bind(globalThis);
      let gifOffers=0, brokenOffer;
      globalThis.fetch=async (path,options)=>{
        const response=await fetch(path,options);
        if (path!=='/api/telegram/next' || response.headers.get('X-Media-Kind')!=='gif') return response;
        const offer=response.headers.get('X-Offer');
        if (++gifOffers===2) brokenOffer=offer;
        if (offer!==brokenOffer) return response;
        await response.body.cancel();
        const body=new globalThis.ReadableStream({start(controller){controller.error(new TypeError('Transfer lost'));}});
        return new globalThis.Response(body,{headers:response.headers});
      };
      video.play=function() {
        if (this.dataset.telegramKind!=='video') return play.call(this);
        if (!this.dataset.testVideo) this.dataset.testVideo=String(++videos);
        globalThis.tabletAttempts.push([Number(this.dataset.testVideo),this.muted]);
        if (!this.muted) return Promise.reject(new DOMException('Gesture required','NotAllowedError'));
        if (this.dataset.testVideo==='1') return new Promise(()=>{});
        return play.call(this);
      };
      const timer=globalThis.setTimeout.bind(globalThis);
      globalThis.setTimeout=(fn,ms,...args)=>timer(fn,ms===10000 ? 500 : ms,...args);
    });
    const id=await configure(page,url,false);
    await page.goto(url+'/#launch/'+id);
    await page.getByRole('button',{name:'Перейти в игру',exact:true}).click();
    await page.getByRole('button',{name:'Начать сессию',exact:true}).click();
    await page.waitForFunction(()=>globalThis.tabletClicks>1);
    const before=await page.evaluate(async()=>{
      await globalThis.tabletContext.suspend();
      return globalThis.tabletClicks;
    });
    await page.waitForFunction(count=>globalThis.tabletContext.state==='running' &&
      globalThis.tabletClicks>count,before,{timeout:5000});
    await page.waitForFunction(()=>globalThis.tabletAttempts.some(([video,muted])=>video===2 && muted),
      null,{timeout:25000});
    const unmute=page.getByRole('button',{name:'Включить звук видео',exact:true});
    await unmute.waitFor();
    assert.equal(await page.getByRole('button',{name:'Включить видео',exact:true}).isVisible(),false);
    assert.deepEqual(await page.evaluate(()=>globalThis.tabletAttempts.slice(0,4)),
      [[1,false],[1,true],[2,false],[2,true]]);
    assert.ok(calls(profile,'read').includes(16));
    assert.equal(calls(profile,'read').includes(15),false);
    assert.ok(calls(profile,'read').includes(18));
    assert.equal(calls(profile,'read').includes(17),false);
    assert.ok(calls(profile,'download').includes(11));
    assert.equal(calls(profile,'read').includes(11),false);
    for (let attempt=0; attempt<25 && !calls(profile,'read').includes(19); attempt++) await delay(80);
    assert.ok(calls(profile,'read').includes(19));
    assert.deepEqual(errors,[]);
    console.log('PASS Chrome tablet playback: muted autoplay, stalled video skipped, next media shown and audio recovered.');
  } finally {
    try {await page.close();} finally {await service.stop();}
  }
}

// Exercise the actual player and browser decoders without a live session.
async function playerPage(browser, files, settings={}) {
  const page=await browser.newPage();
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  page.setDefaultTimeout(5000);
  await page.route('**/*',route=>{
    const path=new URL(route.request().url()).pathname;
    if (path==='/') return route.fulfill({contentType:'text/html',body:
      '<link rel="stylesheet" href="/game.css"><main class="game-stage"><a data-telegram-link></a>'+
      '<output></output><button></button><input value="50"></main>'});
    if (['/game.css','/media.js','/gif-player.js'].includes(path))
      return route.fulfill({path:join('edging_hub/web',path)});
    return route.abort();
  });
  await page.goto('http://127.0.0.1/');
  const fixtures=files.map(([kind,file])=>({kind,video:file.endsWith('.webm'),
    bytes:readFileSync(join('tests/fixtures/media',file)).toString('base64')}));
  await page.evaluate(async ({fixtures,settings})=>{
    const win=globalThis;
    const {TelegramPlayer}=await import('/media.js');
    const stage=win.document.querySelector('main');
    let lease={session:'test',ticket:'test',local:true,settings:{photo_seconds:5,gif_mode:'fixed',
      gif_seconds:.25,video_mode:'full',...settings}};
    const state=win.state={calls:[],shown:[],events:[],blocked:{}};
    const player=win.player=new TelegramPlayer(stage,stage.querySelector('output'),stage.querySelector('button'),
      stage.querySelector('input'),()=>0,()=>{},()=>{});
    player.diagnostic=event=>state.events.push(event);
    let running=true;
    win.resume=()=>{running=true; player.update(lease,true);};
    win.reconnect=changes=>{lease={...lease,...changes};player.update(lease,running);};
    win.pause=()=>{running=false; player.update(lease,false);};
    win.setInterval(()=>player.update(lease,running),100);
    win.fetch=async (path,options)=>{
      const name=path.split('/telegram/')[1];
      const token=options.headers['X-Offer'];
      state.calls.push({name,token,at:performance.now()});
      const error=state.blocked[name];
      if (error) {
        delete state.blocked[name];
        return new Response(JSON.stringify({detail:'Подождите'}),{status:429,headers:{
          'Retry-After':String(error.seconds),...(error.retained?{'X-Offer-Retained':'1'}:{})}});
      }
      if (name==='shown') {
        const index=Number(token.split('/')[0]);
        state.shown.push(index);
        state.count=Math.max(state.count||0,index+1);
        return new Response(null,{status:204,headers:{'X-History-Count':state.count,'X-History-Index':index}});
      }
      if (name==='ready') return new Response(null,{status:204,headers:{'X-Media-Link':'/item/'+token}});
      if (name==='release') return new Response(null,{status:204});
      const index=name==='next'?state.count||0:Number(name.split('/')[1]);
      if (!fixtures[index]) return new Response(null,{status:204});
      const {kind,bytes,video}=fixtures[index];
      const body=kind==='photo' ? await new Promise(resolve=>{
        const canvas=win.document.createElement('canvas');
        canvas.getContext('2d').fillRect(0,0,canvas.width,canvas.height);
        canvas.toBlob(resolve);
      }) : Uint8Array.from(win.atob(bytes),c=>c.charCodeAt(0));
      return new Response(body,{headers:{'Content-Type':video?'video/webm':kind==='gif'?'image/gif':'image/png',
        'X-Offer':index+'/'+state.calls.length,'X-Media-Kind':kind,'X-History-Count':state.count||0}});
    };
    win.resume();
  },{fixtures,settings});
  return {page,errors};
}

async function checkTicketChange(browser) {
  const {page,errors}=await playerPage(browser,[['video','brief.webm'],['photo','short.gif']]);
  try {
    await page.waitForFunction(()=>globalThis.player.item?.confirmed);
    await page.evaluate(()=>{
      const {player,state}=globalThis;
      state.first=player.item.node;
      player.waitForRetry(player.run,{delay:2400});
      state.until=player.wait.until;
      globalThis.reconnect({ticket:'replacement'});
    });
    assert.ok(await page.evaluate(()=>{
      const {player,state}=globalThis;
      return player.hasFrame() && player.item.node===state.first && player.historyCount===1 &&
        player.wait?.until===state.until && !player.repostable() && !state.first.paused;
    }),'local ticket rotation must preserve playback and the flood deadline');
    await page.waitForFunction(()=>globalThis.player.item?.index===1,null,{timeout:7000});
    assert.deepEqual(await page.evaluate(()=>globalThis.state.shown),[0,1]);
    assert.ok(await page.evaluate(()=>{
      const {player}=globalThis;
      const before=player.item.node;
      globalThis.reconnect({session:'another-session',ticket:'new'});
      return !before.isConnected && !player.historyCount && !player.hasFrame();
    }));
    assert.deepEqual(errors,[]);
    console.log('PASS Chrome local ticket rotation preserves the current video, deadline and history.');
  } finally {await page.close();}
}

async function checkReplayWait(browser) {
  const photo=['photo','short.gif'];
  const {page,errors}=await playerPage(browser,[photo,photo,photo]);
  const shown=count=>page.waitForFunction(n=>globalThis.state.shown.length===n && globalThis.player.item.confirmed,count);
  try {
    await shown(1);
    for (const [i,direction] of [1,1,-1,-1].entries()) {
      await page.evaluate(d=>globalThis.player.navigate(d),direction);
      await shown(i+2);
    }
    await page.evaluate(()=>{globalThis.state.blocked['replay/1']={seconds:18};});
    await page.waitForFunction(()=>globalThis.state.calls.filter(c=>c.name==='replay/1').length===2,null,{timeout:7000});
    await delay(250);
    assert.match(await page.locator('output').innerText(),/18 с/);
    assert.equal(await page.evaluate(()=>globalThis.player.repostable()?.index),0);
    await page.waitForFunction(()=>globalThis.state.shown.length===6,null,{timeout:20000});
    const {calls,shown:indices}=await page.evaluate(()=>globalThis.state);
    const attempts=calls.filter(c=>c.name==='replay/1');
    assert.equal(attempts.length,3);
    assert.ok(attempts[2].at-attempts[1].at>=18000);
    assert.deepEqual(indices,[0,1,2,1,0,1]);
    assert.deepEqual(errors,[]);
    console.log('PASS Chrome history: two steps back, timed replay, Retry-After 18.');
  } finally {await page.close();}
}

async function checkContinuousPlayback(browser) {
  for (const [kind,file,settings] of [
    ['video','brief.webm',{}],['video','clip.webm',{video_mode:'limited',video_seconds:.25}],
    ['gif','clip.webm',{}],['gif','short.gif',{}]
  ]) {
    const {page,errors}=await playerPage(browser,[[kind,file]],settings);
    try {
      await page.waitForFunction(()=>globalThis.player.item?.done);
      const playing=await page.evaluate(()=>{
        const item=globalThis.player.item;
        return item.gif ? item.gif.running : !item.node.paused && item.node.loop;
      });
      assert.ok(playing,kind+' '+file+' stopped before its replacement');
      await page.evaluate(()=>globalThis.pause());
      assert.ok(await page.evaluate(()=>{
        const item=globalThis.player.item;
        return item.gif ? !item.gif.running : item.node.paused;
      }));
      await page.evaluate(()=>globalThis.resume());
      await page.waitForFunction(()=>{
        const item=globalThis.player.item;
        return item.gif ? item.gif.running && item.gif.index>1 : !item.node.paused && item.node.currentTime>0;
      });
      assert.deepEqual(await page.evaluate(()=>globalThis.state.shown),[0]);
      assert.deepEqual(errors,[]);
    } finally {await page.close();}
  }
  console.log('PASS Chrome continuous playback: ended and limited video, GIF video and canvas, pause/resume.');
}

async function checkReadyWait(browser) {
  const photo=['photo','short.gif'];
  for (const retained of [true,false]) {
    const {page,errors}=await playerPage(browser,[photo,photo]);
    try {
      await page.waitForFunction(()=>globalThis.player.incoming?.decoded);
      await page.evaluate(keep=>{
        const {state,player}=globalThis;
        state.blocked.ready={seconds:2,retained:keep};
        state.old=player.item.token;
        player.navigate(1);
      },retained);
      await page.waitForFunction(()=>globalThis.player.wait);
      assert.equal(await page.evaluate(()=>globalThis.player.repostable()?.token===globalThis.state.old),true);
      await page.evaluate(()=>globalThis.pause());
      await delay(2100);
      assert.deepEqual(await page.evaluate(()=>globalThis.state.shown),[0]);
      await page.evaluate(()=>globalThis.resume());
      await page.waitForFunction(()=>globalThis.state.shown.length===2);
      const {calls,shown,events}=await page.evaluate(()=>globalThis.state);
      const ready=calls.filter(call=>call.name==='ready');
      assert.equal(ready.length,3);
      assert.equal(ready[1].token===ready[2].token,retained);
      assert.ok(ready[2].at-ready[1].at>=2000);
      assert.equal(calls.filter(call=>call.name==='next' && call.at<ready[2].at).length,retained?2:3);
      assert.deepEqual(shown,[0,1]);
      assert.deepEqual(events.filter(event=>event.operation==='wait').map(event=>event.outcome),['start','ok']);
      assert.equal(events.filter(event=>event.operation==='frame' && event.outcome==='ok').length,2);
      assert.ok(events.every(event=>event.component==='player' && Number.isInteger(event.elapsed_ms) &&
        typeof event.value==='number' && Object.keys(event).length===5));
      assert.deepEqual(errors,[]);
    } finally {await page.close();}
  }
  console.log('PASS Chrome ready: retained and expired offers, pause during Retry-After, one receipt per frame.');
}

async function checkVideoHandoff(browser) {
  const clip=['video','clip.webm'];
  const {page,errors}=await playerPage(browser,[clip,clip],{video_mode:'limited',video_seconds:.6});
  try {
    await page.waitForFunction(()=>globalThis.player.item?.confirmed);
    await page.evaluate(()=>{
      const win=globalThis;
      const {player,state}=win;
      const original=win.HTMLVideoElement.prototype.requestVideoFrameCallback;
      win.HTMLVideoElement.prototype.requestVideoFrameCallback=function(callback) {
        return original.call(this,(...args)=>{state.deliver=()=>callback(...args);});
      };
      state.old=player.item.token;
      state.overlap=false;
      const sample=()=>{
        const nodes=[...win.document.querySelectorAll('video')];
        state.overlap ||= nodes.filter(node=>!node.muted && !node.paused).length>1;
        win.requestAnimationFrame(sample);
      };
      sample();
    });
    await page.waitForFunction(()=>globalThis.state.deliver);
    assert.ok(await page.evaluate(()=>{
      const {player,state}=globalThis;
      return player.repostable()?.token===state.old && !player.previous.node.paused &&
        player.item.node.classList.contains('pending-frame') && player.item.node.muted;
    }));
    await page.evaluate(()=>globalThis.state.deliver());
    await page.waitForFunction(()=>globalThis.player.item?.confirmed && globalThis.player.item.index===1);
    assert.ok(await page.evaluate(()=>!globalThis.state.overlap && !globalThis.player.item.node.muted));
    assert.deepEqual(await page.evaluate(()=>globalThis.state.shown),[0,1]);
    assert.deepEqual(errors,[]);
  } finally {await page.close();}
  console.log('PASS Chrome video handoff: old frame and repost target until first frame, no overlapping audio.');
}

async function run() {
  mkdirSync('audit',{recursive:true});
  const profile=mkdtempSync(resolve('audit/browser-telegram-media-'));
  const folders=['cold','warm','overrides'];
  for(const folder of folders) mkdirSync(join(profile,folder));
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    if (process.argv.includes('--ticket-only')) {await checkTicketChange(browser); return;}
    if (process.argv.includes('--replay-wait-only')) {await checkReplayWait(browser); return;}
    if (process.argv.includes('--continuous-only')) {
      await checkContinuousPlayback(browser);
      await checkReadyWait(browser);
      await checkVideoHandoff(browser);
      return;
    }
    const repostOnly=process.argv.includes('--repost-only');
    if (repostOnly) { await checkReposts(browser,profile); return; }
    if (process.argv.includes('--navigation-only')) {await checkNavigation(browser,profile); return; }
    if (process.argv.includes('--tablet-only')) {await checkTabletPlayback(browser,profile); return;}
    const result=[];
    for(const mode of folders) result.push(await measure(browser,join(profile,mode),mode));
    assert.ok(result[1].firstFrameMs<result[0].firstFrameMs,JSON.stringify(result));
    writeFileSync(join(profile,'measurement.json'),JSON.stringify(result,null,2));
    console.log('PASS Chrome Telegram cache: '+JSON.stringify(result)+' '+profile);
    const repost=join(profile,'repost');
    mkdirSync(repost);
    await checkReposts(browser,repost);
    const navigation=join(profile,'navigation');
    mkdirSync(navigation);
    await checkNavigation(browser,navigation);
    const tablet=join(profile,'tablet');
    mkdirSync(tablet);
    await checkTabletPlayback(browser,tablet);
    await checkTicketChange(browser);
    await checkContinuousPlayback(browser);
    await checkReadyWait(browser);
    await checkVideoHandoff(browser);
    await checkReplayWait(browser);
  } finally {await browser.close();}
}

run().catch(error=>{console.error(error);process.exitCode=1;});
