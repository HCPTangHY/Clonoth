// Run with playwright-core and CHROMIUM_PATH: node --test tests/test_ide_tree.cjs
const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { chromium } = require('playwright-core');

test('IDE context refresh preserves expanded folders, selection, scroll and edits', async t => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 420, height: 580 } });
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(() => {
    window.calls = [];
    window.alerts = [];
    const file = path => ({ path, name: path.split('/').pop(), type: 'file', size: 5 });
    const dir = (path, children) => ({ ...file(path), type: 'directory', truncated: !children, children: children || [] });
    window.__CLONOTH_PANEL__ = {
      sessionId: 'test', alert: message => alerts.push(message),
      async request(url) {
        if (url.startsWith('/plugins/ide/git/status')) return { is_repo: false };
        if (url.startsWith('/sessions/test/file?')) return new Blob(['hello']);
        const params = new URL(url, location.href).searchParams;
        const sub = params.get('sub_path') || '';
        calls.push(sub);
        if (sub && window.fail) throw Error('offline');
        const rows = Array.from({ length: window.count || 0 }, (_, i) => file(`file${i}`));
        return { workspace_path: '/project', tree: sub
          ? dir(sub, [file('src/ui/edit.txt'), file('src/ui/' + (window.changed ? 'new' : 'old'))])
          : dir('.', [dir('src', [dir('src/ui'), dir('src/closed')]), ...rows]) };
      },
    };
  });
  await page.goto(pathToFileURL(path.resolve(__dirname, '../plugins/ide/web/index.html')).href);
  const row = name => page.locator(`.node[title="${name}"]`);
  async function refresh(target, position) {
    await target.click({ button: 'right', position });
    await page.locator('.ctx-menu').getByRole('button', { name: '刷新', exact: true }).click();
  }
  await row('src').click();
  await row('src/ui').click();
  await row('src/ui/edit.txt').click();
  await page.locator('.cm-content').press('End');
  await page.keyboard.type(' unsaved');
  await page.locator('.tab.dirty').waitFor();
  await page.locator('.tab[title="工作区文件"]').click();
  await page.evaluate(() => { window.count = 80; window.changed = true; calls.length = 0; });
  await refresh(page.locator('#view'), { x: 80, y: 420 });
  await row('src/ui/new').waitFor();
  assert.equal(await row('src/ui/old').count(), 0);
  assert.deepEqual(await page.evaluate(() => calls), ['', 'src/ui']);
  assert.equal(await page.locator('.node.active').getAttribute('title'), 'src/ui/edit.txt');
  await page.evaluate(() => { window.fail = true; });
  await refresh(row('src'));
  await page.waitForFunction(() => alerts.length === 1);
  assert.ok(await row('src/ui/new').isVisible());
  await page.evaluate(() => { window.fail = false; window.changed = false; });
  await row('file40').scrollIntoViewIfNeeded();
  const scroll = () => page.locator('#view').evaluate(el => el.scrollTop);
  const before = await scroll();
  assert.ok(before > 0);
  await refresh(row('file40'));
  await row('src/ui/old').waitFor();
  assert.equal(await scroll(), before);
  await page.locator('.tab.dirty').click();
  assert.equal(await page.locator('.cm-content').innerText(), 'hello unsaved');
  assert.deepEqual(errors, []);
});
