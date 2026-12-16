// Run with node test_chooser.cjs and the same Chromium setup as test_tray.cjs.
const assert = require('node:assert/strict');
const { chromium } = require('playwright-core');
const { pathToFileURL } = require('node:url');
const path = require('node:path');

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium' });
  try {
    const page = await browser.newPage({ viewport: { width: 720, height: 600 } });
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
    await page.goto(pathToFileURL(path.join(__dirname, 'panel/chooser.html')).href);
    await page.waitForSelector('#servers article');
    assert.equal(await page.locator('#servers b, #servers img').count(), 0);
    assert.equal(await page.isVisible('#replace'), false);
    assert.equal(await page.locator('#servers h3').textContent(), '<b>远程</b>');
    const origin = page.locator('#origin');
    for (const bad of ['http://example.org', 'https://a:b@example.org', 'https://example.org/path', 'https://example.org?secret', 'https://example.org#team']) {
      await origin.fill(bad);
      await origin.press('Enter');
      assert.ok((await page.locator('#feedback').innerText()).length);
    }
    assert.deepEqual(calls, []);
    await origin.fill('HTTPS://TEST.EXAMPLE:443/');
    await page.locator('#name').fill('  测试  ');
    await origin.press('Enter');
    await page.waitForFunction(() => !document.querySelector('main').inert && !document.getElementById('origin').value);
    assert.deepEqual(calls.pop(), { action: 'new', origin: 'https://test.example', name: '测试' });
    state.source = 'w2';
    state.prefill = 'http://[::1]:8765';
    state.localState = 'failed';
    state.localError = '无法启动本地服务';
    await page.evaluate(() => window.refreshChooser());
    assert.ok(await page.isVisible('#replace'));
    assert.match(await page.locator('#local').innerText(), /重试启动/);
    assert.equal(await origin.inputValue(), state.prefill);
    await page.click('#replace');
    await page.waitForFunction(() => !document.querySelector('main').inert);
    assert.equal(calls.pop().action, 'replace');
    await page.click('#servers .window');
    await page.waitForFunction(() => !document.querySelector('main').inert);
    assert.deepEqual(calls.pop(), { action: 'focus', origin: 'https://example.org', id: 'w2' });
    await page.getByRole('button', { name: '重命名' }).click();
    await page.locator('#name').fill('改名');
    await page.click('#save');
    await page.waitForSelector('#servers h3:text-is("改名")');
    assert.deepEqual(calls.pop(), { action: 'save', origin: 'https://example.org', name: '改名' });
    await page.click('#servers .remove');
    await page.waitForSelector('#feedback.error');
    assert.match(await page.locator('#feedback').innerText(), /关闭该服务器/);
    await page.setViewportSize({ width: 380, height: 480 });
    assert.ok(await page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth));
    console.log('PASS chooser actions, address checks, untrusted titles, rejected commands and narrow layout');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
