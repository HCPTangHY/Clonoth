// Run after npm run build:chooser with the same Chromium setup as test_tray.cjs.
const assert = require('node:assert/strict');
const { chromium } = require('playwright-core');
const path = require('node:path');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || process.env.CHROMIUM || '/usr/bin/chromium' });
  try {
    const page = await browser.newPage({ viewport: { width: 720, height: 600 } });
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const state = {
      servers: [
        { origin: '', name: '本地服务', running: false, windows: [] },
        { origin: 'https://example.org', name: '<b>远程</b>', running: true, windows: [{ id: 'w2', title: '<img>项目' }] },
      ],
      source: null, prefill: null, busy: false, localState: 'stopped', localError: null,
    };
    const calls = [];
    await page.exposeFunction('invoke', (command, args) => {
      if (command === 'chooser_state') return state;
      assert.equal(command, 'chooser_action');
      calls.push(args);
      if (args.action === 'remove') throw Error('请先关闭该服务器的窗口。');
      if (args.action === 'save') state.servers[1].name = args.name;
    });
    await page.addInitScript(() => { window.__TAURI_INTERNALS__ = { invoke: window.invoke }; });
    // Tauri merges the native HTML shell and the separate, trusted chooser bundle.
    await page.route('**/*', route => {
      const { pathname } = new URL(route.request().url());
      if (!/^\/chooser\.(html|js|css)$/.test(pathname)) return route.abort();
      const root = pathname.endsWith('.html') ? 'panel' : '../web/frontend/dist-chooser';
      return route.fulfill({ path: path.join(__dirname, root, pathname) });
    });
    await page.goto('http://tauri.localhost/chooser.html');
    const remote = page.getByRole('group', { name: 'https://example.org' });
    const form = page.locator('form');
    const address = page.getByLabel('服务器地址', { exact: true });
    const button = (root, name) => root.getByRole('button', { name, exact: true });
    await remote.getByText('<b>远程</b>', { exact: true }).waitFor();
    assert.equal(await remote.locator('b, img').count(), 0);
    assert.equal(await button(form, '当前窗口打开').count(), 0);
    assert.ok(await page.evaluate(() => [...document.styleSheets].some(s => s.href?.endsWith('/chooser.css') && s.cssRules.length)));
    for (const bad of ['http://example.org', 'https://a:b@example.org', 'https://example.org/path', 'https://example.org?secret', 'https://example.org#team', 'https://cln3-bad.invalid']) {
      await address.fill(bad);
      await address.press('Enter');
      await page.getByRole('alert').waitFor();
    }
    assert.deepEqual(calls, []);
    await address.fill('HTTPS://TEST.EXAMPLE:443/');
    await page.getByLabel('名称（可选）').fill('  测试  ');
    await page.evaluate(() => window.refreshChooser());
    assert.equal(await address.inputValue(), 'HTTPS://TEST.EXAMPLE:443/');
    await address.press('Enter');
    await page.waitForFunction(() => document.querySelector('input[type=url]')?.value === '');
    assert.deepEqual(calls.pop(), { action: 'new', origin: 'https://test.example', name: '测试' });
    state.source = 'w2';
    state.prefill = 'http://[::1]:8765';
    state.localState = 'failed';
    state.localError = '无法启动本地服务';
    await page.evaluate(() => window.refreshChooser());
    await button(page, '重试启动').waitFor();
    assert.equal(await address.inputValue(), state.prefill);
    await button(form, '当前窗口打开').click();
    await button(remote, '当前窗口 · <img>项目').click();
    await button(remote, '改名').click();
    assert.deepEqual(calls.pop(), { action: 'focus', origin: 'https://example.org', id: 'w2' });
    assert.equal(calls.pop().action, 'replace');
    await page.getByLabel('服务器名称').fill('改名后');
    await button(remote, '保存').click();
    await remote.getByText('改名后', { exact: true }).waitFor();
    assert.deepEqual(calls.pop(), { action: 'save', origin: 'https://example.org', name: '改名后' });
    await button(remote, '移除').click();
    await page.getByRole('alert').filter({ hasText: '关闭该服务器' }).waitFor();
    await page.setViewportSize({ width: 380, height: 480 });
    assert.ok(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth));
    assert.deepEqual(errors, []);
    console.log('PASS shared chooser, desktop controls, address validation, untrusted titles, errors and narrow layout');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
