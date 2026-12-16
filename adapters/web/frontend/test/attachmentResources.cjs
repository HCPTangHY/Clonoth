// Run from adapters/web/frontend with node --test test/attachmentResources.cjs.
// Build in memory so source, tests and the production build use the same code.
const { test, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { buildSync } = require('esbuild');

const { outputFiles } = buildSync({
  stdin: {
    contents: `
      import { createElement } from 'react';
      import { renderToStaticMarkup } from 'react-dom/server';
      import { AttachmentList } from './components/chat/AttachmentList';
      export const markup = props => renderToStaticMarkup(createElement(AttachmentList, props));
      export * from './components/chat/AttachmentList';
      export * from './components/chat/attachmentResources';
      export { useSettingsStore } from './store/settingsStore';
    `,
    resolveDir: path.resolve(__dirname, '../src'),
  },
  nodePaths: require.resolve.paths('react'),
  bundle: true, platform: 'node', write: false, jsx: 'automatic',
});
const mod = { exports: {} };
new Function('module', 'require', 'window', 'localStorage', outputFiles[0].text)(
  mod, require, { innerWidth: 1280 }, { getItem: () => null },
);
const { readPreview, downloadAttachment, forgetPreview, useSettingsStore, getAttachmentHref, isImageAttachment } = mod.exports;
const originalFetch = global.fetch;
let requests;
const fetchImage = (key, controller = new AbortController()) => readPreview(key, controller.signal);
const response = (size = 10) => ({ ok: true, blob: async () => ({ size }) });

beforeEach(() => {
  requests = [];
  useSettingsStore.setState({ adminToken: 'demo', isAuthenticated: true });
  global.fetch = async (url, options) => { requests.push({ url, ...options }); return response(); };
});
afterEach(() => {
  useSettingsStore.setState({ adminToken: null, isAuthenticated: false });
  global.fetch = originalFetch;
});

test('only runtime copies opt in to the attachment source, preserving session, workspace and external URLs', () => {
  const href = getAttachmentHref({ path: 'file://data/attachments/session/chart #2.png' }, 'a/b');
  assert.equal(href, '/v1/sessions/a%2Fb/file?path=data%2Fattachments%2Fsession%2Fchart%20%232.png&source=attachment');
  assert.equal(getAttachmentHref({ path: 'out/report.zip' }, 's'), '/v1/sessions/s/file?path=out%2Freport.zip');
  for (const url of ['https://example.org/file.pdf', 'blob:composer', 'data:image/png;base64,abc']) {
    assert.equal(getAttachmentHref({ url }, 's'), url);
  }
  assert.equal(isImageAttachment({ type: 'file', name: 'invalid.png' }), false);
  assert.equal(isImageAttachment({ name: 'chart.jpg' }), true);
  assert.equal(isImageAttachment({ name: 'logo.svg' }), false);
  assert.equal(requests.length, 0);
});

test('ordinary files begin as buttons, external links stay direct and composer previews remain removable', () => {
  const html = mod.exports.markup({ sessionId: 's', attachments: [
    { path: 'data/attachments/s/archive.zip', name: 'archive.zip', type: 'file' },
    { url: 'https://example.org/document.pdf', name: 'document.pdf', type: 'file' },
  ] });
  assert.match(html, /<button[^>]*title="archive.zip"/);
  assert.doesNotMatch(html, /href="[^" ]*archive/);
  assert.match(html, /href="https:\/\/example.org\/document.pdf"/);
  const preview = mod.exports.markup({ variant: 'composer', onRemove: () => {}, attachments: [
    { name: 'snapshot.png', url: 'blob:composer', type: 'image' },
  ] });
  assert.match(preview, /src="blob:composer"/);
  assert.match(preview, /aria-label="移除附件 snapshot.png"/);
  assert.equal(requests.length, 0);
});

test('concurrent previews share the transfer and cache the result', async () => {
  const [first, second] = await Promise.all([fetchImage('file'), fetchImage('file')]);
  assert.equal(first, second);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].headers.Authorization, 'Bearer demo');
  assert.equal(requests[0].credentials, 'omit');
  assert.equal(requests[0].redirect, 'error');
  assert.equal(requests[0].cache, 'no-store');
  await fetchImage('file');
  assert.equal(requests.length, 1);
});

test('only request a ticket, reject external destinations and discard stale grants', async () => {
  const controller = new AbortController();
  const send = url => downloadAttachment(url, '文件.zip', controller.signal, () => {});
  await assert.rejects(send('https://example.org/file?path=test'));
  assert.equal(requests.length, 0);
  global.fetch = async (url, options) => {
    assert.equal(url, '/v1/sessions/s/download-ticket?path=out.zip');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers.Authorization, 'Bearer demo');
    assert.equal(options.redirect, 'error');
    assert.deepEqual(JSON.parse(options.body), { name: '文件.zip' });
    useSettingsStore.setState({ adminToken: 'other' });
    return Response.json({ ticket: 'a'.repeat(43) });
  };
  await send('/v1/sessions/s/file?path=out.zip');
  global.fetch = async () => new Response(null, { status: 403 });
  await assert.rejects(send('/v1/sessions/s/file?path=out.zip'), /403/);
});

test('one reader may leave without interrupting another, last reader cancels the shared transport', async () => {
  const first = new AbortController(), second = new AbortController();
  const pending = fetchImage('same', first);
  const other = fetchImage('same', second);
  assert.equal(requests.length, 1);
  first.abort();
  assert.equal(requests[0].signal.aborted, false);
  await assert.rejects(pending, { name: 'AbortError' });
  await other;
  const last = new AbortController();
  const cancelled = fetchImage('pending', last);
  last.abort();
  assert.equal(requests[1].signal.aborted, true);
  await assert.rejects(cancelled, { name: 'AbortError' });
  await fetchImage('pending');
  assert.equal(requests.length, 3);
});

test('credential changes invalidate old previews and reject late responses even when the transport ignores abort', async () => {
  await fetchImage('cached');
  const old = fetchImage('late');
  useSettingsStore.setState({ adminToken: 'replacement' });
  assert.equal(requests[1].signal.aborted, true);
  const next = fetchImage('late');
  await assert.rejects(old, { name: 'AbortError' });
  await next;
  await fetchImage('cached');
  await fetchImage('late');
  assert.equal(requests.length, 4);
  assert.equal(requests[3].headers.Authorization, 'Bearer replacement');
  useSettingsStore.setState({ adminToken: null });
  await assert.rejects(fetchImage('cached'));
  assert.equal(requests.length, 4);
});

test('least recently used image evicted at count or byte limit, oversized images bypass cache', async () => {
  for (let i = 0; i < 32; i++) await fetchImage(String(i));
  await fetchImage('0');
  await fetchImage('32');
  await fetchImage('0');
  await fetchImage('1');
  assert.equal(requests.length, 34);
  global.fetch = async url => { requests.push(url); return response((url === 'large' ? 33 : 17) * 1024 ** 2); };
  for (const key of ['a', 'b', 'b', 'a', 'large', 'large']) await fetchImage(key);
  assert.deepEqual(requests.slice(34), ['a', 'b', 'a', 'large', 'large']);
});

test('transport and decode errors are retryable', async () => {
  global.fetch = async () => requests.push(1) === 1 ? { ok: false, status: 404 } : response();
  await assert.rejects(fetchImage('img'), /404/);
  await fetchImage('img');
  forgetPreview('img');
  await fetchImage('img');
  assert.equal(requests.length, 3);
});
