// node tests/test_computer_use_frontend.cjs
// Add --browser for Chromium with playwright-core available on NODE_PATH.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const web = path.resolve(__dirname, '../plugins/computer_use/web');
const read = name => fs.readFileSync(path.join(web, name), 'utf8');
const prefix = '/plugins/computer_use/';
const config = { monitor: 0, format: 'jpeg', quality: 75, max_width: 1280, mark_cursor: true, after_action: true, delay_ms: 200 };
const local = { id: 'desk', name: '工作台', local: true, displays: [{ id: 1, width: 1920, height: 1080, primary: true }] };
const remote = { id: 'away', name: '<img src=x onerror=alert(1)>', local: false, displays: [] };
const desktop = { desktop: true, running: true, local_id: 'desk', error: '', grant: null, config, devices: [local, remote] };

// Exercise the same independent module boundary as PluginSlotHost, with no DOM packages.
async function slot(name) {
  return (await import('data:text/javascript;base64,' + Buffer.from(read(name + '.js')).toString('base64'))).default;
}

test('slot scripts load independently and use authenticated bridge paths', async () => {
  for (const name of ['header', 'composer']) {
    const mod = await slot(name);
    for (const fn of ['mount', 'update', 'destroy']) assert.equal(typeof mod[fn], 'function');
  }
  for (const file of ['header.js', 'composer.js', 'settings.js']) {
    assert.match(read(file), /\.request\('\/plugins\/computer_use\//);
    assert.doesNotMatch(read(file), /\bfetch\(|localStorage|\/v1\/plugins/);
  }
});

test('header reads global status, revokes other sessions, ignores old results and detaches', async t => {
  const mod = await slot('header');
  const requests = [];
  global.window = new EventTarget();
  global.document = Object.assign(new EventTarget(), {
    createElement() { return { remove() { this.removed = true; } }; },
  });
  t.after(() => { delete global.window; delete global.document; });
  const ctx = { data: { sessionId: 'no-session' }, el: { append() {} }, api: {
    request(url, init) { return new Promise(resolve => requests.push({ url, init, resolve })); },
  } };
  const tick = () => new Promise(resolve => setImmediate(resolve));
  mod.mount(ctx);
  try {
    assert.equal(requests[0].url, prefix + 'status');
    const active = { ...desktop, grant: { session_id: 'main', worker_id: 'desk', mode: 'control' } };
    requests[0].resolve(active);
    await tick();
    assert.match(mod.end.textContent, /其他会话控制中/);
    mod.update({ ...ctx, data: { sessionId: 'main' } });
    assert.equal(mod.end.textContent, '控制中 · 撤销');
    document.dispatchEvent(new Event('visibilitychange'));
    mod.end.onclick();
    assert.equal(requests[1].init.signal.aborted, true);
    assert.equal(requests[2].url, prefix + 'revoke');
    assert.equal(requests[2].init.method, 'POST');
    assert.equal(requests[2].init.body, '{}');
    requests[2].resolve(desktop);
    await tick();
    requests[1].resolve(active);
    await tick();
    assert.equal(mod.end.hidden, true);
  } finally { mod.destroy(); }
  document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(requests.length, 3);
  assert.ok(mod.end.removed && mod.idle.removed);
});

if (process.argv.includes('--browser')) test('real browser with isolated panel and blob slots', async t => {
  const { chromium } = require('playwright-core');
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 360, height: 760 } });
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    const file = new URL(route.request().url()).pathname.split('/').pop();
    if (file === 'chat') return route.fulfill({ contentType: 'text/html', body: '<div id="header"></div><div id="composer"></div>' });
    if (!['settings.html', 'settings.js', 'settings.css'].includes(file)) return route.abort();
    return route.fulfill({ path: path.join(web, file) });
  });
  await page.addInitScript(initial => {
    window.data = initial;
    window.calls = [];
    window.liveTimers = new Set();
    const start = window.setInterval, stop = window.clearInterval;
    window.setInterval = (...args) => { const id = start(...args); liveTimers.add(id); return id; };
    window.clearInterval = id => { liveTimers.delete(id); stop(id); };
    window.bridge = { async request(url, init) {
      const method = init?.method || 'GET';
      const body = JSON.parse(init?.body || 'null');
      calls.push({ url, method, body });
      const action = url.split('/').pop();
      if (action === 'grant' && window.pauseGrant) await new Promise(resolve => { window.resumeGrant = resolve; });
      if (action === 'grant' && window.rejectGrant) throw new Error(window.rejectGrant);
      if (action === 'grant') data.grant = body;
      if (action === 'revoke') data.grant = null;
      if (action === 'config') data.config = body;
      if (action === 'stop' || action === 'start') data.running = action === 'start';
      return structuredClone(data);
    } };
  }, desktop);
  const writes = () => page.evaluate(() => calls.filter(c => c.method !== 'GET'));
  const fits = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
  const shape = selector => page.locator(selector).evaluate(el => {
    const style = getComputedStyle(el);
    return [style.borderRadius, style.height];
  });
  await page.goto('https://cu.test/v1/plugins/computer_use/web/settings.html');
  await page.evaluate(() => {
    window.__CLONOTH_PANEL__ = bridge;
    window.dispatchEvent(new Event('clonoth:panel-context'));
  });
  await page.waitForSelector('#devices li');
  assert.equal(await page.locator('#devices li').count(), 2);
  assert.deepEqual(await shape('#save'), ['0px', '40px']);
  assert.deepEqual(await shape('input[name=mark_cursor]'), ['0px', '16px']);
  assert.equal(await page.locator('#capture').evaluate(el => getComputedStyle(el).borderRadius), '0px');
  assert.equal(await page.locator('img').count(), 0);
  assert.ok(await fits());
  assert.deepEqual(await writes(), []);
  await page.selectOption('[name=monitor]', '1');
  await page.fill('[name=quality]', '96');
  await page.click('#save');
  assert.deepEqual(await writes(), []);
  await page.fill('[name=quality]', '87');
  await page.click('#refresh');
  assert.equal(await page.inputValue('[name=quality]'), '87');
  await page.selectOption('[name=format]', 'png');
  assert.ok(await page.isDisabled('[name=quality]'));
  await page.click('#save');
  assert.deepEqual((await writes())[0], { url: prefix + 'config', method: 'PUT', body: { ...config, quality: 87, monitor: 1, format: 'png' } });
  await page.fill('[name=max_width]', '1440');
  await page.evaluate(() => { data.grant = { session_id: 'other', worker_id: 'desk', mode: 'observe' }; });
  await page.click('#refresh');
  assert.ok(await page.isDisabled('#save') && await page.isVisible('#stop'));
  assert.match(await page.innerText('#draft'), /撤销本机授权/);
  await page.click('#revoke');
  assert.equal(await page.inputValue('[name=max_width]'), '1440');
  assert.ok(await page.isEnabled('#save'));
  await page.evaluate(() => { data.config.max_width = 1920; });
  await page.click('#refresh');
  assert.ok(await page.isDisabled('#save'));
  assert.match(await page.innerText('#draft'), /别处更改/);
  await page.click('#discard');
  assert.equal(await page.inputValue('[name=max_width]'), '1920');
  await page.click('#stop');
  await page.click('#start');
  assert.deepEqual((await writes()).slice(-2).map(c => c.url), [prefix + 'stop', prefix + 'start']);
  await page.evaluate(() => { data.desktop = false; data.devices = [data.devices[1]]; data.grant = { session_id: 'other', worker_id: 'away', mode: 'control' }; });
  await page.click('#refresh');
  assert.ok(await page.isHidden('#local') && await page.isHidden('#capture'));
  await page.click('#revoke');
  assert.ok(await page.isHidden('#access'));
  await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
  assert.equal(await page.evaluate(() => liveTimers.size), 0);

  await page.goto('https://cu.test/chat');
  await page.evaluate(async sources => {
    window.slots = [];
    window.view = data => slots.forEach(([mod, ctx]) => mod.update({ ...ctx, data }));
    for (const [id, src] of Object.entries(sources)) {
      const url = URL.createObjectURL(new Blob([src], { type: 'text/javascript' }));
      const mod = (await import(url)).default;
      URL.revokeObjectURL(url);
      const ctx = { data: { sessionId: 'no-session' }, api: bridge, el: document.getElementById(id) };
      mod.mount(ctx);
      slots.push([mod, ctx]);
    }
  }, { header: read('header.js'), composer: read('composer.js') });
  const act = name => page.locator(`[data-act=${name}]`);
  assert.deepEqual(await shape('.cu-open'), ['0px', '24px']);
  await page.click('.cu-open');
  assert.match(await page.innerText('dialog'), /开始一次聊天/);
  assert.ok(await act('observe').isHidden());
  await page.evaluate(() => view({ sessionId: 'child', isChildSession: true }));
  await page.click('.cu-open');
  assert.match(await page.innerText('dialog'), /子会话/);
  assert.ok(await act('control').isHidden());
  await page.evaluate(() => view({ sessionId: 'main' }));
  await page.click('.cu-open');
  assert.ok(await act('observe').isDisabled());
  assert.match(await page.innerText('dialog'), /Ctrl\+Alt\+F11/);
  assert.deepEqual(await shape('[data-act=control]'), ['0px', '40px']);
  assert.ok(await page.locator('dialog').evaluate(el => el.scrollWidth <= el.clientWidth));
  await page.setViewportSize({ width: 1160, height: 800 });
  assert.equal(await page.locator('dialog').evaluate(el => getComputedStyle(el).borderRadius), '0px');
  assert.deepEqual(await shape('span.cu-header'), ['0px', '28px']);
  await page.setViewportSize({ width: 360, height: 760 });
  await page.selectOption('dialog select', 'away');
  assert.deepEqual(await writes(), []);
  await page.evaluate(() => { window.away = data.devices.pop(); });
  await act('status').click();
  assert.equal(await page.inputValue('dialog select'), '');
  assert.ok(await act('observe').isDisabled());
  await page.evaluate(() => data.devices.push(away));
  await act('status').click();
  await page.selectOption('dialog select', 'away');
  await act('observe').click();
  assert.deepEqual((await writes())[0], { url: prefix + 'grant', method: 'POST', body: { session_id: 'main', worker_id: 'away', mode: 'observe' } });
  await page.evaluate(() => view({ sessionId: 'next' }));
  assert.match(await page.innerText('button.cu-header'), /其他会话观察中/);
  await page.click('.cu-open');
  assert.ok(await act('stop').isVisible() && await act('revoke').isVisible());
  assert.ok(await act('control').isHidden());
  await act('revoke').click();
  await page.selectOption('dialog select', 'desk');
  await page.evaluate(() => { window.rejectGrant = '403 设备拒绝授权'; });
  await act('control').click();
  assert.match(await page.innerText('dialog'), /403 设备拒绝/);
  await page.evaluate(() => { window.rejectGrant = '409 紧急停止键 Ctrl+Alt+F11 已被占用。'; window.pauseGrant = true; });
  await act('status').click();
  await act('control').click();
  await page.waitForFunction(() => Boolean(window.resumeGrant));
  assert.match(await page.innerText('dialog'), /Alt\+Tab/);
  await page.evaluate(() => { window.resumeGrant(); window.pauseGrant = false; });
  await page.waitForFunction(() => document.querySelector('[data-field=message]').textContent.includes('已被占用'));
  assert.equal(await page.innerText('[data-field=message]'), '紧急停止键 Ctrl+Alt+F11 已被占用。');
  assert.ok(await act('revoke').isHidden());
  await page.evaluate(() => { window.rejectGrant = false; });
  await act('status').click();
  await act('control').click();
  assert.deepEqual((await writes()).at(-1).body, { session_id: 'next', worker_id: 'desk', mode: 'control' });
  await act('close').click();
  await page.click('button.cu-header');
  await page.evaluate(() => { data.desktop = false; data.running = false; data.devices = [data.devices[1]]; });
  await page.click('.cu-open');
  await page.waitForFunction(() => document.querySelector('[data-act=stop]').hidden);
  assert.ok(await act('start').isHidden());
  assert.ok(await fits());
  await page.evaluate(() => slots.forEach(([mod]) => mod.destroy()));
  assert.equal(await page.evaluate(() => liveTimers.size), 0);
  assert.equal(await page.locator('dialog, .cu-open, .cu-header').count(), 0);
  assert.deepEqual(errors, []);
});
