/* global document, Node, HTMLVideoElement */
const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const { mkdirSync, mkdtempSync, readFileSync, existsSync } = require('node:fs');
const { join, resolve } = require('node:path');
const { createServer } = require('node:net');
const assert = require('node:assert/strict');

const audit = resolve('audit');
mkdirSync(audit, { recursive: true });
const profile = mkdtempSync(join(audit, 'browser-ux-'));
const delay = ms => new Promise(done => setTimeout(done, ms));
const button = (page, name) => page.getByRole('button', { name, exact: true });
const visible = (page, selector) => page.locator(selector + ':visible');

async function openLaunch(page, url) {
  await page.goto(url);
  await button(page, 'Запустить').click();
}

async function checkHud(main, url) {
  const [preset] = await (await main.request.get(url + '/api/presets')).json();
  for (const touch of [false, true]) {
    const page = await main.context().browser().newPage({
      viewport: touch ? {width: 375, height: 780} : {width: 1280, height: 800}, hasTouch: touch,
    });
    const errors = [], actions = [];
    page.on('pageerror', error => errors.push(error.message));
    page.setDefaultTimeout(4000);
    try {
      let socket;
      const frame = (state, extra = {}) => socket.send(JSON.stringify({
        control: true, volume: 0, name: preset.name, ...extra,
        state: state && {id:'hud', elapsed:8, actions:['pause'], hide_event_counts:true, bpm:120,
          tempo_cap:180, edge_confirm_allowed:true, ...state},
        beat: {ticks:[], mask:[], clock:0, pattern:'double', bpm:120},
      }));
      await page.routeWebSocket('**/api/live/ws', client => {
        if (socket) return; // Keep the reconnect pending until the disconnected HUD is checked.
        socket = client;
        frame(null, {ticket: 'test'});
      });
      await page.route(url + '/api/live', route => {
        if (route.request().method() !== 'POST') return route.continue();
        actions.push(route.request().postDataJSON().action);
        return route.fulfill({json: {id:'hud'}});
      });
      await page.goto(url + '/#ready/' + preset.id);
      const prompt = page.locator('.game-center'), readout = page.locator('[data-beat-readout]');
      const opacity = async (locator, value) => {
        await locator.waitFor();
        await locator.evaluate(async node => {
          await Promise.all(node.getAnimations().map(animation => animation.finished));
        });
        assert.equal(await locator.evaluate(node => globalThis.getComputedStyle(node).opacity), String(value), String(locator));
      };
      const shot = name => page.screenshot({path: join(profile, 'hud-' + name + '.png')});
      await button(page, 'Начать сессию').waitFor();
      await opacity(prompt, 1);
      await page.locator('.game-stage').click({position: {x: 2, y: 2}});
      frame({phase:'edge_ready'});
      await page.getByRole('heading', {name:'Ты уже на краю?'}).waitFor();
      await readout.getByText('120 BPM').waitFor();
      await readout.getByText('Предел 180 BPM').waitFor();
      await opacity(readout, .6);
      await opacity(prompt, .6);
      await shot(touch ? 'touch' : 'idle');
      if (touch) {
        const clear = await page.locator('[data-stop-session]').evaluate(stop => {
          const button = stop.getBoundingClientRect();
          const clock = document.querySelector('.top-right').getBoundingClientRect();
          return button.right <= clock.left || button.bottom <= clock.top;
        });
        assert.ok(clear, 'The clock must not cover the stop button');
      }
      const confirm = async input => {
        const [reply] = await Promise.all([
          page.waitForResponse(reply => reply.url() === url + '/api/live' && reply.request().method() === 'POST'),
          input(),
        ]);
        assert.ok(reply.ok());
      };
      if (touch) {
        const cdp = await page.context().newCDPSession(page);
        for (const block of [readout, prompt]) {
          const box = await block.boundingBox();
          await cdp.send('Input.dispatchTouchEvent', {type:'touchStart',
            touchPoints:[{x:box.x + 8, y:box.y + 8}]});
          const element = await block.elementHandle();
          await page.waitForFunction(node => globalThis.getComputedStyle(node).opacity === '1', element);
          await cdp.send('Input.dispatchTouchEvent', {type:'touchEnd', touchPoints:[]});
          await page.waitForFunction(node => globalThis.getComputedStyle(node).opacity === '0.6', element);
        }
        await cdp.detach();
        await confirm(() => button(page, 'Да (Z)').tap());
      } else {
        assert.equal(await prompt.evaluate(node => globalThis.getComputedStyle(node).transitionDuration), '0.15s');
        await readout.hover();
        await opacity(readout, 1);
        await opacity(prompt, .6);
        await shot('tempo');
        await prompt.hover();
        await opacity(readout, .6);
        await opacity(prompt, 1);
        await shot('edge');
        await page.mouse.move(0, 0);
        await opacity(prompt, .6);
        await page.locator('[data-primary]').focus();
        await page.keyboard.press('Tab');
        await opacity(prompt, 1);
        await page.keyboard.press('Tab');
        await opacity(readout, 1);
        await opacity(prompt, .6);
        await shot('focus');
        await page.emulateMedia({reducedMotion:'reduce'});
        await page.keyboard.press('Shift+Tab');
        assert.equal(await prompt.evaluate(node => globalThis.getComputedStyle(node).transitionDuration), '0s');
        await page.keyboard.press('Shift+Tab');
        await confirm(() => page.keyboard.press('Enter'));
        await page.mouse.move(0, 0);
        frame({phase:'play', dialogue:{text:'Всё получается!'}});
        await opacity(page.locator('[data-dialogue]'), 1);
        await shot('dialogue');
        for (const phase of ['full_active','ruin_active']) {
          frame({phase, full_confirm_allowed:phase==='full_active', dialogue:{text:'Так держать!'}});
          await page.getByRole('heading', {name:phase==='full_active' ? 'Давай, кончай' : 'Разрушь свой оргазм'}).waitFor();
          await opacity(prompt, 1);
          await opacity(prompt.locator('[data-cue]'), 1);
          await opacity(prompt.locator('h1'), .6);
          await opacity(prompt.locator('button'), .6);
          await shot(phase);
        }
        frame({phase:'lube'});
        await page.getByRole('heading', {name:'Нанеси смазку'}).waitFor();
        await opacity(prompt, .6);
        frame({phase:'question', question:'Продолжить игру?'});
        await page.getByRole('heading', {name:'Продолжить игру?'}).waitFor();
        await opacity(prompt, .6);
        frame({phase:'paused'}, {control:false, available:true});
        await button(page, 'Вернуть управление').waitFor();
        await opacity(prompt, 1);
        await opacity(readout, 1);
        frame({phase:'paused'}, {civet_refill:'lost'});
        await button(page, 'Переподключить Civet').waitFor();
        await opacity(prompt, 1);
        await opacity(readout, 1);
        await shot('civet');
        frame({phase:'edge_ready'});
        await page.getByRole('heading', {name:'Ты уже на краю?'}).waitFor();
        await page.locator('.game-stage').click({position: {x: 2, y: 2}});
        await opacity(prompt, .6);
        await opacity(readout, .6);
        await socket.close({code:1011});
        await page.getByText('Связь прервана. Переподключение…', {exact:true}).waitFor();
        await opacity(prompt, 1);
        await opacity(readout, 1);
        assert.ok(await button(page, 'Да (Z)').isDisabled());
        await shot('disconnected');
      }
      assert.deepEqual(actions, ['confirm_edge']);
      assert.deepEqual(errors, []);
    } finally { await page.close(); }
  }
  console.log('PASS Chrome: HUD opacity, focus, hover, keyboard and single tap, dialogue and recovery states.');
}

async function checkGame(page, url) {
  const prepareUrl = '**/api/telegram/prepare/**';
  let hold = true;
  let fallback = false;
  await page.route(prepareUrl, route => hold || fallback
    ? route.fulfill({ json: { ready: 0, planned: 2, message: null, playable: false } }) : route.continue());
  await openLaunch(page, url);
  await button(page, 'Перейти в игру').click();
  const primary = page.locator('[data-primary]');
  let playCalls = 0;
  page.on('request', request => {
    if (request.url() === url + '/api/live' && request.method() === 'POST' && request.postDataJSON().action === 'play')
      playCalls++;
  });
  await primary.click();
  await page.getByText('Готовим первое медиа…', { exact: true }).last().waitFor({ timeout: 1800 });
  await delay(350);
  assert.equal(playCalls, 0);
  assert.equal(await page.locator('time').innerText(), '00:00');
  assert.equal(await visible(page, '[data-telegram-kind]').count(), 0);
  const log = join(profile, 'transport.log');
  assert.ok(!existsSync(log) || !readFileSync(log, 'utf8').includes('read '));
  assert.equal(await primary.isDisabled(), true);
  hold = false;

  await page.route('**/api/telegram/ready', async route => {
    if (!fallback) return route.continue();
    await route.fulfill({ status: 409, json: { detail: 'Сообщение уже прочитано' } });
  });
  await page.locator('[data-telegram-link]').waitFor();
  await page.screenshot({ path: join(profile, 'game-1280.png') });
  const next = page.locator('[data-next-media]');
  await next.waitFor();
  const original = await page.locator('[data-telegram-link]').getAttribute('href');
  fallback = true;
  await next.click();
  await page.locator('[data-media-status]').filter({ hasText: 'Ищем следующее медиа' }).waitFor();
  assert.equal(await visible(page, '[data-telegram-kind]').count(), 1);
  assert.equal(await page.locator('[data-telegram-link]').getAttribute('href'), original);
  fallback = false;
  await page.waitForFunction(link => {
    const node = document.querySelector('[data-telegram-link]');
    return !node.hidden && node.getAttribute('href') !== link;
  }, original);

  await next.click();
  await page.locator('[data-media-status]').filter({ hasText: /^Telegram · GIF/ }).waitFor();
  const beforeVideo=await page.locator('[data-telegram-link]').getAttribute('href');
  await page.evaluate(()=>{globalThis.deferFirstVideoFrame=true;});
  await next.click();
  await page.waitForFunction(()=>globalThis.firstVideoFrameDeferred);
  async function togglePause(action) {
    const reply=page.waitForResponse(response=>response.url()===url+'/api/live' &&
      response.request().method()==='POST' && response.request().postDataJSON().action===action);
    await button(page,action==='pause'?'P · Пауза':'P · Продолжить').click();
    assert.ok((await reply).ok());
  }
  await togglePause('pause');
  await button(page,'Скрыть медиа').click();
  await button(page,'Показать медиа').click();
  await delay(150);
  assert.equal(await page.locator('[data-telegram-link]').getAttribute('href'),beforeVideo);
  assert.doesNotMatch(readFileSync(log,'utf8'),/^read \S+ 15$/m);
  await button(page,'Скрыть медиа').click();
  await page.evaluate(()=>{globalThis.deferFirstVideoFrame=false;});
  await togglePause('resume');
  await page.waitForFunction(()=>globalThis.firstVideoFrameDelivered);
  await togglePause('pause');
  await page.evaluate(()=>{globalThis.deferFirstVideoFrame=true;});
  await togglePause('resume');
  await togglePause('pause');
  assert.doesNotMatch(readFileSync(log,'utf8'),/^read \S+ 15$/m);
  let behindPrevious;
  await page.route('**/api/telegram/shown',async route=>{
    behindPrevious=await page.locator('video[data-telegram-kind="video"]').evaluate(node=>node.classList.contains('pending-frame'));
    await route.continue();
  },{times:1});
  const showed=page.waitForResponse('**/api/telegram/shown');
  await button(page,'Показать медиа').click();
  assert.equal((await showed).status(),204);
  assert.equal(behindPrevious,false);
  await page.evaluate(()=>{globalThis.deferFirstVideoFrame=false;});
  await togglePause('resume');
  await page.locator('[data-media-status]').filter({hasText:/^Telegram · Видео/}).waitFor();

  await page.screenshot({ path: join(profile, 'game-video.png') });
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.screenshot({ path: join(profile, 'game-1920.png') });
  await page.setViewportSize({ width: 375, height: 780 });
  for (const selector of ['[data-hide-media]', '[data-prev-media]', '[data-next-media]']) {
    const icon = await page.locator(selector).evaluate(node => {
      const box = node.getBoundingClientRect();
      const glyph = node.querySelector('svg')?.getBoundingClientRect();
      return [box.width, box.height, glyph && Math.round(2 * (glyph.x - box.x) + glyph.width - box.width),
        glyph && Math.round(2 * (glyph.y - box.y) + glyph.height - box.height)];
    });
    assert.deepEqual(icon, [44, 44, 0, 0]);
  }
  await page.getByRole('button', { name: 'Звук и медиа', exact: true }).click();
  await page.getByLabel('Метроном', { exact: true }).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 375);
  assert.equal(await page.locator('.mixer').evaluate(panel=>
    panel.getBoundingClientRect().bottom<=document.querySelector('.bottom-left').getBoundingClientRect().top),true);
  await page.screenshot({ path: join(profile, 'game-375.png') });
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.mixer').isHidden(), true);
  assert.equal(await page.locator('[data-open-mixer]').evaluate(node => node===document.activeElement), true);
  await page.setViewportSize({ width: 844, height: 390 });
  await button(page, 'Звук и медиа').click();
  const clear = await page.locator('.mixer').evaluate(panel => {
    const mixer=panel.getBoundingClientRect();
    const next=document.querySelector('[data-next-media]').getBoundingClientRect();
    const clock=document.querySelector('time').getBoundingClientRect();
    const separate=(a,b)=>a.right<=b.left || b.right<=a.left || a.bottom<=b.top || b.bottom<=a.top;
    return separate(mixer,next) && separate(mixer,clock);
  });
  assert.equal(clear,true);
  await page.keyboard.press('Escape');
  await button(page, 'К карточке запуска').click();
  await button(page, 'Перейти в игру').waitFor();
  await button(page, 'Генераторы').click();
  await page.locator('button').filter({ hasText: 'Вернуться к сессии' }).waitFor();
  page.once('dialog', dialog => dialog.accept());
  await button(page, 'Завершить сессию').click();
  await page.getByText('Сессия завершена', { exact: true }).waitFor();
  await button(page, 'Запустить').click();
  await button(page, 'Перейти в игру').click();
  hold=true;
  let rejected=false;
  const rejectFirstReceipt=async route=>{
    rejected=true;
    await route.fulfill({status:409,json:{detail:'Предложение устарело'}});
  };
  const pauseQueue=async route=>{
    if (rejected) await delay(700);
    await route.continue();
  };
  await page.route('**/api/telegram/shown',rejectFirstReceipt,{times:1});
  await page.route('**/api/telegram/next',pauseQueue);
  const started=page.waitForResponse(response=>response.url()===url+'/api/live' &&
    response.request().method()==='POST' && response.request().postDataJSON().action==='play');
  await primary.click();
  await page.locator('[data-preparing]').waitFor();
  assert.ok((await started).ok());
  const autoStart=await (await page.request.get(url+'/api/live')).json();
  assert.ok(autoStart.id);
  assert.equal(playCalls,2);
  await page.locator('[data-media-placeholder]').filter({hasText:'Ищем следующее медиа'}).waitFor();
  assert.ok(await page.locator('[data-telegram-link]').isHidden());
  assert.equal(await page.locator('[data-telegram-link]').getAttribute('href'),null);
  await page.unroute('**/api/telegram/next',pauseQueue);
  await page.goBack();
  await button(page,'Перейти в игру').waitFor();
  await button(page,'Генераторы').click();
  await page.locator('button').filter({hasText:'Вернуться к сессии'}).click();
  await button(page,'Вернуть управление').waitFor();
  const historyPath=url+'/api/history/'+autoStart.id;
  let releaseHistory;
  const historyGate=new Promise(resolve=>{releaseHistory=resolve;});
  const slowHistory=async route=>{await historyGate; await route.continue();};
  await page.route(historyPath,slowHistory);
  try {
    const oldHistory=page.waitForRequest(historyPath);
    assert.ok((await page.request.post(url+'/api/live/'+autoStart.id+'/finish',{data:{}})).ok());
    await oldHistory;
    const readyUrl=page.url();
    await page.goBack();
    await button(page,'Запустить').waitFor();
    await page.goForward();
    await button(page,'Начать сессию').waitFor();
    const released=page.waitForResponse(historyPath);
    releaseHistory();
    await released;
    await page.evaluate(()=>new Promise(resolve=>globalThis.requestAnimationFrame(()=>globalThis.requestAnimationFrame(resolve))));
    assert.equal(page.url(),readyUrl,'A late report must not replace a newly opened game');
    assert.ok(await button(page,'Начать сессию').isVisible());
  } finally {
    releaseHistory();
    await page.unroute(historyPath,slowHistory);
  }
  await page.unroute(prepareUrl);
  let disconnectedRequests=0;
  const nextUrl='**/api/telegram/next';
  const disconnected=route=>{
    disconnectedRequests++;
    return route.fulfill({status:409,headers:{'Retry-After':'5'},
      json:{detail:'Подключите аккаунт Telegram в настройках'}});
  };
  await page.route(nextUrl,disconnected);
  await button(page,'Начать сессию').click();
  await page.locator('[data-media-placeholder]').filter({hasText:'Подключите аккаунт Telegram в настройках'}).waitFor();
  await delay(550);
  assert.equal(disconnectedRequests,1);
  await page.unroute(nextUrl,disconnected);
  console.log('PASS Chrome: bounded first media wait, retained frame, centred icons, mixer and return.');
}

async function checkNavigation(page, url) {
  await openLaunch(page, url);
  const title = page.getByRole('heading', { name: 'Приёмка интерфейса', exact: true, level: 1 });
  assert.equal(await title.evaluate(node => node === document.activeElement), true);
  assert.ok(await button(page, 'Перейти в игру').evaluate(node =>
    Boolean(node.compareDocumentPosition(document.querySelector('.preview dl')) & Node.DOCUMENT_POSITION_FOLLOWING)));
  await button(page, 'Перейти в игру').click();
  await page.locator('[data-primary]').waitFor();
  await page.goBack();
  await button(page, 'Перейти в игру').waitFor();
  assert.equal(await button(page, 'Перейти в игру').evaluate(node => node === document.activeElement), true);
  await page.goBack();
  await button(page, 'Запустить').waitFor();
  assert.equal(await button(page, 'Запустить').evaluate(node => node === document.activeElement), true);
  await page.goForward();
  await button(page, 'Перейти в игру').waitFor();
  await page.screenshot({ path: join(profile, 'launch.png') });
  await page.setViewportSize({ width: 375, height: 780 });
  assert.ok(await page.locator('.shell > aside').evaluate(node => node.getBoundingClientRect().width >= 374));
  console.log('PASS Chrome: launch hierarchy, browser history, focus and narrow navigation.');
}

async function checkEditor(page, url) {
  await page.goto(url);
  await button(page, 'Редактировать').click();
  const min = page.getByRole('spinbutton', { name: 'Длительность минимум', exact: true });
  await min.fill('99');
  await button(page, 'Паттерны').click();
  await page.getByText('Временные паттерны', { exact: true }).waitFor();
  assert.equal(await min.isHidden(), true);
  await button(page, 'Сохранить').click();
  await page.getByText('Минимум больше максимума', { exact: true }).waitFor();
  assert.equal(await min.evaluate(node => node === document.activeElement), true);
  await min.fill('2');
  await page.screenshot({ path: join(profile, 'editor.png') });
  await button(page, 'Медиа и источники').click();
  await button(page, 'Выбрать источники').click();
  const panel = page.locator('#telegram-source-panel');
  const footer = panel.locator('.source-footer');
  const selected = panel.getByRole('region', { name: 'Выбранные источники' });
  await selected.getByText('Выбрано: 1', { exact: true }).waitFor();
  const search = panel.getByRole('searchbox');
  await search.fill('Альфа');
  const source = panel.getByRole('button', { name: 'Канал Альфа', exact: true });
  await source.click();
  await selected.getByText('Выбрано: 0', { exact: true }).waitFor();
  assert.equal(await source.getAttribute('aria-pressed'), 'false');
  await button(footer, 'Готово').click();
  await button(page, 'Выбрать источники').click();
  await selected.getByText('Выбрано: 0', { exact: true }).waitFor();
  await page.screenshot({ path: join(profile, 'sources.png') });
  await button(footer, 'Готово').click();
  await button(page, 'Сохранить').click();
  await button(page, 'Запустить').waitFor();
  const [saved] = await (await page.request.get(url + '/api/presets')).json();
  assert.equal(saved.duration[0], 2);
  assert.deepEqual(saved.media.sources, []);
  console.log('PASS Chrome: editor sections, invalid-field focus and persistent picker summary.');
}

async function checkHandy(page, url) {
  const active = await (await page.request.get(url + '/api/live')).json();
  if (active.id) {
    assert.ok((await page.request.post(url + '/api/live/' + active.id + '/finish', {data: {}})).ok());
  }
  const preset = await (await page.request.get(url + '/api/defaults')).json();
  preset.name = 'Приёмка Handy';
  assert.equal((await page.request.post(url + '/api/presets', { data: preset })).status(), 201);
  const state = async () => (await page.request.get(url + '/fixture/handy')).json();
  const waitMotion = async (test, message) => {
    const deadline = Date.now() + 2000;
    do {
      const motion = await state();
      if (test(motion)) return motion;
      await delay(40);
    } while (Date.now() < deadline);
    assert.fail(message);
  };
  await page.goto(url + '/#settings');
  const panel = page.getByRole('form', { name: 'Handy' });
  const lowerSlider = panel.getByRole('slider', { name: 'Ход штока минимум' });
  const upperSlider = panel.getByRole('slider', { name: 'Ход штока максимум' });
  const lowerNumber = panel.getByRole('spinbutton', { name: 'Ход штока минимум' });
  const upperNumber = panel.getByRole('spinbutton', { name: 'Ход штока максимум' });
  const expectStroke = (low, high) => panel.getByText(`Ход ${low}–${high}% применён`, { exact: true }).waitFor();
  await lowerSlider.press('Home');
  assert.equal(await lowerNumber.inputValue(), '0');
  await expectStroke(0, 60);
  assert.equal(await button(panel, 'Применить').count(), 0);

  const rail = await upperSlider.boundingBox();
  const point = percent => rail.x + 8 + (rail.width - 16) * percent / 100;
  await page.mouse.move(point(60), rail.y + rail.height / 2);
  await page.mouse.down();
  try {
    await page.mouse.move(point(65), rail.y + rail.height / 2);
    const upper = Number(await upperNumber.inputValue());
    assert.ok(upper > 60);
    await expectStroke(0, upper);
  } finally {
    await page.mouse.up();
  }
  await upperNumber.fill('60');
  await lowerSlider.press('End');
  await expectStroke(59, 60);
  await lowerNumber.fill('20');
  await expectStroke(20, 60);
  assert.equal((await state()).position, null);
  await page.goto(url);
  await button(page.getByRole('article').filter({hasText: preset.name}), 'Запустить').click();
  await button(page, 'Перейти в игру').click();
  await button(page, 'Handy').click();
  await panel.getByRole('checkbox', { name: 'Включить Handy в этой сессии' }).check();
  await button(page, 'Начать сессию').click();
  const initial = await waitMotion(value => value.position >= 20 && value.position <= 60, 'Mock did not start');
  // The device can start before the Play response unlocks the controls in the browser.
  await panel.and(page.locator(':not([inert])')).waitFor();
  const handyUrl = url + '/api/handy';
  const requests = [];
  let release;
  const hold = new Promise(done => { release = done; });
  const delayFirst = async route => {
    if (route.request().method() === 'PUT') {
      requests.push(route.request().postDataJSON().stroke);
      if (requests.length === 1) await hold;
    }
    await route.continue();
  };
  await page.route(handyUrl, delayFirst);
  try {
    const first = page.waitForRequest(req => req.url() === handyUrl && req.method() === 'PUT');
    await upperSlider.press('ArrowRight');
    assert.deepEqual((await first).postDataJSON().stroke, {lower: 20, upper: 61});
    await upperNumber.fill('90');
    await lowerNumber.fill('70');
    assert.deepEqual(requests, [{lower: 20, upper: 61}]);
    release();
    await expectStroke(70, 90);
    assert.deepEqual(requests, [{lower: 20, upper: 61}, {lower: 70, upper: 90}]);
  } finally {
    release();
    await page.unroute(handyUrl, delayFirst);
  }
  const updated = await state();
  assert.ok(updated.position >= 70 && updated.position <= 90);
  assert.equal(updated.stops, initial.stops);
  await lowerSlider.press('p');
  await waitMotion(value => value.position === null, 'Pause did not stop Handy');
  await button(page, 'P · Продолжить').click();
  await waitMotion(value => value.position >= 70 && value.position <= 90, 'Handy did not resume in the new range');
  await button(page, 'К карточке запуска').click();
  await waitMotion(value => value.position === null, 'Exiting did not stop Handy');
  const {stroke} = await (await page.request.get(url + '/api/handy')).json();
  assert.deepEqual(stroke, {lower: 70, upper: 90});
  console.log('PASS Chrome: Handy bounds apply during a drag and consecutive edits survive pause and exit.');
}

async function checkCloudHandy(page, url) {
  let forwardHeartbeat = true;
  let spaceOutFrames = false;
  let lastFrame = -Infinity;
  let firstScheduledBeat;
  const hopMs = 320;
  let invalidClock = false;
  let deliverInvalidProbe;
  await page.addInitScript(() => {
    globalThis.handyClicks = [];
    globalThis.handyProbeOffsets = [];
    const now=performance.now.bind(performance);
    let lastReading;
    performance.now=()=>{lastReading=Math.floor(now())+.75;return lastReading;};
    const send=WebSocket.prototype.send;
    WebSocket.prototype.send=function(message) {
      if (typeof message==='string' && message.startsWith('clock:')) {
        globalThis.handyProbeOffsets.push(Number(message.slice(6))-lastReading);
      }
      return send.call(this,message);
    };
    const AudioContext=globalThis.AudioContext;
    globalThis.AudioContext=class extends AudioContext {
      constructor(options) {
        if (globalThis.handySoundBlocked) throw Error('Audio output unavailable');
        super(options);
        globalThis.handyAudioContext=this;
      }
    };
    const start=globalThis.AudioBufferSourceNode.prototype.start;
    globalThis.AudioBufferSourceNode.prototype.start=function(when) {
      const stamp=this.context.getOutputTimestamp();
      const tick=stamp.performanceTime>0 ? stamp.performanceTime+(when-stamp.contextTime)*1000 :
        performance.now()+(when-this.context.currentTime)*1000;
      globalThis.handyClicks.push(performance.timeOrigin+tick);
      return start.call(this,when);
    };
  });
  await page.routeWebSocket('**/api/live/ws', socket => {
    const server = socket.connectToServer();
    let closed=false;
    function close(to,code,reason) {
      if (closed) return;
      closed=true;
      to.close({code,reason});
    }
    socket.onClose((code,reason)=>close(server,code,reason));
    server.onClose((code,reason)=>close(socket,code,reason));
    function relay(to,message) {
      setTimeout(()=>{if(!closed) to.send(message);},hopMs);
    }
    socket.onMessage(message => {
      if (forwardHeartbeat || typeof message !== 'string' || !message.startsWith('handy_heartbeat')) relay(server,message);
    });
    server.onMessage(message => {
      const data=JSON.parse(message);
      if (invalidClock && data.clock_sync) {
        data.clock_sync.sent-=1000;
        relay(socket,JSON.stringify(data));
        setTimeout(()=>deliverInvalidProbe?.(),hopMs+20);
        return;
      }
      if (firstScheduledBeat===undefined && data.handy_waiting && data.beat?.delay>0) {
        firstScheduledBeat=Date.now()+data.beat.delay*1000;
      }
      if (spaceOutFrames && !data.clock_sync) {
        if (Date.now()-lastFrame<220) return;
        lastFrame=Date.now();
      }
      relay(socket,message);
    });
  });
  const preset = await (await page.request.get(url + '/api/defaults')).json();
  preset.name = 'Приёмка Handy Cloud';
  preset.tempo_percent = 35;
  const saved = await page.request.post(url + '/api/presets', {data: preset});
  assert.equal(saved.status(), 201);
  const {id} = await saved.json();
  const panel = page.getByRole('form', {name: 'Handy'});
  const remote = async (expectation, timeout=4000) => {
    const deadline = Date.now() + timeout;
    do {
      const state = await (await page.request.get(url + '/fixture/handy-cloud')).json();
      if (expectation(state)) return state;
      await delay(40);
    } while (Date.now() < deadline);
    assert.fail('Cloud mock did not reach the expected state');
  };
  const stopped = state => !state.playing && state.points.length === 0 && state.paths.includes('/hsp/flush');
  await page.goto(url + '/#settings');
  await panel.getByLabel('Ключ подключения Handy', {exact: true}).fill('test-device');
  await panel.getByLabel('Application ID или клиентский Bearer-токен', {exact: true}).fill('test-app');
  await button(panel, 'Подключить Handy Cloud').click();
  await panel.getByText('Handy Cloud подключён', {exact: true}).waitFor();
  const idle = await remote(state => !state.playing);
  assert.equal(idle.paths.includes('/hsp/play'), false);
  const start = async (rejectRange = false) => {
    await page.goto(url + '/#ready/' + id);
    await button(page, 'Handy').click();
    await panel.getByRole('checkbox', {name: 'Включить Handy в этой сессии'}).check();
    if (rejectRange) {
      const path = url + '/api/handy';
      await page.route(path, route => route.request().method() === 'PUT'
        ? route.fulfill({status: 422, json: {detail: 'За пределами аппаратного хода'}}) : route.continue());
      const upper = panel.getByRole('spinbutton', {name: 'Ход штока максимум'});
      await upper.fill('43');
      await panel.getByText('За пределами аппаратного хода', {exact: true}).waitFor();
      await button(page, 'Начать сессию').click();
      await page.getByText('Handy не получил выбранный ход. Исправьте границы перед стартом.', {exact: true}).waitFor();
      const rejected = await remote(state => !state.playing);
      assert.equal(rejected.paths.includes('/hsp/play'), false);
      await page.unroute(path);
      await upper.fill('60');
      await panel.getByText('Ход 20–60% применён', {exact: true}).waitFor();
      assert.ok((await page.request.put(path,{data:{stroke:{lower:0,upper:100}}})).ok());
      await button(page, 'Начать сессию').click();
      await page.getByText('Границы Handy изменились. Обновите страницу перед стартом', {exact: true}).waitFor();
      assert.equal((await remote(state => !state.playing)).paths.includes('/hsp/setup'), false);
      assert.ok((await page.request.put(path,{data:{stroke:{lower:20,upper:60}}})).ok());
      assert.ok((await page.request.post(path+'/cloud', {data:{connection_key:'replacement',api_key:'test-app'}})).ok());
      await button(page, 'Начать сессию').click();
      await page.getByText('Подключение Handy изменилось. Обновите страницу перед стартом', {exact: true}).waitFor();
      assert.equal((await remote(state => !state.playing)).paths.includes('/hsp/setup'), false);
      await page.reload();
      await button(page, 'Handy').click();
      await panel.getByRole('checkbox', {name: 'Включить Handy в этой сессии'}).check();
      await page.evaluate(()=>{globalThis.handySoundBlocked=true;});
      await button(page, 'Начать сессию').click();
      await page.getByText('Включите звук метронома перед запуском Handy', {exact: true}).waitFor();
      assert.equal((await remote(state => !state.playing)).paths.includes('/hsp/setup'), false);
      await page.evaluate(()=>{globalThis.handySoundBlocked=false;});
    }
    await button(page, 'Начать сессию').click();
    await remote(state => state.playing);
    await panel.getByText('Handy следует за метрономом', {exact: true}).waitFor();
    await page.locator('[data-phase]').filter({hasText: 'Готовим Handy к запуску…'}).waitFor({state: 'hidden'});
  };

  await start(true);
  const scene = page.locator('.motion-scene[data-mode="handy"]');
  await scene.waitFor();
  const firstDrawing = await scene.evaluate(canvas=>canvas.toDataURL());
  await page.waitForFunction(drawing=>document.querySelector('.motion-scene').toDataURL()!==drawing, firstDrawing);
  const probeOffsets = await page.evaluate(()=>globalThis.handyProbeOffsets);
  assert.ok(probeOffsets.includes(-.75) && probeOffsets.every(offset=>offset<=0),JSON.stringify(probeOffsets));
  await page.waitForFunction(()=>globalThis.handyClicks.length>0);
  const firstClick=await page.evaluate(()=>globalThis.handyClicks[0]);
  assert.ok(firstScheduledBeat && Math.abs(firstClick-firstScheduledBeat)<45,
    `First click and device start differ by ${Math.round(firstClick-firstScheduledBeat)} ms with a ${hopMs} ms hop`);
  const stopCount = state => state.paths.filter(path => path === '/hsp/stop').length;
  const playCount = state => state.paths.filter(path => path === '/hsp/play').length;
  const before = stopCount(await remote(state => state.playing));
  const upper = panel.getByRole('spinbutton', {name: 'Ход штока максимум'});
  await upper.fill('50');
  await panel.getByRole('spinbutton', {name: 'Ход штока минимум'}).fill('45');
  await panel.getByText('Ход 45–50% применён', {exact: true}).waitFor();
  assert.equal(stopCount(await remote(state => state.playing && state.points.at(-1)?.x >= 45)), before);
  await button(page, 'P · Пауза').click();
  const paused = playCount(await remote(stopped));
  const resume = button(page, 'P · Продолжить');
  await resume.waitFor();
  const pausedDrawing = await scene.evaluate(canvas=>canvas.toDataURL());
  await delay(210);
  assert.equal(await scene.evaluate(canvas=>canvas.toDataURL()), pausedDrawing);
  const handyPath = url + '/api/handy';
  const resumeByKey = () => panel.getByRole('slider', {name: 'Ход штока максимум'}).press('p');
  await page.route(handyPath, route => route.request().method() === 'PUT'
    ? route.fulfill({status: 422, json: {detail: 'За пределами аппаратного хода'}}) : route.continue());
  await upper.fill('47');
  await panel.getByText('За пределами аппаратного хода', {exact: true}).waitFor();
  await resume.click();
  await page.getByText('Handy не получил выбранный ход. Исправьте границы перед стартом.', {exact: true}).waitFor();
  assert.equal(playCount(await remote(stopped)), paused);
  await page.unroute(handyPath);

  let releaseSave;
  const saveGate = new Promise(resolve => { releaseSave = resolve; });
  await page.route(handyPath, async route => {
    if (route.request().method() === 'PUT') await saveGate;
    return route.continue();
  });
  try {
    await upper.fill('48');
    await panel.getByText('Применяем ход…', {exact: true}).waitFor();
    await resumeByKey();
    await page.waitForFunction(() => document.querySelector('.handy-panel').inert);
    assert.equal(playCount(await remote(stopped)), paused);
  } finally {
    releaseSave();
  }
  await panel.getByText('Ход 45–48% применён', {exact: true}).waitFor();
  await remote(state => state.playing && state.points.at(-1)?.x >= 45 && state.points.at(-1).x <= 48);
  await page.unroute(handyPath);

  const beforeTabSwitch = await remote(state => state.playing);
  spaceOutFrames = true;
  const backgroundStarted = await page.evaluate(() => {
    // Match a background tab: Chrome stops animation frames but keeps the socket.
    Object.defineProperty(document, 'visibilityState', {configurable: true, value: 'hidden'});
    globalThis.foregroundFrame = globalThis.requestAnimationFrame;
    globalThis.requestAnimationFrame = callback => {
      globalThis.pendingBackgroundFrame = callback;
      return 0;
    };
    document.dispatchEvent(new Event('visibilitychange'));
    return Date.now();
  });
  await delay(4700);
  const inBackground = await remote(state => state.playing && state.paths.length > beforeTabSwitch.paths.length);
  assert.equal(stopCount(inBackground), stopCount(beforeTabSwitch), 'Changing tab must not stop Handy');
  const backgroundClicks = await page.evaluate(start => globalThis.handyClicks.filter(at => at >= start + 200),
    backgroundStarted);
  assert.ok(backgroundClicks.length >= 2, `Only ${backgroundClicks.length} metronome clicks in the background`);
  assert.equal(await button(page, 'P · Пауза').isEnabled(), true);
  await page.evaluate(() => {
    delete document.visibilityState;
    globalThis.requestAnimationFrame = globalThis.foregroundFrame;
    if (globalThis.pendingBackgroundFrame) globalThis.requestAnimationFrame(globalThis.pendingBackgroundFrame);
    document.dispatchEvent(new Event('visibilitychange'));
  });
  spaceOutFrames = false;

  const beforeAudioLoss = playCount(await remote(state => state.playing));
  await page.evaluate(()=>globalThis.handyAudioContext.suspend());
  await resume.waitFor({timeout:5000});
  assert.equal(playCount(await remote(stopped)),beforeAudioLoss);

  await button(page, 'К карточке запуска').click();
  await remote(stopped);

  const active = await (await page.request.get(url + '/api/live')).json();
  assert.ok((await page.request.post(url + '/api/live/' + active.id + '/finish', {data: {}})).ok());
  await start();
  forwardHeartbeat = false;
  const afterLoss = await remote(stopped);
  forwardHeartbeat = true;
  await page.waitForFunction(()=>document.querySelector('.handy-connection')?.textContent==='Handy остановлен');
  const stoppedDrawing = await scene.evaluate(canvas=>canvas.toDataURL());
  await delay(750);
  assert.equal(await scene.evaluate(canvas=>canvas.toDataURL()),stoppedDrawing);
  assert.equal(stopCount(await remote(stopped)), stopCount(afterLoss));
  const suspended = await (await page.request.get(url + '/api/live')).json();
  assert.ok((await page.request.post(url + '/api/live/' + suspended.id + '/finish', {data: {}})).ok());
  await start();
  const beforeLostReply = await remote(state => state.playing);
  const loseReply = url + '/fixture/handy-cloud/lose-add-reply';
  assert.ok((await page.request.post(loseReply, {data: {}})).ok());
  const confirmedAdd = await remote(state => {
    const paths = state.paths.slice(beforeLostReply.paths.length);
    return state.playing && paths.includes('/hsp/state') && paths.at(-1) === '/hsp/add';
  });
  assert.equal(stopCount(confirmedAdd), stopCount(beforeLostReply));
  assert.equal(playCount(confirmedAdd), playCount(beforeLostReply));
  await panel.getByText('Handy следует за метрономом', {exact: true}).waitFor();

  const setupCount = state => state.paths.filter(path => path === '/hsp/setup').length;
  const beforeStall = await remote(state => state.playing);
  assert.ok((await page.request.post(url + '/fixture/handy-cloud/stall', {data:{}})).ok());
  const afterStall = await remote(state => state.playing && setupCount(state) > setupCount(beforeStall));
  assert.ok(stopCount(afterStall) > stopCount(beforeStall));
  assert.equal(await button(page, 'P · Пауза').isEnabled(), true);
  await remote(state => state.paths.at(-1) === '/hsp/add' && state.playing);
  const beforeRecovery = setupCount(await remote(state => state.playing));
  assert.ok((await page.request.post(loseReply + '?confirm=0', {data: {}})).ok());
  await panel.getByText('Восстанавливаем связь с Handy…', {exact: true}).waitFor();
  assert.equal(await button(page, 'P · Пауза').isEnabled(), true);
  await remote(state => state.playing && setupCount(state) > beforeRecovery, 14000);
  await panel.getByText('Handy следует за метрономом', {exact: true}).waitFor();
  assert.equal(await button(page, 'P · Пауза').isEnabled(), true);

  assert.ok((await page.request.post(loseReply + '?confirm=0&offline=1', {data: {}})).ok());
  await panel.getByText('Восстанавливаем связь с Handy…', {exact: true}).waitFor();
  await button(page, 'P · Продолжить').waitFor({timeout: 22000});
  await panel.getByText('Остановка Handy не подтверждена. Проверьте устройство', {exact: true}).waitFor();
  const failed = await (await page.request.get(url + '/api/live')).json();
  assert.ok((await page.request.post(url + '/api/live/' + failed.id + '/finish', {data: {}})).ok());
  assert.ok((await page.request.post(url + '/fixture/handy-cloud/online', {data: {}})).ok());
  await page.goto(url + '/#ready/' + id);
  await button(page, 'Handy').click();
  await button(panel, 'Переподключить Handy').waitFor();
  const beforeReconnect = playCount(await remote(stopped, 8500));
  assert.ok((await page.request.put(handyPath,{data:{stroke:{lower:40,upper:49}}})).ok());
  const reconnect = handyPath + '/cloud/reconnect';
  // Another tab can reconnect while this already-open panel still shows the fault.
  assert.ok((await page.request.post(reconnect, {data: {}})).ok());
  const staleReconnect = page.waitForResponse(response => response.url() === reconnect);
  await button(panel, 'Переподключить Handy').click();
  assert.equal((await staleReconnect).status(), 409);
  await panel.getByText('Handy Cloud подключён', {exact: true}).waitFor();
  assert.equal(await panel.getByRole('checkbox', {name: 'Включить Handy в этой сессии'}).isChecked(), false);
  assert.equal(playCount(await remote(stopped)), beforeReconnect);
  assert.equal(await panel.getByRole('spinbutton', {name: 'Ход штока минимум'}).inputValue(), '40');
  assert.equal(await panel.getByRole('spinbutton', {name: 'Ход штока максимум'}).inputValue(), '49');
  await start();
  const recovered = await (await page.request.get(url + '/api/live')).json();
  await remote(state => state.playing);
  assert.ok((await page.request.post(loseReply + '?confirm=0&offline=1', {data: {}})).ok());
  await panel.getByText('Восстанавливаем связь с Handy…', {exact: true}).waitFor();
  await resume.waitFor({timeout: 22000});
  await panel.getByText('Остановка Handy не подтверждена. Проверьте устройство', {exact: true}).waitFor();
  const pausedReconnect = button(panel, 'Переподключить Handy');
  await pausedReconnect.waitFor({timeout: 4000});
  const failedReconnect = page.waitForResponse(response => response.url() === reconnect);
  await pausedReconnect.click();
  assert.equal((await failedReconnect).status(), 409);
  await pausedReconnect.waitFor();
  const elapsedBeforeReconnect = await page.locator('.game-stage time').innerText();
  const beforePausedReconnect = playCount(await remote(() => true));
  assert.ok((await page.request.post(url + '/fixture/handy-cloud/online', {data: {}})).ok());
  const successfulReconnect = page.waitForResponse(response => response.url() === reconnect);
  await pausedReconnect.click();
  const connected = await successfulReconnect;
  assert.equal(connected.status(), 200, await connected.text());
  await panel.getByText('Handy подключён. Нажмите «Продолжить».', {exact: true}).waitFor();
  assert.equal(playCount(await remote(stopped)), beforePausedReconnect);
  assert.equal(await page.locator('.game-stage time').innerText(), elapsedBeforeReconnect);
  assert.equal((await (await page.request.get(url + '/api/live')).json()).id, recovered.id);
  await resume.click();
  await remote(state => state.playing && playCount(state) > beforePausedReconnect);
  assert.equal((await (await page.request.get(url + '/api/live')).json()).id, recovered.id);
  assert.ok((await page.request.post(url + '/api/live/' + recovered.id + '/finish', {data: {}})).ok());
  await remote(stopped);

  invalidClock = true;
  const probeArrival = new Promise(resolve => { deliverInvalidProbe = resolve; });
  await page.goto(url + '/#ready/' + id);
  await page.reload();
  await button(page, 'Handy').click();
  const optIn = panel.getByRole('checkbox', {name: 'Включить Handy в этой сессии'});
  await optIn.check();
  await Promise.race([probeArrival,delay(3500).then(()=>{throw Error('The delayed clock probe was not delivered');})]);
  const beforeRejectedClock = playCount(await remote(stopped));
  await button(page, 'Начать сессию').click();
  await page.getByText('Handy требует стабильного соединения с задержкой до 1 секунды.', {exact: true}).waitFor();
  assert.equal(playCount(await remote(stopped)), beforeRejectedClock);
  await optIn.uncheck();
  await button(page, 'Начать сессию').click();
  await button(page, 'P · Пауза').waitFor();
  assert.equal(playCount(await remote(stopped)), beforeRejectedClock);
  console.log(`PASS Chrome: mocked Handy Cloud, stale range and device rejection, first click δ${Math.round(firstClick-firstScheduledBeat)} ms under ${hopMs} ms one-way lag, stroke, pause and resume, background motion and metronome, missed heartbeat, automatic stream recovery, paused reconnection after exhausted retries and rejection of an out-of-budget clock.`);
}

(async () => {
  const listener = createServer();
  await new Promise(done => listener.listen(0, '127.0.0.1', done));
  const port = listener.address().port;
  await new Promise(done => listener.close(done));
  const url = `http://127.0.0.1:${port}`;
  const handyMode = process.env.UX_CHECK === 'handy-cloud' ? 'handy-cloud-mock' : 'handy';
  const service = spawn(resolve('.venv/Scripts/python.exe'), ['tests/telegram_fixture.py', profile, String(port), 'benchmark', handyMode],
    { windowsHide: true, stdio: 'inherit', env: { ...process.env, PYTHONPATH: process.cwd() } });
  let browser;
  try {
    const deadline = Date.now() + 25000;
    while (!(await fetch(url + '/api/health').catch(() => null))?.ok) {
      if (service.exitCode !== null || Date.now() > deadline) throw Error('UX fixture did not start');
      await delay(100);
    }
    browser = await chromium.launch({ channel: 'chrome', headless: true });
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    await page.addInitScript(()=>{
      const frame=HTMLVideoElement.prototype.requestVideoFrameCallback;
      HTMLVideoElement.prototype.requestVideoFrameCallback=function(callback) {
        return frame.call(this,(now,metadata)=>{
          if (this.dataset.telegramKind==='video') {
            this.playbackRate=.25;
            if (globalThis.deferFirstVideoFrame) {
              globalThis.firstVideoFrameDeferred=true;
              return;
            }
            globalThis.firstVideoFrameDelivered=true;
          }
          callback(now,metadata);
        });
      };
    });
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const preset = await (await page.request.get(url + '/api/defaults')).json();
    preset.name = 'Приёмка интерфейса';
    preset.media.sources = ['tg:41:-100111'];
    preset.media.photo_seconds = 25;
    assert.equal((await page.request.post(url + '/api/presets', { data: preset })).status(), 201);
    const cases = process.env.UX_CHECK === 'handy-cloud' ? {'handy-cloud': checkCloudHandy} :
      {hud: checkHud, game: checkGame, navigation: checkNavigation, editor: checkEditor, handy: checkHandy};
    for (const [name, check] of Object.entries(cases)) {
      if (process.env.UX_CHECK && process.env.UX_CHECK !== name) continue;
      await page.setViewportSize({ width: 1280, height: 800 });
      await check(page, url);
    }
    assert.deepEqual(errors, []);
    console.log(profile);
  } finally {
    try { if (browser) await browser.close(); }
    finally { if (service.exitCode === null) service.kill(); }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
