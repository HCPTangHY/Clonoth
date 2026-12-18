// From adapters/web/frontend: npm run build:standalone && node --test test/standalone.cjs
// Requires playwright-core and Chromium (set CHROMIUM_PATH to override the executable).
const assert = require('node:assert/strict');
const { readFile } = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const test = require('node:test');
const { chromium } = require('playwright-core');

async function listen(t, handler) {
  const server = http.createServer(handler);
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return `http://127.0.0.1:${server.address().port}`;
}

const panel = `<!doctype html><meta charset="utf-8"><output>loading</output><script>
  const api = window.__CLONOTH_PANEL__;
  const out = document.querySelector('output');
  async function check() {
    if (api.token || window.__CLONOTH_BOOT__) throw Error('credential in panel');
    try { parent.localStorage.getItem('anything'); throw Error('parent accessible'); }
    catch (e) { if (e.name !== 'SecurityError') throw e; }
    const denied = await api.request('/plugins/other/secret').then(() => false, () => true);
    if (!denied) throw Error('cross-plugin request permitted');
    const { name } = await api.request('/plugins/demo/read', { headers: { Authorization: 'Bearer fake' } });
    out.textContent = name;
  }
  check().catch(e => { out.textContent = e.message; });
</script>`;

const manifest = {
  name: 'demo', web: {
    panels: [{ id: 'demo', title: '测试面板', slot: 'settings', entry: '/v1/plugins/demo/web/index.html' }],
    slots: [{ slot_id: 'demo.header', slot: 'header_actions', script: 'window.slotExecuted = true; export default () => {};' }],
    annotators: [{ id: 'demo', script: 'window.annotatorExecuted = true; export default () => [];' }],
    styles: ':root { --demo-unsafe-css: applied; }',
  },
};

async function supervisor(t, site, name) {
  const token = `test-only-${name}-token`;
  const requests = [];
  const routes = {
    '/v1/health': { status: 'ok' },
    '/v1/admin/auth/status': { mode: 'token', setup_completed: true, jwt_available: false },
    '/v1/admin/auth/check': { ok: true },
    '/v1/admin/config/nodes': [],
    '/v1/config': { openai: { model: name } },
    '/v1/config/providers': { providers: { test: { api_key_present: true } } },
    '/v1/sessions': [],
    '/v1/plugins': { plugins: [manifest] },
    '/v1/plugins/demo/web/index.html': panel,
    '/v1/plugins/demo/read': { name },
  };
  const origin = await listen(t, (req, res) => {
    const route = new URL(req.url, site).pathname;
    const auth = req.headers.authorization;
    requests.push({ route, auth, url: req.url, method: req.method });
    res.setHeader('Access-Control-Allow-Origin', site);
    res.setHeader('Access-Control-Allow-Headers', 'Authorization, Content-Type');
    res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
    if (req.method === 'OPTIONS') return res.writeHead(204).end();
    if (!['/v1/health', '/v1/admin/auth/status'].includes(route) && auth !== `Bearer ${token}`) {
      return res.writeHead(401).end();
    }
    const response = routes[route] ?? {};
    if (response === panel) return res.writeHead(200, { 'Content-Type': 'text/html' }).end(panel);
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(response));
  });
  return { name, origin, token, requests, ws: origin.replace(/^http/, 'ws') + '/v1/ws' };
}

async function serveClient(t, staticRequests = []) {
  const root = path.resolve(__dirname, '../dist-standalone');
  const mime = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.png': 'image/png', '.jpg': 'image/jpeg' };
  return listen(t, async (req, res) => {
    const pathname = new URL(req.url, 'http://localhost').pathname;
    staticRequests.push({ pathname, auth: req.headers.authorization });
    const file = path.resolve(root, '.' + (pathname === '/' ? '/index.html' : pathname));
    if (!file.startsWith(root + path.sep)) return res.writeHead(403).end();
    try {
      const body = await readFile(file);
      res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' }).end(body);
    } catch { res.writeHead(404).end(); }
  });
}

test('standalone Web keeps each server, panel and event stream separate', { timeout: 45000 }, async t => {
  const staticRequests = [];
  const site = await serveClient(t, staticRequests);
  const a = await supervisor(t, site, 'alpha');
  const b = await supervisor(t, site, 'beta');
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(6000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const sockets = [];
  await page.routeWebSocket(/.*/, socket => {
    const log = { url: socket.url(), frames: [] };
    sockets.push(log);
    socket.onMessage(data => log.frames.push(JSON.parse(String(data))));
  });
  const button = name => page.getByRole('button', { name, exact: true });
  async function selectServer(server) {
    await page.locator('input[type=url]').fill(server.origin);
    await button('连接').click();
    await page.getByText(server.origin, { exact: true }).waitFor();
    assert.equal(server.requests.find(r => r.route === '/v1/health').auth, undefined);
  }
  async function login(server) {
    await page.getByPlaceholder('管理员令牌').fill(server.token);
    await button('登录').click();
    await button('设置').click();
  }
  async function checkPanel(server) {
    await button('测试面板').click();
    const frame = page.frameLocator('iframe[title="测试面板"]');
    await frame.getByText(server.name, { exact: true }).waitFor();
    await page.evaluate(() => {
      window.dispatchEvent(new Event('focus'));
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await button('通用').click();
    assert.deepEqual(await page.evaluate(() => [!!window.slotExecuted, !!window.annotatorExecuted,
      getComputedStyle(document.documentElement).getPropertyValue('--demo-unsafe-css')]), [false, false, '']);
    assert.ok(server.requests.some(r => r.route === '/v1/plugins/demo/read' && r.auth === `Bearer ${server.token}`));
  }

  await page.goto(site);
  await selectServer(a);
  await login(a);
  await checkPanel(a);
  await checkPanel(a);
  await button('管理服务器').click();
  const manager = page.getByRole('dialog', { name: '管理服务器', exact: true });
  await manager.getByRole('button', { name: '添加服务器', exact: true }).click();
  await selectServer(b);
  assert.ok(b.requests.every(r => !r.auth), 'new origin received a credential before login');
  await login(b);
  await checkPanel(b);
  await button('返回聊天').click();
  await page.getByRole('button', { name: /^服务器连接，.*，已连接$/ }).click();
  const menu = page.getByRole('group', { name: '服务器连接', exact: true });
  await menu.getByRole('button', { name: `当前服务器 ${b.origin}`, exact: true }).waitFor();
  assert.equal(await menu.getByRole('button', { name: /本站|新建窗口|新窗口打开|启动本地服务|切换至 · / }).count(), 0);
  await menu.getByRole('button', { name: `切换至 ${a.origin}`, exact: true }).click();
  // A remembered server should sign in with its own credential on return.
  await button('设置').click();
  await checkPanel(a);
  // Reopening during an outage must not discard a valid saved session.
  await page.route(a.origin + '/v1/admin/auth/status', route => route.abort());
  await page.reload();
  await button('重试').waitFor();
  assert.equal(await page.evaluate(key => localStorage.getItem(key), 'clonoth_admin_token:' + a.origin), a.token);
  await page.unroute(a.origin + '/v1/admin/auth/status');
  await button('重试').click();
  await button('设置').click();
  await checkPanel(a);
  assert.deepEqual(sockets.map(s => s.url), [a.ws, b.ws, a.ws, a.ws]);
  for (const { url, frames } of sockets) {
    const server = url === a.ws ? a : b;
    assert.deepEqual(frames[0], { type: 'auth', token: server.token });
    assert.equal(frames[1].last_seq, 0);
  }
  for (const server of [a, b]) {
    assert.ok(server.requests.some(r => r.method === 'OPTIONS' && r.route === '/v1/admin/auth/check'));
    for (const req of server.requests) {
      if (req.auth) assert.equal(req.auth, `Bearer ${server.token}`);
      assert.ok(!req.url.includes(a.token) && !req.url.includes(b.token));
      assert.notEqual(req.route, '/v1/admin/auth/panel-session');
      assert.notEqual(req.route, '/v1/plugins/other/secret');
    }
  }
  assert.deepEqual(staticRequests.filter(r => r.pathname.startsWith('/v1/') || r.auth), []);
  assert.deepEqual(errors, []);
});

test('desktop focus retries health and only replaces a stale socket', { timeout: 15000 }, async t => {
  const site = await serveClient(t);
  const server = await supervisor(t, site, 'desktop');
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(6000);
  let sockets = 0;
  let onReplacement;
  await page.routeWebSocket(/.*/, () => {
    sockets++;
    onReplacement?.();
  });
  await page.addInitScript(({ origin, token }) => {
    window.__CLONOTH_DESKTOP_SERVER__ = origin;
    window.__CLONOTH_WINDOW_ID__ = 'remote-test';
    window.clonothDesktop = { list: async () => ({ servers: [] }) };
    localStorage.setItem('clonoth_admin_token:' + origin, token);
  }, { origin: server.origin, token: server.token });
  await page.goto(site);
  const status = page.getByRole('button', { name: /^服务器连接，/ });
  await page.getByRole('button', { name: /服务器连接，.*已连接/ }).waitFor();
  const probe = async (ok, label) => {
    await page.evaluate(async ok => {
      const fetch = window.fetch;
      window.fetch = (url, init) => String(url).endsWith('/v1/health')
        ? Promise.resolve(new Response('{}', { status: ok ? 200 : 503 })) : fetch(url, init);
      window.dispatchEvent(new Event('focus'));
      window.fetch = fetch;
      await new Promise(requestAnimationFrame);
    }, ok);
    assert.equal((await status.getAttribute('aria-label')).split('，').at(-1), label);
  };
  for (const ok of [false, false, true, false, false]) await probe(ok, '已连接');
  await probe(false, '已断开');
  await probe(true, '已连接');
  assert.equal(sockets, 1);
  const replaced = new Promise(resolve => { onReplacement = resolve; });
  await page.evaluate(() => {
    const now = Date.now() + 66000;
    Date.now = () => now;
    window.dispatchEvent(new Event('focus'));
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await replaced;
  assert.equal(sockets, 2);
});
