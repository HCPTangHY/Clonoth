// npm run build && npm run build:standalone && node --test test/timeline.cjs.
// Only the native download test uses a real HTTP server, bound to loopback.
const http = require('node:http');
const assert = require('node:assert/strict');
const { readFile } = require('node:fs/promises');
const path = require('node:path');
const test = require('node:test');
const { chromium } = require('playwright-core');

const root = path.resolve(__dirname, '../dist');
const now = new Date().toISOString();
const sessions = ['a', 'b', 'c'].map((id, i) => ({
  session_id: id, conversation_key: `web:${id}`, channel: 'web', created_at: now,
  updated_at: new Date(Date.now() - i * 2000).toISOString(),
}));
const user = id => ({ role: 'user', content: `message #${id}`, created_at: now, id: `user${id}` });
const sample = { index: 0, name: 'sample_tool', id: 'xyz' };

async function open(t, rows, intercept, { site = 'http://127.0.0.1:59600', server = '', desktop = false, windowId = '' } = {}) {
  const assets = server ? path.resolve(__dirname, '../dist-standalone') : root;
  const base = server ? '/' : '/web/';
  // Use a fresh, dedicated Chromium instance for visibility testing. Playwright's
  // default focus emulation otherwise forces every page to remain visible.
  const endpoint = desktop && process.env.BACKGROUND_CDP;
  const browser = endpoint ? await chromium.connectOverCDP(endpoint, { noDefaults: true })
    : await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const context = endpoint ? browser.contexts()[0]
    : await browser.newContext({ viewport: { width: 1500, height: 850 }, acceptDownloads: true });
  const page = await context.newPage();
  if (endpoint) t.after(() => page.close().catch(() => {}));
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.addInitScript(({ server, desktop, windowId }) => {
    if (window !== top) return;
    if (desktop) window.__CLONOTH_DESKTOP_SERVER__ = server;
    else if (server) sessionStorage.setItem('clonoth_current_server', server);
    if (windowId) {
      window.__CLONOTH_WINDOW_ID__ = windowId;
      window.calls = [];
      window.clonothDesktop = {
        Notice: class {
          constructor(title, { data }) {
            this.event = data.clonothEvent;
            window.calls.push(['notice', title, data]);
          }
          close() { window.calls.push(['clear', this.event]); this.onclose?.(); }
        },
        setContext: (...args) => window.calls.push(['context', ...args]),
        picker: async (...args) => window.calls.push(['picker', ...args]),
        open: async (...args) => window.calls.push(['open', ...args]),
        list: async () => ({ servers: [
          { origin: '', name: '本地服务', running: true, windows: [{ id: windowId, title: '本地窗口' }] },
          { origin: 'https://example.org', name: '远程服务', running: true, windows: [{ id: 'other', title: '远程项目' }] },
        ] }),
      };
    }
    if (!windowId || !sessionStorage.getItem('seeded')) {
      localStorage.setItem('clonoth_admin_token' + (server ? ':' + server : ''), 'test-only');
      if (windowId) sessionStorage.setItem('seeded', '1');
    }
    window.timeFormats = 0;
    Intl.DateTimeFormat = new Proxy(Intl.DateTimeFormat, {
      construct(target, args) { window.timeFormats++; return Reflect.construct(target, args); },
    });
  }, { server, desktop, windowId });
  const fixtures = {
    'admin/auth/status': { mode: 'token' }, 'admin/auth/check': { ok: true }, health: { status: 'ok' },
    config: { openai: { model: 'demo' } }, 'config/providers': { providers: { demo: { api_key_present: true } } },
    plugins: { plugins: [] }, sessions,
  };
  let socket;
  await page.routeWebSocket(/.*/, ws => { socket = ws; ws.onMessage(() => {}); });
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin === site && url.pathname.startsWith(base)) {
      // Chromium uses the document's actual network address for local network access checks.
      if (server && !desktop && url.pathname === '/') return route.continue();
      const file = path.resolve(assets, url.pathname.slice(base.length) || 'index.html');
      if (!file.startsWith(assets + path.sep)) return route.abort();
      return route.fulfill({ path: file });
    }
    if (intercept && await intercept(route, url)) return;
    if (url.pathname.endsWith('/history')) {
      const end = rows.length - Number(url.searchParams.get('offset'));
      const start = Math.max(0, end - Number(url.searchParams.get('limit')));
      return route.fulfill({ json: { messages: rows.slice(start, end), total: rows.length, has_more: start > 0 } });
    }
    return route.fulfill({ json: fixtures[url.pathname.slice(4)] ?? [] });
  });
  let seq = 100;
  const send = (type, payload, session = 'a', round = 'r1') => socket.send(JSON.stringify({
    event_id: 'e' + (++seq), seq, ts: now, session_id: session, component: 'shell', type,
    payload: { conversation_key: `web:${session}`, task_id: `task-${session}`, node_id: 'demo',
      llm_request_id: `${session}-${round}`, source_inbound_seq: 2, ...payload },
  }));
  page.setDefaultTimeout(8000);
  await page.goto(site + base);
  await page.locator('[data-message-id]').first().waitFor();
  assert.ok(socket);
  return { page, send, browser };
}

test('desktop alerts on blur and minimize with browser notifications off', async t => {
  const { page, send } = await open(t, [user(1)], null, { desktop: true, windowId: 'flash' });
  await page.waitForFunction(() => window.calls.some(([key,,, sid]) => key === 'context' && sid === 'a'));
  await page.evaluate(() => {
    localStorage.setItem('clonoth_desktop_notifications', 'off');
    window.focused = true;
    window.minimized = false;
    document.hasFocus = () => window.focused;
    Object.defineProperty(document, 'hidden', { get: () => window.minimized });
    window.alerts = () => window.calls.filter(([name]) => name === 'notice');
  });
  const approval = count => send('session_notification', {
    cause: count ? 'approval' : 'decided', pending_approvals: count,
  }, 'b');
  approval(1);
  await page.waitForTimeout(750);
  assert.equal(await page.evaluate(() => window.alerts().length), 0);
  await page.evaluate(() => { window.focused = false; });
  approval(2);
  await page.waitForFunction(() => window.alerts().length === 1);
  assert.deepEqual(await page.evaluate(() => window.alerts()[0]),
    ['notice', 'Clonoth', {clonothEvent:'e102', session:'b', kind:'approval'}]);
  approval(0);
  await page.waitForFunction(() => window.calls.some(([k, id]) => k === 'clear' && id === 'e102'));
  await page.evaluate(() => { window.minimized = true; window.focused = true; });
  send('session_notification', {cause:'finish', notification_seq:201}, 'b');
  await page.waitForFunction(() => window.alerts().length === 2);
  assert.equal(await page.evaluate(() => window.alerts()[1][2].kind), 'finish');
  send('session_notification', {cause:'ask', notification_seq:202}, 'b');
  await page.waitForTimeout(100);
  await page.evaluate(() => { window.minimized = false; });
  await page.waitForTimeout(700);
  assert.equal(await page.evaluate(() => window.alerts().length), 2);
});

test('desktop connection menu stays above chat outside the sidebar', async t => {
  const { page } = await open(t, [user(1)], null, { desktop: true, windowId: 'one' });
  await page.getByRole('button', { name: /^服务器连接，/ }).click();
  const menu = page.getByRole('group', { name: '服务器连接' });
  const button = menu.getByRole('region', { name: '远程服务' }).getByRole('button', { name: '当前窗口打开' });
  await button.waitFor();
  const covered = await menu.evaluate(el => {
    const { right, top, bottom } = el.getBoundingClientRect();
    const x = right - 8;
    if (x <= el.closest('aside').getBoundingClientRect().right) return 'menu does not extend beyond sidebar';
    for (let y = top + 4; y < bottom; y += 8) {
      if (!el.contains(document.elementFromPoint(x, y))) return `menu obscured at ${x}, ${y}`;
    }
    return null;
  });
  assert.equal(covered, null);
  const rect = await button.boundingBox();
  await button.click({ position: { x: rect.width - 8, y: rect.height / 2 } });
  assert.deepEqual(await page.evaluate(() => window.calls.find(([key]) => key === 'open')),
    ['open', 'https://example.org', 'replace']);
});

test('desktop multi-window selection, inactive drafts and same-server sign-in changes', async t => {
  const { page } = await open(t, [user(1)], null, { desktop: true, windowId: 'one' });
  const menu = page.getByRole('button', { name: /^服务器连接，/ });
  const list = page.getByRole('region', { name: '远程服务' });
  for (const [label, args] of [
    ['新窗口打开', ['new']], ['当前窗口打开', ['replace']], ['切换至 · 远程项目', ['focus', 'other']],
  ]) {
    await menu.click();
    await list.getByRole('button', { name: label }).click();
    assert.deepEqual(await page.evaluate(() => window.calls.filter(([name]) => name === 'open').at(-1)),
      ['open', 'https://example.org', ...args]);
  }
  const draft = page.locator('[data-composer-textarea]');
  await draft.fill('retained in first session');
  await page.getByRole('navigation', { name: '对话' }).getByText('b', { exact: true }).click();
  await page.waitForFunction(() => localStorage.getItem('clonoth_last_active_conversation_id:window:one') === 'b');
  assert.equal(await draft.inputValue(), '');
  assert.equal(await page.evaluate(() => window.calls.filter(([name]) => name === 'context').at(-1)[2]), true);
  assert.doesNotMatch(await page.evaluate(() => JSON.stringify(window.calls)), /retained in first session/);
  const peer = await page.context().newPage();
  await peer.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<body></body>' }));
  await peer.goto(new URL('/peer', page.url()).href);
  await peer.evaluate(() => {
    localStorage.setItem('clonoth_last_active_conversation_id:window:two', 'a');
    localStorage.removeItem('clonoth_admin_token');
  });
  await page.getByPlaceholder('管理员令牌').waitFor();
  await page.getByRole('button', { name: '管理服务器' }).click();
  assert.deepEqual(await page.evaluate(() => window.calls.filter(([name]) => name === 'picker')), [['picker', '']]);
  await peer.evaluate(() => localStorage.setItem('clonoth_admin_token', 'updated'));
  await menu.waitFor();
  assert.equal(await page.evaluate(() => localStorage.getItem('clonoth_admin_token')), 'updated');
  assert.equal(await page.evaluate(() => localStorage.getItem('clonoth_last_active_conversation_id:window:one')), 'b');
  await peer.close();
});

test('pagination preserves the visible row and paused following survives another stream', async t => {
  let attempts = 0;
  const rows = Array.from({ length: 96 }, (_, i) => user(i));
  const { page, send } = await open(t, rows, async (route, url) => {
    if (url.pathname.endsWith('/history') && url.searchParams.get('offset') === '80' && !attempts++) {
      await route.fulfill({ status: 503 });
      return true;
    }
  });
  const scroller = page.locator('[data-row]').first().locator('xpath=ancestor::div[contains(@class,"overflow-y-auto")][1]');
  const first = page.locator('[data-row$=":user16"]');
  assert.equal(await page.locator('[data-row]').count(), 80);
  await scroller.evaluate(el => { el.scrollTop = 0; });
  const retry = page.getByRole('button', { name: /加载更早.*重试/ });
  await retry.waitFor();
  const before = (await first.boundingBox()).y;
  await retry.click();
  await page.locator('[data-row$=":user0"]').waitFor({ state: 'attached' });
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  assert.equal(await page.locator('[data-row]').count(), 96);
  assert.ok(Math.abs((await first.boundingBox()).y - before) <= 2, 'reader moved during prepend');
  send('stream_delta', { type: 'text', content: 'more output' });
  await page.getByText('more output').first().waitFor({ state: 'attached' });
  assert.ok(Math.abs((await first.boundingBox()).y - before) <= 2, 'stream moved the reader');
  await page.getByRole('button', { name: /回到最新/ }).click();
  assert.ok(await scroller.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight < 4));
});

test('scroll-to-top pagination keeps an offset inside the original page', async t => {
  const { page } = await open(t, Array.from({ length: 96 }, (_, i) => user(i)));
  const first = page.locator('[data-row$=":user16"]');
  const before = await first.evaluate(row => {
    const scroller = row.closest('.overflow-y-auto');
    scroller.scrollTop = 35;
    return row.getBoundingClientRect().top;
  });
  await page.locator('[data-row$=":user0"]').waitFor({ state: 'attached' });
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  assert.ok(Math.abs((await first.boundingBox()).y - before) <= 2, 'page load changed reading position');
});

test('a live message during pagination shifts the offset without erasing identical older text', async t => {
  const rows = Array.from({ length: 96 }, (_, i) => user(i));
  let release;
  const paused = new Promise(resolve => { release = resolve; });
  const { page, send } = await open(t, rows, async (_route, url) => {
    if (url.pathname.endsWith('/history') && url.searchParams.get('offset') === '80') await paused;
  });
  const first = page.locator('[data-row$=":user16"]');
  const before = await first.evaluate(row => {
    row.closest('.overflow-y-auto').scrollTop = 35;
    return row.getBoundingClientRect().top;
  });
  await page.getByRole('button', { name: '加载中…' }).waitFor();
  rows.push({ ...user(96), content: 'message #0' });
  send('inbound_message', { text: 'message #0' });
  await page.locator('[data-row]').last().getByText('message #0', { exact: true }).waitFor({ state: 'attached' });
  release();
  await page.locator('[data-row$=":user1"]').waitFor({ state: 'attached' });
  const ids = await page.locator('[data-row]').evaluateAll(elements => elements.map(el => el.dataset.row));
  assert.equal(ids.length, 97);
  assert.equal(new Set(ids).size, 97);
  assert.ok(ids[0].endsWith(':user0'));
  assert.ok(Math.abs((await first.boundingBox()).y - before) <= 2, 'live arrival moved the reader');
});

test('tool disclosure survives reply, group collapse and next round', async t => {
  const { page, send } = await open(t, [user(1)]);
  const tool = page.locator('button[aria-expanded]').filter({ hasText: 'sample_tool' });
  send('tool_call_delta', { ...sample, event: 'tool_call_start' });
  await tool.click();
  await page.getByText('执行信息', { exact: true }).waitFor();
  send('tool_call_delta', { ...sample, event: 'tool_call_args_delta', delta: '{"key":"payload"}' });
  send('tool_call_delta', { ...sample, event: 'tool_call_done' });
  send('tool_call_start', { tool_name: sample.name, tool_call_id: sample.id, arguments: { key: 'payload' } });
  send('tool_call_end', { tool_name: sample.name, tool_call_id: sample.id, status: 'success', result: { ok: true, data: { result: 'tool output' } } });
  send('intermediate_reply', { text: 'first reply' });
  await page.getByText('first reply', { exact: true }).first().waitFor();
  assert.equal(await tool.getAttribute('aria-expanded'), 'true');
  const group = page.locator('button[aria-expanded]').filter({ hasText: 'Working' }).first();
  await group.click();
  await tool.waitFor({ state: 'detached' });
  await group.click();
  send('stream_delta', { type: 'text', content: 'the next round' }, 'a', 'r2');
  await page.getByText('the next round').first().waitFor();
  assert.equal(await tool.getAttribute('aria-expanded'), 'true');
});

test('offscreen previews wait, failed live images can retry, downloads require a click', async t => {
  const files = [];
  const ticket = 'a'.repeat(43);
  const rows = Array.from({ length: 50 }, (_, i) => user(i));
  const attachment = name => ({ path: `data/attachments/s/${name}`, name, type: name.endsWith('jpg') ? 'image' : 'file' });
  rows[0].attachments = [attachment('old.jpg')];
  const { page, send } = await open(t, rows, async (route, url) => {
    if (url.pathname === '/v1/attachments/download') {
      assert.equal(route.request().postData(), `ticket=${ticket}`);
      await route.fulfill({ headers: { 'Content-Disposition': 'attachment; filename="one.bin"' }, body: Buffer.alloc(1024) });
      return true;
    }
    if (!url.pathname.endsWith('/file') && !url.pathname.endsWith('/download-ticket')) return;
    const file = path.basename(url.searchParams.get('path'));
    files.push([file, url.searchParams.get('source'), route.request().headers().authorization]);
    if (file === 'reply.jpg' && files.length === 1) await route.fulfill({ status: 404 });
    else if (file.endsWith('jpg')) await route.fulfill({ path: path.join(root, 'logo-sm.jpg') });
    else await route.fulfill({ json: { ticket } });
    return true;
  });
  send('intermediate_reply', { text: 'files', attachments: ['reply.jpg', 'one.bin', 'two.bin', 'three.bin'].map(attachment) });
  const retry = page.locator('figure').filter({ hasText: 'reply.jpg' }).getByRole('button');
  await retry.waitFor();
  assert.deepEqual(files, [['reply.jpg', 'attachment', 'Bearer test-only']]);
  await retry.click();
  await page.waitForFunction(() => document.querySelector('img[alt="reply.jpg"]')?.naturalWidth > 0);
  assert.equal(files.length, 2);
  const save = page.waitForEvent('download');
  await page.getByRole('button').filter({ hasText: 'one.bin' }).click();
  const download = await save;
  assert.equal(download.suggestedFilename(), 'one.bin');
  assert.equal(download.url(), 'http://127.0.0.1:59600/v1/attachments/download');
  assert.deepEqual(files.map(([name]) => name), ['reply.jpg', 'reply.jpg', 'one.bin']);
  await page.locator('figure').filter({ hasText: 'old.jpg' }).scrollIntoViewIfNeeded();
  await page.waitForFunction(() => document.querySelector('img[alt="old.jpg"]')?.naturalWidth > 0);
});

for (const standalone of [false, true]) {
  test(`browser starts downloading before the body finishes (${standalone ? 'standalone' : 'bundled'})`, async t => {
    const bytes = Buffer.alloc(2 * 1024 * 1024, 77);
    const ticket = 'X_-'.repeat(14) + 'a';
    const requests = [];
    let transfer;
    const server = http.createServer(async (req, res) => {
      let body = '';
      for await (const chunk of req) body += chunk;
      requests.push({ method: req.method, url: req.url, headers: req.headers, body });
      if (req.url !== '/v1/attachments/download') return res.writeHead(404).end();
      transfer = res;
      res.writeHead(200, {
        'Content-Type': 'application/octet-stream', 'Content-Length': bytes.length,
        'Content-Disposition': `attachment; filename*=utf-8''${encodeURIComponent('导出 文件.zip')}`,
      });
      // Withhold all but the first chunk until Chromium reports a download.
      res.write(bytes.subarray(0, 65536));
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    t.after(() => { server.closeAllConnections(); server.close(); });
    const origin = `http://127.0.0.1:${server.address().port}`;
    let site = origin;
    if (standalone) {
      const html = await readFile(path.resolve(__dirname, '../dist-standalone/index.html'));
      const web = http.createServer((_req, res) => res.writeHead(200, { 'Content-Type': 'text/html' }).end(html));
      await new Promise(resolve => web.listen(0, '127.0.0.1', resolve));
      t.after(() => { web.closeAllConnections(); web.close(); });
      site = `http://127.0.0.1:${web.address().port}`;
    }
    const { page, send } = await open(t, [user(1)], async (route, url) => {
      if (url.pathname === '/v1/attachments/download') {
        await route.continue();
        return true;
      }
      if (!url.pathname.endsWith('/download-ticket')) return;
      assert.equal(route.request().method(), 'POST');
      assert.equal(route.request().headers().authorization, 'Bearer test-only');
      assert.deepEqual(route.request().postDataJSON(), { name: '导出 文件.zip' });
      assert.equal(url.searchParams.get('source'), 'attachment');
      await route.fulfill({ json: { ticket } });
      return true;
    }, { site, server: standalone ? origin : '' });
    const chat = page.url();
    send('intermediate_reply', { text: 'download', attachments: [
      { path: 'data/attachments/s/stored.bin', name: '导出 文件.zip', type: 'file' },
    ] });
    const [download] = await Promise.all([
      page.waitForEvent('download'), page.getByRole('button').filter({ hasText: '导出 文件.zip' }).click(),
    ]);
    assert.equal(download.url(), origin + '/v1/attachments/download');
    assert.equal(download.suggestedFilename(), '导出 文件.zip');
    assert.equal(requests.length, 1);
    assert.equal(requests[0].method, 'POST');
    assert.equal(requests[0].headers.origin, site);
    assert.equal(requests[0].headers['sec-fetch-mode'], 'navigate');
    assert.equal(requests[0].headers.authorization, undefined);
    assert.equal(requests[0].body, 'ticket=' + ticket);
    assert.equal(transfer.writableEnded, false);
    transfer.end(bytes.subarray(65536));
    assert.deepEqual(await readFile(await download.path()), bytes);
    assert.equal(page.url(), chat);
  });
}

for (const remote of [false, true]) {
  test(`desktop selects a file before downloading, streams and cancels (${remote ? 'remote' : 'local'})`, async t => {
    const site = remote ? 'http://tauri.localhost' : 'http://127.0.0.1:59600';
    const server = remote ? 'https://example.org' : '';
    const { page, send } = await open(t, [user(1)], undefined, { site, server, desktop: true });
    // Substitute only the OS picker and network. Use Chromium's real file writer.
    await page.evaluate(async () => {
      const dir = await navigator.storage.getDirectory();
      window.handle = await dir.getFileHandle('output.bin', { create: true });
      window.calls = [];
      window.showSaveFilePicker = async options => {
        window.calls.push(['picker', options.suggestedName, navigator.userActivation.isActive]);
        if (window.cancelPicker) throw new DOMException('Cancelled', 'AbortError');
        return window.handle;
      };
      const request = window.fetch;
      window.fetch = (url, init) => {
        if (!String(url).includes('/file?')) return request(url, init);
        window.calls.push(['file', url, init.headers.Authorization]);
        return Promise.resolve(new Response(new ReadableStream({
          start(controller) { window.body = controller; controller.enqueue(new Uint8Array([65, 66])); },
          cancel() { window.cancelled = true; },
        }), { headers: { 'Content-Length': '4' } }));
      };
      window.cancelPicker = true;
    });
    send('intermediate_reply', { text: 'files', attachments: [
      { path: 'data/attachments/a/sample.bin', name: '样本.bin', type: 'file' },
    ] });
    const button = page.getByRole('button').filter({ hasText: '样本.bin' });
    await button.click();
    assert.deepEqual(await page.evaluate(() => window.calls), [['picker', '样本.bin', true]]);
    assert.equal(await page.getByText('下载失败，重试').count(), 0);
    await page.evaluate(() => { window.cancelPicker = false; });
    await button.click();
    await page.getByText('保存中 50%', { exact: true }).waitFor();
    assert.deepEqual(await page.evaluate(() => window.calls.slice(1)), [
      ['picker', '样本.bin', true],
      ['file', server + '/v1/sessions/a/file?path=data%2Fattachments%2Fa%2Fsample.bin&source=attachment', 'Bearer test-only'],
    ]);
    await page.evaluate(() => { window.body.enqueue(new Uint8Array([67, 68])); window.body.close(); });
    await page.getByText('已保存', { exact: true }).waitFor();
    const readSaved = () => page.evaluate(async () => (await window.handle.getFile()).text());
    assert.equal(await readSaved(), 'ABCD');
    await button.click();
    await page.getByText('保存中 50%', { exact: true }).waitFor();
    await page.getByRole('button', { name: '取消下载' }).click();
    await page.waitForFunction(() => window.cancelled);
    assert.equal(await readSaved(), 'ABCD');
    assert.equal(await page.getByText('下载失败，重试').count(), 0);
    await button.click();
    await page.getByText('保存中 50%', { exact: true }).waitFor();
    await page.evaluate(() => window.body.error(new Error('disconnected')));
    await page.getByText('下载失败，重试', { exact: true }).waitFor();
    assert.equal(await readSaved(), 'ABCD');
  });
}

test('desktop downloads survive switching sessions with weighted tray progress', async t => {
  const attachment = { path: 'out/file.zip', name: 'file.zip', type: 'file' };
  const { page } = await open(t, [{ ...user(1), attachments: [attachment] }], undefined, { desktop: true });
  await page.evaluate(async () => {
    const dir = await navigator.storage.getDirectory();
    window.summary = [];
    window.streams = {};
    window.clonothDesktop = { downloads: (...args) => window.summary.push(args) };
    let index = 0;
    window.showSaveFilePicker = () => dir.getFileHandle(`file-${++index}.zip`, { create: true });
    const request = window.fetch;
    window.fetch = (url, init) => {
      if (!String(url).includes('/file?')) return request(url, init);
      const sid = url.split('/')[3];
      const headers = sid === 'c' ? {} : { 'Content-Length': sid === 'a' ? '8' : '4' };
      return Promise.resolve(new Response(new ReadableStream({
        start(controller) {
          window.streams[sid] = controller;
          controller.enqueue(new Uint8Array(2));
        },
      }), { headers }));
    };
  });
  const pick = id => page.getByRole('navigation', { name: '对话' }).getByText(id, { exact: true }).click();
  const file = page.getByRole('button').filter({ hasText: 'file.zip' });
  const bar = page.getByRole('progressbar', { name: 'file.zip 下载进度' });
  const last = () => page.evaluate(() => window.summary.at(-1));
  await file.click();
  await page.getByText('保存中 25%', { exact: true }).waitFor();
  assert.deepEqual(await last(), [1, 25, 2, 8]);
  await pick('b');
  await file.click();
  await page.getByText('保存中 50%', { exact: true }).waitFor();
  assert.deepEqual(await last(), [2, 33, 4, 12]);
  const other = await page.context().newPage();
  await other.bringToFront();
  if (process.env.BACKGROUND_CDP) {
    await page.waitForFunction(() => document.hidden, undefined, { polling: 100 });
    t.diagnostic('Window hidden during transfer');
  }
  await page.waitForTimeout(300);
  await page.evaluate(() => window.streams.a.enqueue(new Uint8Array(4)));
  await page.waitForFunction(() => window.summary.at(-1)[1] === 66, undefined, { polling: 100 });
  assert.deepEqual(await last(), [2, 66, 8, 12]);
  await page.evaluate(() => { window.streams.b.enqueue(new Uint8Array(2)); window.streams.b.close(); });
  await page.waitForFunction(() => window.summary.at(-1)[0] === 1, undefined, { polling: 100 });
  if (process.env.BACKGROUND_CDP) assert.equal(await page.evaluate(() => document.hidden), true);
  await page.bringToFront();
  await other.close();
  await page.getByText('已保存', { exact: true }).waitFor();
  await pick('a');
  await bar.waitFor();
  assert.equal(await bar.getAttribute('aria-valuenow'), '75');
  assert.deepEqual(await last(), [1, 75, 6, 8]);
  await pick('c');
  await file.click();
  await bar.waitFor();
  await page.waitForFunction(() => window.summary.at(-1)[2] === 8);
  assert.equal(await bar.getAttribute('aria-valuenow'), null);
  assert.deepEqual(await last(), [2, null, 8, 0]);
  await page.getByRole('button', { name: '取消下载' }).click();
  await file.waitFor();
  assert.deepEqual(await last(), [1, 75, 6, 8]);
  await page.evaluate(() => { window.streams.a.enqueue(new Uint8Array(2)); window.streams.a.close(); });
  await page.waitForFunction(() => window.summary.at(-1)[0] === 0);
  assert.deepEqual(await last(), [0, null, 0, 0]);
  await pick('a');
  await page.getByText('已保存', { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(async () => {
    const dir = await navigator.storage.getDirectory();
    return Promise.all([1, 2].map(async n => (await (await dir.getFileHandle(`file-${n}.zip`)).getFile()).size));
  }), [8, 4]);
});

test('three busy sessions share timestamp formatters and keep their tools separate', { timeout: 40000 }, async t => {
  const { page, send, browser } = await open(t, [user(1)]);
  const metrics = process.env.TIMELINE_METRICS && process.platform === 'linux';
  let rss = () => 0;
  if (metrics) {
    const cdp = await browser.newBrowserCDPSession();
    const ids = (await cdp.send('SystemInfo.getProcessInfo')).processInfo.filter(p => p.type === 'renderer').map(p => p.id);
    rss = async () => {
      const samples = await Promise.all(ids.map(pid => readFile(`/proc/${pid}/status`, 'utf8').catch(() => '')));
      return Math.round(samples.reduce((sum, text) => sum + Number(/VmRSS:\s+(\d+)/.exec(text)?.[1] || 0), 0) / 1024);
    };
  }
  for (const session of sessions) send('tool_call_delta', { ...sample, event: 'tool_call_start' }, session.session_id);
  const tool = page.locator('button[aria-expanded]').filter({ hasText: 'sample_tool' });
  await tool.first().waitFor();
  const idle = await rss();
  let peak = idle;
  const timer = metrics && setInterval(async () => { peak = Math.max(peak, await rss()); }, 60);
  t.after(() => clearInterval(timer));
  const start = performance.now();
  for (let n = 1; n <= 360; n++) {
    const id = n % 4 < 2 ? 'a' : n % 4 === 2 ? 'b' : 'c';
    send('tool_call_delta', { ...sample, event: 'tool_call_args_delta', delta: `session-${id} `.repeat(6) }, id);
    if (n % 4 === 0) await new Promise(r => setTimeout(r, 8));
  }
  send('intermediate_reply', { text: 'end of burst' });
  await page.getByText('end of burst', { exact: true }).first().waitFor({ timeout: 22000 });
  const elapsed = Math.round(performance.now() - start);
  const formats = await page.evaluate(() => window.timeFormats);
  if (metrics) t.diagnostic(JSON.stringify({ elapsed, idleMiB: idle, peakMiB: Math.max(peak, await rss()), formats }));
  assert.ok(formats < 100, `unexpected formatter allocations: ${formats}`);
  assert.equal(await tool.count(), 1);
  await tool.click();
  await page.getByRole('button', { name: '查看完整内容', exact: true }).click();
  const args = await page.locator('pre').filter({ hasText: 'session-a' }).first().textContent();
  assert.equal(args, 'session-a '.repeat(180 * 6));
});
