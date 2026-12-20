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

async function open(t, rows, intercept, { site = 'http://127.0.0.1:59600', server = '', desktop = false, windowId = '', viewport = { width: 1500, height: 850 } } = {}) {
  const assets = server ? path.resolve(__dirname, '../dist-standalone') : root;
  const base = server ? '/' : '/web/';
  // Use a fresh, dedicated Chromium instance for visibility testing. Playwright's
  // default focus emulation otherwise forces every page to remain visible.
  const endpoint = desktop && process.env.BACKGROUND_CDP;
  const browser = endpoint ? await chromium.connectOverCDP(endpoint, { noDefaults: true })
    : await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const context = endpoint ? browser.contexts()[0]
    : await browser.newContext({ viewport, acceptDownloads: true });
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

test('Session remote devices preserve offline choices, replace namespace peers and restore defaults', async t => {
  const worker = (worker_id, namespace, mode = 'session') => ({ worker_id, worker_name: worker_id, namespace, mode, online: worker_id !== 'offline' });
  const workers = [worker('offline', 'images'), worker('new-pc', 'images'), worker('nas', 'files'), worker('blocked', 'test', 'disabled')];
  let selection = { mode: 'custom', workers: ['offline'] };
  const { page } = await open(t, [user(1)], async (route, url) => {
    if (url.pathname === '/v1/sessions/a/active_node') {
      await route.fulfill({ json: { node_id: 'bootstrap.coder', effective_model: 'gpt-6.3-astra-high' } });
    } else if (url.pathname === '/v1/sessions/a/workspace') {
      await route.fulfill({ json: { name: 'clonoth' } });
    } else if (url.pathname === '/v1/remote/devices') {
      await route.fulfill({ json: { workers, enabled: false, has_key: false, default_mode: 'session' } });
    } else if (url.pathname === '/v1/sessions/a/remote_worker_override') {
      const request = route.request();
      if (request.method() === 'PUT') selection = request.postDataJSON();
      if (request.method() === 'DELETE') selection = { mode: 'inherit', workers: [] };
      await route.fulfill({ json: selection });
    } else return false;
    return true;
  }, { viewport: { width: 390, height: 844 } });
  const summary = page.getByRole('group', { name: '会话配置' });
  await summary.getByText('gpt-6.3-astra-high').waitFor();
  assert.ok(await summary.evaluate(el => [el, ...el.querySelectorAll('button')].every(node => {
    const style = getComputedStyle(node);
    return style.borderRadius === '0px' && style.borderWidth === '0px'
      && style.backgroundColor === 'rgba(0, 0, 0, 0)' && style.boxShadow === 'none';
  })));
  const badge = page.locator('header').getByTitle('左键打开文件树 · 右键编辑工作区');
  assert.equal(await badge.evaluate(el => getComputedStyle(el).borderRadius), '0px');
  let headerHeight;
  for (const width of [320, 360, 390]) {
    await page.setViewportSize({ width, height: 844 });
    const metrics = await summary.evaluate(el => ({
      height: el.closest('header').clientHeight,
      singleLine: el.scrollWidth <= el.clientWidth && el.clientHeight < 25,
      readable: [...el.querySelectorAll('button span')].every(s => s.scrollWidth <= s.clientWidth),
    }));
    headerHeight ??= metrics.height;
    assert.equal(metrics.height, headerHeight);
    assert.ok(metrics.singleLine);
    if (width >= 360) assert.ok(metrics.readable);
  }
  await summary.getByRole('button', { name: '会话配置 · 模型' }).click();
  const panel = page.getByRole('dialog', { name: '会话配置' });
  const tab = name => panel.getByRole('button', { name, exact: true });
  assert.equal(await tab('模型').getAttribute('aria-pressed'), 'true');
  await tab('工作区').click();
  const workspace = panel.getByPlaceholder('clonoth', { exact: true });
  await workspace.fill('unsaved-workspace');
  await tab('节点').click();
  await tab('工作区').click();
  assert.equal(await workspace.inputValue(), 'unsaved-workspace');
  await panel.getByRole('button', { name: '关闭会话配置' }).click();
  await summary.getByRole('button', { name: '会话配置 · 节点' }).click();
  assert.equal(await tab('节点').getAttribute('aria-pressed'), 'true');
  await tab('设备').click();
  const choose = id => panel.getByRole('checkbox', { name: new RegExp(id) });
  assert.equal(await choose('offline').isChecked(), true);
  assert.equal(await choose('blocked').count(), 0);
  await choose('new-pc').check();
  await tab('模型').click();
  await tab('设备').click();
  assert.ok(await choose('new-pc').isChecked());
  assert.equal(await choose('offline').isChecked(), false);
  await choose('nas').check();
  const save = async name => {
    await Promise.all([page.waitForResponse('**/sessions/a/remote_worker_override'), panel.getByRole('button', { name }).click()]);
    await panel.getByText(/已保存。请在新任务中/).waitFor();
  };
  await save('保存设备设置');
  assert.deepEqual(selection, { mode: 'custom', workers: ['new-pc', 'nas'] });
  await panel.getByLabel('会话设备策略').selectOption('disabled');
  await save('保存设备设置');
  assert.deepEqual(selection, { mode: 'disabled', workers: [] });
  await save('恢复默认');
  assert.deepEqual(selection, { mode: 'inherit', workers: [] });
  assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth));
});

test('IDE checks visible file references in batches and searches only on @ input', async t => {
  const script = name => readFile(path.resolve(__dirname, '../../../../plugins/ide/web', name), 'utf8');
  const web = {
    annotators: [{ id: 'file', script: await script('annotator.js') }],
    slots: [{ slot_id: 'ide.completer', slot: 'input_above', script: await script('completer.js') }],
  };
  const requests = [];
  const { page } = await open(t, [user(1), { ...user(2), role: 'assistant', content: '`src/app.py` `src/app.py` `missing.py` `ordinary`' }], async (route, url) => {
    if (url.pathname === '/v1/plugins') await route.fulfill({ json: { plugins: [{ name: 'ide', web }] } });
    else if (url.pathname.startsWith('/v1/workspace/')) {
      const post = route.request().method() === 'POST';
      requests.push([url.pathname, url.searchParams.get('session_id'), post ? route.request().postDataJSON() : url.searchParams.get('q')]);
      await route.fulfill({ json: { files: ['src/app.py'] } });
    } else return false;
    return true;
  });
  const links = page.locator('button.msg-annotation');
  await links.nth(1).waitFor();
  assert.deepEqual(await links.allTextContents(), ['src/app.py', 'src/app.py']);
  const input = page.locator('[data-composer-textarea]');
  await input.fill('ordinary text');
  await input.fill('@ap');
  await input.fill('@app');
  await page.locator('.ide-completer-row').click();
  assert.equal(await input.inputValue(), '@src/app.py ');
  assert.deepEqual(requests, [
    ['/v1/workspace/files', 'a', ['src/app.py', 'missing.py']],
    ['/v1/workspace/files', 'a', 'app'],
  ]);
  await page.getByRole('navigation', { name: '对话' }).getByText('b', { exact: true }).click();
  await links.nth(1).waitFor();
  assert.equal(requests.at(-1)[1], 'b');
  assert.equal(requests.length, 3);
});

test('composer keeps the draft through upload, rejection and retry until the server accepts it', async t => {
  let uploads = 0, sends = 0;
  let releaseUpload, releasePost;
  const upload = new Promise(resolve => { releaseUpload = resolve; });
  const post = new Promise(resolve => { releasePost = resolve; });
  const file = { name: 'draft.txt', type: 'file', path: 'data/attachments/a/draft.txt', size: 3 };
  const { page } = await open(t, [user(1)], async (route, url) => {
    if (url.pathname === '/v1/attachments/upload') {
      assert.equal(url.searchParams.get('conversation_key'), 'web:a');
      if (++uploads === 1) {
        await upload;
        await route.fulfill({ status: 413, json: { detail: '文件过大' } });
      } else await route.fulfill({ json: file });
    } else if (url.pathname === '/v1/inbound') {
      const body = route.request().postDataJSON();
      assert.equal(body.text, 'unsent draft');
      assert.equal(body.attachments[0].path, file.path);
      if (++sends === 1) await post;
      await route.fulfill({ json: { session_id: 'a', inbound_seq: 102, accepted: sends === 2 } });
    } else return false;
    return true;
  });
  const draft = page.locator('[data-composer-textarea]');
  const submit = page.getByRole('button', { name: '发送消息', exact: true });
  const remove = page.getByRole('button', { name: '移除附件 draft.txt' });
  const message = page.locator('[data-message-id]').filter({ hasText: 'unsent draft' });
  await draft.fill('unsent draft');
  await page.locator('input[type=file]').first().setInputFiles({ name: file.name, mimeType: 'text/plain', buffer: Buffer.from('abc') });
  await remove.waitFor();
  await draft.press('Enter');
  await page.getByRole('button', { name: '上传中' }).waitFor();
  assert.ok(await draft.isDisabled());
  assert.equal(await draft.inputValue(), 'unsent draft');
  assert.equal(await message.count(), 0);
  await draft.evaluate(el => el.form.requestSubmit());
  releaseUpload();
  await page.getByRole('alert').filter({ hasText: '附件上传失败' }).waitFor();
  assert.equal(uploads, 1);
  assert.equal(sends, 0);
  assert.equal(await draft.inputValue(), 'unsent draft');
  assert.ok(await remove.isVisible());
  await submit.click();
  await page.getByRole('button', { name: '发送中' }).waitFor();
  assert.equal(await draft.inputValue(), 'unsent draft');
  assert.ok(await page.getByText(file.name, { exact: true }).isVisible());
  assert.equal(await message.count(), 0);
  releasePost();
  await page.getByRole('alert').filter({ hasText: '未确认消息是否发送成功' }).waitFor();
  assert.equal(await draft.inputValue(), 'unsent draft');
  assert.ok(await remove.isVisible());
  assert.equal(await message.count(), 0);
  await submit.click();
  await message.waitFor();
  assert.equal(await draft.inputValue(), '');
  assert.equal(await remove.count(), 0);
  assert.equal(await message.count(), 1);
  assert.equal(sends, 2);
});

test('a rejected attachment-only preempt keeps the file and the current task', async t => {
  const file = { name: 'append.txt', type: 'file', path: 'data/attachments/a/append.txt', size: 3 };
  const { page, send } = await open(t, [user(1)], async (route, url) => {
    if (url.pathname === '/v1/attachments/upload') await route.fulfill({ json: file });
    else if (url.pathname === '/v1/tasks/task-a/preempt') {
      const body = route.request().postDataJSON();
      assert.equal(body.attachments[0].path, file.path);
      assert.equal(body.session_id, 'a');
      await route.fulfill({ status: 409, json: { detail: '任务状态已变化' } });
    } else return false;
    return true;
  });
  send('task_started', {});
  await page.getByRole('button', { name: '停止当前任务' }).waitFor();
  await page.locator('input[type=file]').first().setInputFiles({ name: file.name, mimeType: 'text/plain', buffer: Buffer.from('abc') });
  await page.getByRole('button', { name: '发送消息' }).click();
  await page.getByRole('alert').filter({ hasText: '任务状态已变化' }).waitFor();
  assert.equal(await page.locator('[data-message-id]').filter({ hasText: file.name }).count(), 0);
  await page.getByRole('button', { name: '移除附件 append.txt' }).click();
  await page.getByRole('button', { name: '停止当前任务' }).waitFor();
});

test('a pending plain text send only locks and clears its own draft', async t => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const { page } = await open(t, [user(1)], async (route, url) => {
    if (url.pathname !== '/v1/inbound') return false;
    assert.equal(route.request().postDataJSON().conversation_key, 'web:a');
    await gate;
    await route.fulfill({ json: { accepted: true, session_id: 'a', inbound_seq: 21, handled: true } });
    return true;
  });
  const nav = page.getByRole('navigation', { name: '对话' });
  const select = id => nav.getByText(id, { exact: true }).click();
  const draft = page.locator('[data-composer-textarea]');
  await draft.fill('from A');
  await draft.press('Enter');
  await page.getByRole('button', { name: '发送中' }).waitFor();
  await select('b');
  await draft.fill('draft B');
  await select('a');
  assert.equal(await draft.inputValue(), 'from A');
  assert.ok(await draft.isDisabled());
  await select('b');
  const response = page.waitForResponse('**/v1/inbound');
  release();
  await response;
  await nav.getByText('a', { exact: true }).waitFor();
  assert.equal(await draft.inputValue(), 'draft B');
  await select('a');
  assert.equal(await draft.inputValue(), '');
  assert.ok(await draft.isEnabled());
});

test('welcome keeps the first draft and creates no conversation until acceptance', async t => {
  let sends = 0;
  const { page } = await open(t, [user(1)], async (route, url) => {
    if (url.pathname !== '/v1/inbound') return false;
    if (++sends === 1) await route.fulfill({ status: 503, json: { detail: '稍后重试' } });
    else await route.fulfill({ json: { accepted: true, session_id: 'new', inbound_seq: 32 } });
    return true;
  });
  await page.getByRole('button', { name: '新对话', exact: true }).click();
  const draft = page.locator('[data-composer-textarea]');
  const before = page.url();
  await draft.fill('first message');
  await draft.press('Enter');
  await page.getByRole('alert').filter({ hasText: '503' }).waitFor();
  assert.equal(page.url(), before);
  assert.equal(await draft.inputValue(), 'first message');
  assert.equal(await page.locator('[data-message-id]').count(), 0);
  assert.equal(await page.getByRole('navigation', { name: '对话' }).getByText('first message').count(), 0);
  await draft.press('Enter');
  await page.locator('[data-message-id]').filter({ hasText: 'first message' }).waitFor();
  assert.equal(await draft.inputValue(), '');
  await page.getByRole('button', { name: '新对话', exact: true }).click();
  assert.equal(await draft.inputValue(), '');
});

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
  const remote = menu.getByRole('region', { name: '远程服务' });
  const button = remote.getByRole('button', { name: '当前窗口打开' });
  await button.waitFor();
  assert.ok(await remote.getByRole('button', { name: '新窗口打开' }).isVisible());
  assert.ok(await menu.evaluate(el => [el, ...el.querySelectorAll('button')]
    .every(node => getComputedStyle(node).borderRadius === '0px')));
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

test('draft and linked Markdown images open in place on narrow screens', async t => {
  const { page, send } = await open(t, [user(1)], null, { viewport: { width: 360, height: 720 } });
  const original = await readFile(path.join(root, 'logo-sm.jpg'));
  await page.locator('input[type=file]').first().setInputFiles({ name: 'draft.jpg', mimeType: 'image/jpeg', buffer: original });
  await page.getByAltText('draft.jpg').click();
  const dialog = page.getByRole('dialog', { name: '图片预览' });
  const image = dialog.locator('img');
  await dialog.getByRole('button', { name: '保存原图' }).waitFor();
  const width = (await image.boundingBox()).width;
  await image.click();
  await page.waitForFunction(w => document.querySelector('dialog img').width >= w * 1.9, width);
  const [download] = await Promise.all([page.waitForEvent('download'), dialog.getByRole('button', { name: '保存原图' }).click()]);
  assert.deepEqual(await readFile(await download.path()), original);
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: '移除附件 draft.jpg' }).click();
  const before = page.url();
  send('intermediate_reply', { text: '[![正文图片](/web/logo-sm.jpg)](https://example.org/)' });
  await page.getByAltText('正文图片').click();
  await dialog.waitFor();
  assert.equal(page.url(), before);
  await dialog.getByRole('button', { name: '关闭预览' }).click();
});

for (const desktop of [false, true]) {
  test(`image preview copies PNG and saves the original JPEG in chat (${desktop ? 'desktop' : 'web'})`, async t => {
    const original = await readFile(path.join(root, 'logo-sm.jpg'));
    const ticket = 'p'.repeat(43);
    const { page, send } = await open(t, [user(1)], async (route, url) => {
      if (url.pathname.endsWith('/file')) {
        await route.fulfill({ contentType: 'image/jpeg', body: original });
      } else if (url.pathname.endsWith('/download-ticket')) {
        assert.deepEqual(route.request().postDataJSON(), { name: 'photo.jpg' });
        await route.fulfill({ json: { ticket } });
      } else if (url.pathname === '/v1/attachments/download') {
        assert.equal(route.request().postData(), `ticket=${ticket}`);
        await route.fulfill({ headers: { 'Content-Disposition': 'attachment; filename="photo.jpg"' }, body: original });
      } else return;
      return true;
    }, { desktop });
    const chat = page.url();
    let popups = 0;
    page.on('popup', () => popups++);
    await page.evaluate(desktop => {
      navigator.clipboard.write = async ([item]) => {
        const png = await item.getType('image/png');
        window.pngHeader = [...new Uint8Array(await png.slice(0, 8).arrayBuffer())];
      };
      if (desktop) window.showSaveFilePicker = async ({ suggestedName }) => {
        const dir = await navigator.storage.getDirectory();
        return dir.getFileHandle(suggestedName, { create: true });
      };
    }, desktop);
    send('intermediate_reply', { text: 'photo', attachments: [
      { path: 'data/attachments/a/photo.jpg', name: 'photo.jpg', type: 'image' },
    ] });
    const thumbnail = page.getByRole('button', { name: '预览图片 photo.jpg', exact: true });
    const dialog = page.getByRole('dialog', { name: '图片预览' });
    await thumbnail.click();
    await dialog.getByRole('button', { name: '复制图片' }).click();
    assert.ok(await dialog.evaluate(el => [el, ...el.querySelectorAll('footer, button')]
      .every(item => getComputedStyle(item).borderRadius === '0px')));
    await page.waitForFunction(() => window.pngHeader);
    assert.deepEqual(await page.evaluate(() => window.pngHeader), [137, 80, 78, 71, 13, 10, 26, 10]);
    const save = dialog.getByRole('button', { name: '保存原图' });
    if (desktop) {
      await save.click();
      await page.waitForFunction(async size => {
        const dir = await navigator.storage.getDirectory();
        const handle = await dir.getFileHandle('photo.jpg').catch(() => null);
        return handle && (await handle.getFile()).size === size;
      }, original.length);
    } else {
      const [download] = await Promise.all([page.waitForEvent('download'), save.click()]);
      assert.deepEqual(await readFile(await download.path()), original);
    }
    await dialog.getByRole('button', { name: '关闭预览' }).click();
    await dialog.waitFor({ state: 'hidden' });
    await thumbnail.click();
    await dialog.waitFor();
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(page.url(), chat);
    assert.equal(popups, 0);
  });
}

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
