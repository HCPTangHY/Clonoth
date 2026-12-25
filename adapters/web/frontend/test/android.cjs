// npm run build:standalone && node --test test/android.cjs
const assert = require('node:assert/strict');
const path = require('node:path');
const test = require('node:test');
const { chromium } = require('playwright-core');
const { transfer, openBrowser } = require('./sessionActions.cjs');

test('Android remote login, download ticket, resume and logout', { timeout: 45000 }, async t => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  page.setDefaultTimeout(7000);
  const origin = 'http://tauri.localhost';
  const server = 'https://phone.example';
  const credentials = new Map();
  const calls = [], sockets = [], errors = [];
  let currentSocket, historyRequests = 0;
  const archive = Buffer.concat([Buffer.from([80, 75, 3, 4]), Buffer.alloc(49152, 255)]);
  const ticket = 'a'.repeat(43);
  page.on('pageerror', e => errors.push(e.message));
  await page.exposeFunction('nativeCall', request => {
    calls.push(request);
    if (request.action === 'workerStatus') {
      assert.equal(request.origin, '');
      return '未连接';
    }
    if (request.action === 'workerSettings') {
      assert.deepEqual(request, { action: 'workerSettings', origin: '' });
      return 'ok';
    }
    assert.equal(request.origin, server);
    if (request.action === 'write') credentials.set(request.origin, request.token);
    if (request.action === 'read') return credentials.get(request.origin) || '';
    if (request.action === 'permission') return 'granted';
    return 'ok';
  });
  await page.addInitScript(() => {
    window.__CLONOTH_ANDROID__ = true;
    window.ClonothAndroid = { async postMessage(text) {
      const request = JSON.parse(text);
      const value = await window.nativeCall(request);
      this.onmessage({ data: JSON.stringify({ id: request.id, value }) });
    } };
  });
  const now = new Date().toISOString();
  const fixtures = {
    health: { status: 'ok' }, 'admin/auth/status': { mode: 'token' }, 'admin/auth/check': { ok: true },
    'config/providers': { providers: { demo: { api_key_present: true } } }, config: { openai: { model: 'demo' } },
    plugins: { plugins: [transfer] }, sessions: [{ session_id: 's', conversation_key: 'web:s', channel: 'web', updated_at: now, created_at: now }],
    'sessions/s/history': { messages: [{ role: 'user', content: 'Android test', created_at: now, id: 'm',
      attachments: [{ path: 'data/attachments/s/sample.bin', name: 'sample.bin', type: 'file' },
        { path: 'data/attachments/s/preview.png', name: 'preview.png', type: 'image' }] }], total: 1, has_more: false },
    'remote/devices': { workers: [], enabled: false, has_key: false, default_mode: 'session' },
    'sessions/s/download-ticket': { ticket },
  };
  await page.routeWebSocket(/.*/, socket => {
    assert.equal(socket.url(), 'wss://phone.example/v1/ws');
    currentSocket = socket;
    const frames = [];
    sockets.push(frames);
    socket.onMessage(data => frames.push(JSON.parse(String(data))));
  });
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin === origin) return route.fulfill({ path: path.join(__dirname, '../dist-standalone', url.pathname === '/' ? 'index.html' : url.pathname) });
    assert.equal(url.origin, server);
    const name = url.pathname.slice(4);
    if (name === 'sessions/s/history') historyRequests++;
    const auth = route.request().headers().authorization;
    if (name === 'health' && !credentials.size) assert.equal(auth, undefined);
    if (name === 'sessions/s/export') {
      assert.equal(auth, 'Bearer test-mobile');
      return route.fulfill({ headers: { 'Access-Control-Allow-Origin': origin }, contentType: 'application/zip', body: archive });
    }
    if (name === 'sessions/s/file') return route.fulfill({ headers: { 'Access-Control-Allow-Origin': origin },
      contentType: 'image/png', path: path.join(__dirname, '../dist-standalone/favicon-192.png') });
    if (name === 'admin/remote-workers') {
      assert.equal(auth, 'Bearer test-mobile');
      const action = route.request().postDataJSON();
      if (action.action === 'settings') fixtures['remote/devices'].enabled = action.enabled;
      else assert.equal(action.action, 'rotate');
      return route.fulfill({ headers: { 'Access-Control-Allow-Origin': origin },
        json: { ok: true, token: action.action === 'rotate' ? 'test-only-join' : undefined } });
    }
    if (name.endsWith('/download-ticket')) assert.equal(auth, 'Bearer test-mobile');
    return route.fulfill({ headers: { 'Access-Control-Allow-Origin': origin }, json: fixtures[name] || [] });
  });
  await page.goto(origin);
  assert.equal(await page.evaluate(() => window.isSecureContext && !!crypto.subtle && typeof crypto.randomUUID === 'function'), true);
  const input = page.locator('input[type=url]');
  const button = name => page.getByRole('button', { name, exact: true });
  await button('本机 Worker 设置').click();
  await page.waitForFunction(() => document.activeElement?.textContent === '本机 Worker 设置');
  await input.fill('http://127.0.0.1:9999');
  await button('连接').click();
  await page.getByRole('alert').filter({ hasText: /仅支持 HTTPS/ }).waitFor();
  await input.fill(server);
  await button('连接').click();
  const manager = page.getByRole('dialog', { name: '管理服务器', exact: true });
  await button('管理服务器').click();
  await manager.getByRole('button', { name: '关闭管理服务器', exact: true }).click();
  await manager.waitFor({ state: 'hidden' });
  await page.getByPlaceholder('管理员令牌').fill('test-mobile');
  await button('登录').click();
  await page.getByText('Android test', { exact: true }).waitFor();
  assert.equal(credentials.get(server), 'test-mobile');
  assert.equal(await page.evaluate(() => JSON.stringify(localStorage).includes('test-mobile')), false);
  assert.equal(await button('手机工具').count(), 0);
  await page.getByAltText('preview.png').click();
  const preview = page.getByRole('dialog', { name: '图片预览' });
  await button('放大').click();
  assert.ok(await preview.evaluate(el => [el, ...el.querySelectorAll('footer, button')]
    .every(item => getComputedStyle(item).borderRadius === '0px')));
  await button('复制图片').click();
  await preview.getByText('已复制图片').waitFor();
  const chunks = calls.filter(c => c.action === 'instanceChunk' && c.mode === 'copy');
  const png = Buffer.concat(chunks.map(c => Buffer.from(c.data, 'base64')));
  assert.equal(png.length, Number(chunks[0].total));
  assert.equal(png.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
  assert.equal(await page.evaluate(() => window.dispatchEvent(new Event('clonoth:back', { cancelable: true }))), false);
  await preview.waitFor({ state: 'hidden' });
  await page.getByText('sample.bin', { exact: true }).first().click();
  await page.getByText('已保存').waitFor();
  const download = calls.find(c => c.action === 'download');
  assert.equal(download.ticket, ticket);
  assert.equal(download.token, undefined);
  await openBrowser(page);
  await button('导入会话').click();
  const file = page.getByRole('dialog', { name: '导入会话' }).locator('input[type=file]');
  assert.equal(await file.getAttribute('accept'), '*/*');
  await file.setInputFiles({ name: 'not-session.zip', mimeType: 'application/zip', buffer: archive });
  await page.getByText('请选择 .clonoth 文件。').waitFor();
  assert.ok(await button('确认导入').isDisabled());
  await page.evaluate(() => window.dispatchEvent(new Event('clonoth:back', { cancelable: true })));
  await page.getByRole('dialog', { name: '会话浏览' }).getByRole('button', { name: '更多操作' }).click();
  await button('导出会话').click();
  await button('确认导出').click();
  await page.getByRole('dialog', { name: '导出会话' }).waitFor({ state: 'hidden' });
  const parts = calls.filter(c => c.action === 'instanceChunk' && c.mode === 'session');
  assert.deepEqual(parts.map(c => c.offset), ['0', '49152']);
  assert.ok(parts.every(c => c.name === 'session-s.clonoth' && !c.token));
  assert.deepEqual(Buffer.concat(parts.map(c => Buffer.from(c.data, 'base64'))), archive);
  await page.reload();
  await page.getByText('Android test', { exact: true }).waitFor();
  assert.equal(sockets.length, 2);
  const beforeResume = historyRequests;
  await page.evaluate(() => {
    for (let i = 0; i < 3; ++i) {
      Object.defineProperty(document, 'hidden', { value: true, configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      delete document.hidden;
      document.dispatchEvent(new Event('visibilitychange'));
      window.dispatchEvent(new Event('focus'));
      window.dispatchEvent(new Event('online'));
    }
  });
  await page.waitForFunction(() => !!document.querySelector('[data-message-id]'));
  async function openSettings() {
    await page.getByTitle('收起侧栏').click();
    await button('设置').click();
    await page.getByRole('heading', { name: '通用', exact: true }).waitFor();
  }
  await openSettings();
  assert.equal(calls.filter(c => c.action === 'workerSettings').length, 1);
  const phone = page.getByRole('region', { name: '本机 Worker' });
  const devices = page.getByRole('region', { name: '远程设备' });
  await phone.getByText('未连接', { exact: true }).waitFor();
  await devices.getByRole('switch').waitFor();
  assert.equal(await button('本机 Worker 设置').count(), 0);
  const address = page.getByText(server, { exact: true });
  for (const width of [320, 360, 390]) {
    await page.setViewportSize({ width, height: 844 });
    const box = await address.boundingBox();
    const manage = await button('管理服务器').boundingBox();
    assert.ok(box.width > width * 0.7 && box.height < 25 && box.y + box.height <= manage.y, `address layout at ${width}`);
    assert.ok(await devices.evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.ok(await phone.evaluate(el => el.scrollWidth <= el.clientWidth));
    if (process.env.WORKER_UI_SHOTS) await page.screenshot({ animations: 'disabled', path: `${process.env.WORKER_UI_SHOTS}/settings-${width}.png` });
  }
  await phone.getByRole('button', { name: '配置 Worker' }).click();
  await devices.getByRole('switch').click();
  await devices.getByRole('switch', { checked: true }).waitFor();
  await button('生成接入密钥').click();
  await devices.getByLabel('Worker 接入密钥').waitFor();
  assert.equal(await devices.getByLabel('Worker 连接地址').inputValue(), server);
  assert.equal(await devices.getByLabel('Worker 接入密钥').inputValue(), 'test-only-join');
  await button('关闭密钥').click();
  assert.equal(calls.filter(c => c.action === 'workerSettings').length, 2);
  await page.getByRole('switch', { name: '系统通知' }).click();
  await page.getByRole('switch', { name: '系统通知', checked: true }).waitFor();
  assert.equal(sockets.length, 2, 'brief switches preserve the existing socket');
  assert.equal(historyRequests, beforeResume, 'healthy resumes do not reload history');
  const recovered = page.waitForResponse(r => new URL(r.url()).pathname === '/v1/sessions/s/history');
  await page.evaluate(() => {
    const now = Date.now() + 66000;
    Date.now = () => now;
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('online'));
    window.dispatchEvent(new Event('focus'));
  });
  await recovered;
  assert.equal(sockets.length, 3, 'a stale connection is replaced once');
  assert.equal(historyRequests, beforeResume + 1);
  await page.evaluate(() => Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true }));
  currentSocket.send(JSON.stringify({ type: 'session_notification', event_id: 'note', session_id: 's', ts: now,
    payload: { cause: 'approval', pending_approvals: 1 } }));
  await page.waitForTimeout(1000);
  assert.deepEqual(calls.filter(c => c.action === 'notify'), [{ action: 'notify', origin: server }]);
  await page.evaluate(() => { delete document.visibilityState; });
  for (const frames of sockets) assert.deepEqual(frames[0], { type: 'auth', token: 'test-mobile' });
  assert.equal(await page.evaluate(() => window.dispatchEvent(new Event('clonoth:back', { cancelable: true }))), false);
  await page.getByText('Android test', { exact: true }).waitFor();
  await openSettings();
  await button('退出登录').click();
  await page.getByPlaceholder('管理员令牌').waitFor();
  assert.equal(credentials.get(server), '');
  assert.deepEqual(errors, []);
});

test('Android drawing preview isolates the worker, waits for acceptance and stops a busy script', { timeout: 18000 }, async t => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  const requests = [], messages = [];
  await page.exposeFunction('output', text => messages.push(JSON.parse(text)));
  await page.route('**/*', route => {
    if (route.request().url() === 'https://canvas.invalid/') return route.fulfill({
      path: path.join(__dirname, '../../../mobile/android/device-draw.html'), contentType: 'text/html; charset=utf-8',
    });
    requests.push(route.request().url());
    return route.abort();
  });
  await page.goto('https://canvas.invalid/');
  await page.evaluate(() => {
    window.DevicePreview = { postMessage: window.output };
    draw({ width: 40, height: 40, save: true, code: `
      const network = await fetch('https://blocked.invalid/').then(() => true, () => false);
      ctx.fillStyle = 'red'; ctx.fillRect(0,0,value,40);
      return [typeof DevicePreview, typeof ClonothAndroid, typeof document, network, value];` });
  });
  await page.getByText(/undefined.*false,50/).waitFor();
  assert.deepEqual(messages, []);
  await page.locator('input').focus();
  await page.keyboard.press('ArrowLeft');
  await page.getByText(/undefined.*false,49/).waitFor();
  await page.getByRole('button').click();
  await page.evaluate(() => draw({ width: 2, height: 2, save: false, code: 'while (true) {}' }));
  await page.getByText(/已停止/).waitFor();
  assert.equal(await page.getByRole('button').isDisabled(), true);
  assert.deepEqual(requests, []);
  assert.equal(messages.length, 1);
  assert.deepEqual(JSON.parse(messages[0].text), ['undefined', 'undefined', 'undefined', false, 49]);
  assert.equal(Buffer.from(messages[0].png, 'base64').subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
});
