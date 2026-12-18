// Build both web targets before running with node --test.
const assert = require('node:assert/strict');
const path = require('node:path');
const test = require('node:test');
const { chromium } = require('playwright-core');

const button = (root, name) => root.getByRole('button', { name, exact: true });
const menuToggle = page => page.getByRole('button', { name: /^服务器连接，.*，已连接$/ });
const manager = page => page.getByRole('dialog', { name: '管理服务器', exact: true });
const windowActions = /新建窗口|新窗口打开|启动本地服务|切换至 · /;
const menu = page => page.getByRole('group', { name: '服务器连接', exact: true });
const instance = `https://cln3-${'a'.repeat(52)}.relay.clonoth.workers.dev.invalid`;

const clientData = { health: { status: 'ok' }, 'admin/auth/status': { mode: 'token' }, 'admin/auth/check': { ok: true },
  'config/providers': { providers: { demo: { api_key_present: true } } }, config: { openai: { model: 'demo' } },
  plugins: { plugins: [] }, sessions: [] };

async function launch(t, mobile) {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: mobile ? { width: 360, height: 800 } : { width: 1376, height: 900 },
    isMobile: mobile, hasTouch: mobile });
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  return page;
}

test('Android preserves saved servers, isolates credentials, and switches without disclosing a login', async t => {
  const page = await launch(t, true);
  const base = 'http://tauri.localhost';
  const a = 'https://first.example', b = 'https://second.example';
  const credentials = new Map([[a, 'first-only'], [b, 'second-only']]);
  const probes = [], logins = [];
  await page.exposeFunction('bridge', ({ action, origin, token }) => {
    if (action === 'write') credentials.set(origin, token);
    return action === 'read' ? credentials.get(origin) || '' : 'ok';
  });
  await page.addInitScript(({ a, instance }) => {
    window.__CLONOTH_ANDROID__ = true;
    window.ClonothAndroid = { async postMessage(text) {
      const request = JSON.parse(text);
      const value = await window.bridge(request);
      this.onmessage({ data: JSON.stringify({ id: request.id, value }) });
    } };
    if (!localStorage.seeded) {
      localStorage.seeded = '1';
      localStorage.clonoth_recent_servers = JSON.stringify([a, null, 'invalid', a + '/', instance]);
      localStorage.setItem(`clonoth_name:${a}`, '旧记录');
      localStorage.setItem(`clonoth_name:${instance}`, '远程实例');
    }
  }, { a, instance });
  await page.routeWebSocket(/.*/, socket => socket.onMessage(() => {}));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin === base) return route.fulfill({ path: path.join(__dirname, '../dist-standalone', url.pathname === '/' ? 'index.html' : url.pathname) });
    const auth = route.request().headers().authorization;
    if (url.pathname === '/v1/health') probes.push([url.origin, auth]);
    if (url.pathname === '/v1/admin/auth/check') logins.push([url.origin, auth]);
    return route.fulfill({ headers: { 'Access-Control-Allow-Origin': base }, json: clientData[url.pathname.slice(4)] || [] });
  });
  const item = origin => page.getByRole('group', { name: origin, exact: true });
  const openMenu = async current => {
    await page.getByTitle('收起侧栏').click();
    await menuToggle(page).click();
    await button(menu(page), `当前服务器 ${current}`).waitFor();
    assert.equal(await menu(page).getByRole('button', { name: /本站/ }).count(), 0);
    assert.equal(await menu(page).getByRole('button', { name: windowActions }).count(), 0);
    assert.ok(await menu(page).evaluate(el => el.getBoundingClientRect().right <= innerWidth &&
      [el, ...el.querySelectorAll('button')].every(node => getComputedStyle(node).borderRadius === '0px')));
  };
  await page.goto(base);
  await item(a).getByText('旧记录').waitFor();
  assert.equal(await page.getByRole('group').count(), 2);
  assert.equal(await page.getByText(/配对|扫码/).count(), 0);
  await button(page, '添加服务器').click();
  await page.getByLabel('服务器地址', { exact: true }).fill(b + '/');
  await page.getByLabel('名称（可选）').fill('工作');
  await button(page, '仅保存').click();
  await item(b).getByText('工作').waitFor();
  assert.deepEqual(probes, []);
  await button(item(a), '改名').click();
  await page.getByLabel('服务器名称').fill('个人');
  await button(item(a), '保存').click();
  await page.reload();
  await item(a).getByText('个人').waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await button(item(a), '连接').click();
  const draft = page.locator('[data-composer-textarea]');
  await draft.fill('尚未发送');
  await openMenu(a);
  await button(menu(page), '管理服务器…').click();
  await button(manager(page), '添加服务器').click();
  await manager(page).getByLabel('服务器地址', { exact: true }).waitFor();
  assert.equal(await manager(page).getByRole('button', { name: windowActions }).count(), 0);
  assert.ok(await manager(page).evaluate(el => el.scrollWidth <= el.clientWidth &&
    el.getBoundingClientRect().right <= innerWidth &&
    [el, ...el.querySelectorAll('input, button')].every(node => getComputedStyle(node).borderRadius === '0px')));
  assert.equal(await page.evaluate(() => window.dispatchEvent(new Event('clonoth:back', { cancelable: true }))), false);
  await manager(page).waitFor({ state: 'hidden' });
  await menu(page).waitFor({ state: 'hidden' });
  await draft.click();
  assert.equal(await draft.inputValue(), '尚未发送');
  await openMenu(a);
  const cancelled = page.waitForEvent('dialog', { timeout: 6000 });
  page.once('dialog', dialog => dialog.dismiss());
  await button(menu(page), `切换至 ${b}`).click();
  assert.match((await cancelled).message(), /草稿/);
  assert.equal(await page.evaluate(() => localStorage.clonoth_current_server), a);
  assert.equal(await draft.inputValue(), '尚未发送');
  if (!await menu(page).isVisible()) await menuToggle(page).click();
  page.once('dialog', dialog => dialog.accept());
  await Promise.all([page.waitForEvent('domcontentloaded'), button(menu(page), `切换至 ${b}`).click()]);
  await openMenu(b);
  await button(menu(page), '管理服务器…').click();
  await manager(page).getByRole('group', { name: b, exact: true }).getByText('当前服务器').waitFor();
  assert.ok(await manager(page).getByText(instance, { exact: true }).evaluate(el => el.scrollWidth <= el.clientWidth));
  assert.deepEqual(probes.filter(([, auth]) => !auth).map(([origin]) => origin).filter((x, i, arr) => x !== arr[i-1]), [a, b]);
  assert.deepEqual(logins, [[a, 'Bearer first-only'], [b, 'Bearer second-only']]);
  assert.equal(await page.evaluate(() => JSON.stringify(localStorage).includes('-only')), false);
  page.once('dialog', dialog => dialog.dismiss());
  await button(item(a), '移除').click();
  assert.equal(credentials.get(a), 'first-only');
  page.once('dialog', dialog => dialog.accept());
  await button(item(a), '移除').click();
  await item(a).waitFor({ state: 'detached' });
  assert.equal(credentials.get(a), '');
  assert.equal(credentials.get(b), 'second-only');
  page.once('dialog', dialog => dialog.accept());
  await button(item(b), '移除').click();
  await button(item(instance), '连接').waitFor();
  assert.equal(await page.evaluate(() => localStorage.getItem('clonoth_current_server')), null);
  assert.equal(credentials.get(b), '');
});

test('Bundled Web defaults to this site, keeps it on failed switches and restores its own login on return', async t => {
  const page = await launch(t, false);
  const site = 'https://home.example', remote = 'https://work.example', offline = 'https://offline.example';
  const logins = [], probes = [], wrongAuth = [];
  await page.addInitScript(({ remote, offline }) => {
    if (localStorage.seeded) return;
    localStorage.seeded = '1';
    localStorage.clonoth_admin_token = 'home-only';
    localStorage.setItem(`clonoth_admin_token:${remote}`, 'work-only');
    localStorage.clonoth_recent_servers = JSON.stringify([remote, offline]);
  }, { remote, offline });
  await page.routeWebSocket(/.*/, socket => socket.onMessage(() => {}));
  await page.route('**/*', route => {
    const { origin, pathname } = new URL(route.request().url());
    if (origin === site && pathname.startsWith('/web/')) {
      return route.fulfill({ path: path.join(__dirname, '../dist', pathname.slice(5) || 'index.html') });
    }
    const auth = route.request().headers().authorization;
    if (auth && auth !== ({ [site]: 'Bearer home-only', [remote]: 'Bearer work-only' })[origin]) wrongAuth.push(origin);
    if (pathname === '/v1/admin/auth/check') logins.push([origin, auth]);
    if (pathname === '/v1/health' && origin !== site) probes.push([origin, auth]);
    if (origin === offline) return route.abort();
    return route.fulfill({ headers: { 'Access-Control-Allow-Origin': site }, json: clientData[pathname.slice(4)] || [] });
  });
  const selected = () => page.evaluate(() => sessionStorage.getItem('clonoth_current_server'));
  await page.goto(site + '/web/');
  await menuToggle(page).click();
  const home = button(menu(page), '当前服务器 本站');
  await home.waitFor();
  assert.match(await home.innerText(), /home\.example/);
  assert.equal(await menu(page).getByRole('button', { name: windowActions }).count(), 0);
  await button(menu(page), '管理服务器…').click();
  await button(manager(page), '添加服务器').waitFor();
  await page.keyboard.press('Escape');
  await manager(page).waitFor({ state: 'hidden' });
  await menu(page).waitFor({ state: 'hidden' });
  await menuToggle(page).click();
  assert.deepEqual(logins, [[site, 'Bearer home-only']]);
  await button(menu(page), `切换至 ${offline}`).click();
  await menu(page).getByRole('alert').waitFor();
  assert.equal(await selected(), null);
  assert.equal(await home.isVisible(), true);
  await Promise.all([page.waitForEvent('domcontentloaded'), button(menu(page), `切换至 ${remote}`).click()]);
  await menuToggle(page).click();
  await button(menu(page), `当前服务器 ${remote}`).waitFor();
  assert.equal(await selected(), remote);
  assert.deepEqual(probes.slice(0, 2), [[offline, undefined], [remote, undefined]]);
  await Promise.all([page.waitForEvent('domcontentloaded'), button(menu(page), '返回本站').click()]);
  await menuToggle(page).click();
  await home.waitFor();
  assert.equal(await selected(), null);
  assert.deepEqual(logins, [[site, 'Bearer home-only'], [remote, 'Bearer work-only'], [site, 'Bearer home-only']]);
  assert.deepEqual(wrongAuth, []);
});

async function localSettings(t, handle) {
  const page = await launch(t, false);
  const base = 'http://127.0.0.1:30210';
  await page.addInitScript(() => {
    window.__CLONOTH_DESKTOP_SERVER__ = '';
    localStorage.setItem('clonoth_admin_token', 'fixture');
  });
  await page.routeWebSocket(/.*/, socket => socket.onMessage(() => {}));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.pathname.startsWith('/web/')) return route.fulfill({ path: path.join(__dirname, '../dist', url.pathname.slice(5) || 'index.html') });
    const name = url.pathname.slice(4);
    const response = handle(name, route);
    if (response) return response;
    return route.fulfill({ json: clientData[name] || [] });
  });
  await page.goto(base + '/web/');
  await button(page, '设置').click();
  return page;
}

test('Local runtime waits for unfinished saves, verifies the file and never replaces invalid YAML with defaults', async t => {
  const { promise, resolve } = Promise.withResolvers();
  let content = 'engine:\n  max_steps: 96\n  tool_mode: fake_native\nplugins:\n  other: true\n';
  let writes = 0;
  const page = await localSettings(t, (name, route) => {
    if (name !== 'admin/config/runtime/raw') return;
    if (route.request().method() === 'GET') return route.fulfill({ json: { content } });
    const payload = route.request().postDataJSON();
    assert.equal(payload.previous, content);
    writes++;
    // Delay the first write. The second simulates a service acknowledging a write it did not persist.
    if (writes === 1) return promise.then(() => {
      content = payload.content;
      return route.fulfill({ json: { ok: true } });
    });
    return route.fulfill({ json: { ok: true } });
  });
  const steps = page.getByLabel(/最大步骤数/);
  const save = button(page, '保存运行参数');
  await button(page, '系统').click();
  assert.equal(await steps.inputValue(), '96');
  assert.equal(await page.getByLabel(/工具格式模式/).inputValue(), 'fake-native');
  await steps.fill('123');
  await Promise.all([page.waitForRequest(r => r.method() === 'PUT' && r.url().endsWith('/runtime/raw')), save.click()]);
  await button(page, '通用').click();
  await button(page, '系统').click();
  await button(page, '读取中...').waitFor();
  assert.equal(await steps.count(), 0);
  resolve();
  assert.equal(await steps.inputValue(), '123');
  assert.match(content, /other: true/);
  await steps.fill('124');
  await save.click();
  await page.getByText(/服务返回的配置与提交内容不一致/).waitFor();
  assert.equal(await steps.inputValue(), '124');
  content = 'engine: [';
  await button(page, '重新读取').click();
  await page.getByText(/无法解析 runtime.yaml/).waitFor();
  assert.equal(await steps.count(), 0);
  assert.equal(await save.isDisabled(), true);
  assert.equal(writes, 2);
});

test('Remote Worker enrollment uses authenticated controls and tool changes require review', async t => {
  const key = 'fixture-worker-only';
  const worker = { worker_id: 'w', worker_name: 'Image Server', namespace: 'images', online: true, mode: 'session', transport: 'direct',
    tools: ['resize'], disabled_tools: ['resize'], max_concurrency: 2, running_calls: 0, last_seen_at: '', legacy: false, revoked: false,
    revision: 'rev-1', changes: ['resize 已变更'], definitions: { resize: { description: '调整尺寸', input_schema: { type: 'object' } } } };
  const state = { workers: [worker], default_mode: 'session', has_key: false, enabled: false };
  const actions = [];
  const page = await localSettings(t, (name, route) => {
    if (name === 'admin/instance-access') return route.fulfill({ json: { enabled: true, address: instance, state: 'online' } });
    if (name === 'remote/devices') return route.fulfill({ json: state });
    if (name !== 'admin/remote-workers') return;
    assert.equal(route.request().headers().authorization, 'Bearer fixture');
    const action = route.request().postDataJSON();
    actions.push(action);
    if (action.action === 'rotate') state.has_key = true;
    if (action.action === 'settings') {
      if ('enabled' in action) state.enabled = action.enabled;
      if ('default_mode' in action) state.default_mode = action.default_mode;
    }
    if (action.action === 'update') worker.disabled_tools = action.disabled_tools;
    return route.fulfill({ json: { ok: true, token: action.action === 'rotate' ? key : undefined } });
  });
  const card = page.getByRole('region', { name: '远程设备' });
  assert.equal(await page.getByRole('region', { name: '本机 Worker' }).count(), 0);
  await button(card, '生成接入密钥').click();
  assert.equal(await card.getByLabel('Worker 接入密钥').inputValue(), key);
  await page.waitForFunction(value => document.querySelector('[aria-label="Worker 连接地址"]')?.value === value, instance);
  await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', { value: { writeText: text => { window.copied = text; } } }));
  await button(card, '复制连接配置').click();
  assert.deepEqual(await page.evaluate(() => JSON.parse(window.copied)), { supervisor: instance, token: key });
  assert.equal(await page.evaluate(secret => JSON.stringify([localStorage, sessionStorage]).includes(secret), key), false);
  await button(card, '关闭密钥').click();
  assert.equal(await card.getByLabel('Worker 接入密钥').count(), 0);
  await card.getByRole('switch').click();
  await card.getByRole('switch', { checked: true }).waitFor();
  assert.deepEqual(actions.at(-1), { action: 'settings', enabled: true });
  const policy = card.getByRole('combobox', { name: '新设备默认策略' });
  const confirmations = [];
  let allowGlobal = false;
  page.on('dialog', async dialog => {
    confirmations.push(dialog.message());
    if (allowGlobal) await dialog.accept();
    else await dialog.dismiss();
  });
  await policy.selectOption('global');
  assert.equal(confirmations.length, 1);
  assert.equal(await policy.inputValue(), 'session');
  assert.deepEqual(actions.at(-1), { action: 'settings', enabled: true });
  allowGlobal = true;
  await Promise.all([page.waitForResponse('**/admin/remote-workers'), policy.selectOption('global')]);
  allowGlobal = false;
  assert.deepEqual(actions.at(-1), { action: 'settings', default_mode: 'global' });
  await card.locator('summary').filter({ hasText: 'Image Server' }).click();
  const resize = card.getByRole('checkbox', { name: 'resize' });
  assert.equal(await resize.isChecked(), false);
  await card.locator('summary').filter({ hasText: 'resize' }).click();
  await card.getByText('调整尺寸').waitFor();
  await resize.check();
  await Promise.all([page.waitForResponse('**/admin/remote-workers'), button(card, '保存设备').click()]);
  assert.deepEqual(actions.at(-1), { action: 'update', worker_id: 'w', revision: 'rev-1', mode: 'session', max_concurrency: 2, disabled_tools: [] });
  const saved = actions.length;
  await card.getByRole('combobox', { name: '使用策略', exact: true }).selectOption('global');
  await button(card, '保存设备').click();
  assert.equal(confirmations.length, 3);
  assert.equal(actions.length, saved);
  delete state.enabled;
  await button(card, '刷新设备').click();
  await card.getByText(/请更新服务器以管理远程设备/).waitFor();
  assert.equal(await card.getByRole('switch').count(), 0);
  assert.equal(await resize.isDisabled(), true);
  assert.equal(await button(card, '撤销凭据').count(), 0);
});

test('Local remote access uses the shared settings controls and preserves a custom relay', async t => {
  let state = { enabled: false, relay: '', state: 'off', clients: 0, address: '' };
  const page = await localSettings(t, (name, route) => {
    if (name !== 'admin/instance-access') return;
    if (route.request().method() === 'PUT') {
      const { enabled, relay } = route.request().postDataJSON();
      state = { enabled, relay, state: enabled ? 'online' : 'off', clients: 0, address: enabled ? instance : '' };
    }
    return route.fulfill({ json: state });
  });
  const section = page.getByRole('region', { name: '远程访问', exact: true });
  await section.getByText('已关闭').waitFor();
  assert.equal(await page.getByText(/与手机配对|远程访问此电脑/).count(), 0);
  assert.equal(await section.evaluate(el => getComputedStyle(el).borderRadius), '0px');
  const relay = section.getByLabel('远程访问中继地址');
  assert.equal(await relay.isVisible(), false);
  await section.locator('summary').click();
  assert.equal(await relay.inputValue(), 'wss://relay.clonoth.workers.dev');
  await relay.fill('wss://custom.example');
  await button(section, '启用远程访问').click();
  await section.getByText(/已连接中继/).waitFor();
  assert.equal(await section.getByLabel('实例连接地址').inputValue(), instance);
  await button(section, '停用远程访问').click();
  await section.locator('summary').click();
  assert.equal(await relay.inputValue(), 'wss://custom.example');
  await button(section, '恢复默认').click();
  assert.equal(await relay.inputValue(), 'wss://relay.clonoth.workers.dev');
});
