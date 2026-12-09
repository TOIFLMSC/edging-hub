const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const { mkdirSync, mkdtempSync, readFileSync } = require('node:fs');
const { join, resolve } = require('node:path');
const { createServer } = require('node:net');
const assert = require('node:assert/strict');

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const audit = resolve('audit');
mkdirSync(audit, { recursive: true });
const evidence = mkdtempSync(join(audit, 'browser-ruin-'));

async function run(browser, name, configure, scenario) {
  const listener = createServer();
  await new Promise(resolve => listener.listen(0, '127.0.0.1', resolve));
  const port = listener.address().port;
  await new Promise(resolve => listener.close(resolve));
  const base = `http://127.0.0.1:${port}`;
  const profile = join(evidence, name);
  const server = spawn(resolve('.venv/Scripts/python.exe'), [
    '-m', 'edging_hub', '--no-browser', '--port', String(port), '--data-dir', profile,
  ], { windowsHide: true, stdio: 'ignore' });
  const context = await browser.newContext({ viewport: { width: 1366, height: 880 } });
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const started = Date.now();
    while (!(await fetch(base + '/api/health').catch(() => null))?.ok) {
      if (server.exitCode !== null || server.signalCode || Date.now() - started > 20000)
        throw Error('Ruin test server failed to start: ' + name);
      await delay(120);
    }
    const request = page.request;
    const headers = {Origin: base};
    const code = readFileSync(join(profile,'admin-setup.code'),'utf8').trim();
    assert.equal((await request.post(base + '/api/auth/activate', {
      headers, data: {username:'admin', code, password:'ruin scenario fixture password'}
    })).status(), 200);
    assert.equal((await request.put(base + '/api/settings', { headers, data: { max_bpm: 120 } })).status(), 200);
    const data = await (await request.get(base + '/api/defaults')).json();
    Object.assign(data, { name, duration: [1, 1], interval: [4, 4], tempo_percent: 100,
      patterns: ['steady'], warmup_enabled: false });
    Object.assign(data.edge, { enabled: false, auto_confirm: true, countdown: [2, 2], phase: [4, 4] });
    Object.assign(data.full, { enabled: true, count: [1, 1] });
    Object.assign(data.ruin, { enabled: true, count: [1, 1], rest: [30, 30], gap: [60, 60] });
    data.final = { full: 100, ruin: 0, denial: 0 };
    configure(data);
    assert.equal((await request.post(base + '/api/presets', { headers, data })).status(), 201);
    await page.goto(base);
    const button = label => page.getByRole('button', { name: label, exact: true });
    const heading = label => page.getByRole('heading', { name: label, exact: true });
    const text = label => page.getByText(label, { exact: true });
    const shot = label => page.screenshot({ path: join(evidence, name + '-' + label + '.png') });
    const bpm = page.locator('[data-bpm]');
    const waitBpm = label => bpm.filter({ hasText: new RegExp(`^${label} BPM$`) }).waitFor();
    const counts = (edge, ruin, full) => text(`E ${edge}  ·  R ${ruin}  ·  O ${full}`).waitFor();
    const task = page.getByRole('complementary', { name: 'Текущее задание' });
    const finish = async label => {
      if (label === 'Full orgasm') {
        await heading('Давай, кончай').waitFor({ timeout: 150000 });
        assert.ok(await page.locator('.motion-effects').isHidden());
        await button('Я кончил').click();
        await page.locator('.motion-effects').waitFor({state:'visible'});
      }
      await heading('Штатный финал').waitFor({ timeout: 150000 });
      await heading(label).waitFor();
      await text('Журнал сессии').click();
    };
    await button('Генераторы').click();
    const card = page.locator('article').filter({ has: heading(name) });
    await card.getByRole('button', { name: 'Запустить', exact: true }).click();
    await button('Перейти в игру').click();
    await page.getByRole('button', { name: 'Начать сессию', exact: true }).click();
    await scenario({ page, button, heading, text, shot, waitBpm, counts, task, finish });
    assert.deepEqual(errors, []);
    console.log('PASS: Chrome Ruin ' + name);
  } finally {
    await context.close();
    if (server.exitCode === null && server.signalCode === null) server.kill();
  }
}

const waitForTextBpm=(page,value)=>page.locator('[data-bpm]').filter({hasText:new RegExp('^'+value+'$')}).waitFor();

function ruinFinal(data) {
  data.full.enabled = false;
  data.final = { full: 0, ruin: 100, denial: 0 };
}

(async () => {
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  try {
    const results = await Promise.allSettled([
      run(browser, 'intermediate', () => {}, async ({ page, button, heading, shot, waitBpm, counts, task, finish }) => {
        await heading('Ты уже на краю?').waitFor({ timeout: 95000 });
        await counts(0, 0, 0);
        await heading('Разрушь свой оргазм').waitFor({ timeout: 95000 });
        await counts(1, 0, 0);
        await task.getByText('Ruin', { exact: true }).waitFor();
        await waitBpm(120);
        assert.equal(await page.locator('.game-center').getByRole('checkbox').count(), 0);
        assert.ok(await page.locator('[data-task-left]').isHidden());
        await shot('awaiting-confirmation');
        assert.ok(await page.locator('.motion-effects').isHidden());
        await button('Испорчен').click();
        const effects=page.locator('.motion-effects');
        await effects.waitFor({state:'visible'});
        assert.ok(await effects.evaluate(canvas=>{
          const doc=canvas.ownerDocument,scene=doc.querySelector('.motion-scene');
          const {left,top,width,height}=scene.getBoundingClientRect();
          canvas.style.pointerEvents='auto';
          scene.style.pointerEvents='auto';
          try {
            const layers=doc.elementsFromPoint(left+width/2,top+height/3);
            return layers.includes(scene) && layers.indexOf(canvas)>=0 && layers.indexOf(canvas)<layers.indexOf(scene);
          } finally {canvas.style.pointerEvents=scene.style.pointerEvents='';}
        }));
        await shot('ruin-motion');
        await counts(1, 1, 0);
        await waitBpm(0);
        await task.getByText('Перерыв').waitFor();
        assert.equal(await page.locator('.beats i:visible').count(), 0);
        await page.locator('[data-phase]').filter({ hasText: 'Возвращение к темпу' }).waitFor({ timeout: 35000 });
        await finish('Full orgasm');
        assert.equal(await page.getByText(/Зачтено · Ruin · автоматически/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Edge · автоматически/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Full orgasm · финал/).count(), 1);
      }),
      run(browser, 'intermediate-full', data => {
        data.ruin.enabled = false;
        data.full.count = [2, 2];
      }, async ({ page, button, heading, counts, task, finish }) => {
        await heading('Ты уже на краю?').waitFor({timeout:95000});
        await counts(0,0,0);
        assert.ok(await task.getByText('Edge',{exact:true}).isVisible());
        await button('Да (Z)').click();
        const completion=heading('Давай, кончай');
        await completion.waitFor();
        await counts(1,0,0);
        await waitForTextBpm(page,'120 BPM');
        assert.equal(await button('O · Premature orgasm').isDisabled(),true);
        await button('Я кончил').click();
        await page.locator('.motion-effects').waitFor({state:'visible'});
        await waitForTextBpm(page,'60 BPM');
        await task.getByText('Перерыв',{exact:true}).waitFor({timeout:18000});
        await counts(1,0,1);
        await finish('Full orgasm');
        assert.equal(await page.getByText(/Зачтено · Full orgasm · автоматически/).count(), 1);
      }),
      run(browser, 'lube', data => {
        data.ruin.enabled=false;
        data.interval=[1,1];
        Object.assign(data.stroking.lube,{enabled:true,weight:100,gap:180});
      }, async ({page,button,heading,waitBpm,task,shot})=>{
        await heading('Нанеси смазку').waitFor({timeout:60000});
        await waitBpm(0);
        assert.ok(await task.getByText('Lube',{exact:true}).isVisible());
        assert.ok(await page.locator('[data-task-left]').isHidden());
        assert.equal(await page.locator('.beats i:visible').count(),0);
        await page.keyboard.press('p');
        await button('P · Продолжить').waitFor();
        assert.ok(await heading('Нанеси смазку').isHidden());
        await page.keyboard.press('p');
        await shot('lube-prompt');
        await button('Нанес').click();
        await page.locator('[data-bpm]').filter({hasText:/^[1-9]\d* BPM$/}).waitFor();
      }),
      run(browser, 'bonus-ruin', data => {
        data.full.enabled = false;
        data.full.rest = [1, 1];
        data.ruin.count = [0, 0];
        data.denial_enabled = true;
        data.final = { full: 0, ruin: 0, denial: 100 };
        Object.assign(data.penalty, {mode:'continue', seconds:60, patterns:[0,0], probability:100, bonus:['ruin']});
      }, async ({ page, button, heading, counts, finish }) => {
        await page.locator('[data-action="O"]:enabled').waitFor();
        await page.keyboard.press('o');
        await heading('Ты уже на краю?').waitFor({timeout:25000});
        await counts(0, 0, 1);
        await button('Да (Z)').click();
        await heading('Разрушь свой оргазм').waitFor({timeout:10000});
        await counts(1, 0, 1);
        await button('Испорчен').click();
        await counts(1, 1, 1);
        await finish('Denial');
        assert.equal(await page.getByText(/Зачтено · Edge · пенальти/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Ruin · пенальти/).count(), 1);
      }),
      run(browser, 'final', ruinFinal, async ({ page, button, heading, shot, waitBpm, counts, task, finish }) => {
        const keys = page.locator('[data-pause], [data-action]');
        await heading('Ты уже на краю?').waitFor({ timeout: 70000 });
        assert.deepEqual(await keys.evaluateAll(items => items.map(el => el.disabled)), [false, true, true, true]);
        await page.keyboard.press('e');
        assert.ok(await heading('Ты уже на краю?').isVisible());
        await page.keyboard.press('p');
        await button('P · Продолжить').waitFor();
        await button('P · Продолжить').click();
        await button('Да (Z)').click();
        await heading('Разрушь свой оргазм').waitFor({ timeout: 10000 });
        await waitBpm(120);
        assert.deepEqual(await keys.evaluateAll(items => items.map(el => el.disabled)), [false, true, true, true]);
        assert.ok(await button('Репост в Telegram').isDisabled());
        await task.getByText('Ожидание отметки Ruin').waitFor({ timeout: 12000 });
        await waitBpm(120);
        await shot('active');
        await button('Испорчен').click();
        await task.getByText('Перед итогом').waitFor({ timeout: 15000 });
        await counts(1, 1, 0);
        await waitBpm(0);
        assert.equal(await page.locator('.beats i:visible').count(), 0);
        await shot('silent');
        await finish('Ruin');
        assert.equal(await page.getByText(/Зачтено · Edge · финал/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Ruin · финал/).count(), 1);
      }),
      run(browser, 'denial-final', data => {
        data.full.enabled = data.ruin.enabled = false;
        data.denial_enabled = true;
        data.final = { full: 0, ruin: 0, denial: 100 };
      }, async ({ page, button, heading, counts, task, finish }) => {
        await heading('Ты уже на краю?').waitFor({ timeout: 70000 });
        await counts(0, 0, 0);
        await button('Да (Z)').click();
        await task.getByText('Удержание', { exact: true }).waitFor();
        await finish('Denial');
        assert.equal(await page.getByText(/Зачтено · Edge · финал/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · (Ruin|Full orgasm)/).count(), 0);
      }),
      run(browser, 'repeated-r', data => { data.interval = [80, 80]; }, async ({ page, button, shot, waitBpm, counts, task, finish }) => {
        const keys = page.locator('[data-pause], [data-action]');
        await button('R · Ruin').waitFor();
        await page.keyboard.press('r');
        await task.getByText('Подтверждение отметки').waitFor();
        await waitBpm(0);
        assert.deepEqual(await keys.evaluateAll(items => items.map(el => el.disabled)), [true, true, true, true]);
        await task.getByText('Перерыв').waitFor({ timeout: 16000 });
        await counts(1, 1, 0);
        await page.locator('[data-action="R"]:enabled').waitFor({ timeout: 12000 });
        await shot('rest-unlocked');
        await waitBpm(0);
        await page.keyboard.press('r');
        await counts(2, 2, 0);
        await finish('Full orgasm');
        assert.equal(await page.getByText(/Зачтено · Ruin · вручную/).count(), 2);
        assert.equal(await page.getByText(/Зачтено · Edge · вручную/).count(), 2);
      }),
      run(browser, 'edge-interruption', data => {
        ruinFinal(data);
        Object.assign(data.edge, { enabled: true, count: [1, 1], countdown: [3, 3], phase: [10, 10] });
        data.ruin.rest = [5, 5];
      }, async ({ page, button, heading, shot, waitBpm, counts, task, finish }) => {
        await heading('Ты уже на краю?').waitFor({ timeout: 70000 });
        const edgeKey = page.waitForRequest(request => request.url().endsWith('/api/live') && request.method() === 'POST');
        await page.keyboard.press('e');
        assert.equal((await edgeKey).postDataJSON().action, 'E');
        await task.getByText('Удержание', { exact: true }).waitFor();
        await page.keyboard.press('r');
        await task.getByText('Подтверждение отметки').waitFor();
        await waitBpm(0);
        await shot('hold-interrupted');
        await task.getByText('Перерыв').waitFor({ timeout: 16000 });
        await counts(1, 1, 0);
        await heading('Ты уже на краю?').waitFor({ timeout: 95000 });
        // A replacement Edge still has its own hold, rest and gap before the final Edge.
        await button('Испорчен').waitFor({ timeout: 115000 });
        await delay(10200);
        assert.ok(await heading('Разрушь свой оргазм').isVisible());
        await button('Испорчен').click();
        await finish('Ruin');
        assert.equal(await page.getByText(/Событие прервано · Edge · вручную/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Ruin · вручную/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Edge · автоматически/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Edge · финал/).count(), 1);
        assert.equal(await page.getByText(/Зачтено · Ruin · финал/).count(), 1);
      }),
    ]);
    const failed = results.filter(result => result.status === 'rejected');
    if (failed.length) throw new AggregateError(failed.map(result => result.reason), 'Chrome Ruin scenario failed');
    console.log('Chrome Ruin evidence: ' + evidence);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
