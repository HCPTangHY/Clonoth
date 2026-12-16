// node test_tray.cjs  (requires playwright-core and a Chromium executable)
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { pathToFileURL } = require('node:url');
const path = require('node:path');
const options = { executablePath: process.env.CHROMIUM || '/usr/bin/chromium' };
const prefs = { close: 'ask', hidden: false, startup: false, notices: false, taskbarFlash: true, badges: true, protect: true, startupMode: 'demand' };
const status = { service: 'online', tasks: 3, approvals: 1, local: true, granted: false, cu_known: true };

async function panel(browser, scale) {
  const page = await browser.newPage({ viewport: {width:520, height: 376}, deviceScaleFactor:scale, locale:'zh-CN' });
  const calls = [];
  let view = 'choice', action = 'exit', localRunning = true, destination = null, downloads = 0, dirty = 0;
  await page.exposeFunction('invoke', (name, args) => {
    if (name === 'panel_state') return {view, prefs, status, action, localRunning, destination, downloads, dirty, canHide: ['exit','close'].includes(action)};
    assert.equal(name, 'panel_action');
    calls.push(args);
  });
  await page.addInitScript(() => { window.__TAURI_INTERNALS__ = { invoke: window.invoke }; });
  await page.goto(pathToFileURL(path.resolve(__dirname, 'panel/desktop.html')).href);
  await page.waitForSelector('body[data-view="choice"]');
  async function check(height, next) {
    view = next;
    await page.setViewportSize({width:520, height});
    await page.evaluate(() => window.refreshPanel());
    await page.mouse.move(1,1);
    const overflow = await page.locator('main').evaluate(el => [el.scrollWidth-el.clientWidth,el.scrollHeight-el.clientHeight]);
    assert.deepEqual(overflow, [0,0], `${next} @ ${scale}, overflow: ${overflow}`);
    if (process.env.PREVIEW) await page.screenshot({path:`${process.env.PREVIEW}/${view}-${scale}.png`, animations:'disabled'});
  }
  await check(400,'choice');
  assert.match(await page.textContent('#summary'), /3 个未完成任务，1 项待审批/);
  assert.equal(await page.evaluate(() => document.activeElement.value), 'tray');
  await page.keyboard.press('Enter');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'tray',remember:false});
  await page.click('.option:nth-child(2)');
  await page.click('.remember');
  await page.evaluate(() => window.refreshPanel(true));
  await page.click('#accept');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'exit',remember:true});
  await check(272,'checking');
  assert.equal(await page.isVisible('#accept'),false);
  await check(356,'confirm');
  await page.keyboard.press('Enter');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'cancel'});
  await page.click('#tray');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'tray'});
  destination = 'https://clonoth.example.org';
  downloads = 2;
  dirty = 1;
  action = 'replace';
  await check(356, 'confirm');
  assert.match(await page.textContent('#summary'), /正在下载 2 个文件.*1 个窗口有未保存的草稿/);
  assert.equal(await page.textContent('#destination'), destination);
  assert.equal(await page.isVisible('#tray'), false);
  assert.doesNotMatch(await page.textContent('#warning'), /停止本地服务/);
  destination = '';
  await check(356, 'confirm');
  assert.equal(await page.textContent('#destination'), '本地服务');
  assert.match(await page.textContent('#warning'), /其他窗口和服务继续运行/);
  await page.click('#accept');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'confirm'});
  destination = null;
  action = 'close';
  await check(356, 'confirm');
  assert.equal(await page.textContent('#tray'), '隐藏窗口');
  for (action of ['stop', 'restart']) {
    await check(356, 'confirm');
    assert.match(await page.textContent('#warning'), /远程窗口不受影响/);
    assert.equal(await page.isVisible('#tray'), false);
  }
  action = 'exit';
  localRunning = false;
  dirty = 0;
  await check(356, 'confirm');
  assert.match(await page.textContent('#warning'), /中断下载/);
  assert.match(await page.textContent('#warning'), /仅断开/);
  downloads = 0;
  await check(400, 'choice');
  assert.match(await page.textContent('#exit-help'), /仅断开/);
  await check(612,'settings');
  assert.equal(await page.isChecked('#taskbarFlash'), true);
  assert.equal(await page.isChecked('#notices'), false);
  await page.click('#taskbarFlash');
  await page.selectOption('#startupMode', 'manual');
  await page.click('#settings fieldset label:nth-of-type(3)');
  await page.click('#startup');
  await page.click('#accept');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'save',prefs:{...prefs, close:'exit',startup:true,taskbarFlash:false,startupMode:'manual'}});
  await page.keyboard.press('Escape');
  await page.waitForTimeout(50);
  assert.deepEqual(calls.pop(), {action:'cancel'});
  await page.close();
  console.log('PASS panel', scale);
}

async function bridge(browser) {
  const origin = 'http://127.0.0.1:39821';
  const page = await browser.newPage();
  const calls = [], posts = [];
  const script = fs.readFileSync(path.join(__dirname,'src/desktop.js'),'utf8')
    .replace('__ORIGIN__', origin).replace('__SERVER_JSON__', '""');
  await page.exposeFunction('invoke', (cmd, args) => { calls.push([cmd, args]); return true; });
  await page.addInitScript(() => {
    localStorage.setItem('clonoth_admin_token','test-login');
    window.__TAURI_INTERNALS__ = { invoke: window.invoke };
  });
  let offline = false;
  await page.route('**/*', route => {
    const req = route.request(), url = new URL(req.url());
    if (url.pathname === '/web/') return route.fulfill({contentType:'text/html; charset=utf-8', body:'<body><div><h3></h3><p role="status"></p><button aria-label="浏览器通知"></button></div></body>'});
    if (!url.pathname.startsWith('/v1/')) return route.abort();
    if (offline) return route.fulfill({status:503});
    assert.equal(req.headers().authorization,'Bearer test-login');
    if (req.method() === 'POST') posts.push(url.pathname);
    return route.fulfill({json:url.pathname === '/v1/admin/state' ? {tasks:{running:1,pending:1,suspended:1}, approvals:{pending:1}} : {grant:null,running:true}});
  });
  await page.addInitScript({content:script});
  await page.goto(origin+'/web/');
  await page.evaluate(() => {
    const text = document.createElement('div');
    text.className = 'markdown-body';
    text.innerHTML = '<a href="https://example.org/doc?v=2&amp;lang=zh#part"><strong>文档</strong></a>';
    document.body.appendChild(text);
  });
  await page.locator('.markdown-body strong').click();
  await page.locator('.markdown-body a').press('Enter');
  await page.locator('.markdown-body a').click({button:'middle'});
  assert.deepEqual(calls.filter(([name]) => name === 'desktop_open_link'),
    Array(3).fill(['desktop_open_link', {url:'https://example.org/doc?v=2&lang=zh#part'}]));
  assert.equal(page.url(), origin + '/web/');
  await page.evaluate(async () => {
    const timeout = AbortSignal.timeout;
    window.timeouts = [];
    AbortSignal.timeout = ms => { window.timeouts.push(ms); return timeout(ms); };
    await window.clonothDesktop.poll(0);
    await window.clonothDesktop.poll(17);
    AbortSignal.timeout = timeout;
  });
  assert.deepEqual(await page.evaluate(() => window.timeouts), [5000, 5000, 2200, 2200]);
  assert.deepEqual(calls.at(-1),['desktop_status',{status,request:17,stopFailed:false}]);
  await page.evaluate(() => window.clonothDesktop.downloads(2, 45, 49152, 109226));
  assert.deepEqual(calls.at(-1), ['desktop_downloads', {count:2,percent:45,received:49152,total:109226}]);
  await page.evaluate(() => window.clonothDesktop.downloads(0, null, 0));
  assert.deepEqual(calls.at(-1), ['desktop_downloads', {count:0,percent:null,received:0,total:0}]);
  await page.keyboard.press('Control+Shift+N');
  assert.deepEqual(calls.at(-1), ['desktop_connect', {origin:null}]);
  await page.click('[data-desktop-settings]');
  assert.equal(calls.at(-1)[0],'desktop_settings');
  await page.evaluate(() => window.clonothDesktop.stop());
  assert.deepEqual(posts,['/v1/plugins/computer_use/revoke','/v1/plugins/computer_use/stop']);
  await page.evaluate(() => {
    const n = new Notification('Clonoth',{body:'等待审批',tag:'clonoth:private-id'});
    n.onclick = () => {window.clicked = true; n.close();};
  });
  const notice = calls.find(([cmd]) => cmd === 'desktop_notice')[1];
  assert.equal(notice.kind,'approval');
  assert.doesNotMatch(JSON.stringify(calls),/test-login|private-id/);
  await page.evaluate(id => window.clonothDesktop.activate(id),notice.id);
  assert.equal(await page.evaluate(() => window.clicked),true);
  await page.evaluate(() => {
    window.clonothDesktop.configure(false);
    window.taskbarOnly = new window.clonothDesktop.Notice('Clonoth', {
      tag:'clonoth:one', body:'等待你的回复', data:{ kind:'ask', session:'one', clonothEvent:'e47' },
    });
  });
  const flash = calls.at(-1)[1];
  assert.deepEqual(flash, {kind:'ask', session:'one', eventKey:'e47', id:flash.id});
  await page.evaluate(() => window.taskbarOnly.close());
  assert.deepEqual(calls.at(-1), ['desktop_notice', {kind:'clear',id:flash.id}]);
  offline = true;
  await page.evaluate(() => window.clonothDesktop.poll(18));
  assert.equal(calls.at(-1)[1].status.service,'offline');
  await page.evaluate(() => {localStorage.clear(); return window.clonothDesktop.poll(19);});
  assert.equal(calls.at(-1)[1].status.service,'locked');
  await page.close();
  console.log('PASS desktop bridge, CU, notifications and missing status');
}

async function remoteBridge(browser) {
  const origin = 'http://tauri.localhost';
  const server = 'https://clonoth.example.org';
  const page = await browser.newPage();
  const calls = [], requests = [];
  const script = fs.readFileSync(path.join(__dirname, 'src/desktop.js'), 'utf8')
    .replace('__ORIGIN__', origin).replace('__SERVER_JSON__', JSON.stringify(server));
  await page.exposeFunction('invoke', (cmd, args) => { calls.push([cmd, args]); return true; });
  await page.addInitScript({content:script});
  await page.addInitScript(server => {
    window.__TAURI_INTERNALS__ = { invoke: window.invoke };
    localStorage.setItem('clonoth_admin_token', 'local-login');
    localStorage.setItem('clonoth_admin_token:' + server, 'remote-login');
  }, server);
  await page.route('**/*', route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname === '/') return route.fulfill({contentType:'text/html', body:'<body></body>'});
    if (!url.pathname.startsWith('/v1/')) return route.abort();
    const headers = {'Access-Control-Allow-Origin':origin, 'Access-Control-Allow-Headers':'authorization'};
    if (req.method() === 'OPTIONS') return route.fulfill({status:204, headers});
    assert.equal(req.method(), 'GET');
    assert.equal(url.origin, server);
    assert.equal(req.headers().authorization, 'Bearer remote-login');
    requests.push(url.pathname);
    return route.fulfill({headers, json:url.pathname === '/v1/admin/state'
      ? {tasks:{running:1,pending:1,suspended:1}, approvals:{pending:1}}
      : {grant:{}, running:true}});
  });
  await page.goto(origin);
  assert.equal(await page.evaluate(() => window.__CLONOTH_DESKTOP_SERVER__), server);
  await page.evaluate(() => window.clonothDesktop.poll(20));
  assert.deepEqual(calls.at(-1), ['desktop_status',{status:{...status, local:false, granted:true},request:20,stopFailed:false}]);
  const count = requests.length;
  await page.evaluate(() => window.clonothDesktop.stop());
  assert.equal(requests.length, count);
  await page.evaluate(() => window.clonothDesktop.connect(''));
  assert.deepEqual(calls.at(-1), ['desktop_connect', {origin:''}]);
  assert.doesNotMatch(JSON.stringify(calls), /local-login|remote-login/);
  await page.goto(server);
  assert.equal(await page.evaluate(() => window.clonothDesktop), undefined);
  await page.close();
  console.log('PASS embedded remote bridge, scoped credentials, local CU boundary and switch');
}

(async () => {
  const browser = await chromium.launch(options);
  try {
    for (const scale of [1,1.25,1.5,2]) await panel(browser, scale);
    await bridge(browser);
    await remoteBridge(browser);
  }
  finally { await browser.close(); }
})().catch(error => {console.error(error); process.exitCode = 1;});
