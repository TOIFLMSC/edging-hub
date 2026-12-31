const assert = require('node:assert/strict');
const { execFileSync, spawn } = require('node:child_process');
const { mkdirSync, mkdtempSync, readFileSync, existsSync } = require('node:fs');
const { createServer } = require('node:net');
const { join, resolve } = require('node:path');
const { chromium } = require('playwright');

const delay = ms => new Promise(done => setTimeout(done, ms));
const python = resolve('.venv', 'Scripts', 'python.exe');
const audit = resolve('audit');
const password = 'browser fixture password only';
const rotatedPassword = 'browser fixture rotated password';
const button = (root, name) => root.getByRole('button', {name, exact: true});
const heading = (root, name) => root.getByRole('heading', {name, exact: true});
const input = (root, name) => root.getByLabel(name, {exact: true});

async function ready(server, url) {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    if (server.exitCode !== null) throw new Error(`Fixture exited with code ${server.exitCode}`);
    try {
      const response = await fetch(`${url}/api/health`);
      if (response.ok && (await response.json()).account_mode === 'managed') return;
    } catch (error) {
      if (!(error instanceof TypeError)) throw error;
    }
    await delay(100);
  }
  throw new Error('Managed fixture failed to start');
}

async function run() {
  mkdirSync(audit, {recursive: true});
  const profile = mkdtempSync(join(audit, 'browser-accounts-'));
  execFileSync(python, ['-c', [
    'import sys', 'from pathlib import Path', 'from edging_hub.store import Store',
    'from edging_hub.accounts import Accounts',
    'from edging_hub.presets import Preset',
    'directory = Path(sys.argv[1])',
    'Store(directory / "hub.sqlite3").save(Preset(name="Пресет владельца"))',
    'accounts = Accounts.prepare(directory)',
    'admin = accounts.user("admin")',
    'first = accounts.add_device(admin.id, "browser-fixture-handyman", "H01", select=True)',
    'accounts.device_motion(admin.id, first.id, True)',
    'accounts.add_device(admin.id, "browser-fixture-pro", "H02_pro")',
  ].join('\n'), profile], {windowsHide: true});
  const allocation = createServer();
  await new Promise(done => allocation.listen(0, '127.0.0.1', done));
  const port = allocation.address().port;
  await new Promise(done => allocation.close(done));
  const url = `http://127.0.0.1:${port}`;
  const server = spawn(python, ['tests/account_browser_fixture.py', profile, String(port)],
    {env: {...process.env, PYTHONPATH: process.cwd()}, stdio: ['ignore', 'ignore', 'inherit'], windowsHide: true});
  let browser;
  try {
    await ready(server, url);
    browser = await chromium.launch({channel: 'chrome', headless: true});
    const ownerContext = await browser.newContext({viewport: {width: 375, height: 780}});
    const owner = await ownerContext.newPage();
    const guestContext = await browser.newContext({viewport: {width: 1280, height: 900}});
    const guest = await guestContext.newPage();
    const errors = [];
    for (const page of [owner, guest]) {
      page.setDefaultTimeout(7000);
      page.on('pageerror', error => errors.push(error.message));
    }
    await owner.goto(url);
    await heading(owner, 'Первый вход Admin').waitFor();
    const iconPath = await owner.locator('link[rel="icon"]').getAttribute('href');
    const favicon = await owner.request.get(new URL(iconPath, url).href);
    assert.equal(favicon.status(), 200);
    assert.match(favicon.headers()['content-type'], /^image\//);
    assert.equal(await button(owner, 'Генераторы').isVisible(), false);
    await owner.screenshot({path: join(profile, 'first-run-375.png')});
    const setup = join(profile, 'admin-setup.code');
    await input(owner, 'Одноразовый код').fill(readFileSync(setup, 'utf8').trim());
    await input(owner, 'Новый пароль').fill(password);
    await button(owner, 'Задать пароль').click();
    await heading(owner, 'Пресет владельца').waitFor();
    assert.equal(existsSync(setup), false);

    await owner.setViewportSize({width: 1280, height: 900});
    await button(owner, 'Аккаунт').click();
    await heading(owner, 'Устройства').waitFor();
    const handyOne = owner.locator('.device-tile').filter({hasText: 'Handy 1'});
    const handyPro = owner.locator('.device-tile').filter({hasText: 'Handy 2 Pro'});
    await handyPro.click();
    const details = owner.getByRole('dialog', {name: 'Handy 2 Pro'});
    const deviceId = await handyPro.getAttribute('data-device');
    const otherTabEdit = await owner.request.patch(`${url}/api/devices/${deviceId}`, {
      headers: {Origin: url}, data: {stroke: {lower: 12, upper: 65}}
    });
    assert.equal(otherTabEdit.status(), 200);
    await input(details, 'Максимальный BPM').fill('180');
    await input(details, 'Максимальный BPM').press('Tab');
    await details.getByText('Настройки сохранены', {exact: true}).waitFor();
    await button(details, 'Подключить для игры').click();
    await handyPro.getByText('Для игры', {exact: true}).waitFor();
    await handyPro.getByText('Подключён', {exact: true}).waitFor();
    assert.equal(await handyOne.getByText('Для игры', {exact: true}).count(), 0);
    await owner.reload();
    await handyPro.getByText('Для игры', {exact: true}).waitFor();
    await owner.screenshot({path: join(profile, 'devices-1280.png')});
    const [preset] = await (await owner.request.get(url+'/api/presets')).json();
    const readyRoute = visit => url+'/?visit='+visit+'#ready/'+preset.id;
    await owner.goto(readyRoute('stale-stroke'));
    await owner.getByText('С устройством Handy 2 Pro',{exact:true}).waitFor();
    assert.ok((await owner.request.patch(`${url}/api/devices/${deviceId}`, {
      headers:{Origin:url},data:{stroke:{lower:12,upper:70}}
    })).ok());
    await button(owner,'Начать сессию').click();
    await owner.getByText('Границы Handy изменились. Проверьте их перед стартом.',{exact:true}).waitFor();
    assert.equal((await (await owner.request.get(url+'/api/live')).json()).id,null);
    assert.ok((await owner.request.patch(`${url}/api/devices/${deviceId}`, {
      headers:{Origin:url},data:{stroke:{lower:12,upper:65}}
    })).ok());
    let lastAudio;
    for (const pass of [1,2,3]) {
      await owner.goto(readyRoute(pass));
      await owner.getByText('С устройством Handy 2 Pro',{exact:true}).waitFor();
      if (pass === 3) {
        await button(owner,'Handy').click();
        await button(owner,'Играть вручную').click();
        await owner.getByText('Ручной режим',{exact:true}).waitFor();
      }
      const reply = owner.waitForResponse(response => response.url()===url+'/api/live' &&
        response.request().method()==='POST' && response.request().postDataJSON().action==='play');
      await button(owner,'Начать сессию').click();
      const played = await reply;
      assert.equal(played.status(),200,await played.text());
      const options = played.request().postDataJSON();
      const game = await played.json();
      if (pass < 3) {
        assert.equal(options.handy,true);
        assert.deepEqual(options.handy_stroke,{lower:12,upper:65});
        await owner.locator('.motion-scene[data-mode="handy-2-pro"]').waitFor();
        assert.equal(await owner.getByRole('checkbox',{name:/Включить Handy/}).count(),0);
        await owner.waitForFunction(() => {
          const canvas=globalThis.document.querySelector('.motion-scene[data-mode="handy-2-pro"]');
          return !!canvas && [...canvas.getContext('2d').getImageData(61,0,1,144).data]
            .some((value,i,pixels) => i%4===0 && value===126 && pixels[i+1]===170 && pixels[i+2]===171);
        });
      } else assert.equal(options.handy,undefined);
      if (pass <= 2) {
        await button(owner,'Звук и медиа').click();
        const sound = owner.getByRole('slider',{name:'Метроном',exact:true});
        const media = owner.getByRole('slider',{name:'Медиа',exact:true});
        if (pass === 1) {
          const audioURL=url+'/api/settings/audio';
          let releaseStale, seeStale;
          const holdStale=new Promise(resolve=>{ releaseStale=resolve; });
          const staleSeen=new Promise(resolve=>{ seeStale=resolve; });
          async function delayOlderLevel(route) {
            if (route.request().postDataJSON().value===30) {
              seeStale();
              await holdStale;
            }
            await route.continue();
          }
          await owner.route(audioURL,delayOlderLevel);
          await sound.fill('30');
          await staleSeen;
          await sound.fill('33');
          await media.fill('21');
          await owner.waitForFunction(async() => (await (await fetch('/api/settings')).json()).metronome_volume===33);
          const staleReply=owner.waitForResponse(response=>response.url()===audioURL &&
            response.request().postDataJSON().value===30);
          releaseStale();
          const delayed=await staleReply;
          lastAudio=delayed.request().postDataJSON();
          assert.equal((await delayed.json()).metronome_volume,33);
          await owner.unroute(audioURL,delayOlderLevel);
          await owner.waitForFunction(async() => {
            const response=await fetch('/api/settings');
            const settings=await response.json();
            return settings.metronome_volume===33 && settings.media_volume===21;
          });
        } else {
          assert.equal(await sound.inputValue(),'33');
          assert.equal(await media.inputValue(),'21');
        }
      }
      if (pass === 2) {
        // A lost browser connection revokes permission to move, even if Handy Cloud stayed online.
        let releaseFrames = false;
        await owner.routeWebSocket('**/api/live/ws', socket => {
          const server = socket.connectToServer();
          server.onMessage(message => {
            if (!releaseFrames && JSON.parse(message).handy_resume_ready) return;
            socket.send(message);
          });
        });
        await owner.reload();
        await button(owner,'Вернуть управление').click();
        await button(owner,'Handy').click();
        const reconnected = owner.waitForResponse(response => response.url()===url+'/api/handy/cloud/reconnect');
        await button(owner,'Переподключить Handy').click();
        assert.equal((await reconnected).status(), 200);
        await delay(220);
        assert.equal(await owner.getByText('Handy подключён. Нажмите «Продолжить».',{exact:true}).isVisible(), false);
        releaseFrames = true;
        await owner.getByText('Handy подключён. Нажмите «Продолжить».',{exact:true}).waitFor();
        const resumed = owner.waitForResponse(response => response.url()===url+'/api/live' &&
          response.request().method()==='POST' && response.request().postDataJSON().action==='resume');
        await button(owner,'P · Продолжить').click();
        const resumedGame = await resumed;
        assert.equal(resumedGame.status(),200,await resumedGame.text());
        assert.equal(resumedGame.request().postDataJSON().handy,true);
        assert.equal((await resumedGame.json()).id,game.id);
        await button(owner,'Звук и медиа').click();
        const changed=owner.waitForResponse(response=>response.url()===url+'/api/settings/audio');
        await owner.getByRole('slider',{name:'Метроном',exact:true}).fill('63');
        const audioReply=await changed;
        assert.equal((await audioReply.json()).metronome_volume,63);
        const change=audioReply.request().postDataJSON();
        assert.equal(change.source,lastAudio.source);
        assert.ok(change.sequence>lastAudio.sequence);
        const oldWrite=await owner.request.put(url+'/api/settings/audio',{headers:{Origin:url},data:lastAudio});
        assert.equal((await oldWrite.json()).metronome_volume,63);
        const fresh=await owner.context().newPage();
        await fresh.goto(url);
        assert.equal(await fresh.evaluate(()=>localStorage.getItem('edging-hub-mixer-id')),change.source);
        await fresh.close();
      }
      assert.ok((await owner.request.post(url+`/api/live/${game.id}/finish`,{headers:{Origin:url},data:{}})).ok());
      await owner.waitForFunction(async() => {
        const before=await (await fetch('/api/handy')).json();
        if (!before.ready) return false;
        await new Promise(resolve=>setTimeout(resolve,100));
        return (await (await fetch('/api/handy')).json()).ready;
      });
    }
    await button(owner, 'Аккаунт').click();
    await handyPro.click();
    assert.equal(await input(details, 'Максимальный BPM').inputValue(), '180');
    assert.equal(await details.getByRole('spinbutton', {name:'Ход штока минимум',exact:true}).inputValue(), '12');
    await button(details, 'Удалить устройство').click();
    const removeDevice = owner.getByRole('dialog', {name: 'Удалить устройство?'});
    await button(removeDevice, 'Отмена').click();
    await button(details, 'Удалить устройство').click();
    await button(removeDevice, 'Удалить').click();
    await handyPro.waitFor({state: 'detached'});
    await handyOne.waitFor();
    const firstId = await handyOne.getAttribute('data-device');
    assert.ok((await owner.request.post(`${url}/api/devices/${firstId}/select`, {headers:{Origin:url},data:{}})).ok());
    await owner.reload();
    await handyOne.getByText('Для игры',{exact:true}).waitFor();
    await handyOne.click();
    await button(owner.getByRole('dialog',{name:'Handy 1'}),'Снять выбор').click();
    await handyOne.getByText('Для игры',{exact:true}).waitFor({state:'detached'});
    await handyOne.waitFor();
    assert.equal(await handyOne.getByText('Для игры',{exact:true}).count(),0);

    await button(owner, 'Управление пользователями').click();
    await button(owner, 'Добавить аккаунт').click();
    const add = owner.getByRole('dialog', {name: 'Новый аккаунт'});
    await input(add, 'Логин').fill('separate');
    await button(add, 'Создать аккаунт').click();
    const invitation = owner.getByRole('dialog', {name: 'Одноразовый код'});
    const code = await input(invitation, 'Одноразовый код').inputValue();
    await button(invitation, 'Готово').click();
    await owner.screenshot({path: join(profile, 'accounts-1280.png')});

    await guest.goto(url);
    await heading(guest, 'Вход в Edging Hub').waitFor();
    await button(guest, 'Войти по коду').click();
    await input(guest, 'Логин').fill('separate');
    await input(guest, 'Одноразовый код').fill(code);
    await input(guest, 'Новый пароль').fill(password);
    await button(guest, 'Задать пароль').click();
    await button(guest, 'Создать генератор').click();
    await input(guest, 'Название').fill('Отдельный пресет');
    await button(guest, 'Сохранить').click();
    await heading(guest, 'Отдельный пресет').waitFor();
    assert.equal(await heading(guest, 'Пресет владельца').count(), 0);
    assert.equal(await button(guest, 'Управление пользователями').isVisible(), false);

    await button(owner, 'Генераторы').click();
    await heading(owner, 'Пресет владельца').waitFor();
    assert.equal(await heading(owner, 'Отдельный пресет').count(), 0);
    const stale = await guestContext.newPage();
    await stale.goto(url);
    await heading(stale, 'Отдельный пресет').waitFor();
    await button(stale, 'Аккаунт').click();
    await button(guest, 'Аккаунт').click();
    await heading(guest, 'Мой аккаунт').waitFor();
    let deliver, committed;
    const holdResponse = new Promise(done => { deliver = done; });
    const passwordSaved = new Promise(done => { committed = done; });
    await guest.route('**/api/auth/password', async route => {
      const response = await route.fetch();
      committed(response.status());
      await holdResponse;
      await route.fulfill({response});
    });
    let logoutSent = false;
    stale.on('request', request => {
      if (request.url() === `${url}/api/auth/logout`) logoutSent = true;
    });
    await button(guest, 'Сменить пароль').click();
    const change = guest.getByRole('dialog', {name: 'Смена пароля'});
    await input(change, 'Текущий пароль').fill(password);
    await input(change, 'Новый пароль').fill(rotatedPassword);
    await button(change, 'Сохранить').click();
    try {
      assert.equal(await passwordSaved, 200);
      await button(stale, 'Выйти').click();
      await delay(150);
      assert.equal(logoutSent, false, 'Logout sent the old cookie while the new password response was pending');
    } finally {
      deliver();
    }
    await heading(stale, 'Вход в Edging Hub').waitFor();
    await heading(guest, 'Вход в Edging Hub').waitFor();
    assert.equal(logoutSent, true);
    assert.equal(await heading(stale, 'Отдельный пресет').count(), 0);
    await guest.reload();
    await heading(guest, 'Вход в Edging Hub').waitFor();
    execFileSync(python, ['-m', 'edging_hub', '--data-dir', profile, '--reset-admin-password'], {windowsHide: true});
    await guest.reload();
    await heading(guest, 'Первый вход Admin').waitFor();
    await button(guest, 'Вход с паролем').click();
    await input(guest, 'Логин').fill('separate');
    await input(guest, 'Пароль').fill(rotatedPassword);
    await button(guest, 'Войти').click();
    await heading(guest, 'Отдельный пресет').waitFor();
    assert.deepEqual(errors, []);
    console.log('Managed accounts Chrome checks passed');
  } finally {
    await browser?.close();
    server.kill();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
