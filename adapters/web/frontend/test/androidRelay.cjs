// Invoked by tests/test_remote_workers.py with a throwaway local workerd instance.
// The test process receives its temporary credential over stdin, not in argv.
const { chromium } = require('playwright-core');
const { build } = require('esbuild');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');

async function run() {
  const config = JSON.parse(readFileSync(0, 'utf8'));
  const relay = await build({ entryPoints: [path.resolve(__dirname, '../src/androidRelay.ts')],
    bundle: true, platform: 'browser', globalName: 'WorkerRelay', target: 'es2021', write: false });
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium' });
  try {
    const page = await browser.newPage();
    // Use the live test server. A page served via route.fulfill has no peer IP
    // and Chromium can block it from reaching the loopback relay.
    assert.match(config.site, /^http:\/\/127\.0\.0\.1:\d+$/);
    await page.goto(`${config.site}/v1/health`);
    await page.addScriptTag({ content: relay.outputFiles[0].text });
    const result = await page.evaluate(async ({ target, token, hello }) => {
      const queue = [];
      let notify;
      window.WorkerPort = { postMessage(raw) { queue.push(JSON.parse(raw)); notify?.(); } };
      async function next() {
        if (!queue.length) await new Promise((resolve, reject) => {
          const timer = setTimeout(() => reject(new Error('Worker relay timeout')), 8000);
          notify = () => { clearTimeout(timer); resolve(); };
        });
        return queue.shift();
      }
      const ready = async (key) => {
        await WorkerRelay.start(target, key);
        if ((await next()).event !== 'open') throw Error('Worker admission failed');
        WorkerRelay.send(hello);
        const ack = (await next()).data;
        if (ack?.type !== 'hello_ack' || !ack.accepted) throw Error('Invalid hello ack');
        return ack;
      };
      const first = await ready(token);
      if (!first.device_token?.startsWith('cln_dev_')) throw Error('No issued credential');
      WorkerRelay.close();
      if ((await next()).event !== 'close') throw Error('No close');
      const second = await ready(first.device_token);
      WorkerRelay.send({ type: 'heartbeat', running_calls: 0, padding: '测'.repeat(25000) });
      const reply = await next();
      WorkerRelay.close();
      return !second.device_token && second.connection_id !== first.connection_id && reply.data?.type === 'heartbeat_ack';
    }, config);
    assert.ok(result);
  } finally { await browser.close(); }
}
if (process.argv[2] === '--local-relay') run().catch(e => { console.error(e.message); process.exitCode = 1; });
