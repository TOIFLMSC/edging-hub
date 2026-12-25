const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const { mkdtempSync, mkdirSync, readFileSync, existsSync } = require('node:fs');
const { resolve, join } = require('node:path');
const { createServer } = require('node:net');
const assert = require('node:assert/strict');
const delay = ms => new Promise(ok => setTimeout(ok, ms));
const peer = '-100111';
const ref = id => 'tg:41:' + id;

async function checkLoginDelivery(page) {
  let status = {state:'disconnected',account:null};
  let resends = 0;
  const endpoint = '**/api/telegram/**';
  await page.route(endpoint, async route=>{
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/start')) {
      assert.equal(route.request().postDataJSON().phone,'+10000000000');
      status = {state:'code',delivery:'app',next_delivery:'sms',retry_after:60,phone_last4:'0000',phone_digits:11};
    }
    if (path.endsWith('/qr')) {
      assert.deepEqual(route.request().postDataJSON(), {});
      return route.continue();
    }
    if (path.endsWith('/qr/poll')) status = {state:'password',account:null};
    if (path.endsWith('/password')) status = {state:'connected',account:'41'};
    if (path.endsWith('/resend')) {
      resends++;
      status = {state:'code',delivery:'sms',next_delivery:null,retry_after:0};
    }
    await route.fulfill({json:status});
  });
  const button = name => page.getByRole('button',{name,exact:true});
  await button('Настройки').click();
  await button('Подключить Telegram').click();
  await button('Войти по QR-коду').click();
  assert.equal(await page.locator('dialog input:invalid:focus').getAttribute('name'),'api_id');
  await button('Закрыть').click();
  status = {state:'disconnected',account:null,saved_app:true};
  await button('Подключить Telegram').click();
  const savedQR = button('Войти по QR-коду');
  await savedQR.waitFor();
  const login = page.getByRole('dialog',{name:'Вход в Telegram'});
  const hash = login.locator('input[name=api_hash]');
  // A password manager can fill the hash even when the user didn't enter an API ID.
  if (await hash.count()) await hash.fill('autofilled-password');
  await savedQR.click();
  const savedImage = login.getByRole('img',{name:'QR-код для входа в Telegram'});
  await savedImage.waitFor();
  assert.ok(await savedImage.evaluate(async img=>{await img.decode();return img.naturalWidth>=150;}));
  await button('Закрыть').click();
  await button('Подключить Telegram').click();
  await button('Ввести данные вручную').click();
  await hash.fill('autofilled-password');
  await button('Вернуться к сохранённым данным').click();
  assert.equal(await login.locator('input').count(),0);
  await button('Ввести данные вручную').click();
  await page.getByLabel('API ID',{exact:true}).fill('123');
  await page.getByLabel('API hash',{exact:true}).fill('a'.repeat(32));
  await page.getByLabel('Номер телефона',{exact:true}).fill('+1\u00a0(000)\u202f000-0000');
  await page.getByText('Номер для Telegram: +10000000000').waitFor();
  await button('Получить код').click();
  await page.getByText(/Откройте служебный чат/).waitFor();
  await page.getByText('Номер в запросе: …0000 · цифр: 11').waitFor();
  const resend = page.getByRole('button',{name:/Запросить ещё раз/});
  assert.equal(await resend.isDisabled(),true);
  await button('Закрыть').click();
  await button('Продолжить вход').waitFor();
  status = {...status,retry_after:0};
  await button('Продолжить вход').click();
  await resend.click();
  await page.getByText(/Проверьте SMS/).waitFor();
  assert.equal(resends,1);
  assert.equal(await resend.count(),0);
  await button('Войти по QR-коду').click();
  const qr = page.getByRole('img',{name:'QR-код для входа в Telegram'});
  await qr.waitFor();
  assert.ok(await qr.evaluate(async img=>{await img.decode();return img.naturalWidth>=150;}));
  await page.getByLabel('Пароль двухэтапной аутентификации').fill('test-password');
  await button('Войти').click();
  await page.getByText('Telegram подключён',{exact:true}).waitFor();
  await page.unroute(endpoint);
  await button('Генераторы').click();
}

async function run() {
  mkdirSync('audit', {recursive:true});
  const profile = mkdtempSync(resolve('audit/browser-telegram-'));
  const log = join(profile, 'transport.log');
  const calls = () => existsSync(log) ? readFileSync(log, 'utf8') : '';
  const listener = createServer();
  await new Promise(ok => listener.listen(0, '127.0.0.1', ok));
  const port = listener.address().port;
  await new Promise(ok => listener.close(ok));
  const url = 'http://127.0.0.1:' + port;
  const python = process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python';
  const server = spawn(python, ['tests/telegram_fixture.py', profile, String(port), 'forwards'], {
    windowsHide:true, stdio:'inherit', env:{...process.env, PYTHONPATH:process.cwd()}
  });
  let browser;
  try {
    const deadline = Date.now()+60000;
    while (true) {
      if (server.exitCode !== null) throw Error('Fixture exited with ' + server.exitCode);
      try { if ((await fetch(url+'/api/health')).ok) break; } catch { /* starting */ }
      if (Date.now()>=deadline) throw Error('Telegram fixture failed to become healthy');
      await delay(100);
    }
    browser = await chromium.launch({channel:'chrome',headless:true});
    const page = await browser.newPage({viewport:{width:1366,height:880}});
    page.setDefaultTimeout(8000);
    const errors=[];
    page.on('pageerror', e=>errors.push(e.message));
    const click = name=>page.getByRole('button',{name,exact:true}).click();
    await page.goto(url);
    await checkLoginDelivery(page);
    await click('Создать генератор');
    await page.getByLabel('Название',{exact:true}).fill('Очередь альбома');
    await page.getByRole('button',{name:'Медиа и источники',exact:true}).click();
    await page.getByLabel('Показ фото, с',{exact:true}).fill('1');
    const tile = id=>page.locator('[data-source-id="'+ref(id)+'"]');
    const selectedTile = id=>page.locator('[data-selected-source-id="'+ref(id)+'"]');
    const nextPageTimes = [], avatarRequests = [];
    let avatarInFlight = 0, peakAvatars = 0;
    page.on('request', req=>{
      const url = new URL(req.url());
      if (url.pathname.endsWith('/sources/page') && url.searchParams.get('cursor') && url.searchParams.get('cursor') !== 'fill') {
        nextPageTimes.push(performance.now());
      }
      if (url.pathname.includes('/avatar/')) {
        avatarRequests.push({peer:url.pathname.split('/').pop()});
        peakAvatars = Math.max(peakAvatars, ++avatarInFlight);
      }
    });
    page.on('response', response=>{if (response.url().includes('/api/telegram/avatar/')) avatarInFlight--;});
    await click('Выбрать источники');
    await tile(peer).click();
    assert.ok(await tile(peer).locator('img').evaluate(async img=>{await img.decode();return img.naturalWidth>=160;}));
    const peerRequests = () => avatarRequests.filter(r=>r.peer===peer);
    await selectedTile(peer).locator('img').evaluate(img=>img.decode());
    assert.equal(peerRequests().length,2);
    const avatarWait=await page.evaluate(peerId=>{
      const requests=performance.getEntriesByType('resource').filter(entry=>entry.name.includes('/avatar/'+peerId+'?'));
      return requests[1].startTime-requests[0].responseStart;
    },peer);
    assert.ok(avatarWait>=950,`Avatar retry after ${avatarWait} ms`);
    const results = page.locator('.source-results');
    if (!await tile('1062').count()) await results.evaluate(grid=>{ grid.scrollTop = grid.scrollHeight; });
    await tile('1062').waitFor({state:'attached'});
    assert.equal(avatarRequests.some(r=>r.peer==='1062'),false);
    assert.equal(await tile('312').count(),0);
    const more = page.getByRole('button',{name:'Загрузить ещё'});
    const columns = () => page.locator('.telegram-sources-grid').evaluate(grid=>
      grid.ownerDocument.defaultView.getComputedStyle(grid).gridTemplateColumns.split(' ').length);
    assert.ok(await columns()>=8);
    assert.equal(nextPageTimes.length,0);
    await results.hover();
    await page.mouse.wheel(0, 800);
    await page.getByText(/Telegram просит подождать/).waitFor();
    assert.equal(await more.isDisabled(),true);
    await tile('-45').waitFor();
    const throttled = page.waitForResponse(r=>r.url().includes('/sources/page?') && r.status()===429);
    await tile(peer).click();
    await tile(peer).click();
    await throttled;
    const search = page.getByRole('searchbox',{name:'Поиск источников'});
    await search.fill('бЕтА');
    assert.equal(await tile(peer).isVisible(),false);
    await tile('312').click();
    assert.equal(nextPageTimes.length,4);
    assert.ok(nextPageTimes[1]-nextPageTimes[0]>=1950);
    assert.ok(nextPageTimes[2]-nextPageTimes[1]>=1950);
    await search.fill('');
    for (const id of [peer,'312']) assert.equal(await tile(id).getAttribute('aria-pressed'),'true');
    await tile('1062').scrollIntoViewIfNeeded();
    await tile('1062').locator('img').evaluate(img=>img.decode());
    assert.ok(peakAvatars>=1 && peakAvatars<=2);
    const folderRow = page.getByRole('group',{name:'Папки Telegram'});
    await folderRow.getByRole('button',{name:/^Новости/}).click({timeout:2000});
    await search.fill('Альфа');
    assert.equal(await tile('-45').isVisible(),false);
    const bulk = name => folderRow.getByRole('checkbox',{name, exact:true});
    assert.equal(await bulk('Выбрать все источники папки «Новости»').evaluate(input=>input.indeterminate),true);
    await bulk('Выбрать все источники папки «Новости»').click();
    await folderRow.getByRole('button',{name:/^Архив/}).click();
    assert.equal(await tile('-45').isVisible(),true);
    assert.equal(await tile('-45').getAttribute('aria-pressed'),'true');
    assert.equal(await tile(peer).isVisible(),false);
    assert.equal(await selectedTile(peer).isVisible(),true);
    await selectedTile(peer).focus();
    await page.keyboard.press('Enter');
    assert.equal(await selectedTile(peer).count(),0);
    assert.equal(await tile(peer).getAttribute('aria-pressed'),'false');
    assert.equal(await selectedTile('312').evaluate(card=>card.ownerDocument.activeElement===card),true);
    await bulk('Выбрать все источники папки «Новости»').click();
    await bulk('Снять выбор со всех источников папки «Новости»').click();
    assert.equal(await tile('-45').getAttribute('aria-pressed'),'false');
    await folderRow.getByRole('button',{name:'Все',exact:true}).click();
    assert.equal(await tile('312').getAttribute('aria-pressed'),'true');
    await tile(peer).click();
    await page.screenshot({path:join(profile,'sources.png')});
    await page.setViewportSize({width:390,height:740});
    await page.waitForFunction(panel=>{
      const box = panel.getBoundingClientRect();
      return box.left>=0 && box.right<=390 && box.top>=0 && box.bottom<=740;
    }, await page.locator('.source-panel').elementHandle());
    assert.ok(await columns()>=2 && await columns()<=3);
    assert.ok(await folderRow.evaluate(row=>row.scrollWidth>row.clientWidth));
    const right = page.getByRole('button',{name:'Прокрутить папки вправо'});
    await right.click();
    assert.ok(await folderRow.evaluate(row=>row.scrollLeft>0));
    await bulk('Снять выбор со всех источников папки «Видеотехнологии»').click();
    await folderRow.evaluate(row=>{ row.scrollLeft = row.scrollWidth; });
    await right.and(page.locator(':disabled')).waitFor();
    await bulk('Выбрать все источники папки «Видеотехнологии»').click();
    assert.equal(await right.isEnabled(),true);
    await click('Готово');
    await page.setViewportSize({width:1366,height:880});
    await click('Выбрать источники');
    await tile(peer).locator('img').evaluate(img=>img.decode());
    assert.equal(peerRequests().length,2);
    // A folder action from the first page must wait for members on later pages.
    assert.equal(await tile('-45').count(),0);
    await bulk('Выбрать все источники папки «Новости»').click();
    assert.equal(await page.getByRole('button',{name:'Готово',exact:true}).isDisabled(),true);
    assert.equal(await tile(peer).isDisabled(),true);
    await tile('-45').and(page.locator('[aria-pressed="true"]')).waitFor();
    assert.equal(await tile(peer).isEnabled(),true);
    await tile('-45').click();
    await page.keyboard.press('Escape');
    await page.route('**/api/telegram/sources/page?*', route=>route.fulfill({json:{
      folders:[{id:'limit',title:'Большая папка'}], next:null,
      items:Array.from({length:199}, (_, index)=>({id:String(5000+index),title:'Канал '+index,
        kind:'channel',avatar:null,folders:['limit']}))
    }}), {times:1});
    await click('Выбрать источники');
    await bulk('Выбрать все источники папки «Большая папка»').click();
    await page.getByText('Папка превысит лимит в 200 источников.',{exact:true}).waitFor();
    assert.equal(await page.locator('.source-tile[aria-pressed="true"]').count(),0);
    assert.equal(await page.getByText('Выбрано: 2',{exact:true}).count(),1);
    await page.keyboard.press('Escape');
    await click('Выбрать источники');
    await tile('1062').waitFor({state:'attached'});
    await page.route('**/api/telegram/sources/page?*', route=>route.fulfill({
      status:409, json:{detail:'Выбранный аккаунт Telegram не подключён.'}
    }), {times:1});
    await more.evaluate(button=>button.focus({preventScroll:true}));
    await page.keyboard.press('Space');
    await page.getByRole('button',{name:'Обновить список'}).waitFor();
    assert.equal(await page.locator('.source-tile').count(),0);
    await click('Обновить список');
    assert.equal(await tile(peer).getAttribute('aria-pressed'),'true');
    await page.keyboard.press('Escape');
    await page.route('**/api/telegram/sources/cached', route=>route.fulfill({
      status:503, json:{detail:'Каталог временно недоступен.'}
    }), {times:1});
    await click('Выбрать источники');
    await page.getByRole('button',{name:'Повторить',exact:true}).waitFor();
    await page.locator('.source-selected .source-count').filter({hasText:/^Выбрано: 2$/}).waitFor();
    assert.equal(await selectedTile('312').isEnabled(),true);
    assert.equal(await selectedTile('312').locator('.source-title').textContent(),ref('312'));
    await click('Готово');

    let warmGeneration=1;
    let coldPages=0;
    let warmPhotos=0;
    let failOldPhoto;
    const oldPhoto = new Promise(resolve=>{ failOldPhoto = resolve; });
    const warmAvatar=`/api/telegram/avatar/${peer}?account=41&refresh_test=true`;
    await page.route(/\/api\/telegram\/avatar\/.*[?&]refresh_test=true$/, async route=>{
      warmPhotos++;
      if (warmPhotos===1) {
        await oldPhoto;
        return route.fulfill({status:503});
      }
      return route.continue();
    });
    const warmRoute=route=>route.fulfill({json:{ account:'41', generation:String(warmGeneration),
      folders:[{id:'archive',title:'Архив'},{id:'warm',title:'Подписки'}],
      items:[{id:peer,title:`Каталог ${warmGeneration}`,kind:'channel',avatar:warmGeneration>1 ? warmAvatar : null,folders:['warm']},
        {id:'312',title:'Из архива',kind:'user',avatar:null,folders:['archive']},
        ...Array.from({length:16}, (_, index)=>({id:String(9000+index),title:'Источник '+index,
          kind:'channel',avatar:null,folders:['warm']}))]
    }});
    let continueCatalog;
    const delayedCatalog = new Promise(resolve=>{ continueCatalog = resolve; });
    await page.route('**/api/telegram/sources/cached', async route=>{
      await delayedCatalog;
      return warmRoute(route);
    }, {times:1});
    await click('Выбрать источники');
    await selectedTile(peer).focus();
    continueCatalog();
    await tile(peer).waitFor();
    assert.equal(await selectedTile(peer).evaluate(card=>card.ownerDocument.activeElement===card),true);
    await click('Готово');

    let unusedPages=0;
    const stagedCatalog = route=>{
      if (new URL(route.request().url()).searchParams.has('cursor')) unusedPages++;
      return route.fulfill({json:{folders:[],next:'more',items:[{id:peer,title:'Канал на первой странице',kind:'channel'},
        ...Array.from({length:79}, (_, index)=>({id:String(9500+index),title:'Чат '+index,kind:'group'}))]}});
    };
    await page.route('**/api/telegram/sources/page?*',stagedCatalog);
    await click('Выбрать источники');
    await tile(peer).waitFor();
    await selectedTile('312').click();
    await delay(1400);
    assert.equal(unusedPages,0);
    await click('Готово');
    await page.unroute('**/api/telegram/sources/page?*',stagedCatalog);

    const coldRoute=route=>{ coldPages++; return route.continue(); };
    await page.route('**/api/telegram/sources/cached',warmRoute);
    await page.route('**/api/telegram/sources/page?*',coldRoute);
    await click('Выбрать источники');
    await tile('312').click();
    await click('Готово');
    for (let open=0;open<2;open++) {
      await click('Выбрать источники');
      await folderRow.getByRole('button',{name:'Подписки',exact:true}).click();
      assert.equal(await tile(peer).getAttribute('aria-pressed'),'true');
      assert.ok(await tile('312').isHidden());
      if (open===0) await click('Готово');
    }
    const sourceSearch=page.getByRole('searchbox',{name:'Поиск источников'});
    await sourceSearch.fill('Каталог');
    await selectedTile(peer).focus();
    const firstPhoto = page.waitForRequest(request=>request.url().includes(warmAvatar));
    warmGeneration=2;
    await page.getByRole('button',{name:'Каталог 2',exact:true}).waitFor({timeout:9000});
    assert.equal(await sourceSearch.inputValue(),'Каталог');
    assert.equal(await folderRow.getByRole('button',{name:'Подписки',exact:true}).getAttribute('aria-pressed'),'true');
    assert.equal(await tile(peer).getAttribute('aria-pressed'),'true');
    assert.equal(await selectedTile(peer).getAttribute('aria-label'),'Убрать источник «Каталог 2»');
    assert.equal(await selectedTile(peer).evaluate(card=>card.ownerDocument.activeElement===card),true);
    await firstPhoto;
    warmGeneration=3;
    await page.getByRole('button',{name:'Каталог 3',exact:true}).waitFor({timeout:9000});
    failOldPhoto();
    await selectedTile(peer).locator('img').evaluate(img=>img.decode());
    assert.equal(warmPhotos,2);
    await page.setViewportSize({width:360,height:650});
    await bulk('Выбрать все источники папки «Подписки»').click();
    const chosen = page.locator('.source-selected-grid');
    assert.equal(await chosen.locator('button').count(),18);
    assert.equal(await chosen.evaluate(grid=>grid.ownerDocument.defaultView.getComputedStyle(grid).gridTemplateColumns.split(' ').length),2);
    assert.ok(await chosen.evaluate(grid=>grid.scrollHeight>grid.clientHeight && grid.scrollWidth<=grid.clientWidth));
    await selectedTile('9015').scrollIntoViewIfNeeded();
    assert.ok(await chosen.evaluate(grid=>grid.scrollTop>0));
    assert.ok((await page.getByRole('button',{name:'Готово',exact:true}).boundingBox()).y+42<=650);
    await bulk('Снять выбор со всех источников папки «Подписки»').click();
    await tile(peer).click();
    await page.setViewportSize({width:1366,height:880});
    assert.equal(coldPages,0);
    await click('Готово');
    await page.locator('#telegram-source-panel').waitFor({state:'hidden'});
    await page.unroute('**/api/telegram/sources/cached',warmRoute);
    await page.unroute('**/api/telegram/sources/page?*',coldRoute);
    let switched=false;
    const accountRoute=route=>route.fulfill({json:switched ? {account:'42',generation:'switch',folders:[],
      items:[{id:'100',title:'Новый аккаунт',kind:'user',avatar:null}]} : {account:'41'}});
    await page.route('**/api/telegram/sources/cached',accountRoute);
    const firstColdPage=page.waitForResponse(response=>response.url().includes('/api/telegram/sources/page?') &&
      !response.url().includes('cursor=') && response.status()===200);
    await click('Выбрать источники');
    await firstColdPage;
    await tile(peer).waitFor();
    switched=true;
    await page.getByRole('button',{name:'Новый аккаунт',exact:true}).waitFor({timeout:9000});
    assert.equal(await tile(peer).count(),0);
    assert.equal(await selectedTile(peer).getAttribute('aria-label'),`Убрать источник «${ref(peer)}»`);
    await click('Готово');
    await page.unroute('**/api/telegram/sources/cached',accountRoute);
    await click('Сохранить');
    await page.getByRole('heading', {name:'Очередь альбома',exact:true}).waitFor();
    const saved = await (await page.request.get(url+'/api/presets')).json();
    assert.deepEqual(saved[0].media.sources.sort(),[ref(peer),ref('312')].sort());
    await click('Запустить');
    const connection = page.waitForEvent('websocket');
    await click('Перейти в игру');
    let allowReady;
    const readyGate = new Promise(ok=>{allowReady=ok;});
    await page.route('**/api/telegram/ready', async route=>{
      await readyGate;
      await route.continue();
    }, {times:1});
    const preparing = page.waitForRequest('**/api/telegram/ready');
    await page.getByRole('button',{name:'Начать сессию',exact:true}).click();
    await preparing.catch(async error=>{
      await page.screenshot({path:join(profile,'before-ready-error.png')});
      const status=await page.locator('[data-media-status]').textContent();
      throw Error(`${error.message}. Media: ${status}. Page errors: ${errors.join(', ')}. ${profile}`,{cause:error});
    });
    assert.match(calls(), /download -100111 12/);
    assert.doesNotMatch(calls(), /read /);
    const visiblePhoto = page.locator('[data-telegram-kind="photo"]:visible');
    assert.equal(await visiblePhoto.count(),0);
    const visibleOnReceipt = [];
    const attempts = [];
    const frameTimes = [];
    const releaseAttempts = [];
    await page.route('**/api/telegram/release',async route=>{
      releaseAttempts.push(route.request().headers()['x-offer']);
      if (releaseAttempts.length===1) await route.abort();
      else await route.continue();
    });
    await page.route('**/api/telegram/shown', async route=>{
      const token = route.request().headers()['x-offer'];
      frameTimes.push(route.request().postDataJSON().elapsed);
      if (!attempts.includes(token)) {
        visibleOnReceipt.push(await visiblePhoto.evaluateAll(els=>els.some(e=>e.complete && e.naturalWidth>0)));
      }
      attempts.push(token);
      if (attempts.length === 1) {
        await route.fulfill({status:503, contentType:'application/json', body:'{"detail":"Повтор записи"}'});
        return;
      }
      await route.continue();
    });
    const failure = page.waitForResponse(r=>r.url().endsWith('/shown') && r.status()===503);
    allowReady();
    await visiblePhoto.first().waitFor();
    await failure;
    await click('P · Пауза');
    await page.getByRole('button', {name:'P · Продолжить'}).waitFor();
    assert.doesNotMatch(calls(), /read /);
    await click('P · Продолжить');
    for (let i=0; i<100 && !calls().includes('read '+peer+' 14'); i++) await delay(100);
    const reads = calls().split(/\r?\n/).filter(line=>line.startsWith('read '));
    assert.deepEqual(reads.slice(0,3), [12,13,14].map(id=>'read '+peer+' '+id));
    assert.doesNotMatch(calls(), /(?:read|download) 312 1/);
    assert.deepEqual(visibleOnReceipt.slice(0,3),[true,true,true]);
    assert.equal(attempts[1], attempts[0]);
    assert.equal(frameTimes[1],frameTimes[0]);
    assert.equal(releaseAttempts.filter(token=>token===attempts[0]).length,2);
    assert.equal(calls().split(/\r?\n/).filter(line=>line==='download '+peer+' 12').length,1);
    const closed = (await connection).waitForEvent('close');
    await click('К карточке запуска');
    await closed;
    assert.deepEqual(errors,[]);
    console.log('PASS Chrome: source picker, Telegram folders and archive, deduplicated forward, album 12 → 13 → 14. '+profile);
  } finally {
    try { await browser?.close(); } finally { server.kill(); }
  }
}

run().catch(error=>{console.error(error);process.exitCode=1;});
