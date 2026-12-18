// Run with the same esbuild / Node harness as storeLifecycle.test.ts.
import assert from 'node:assert/strict';

Object.defineProperty(globalThis, 'localStorage', { configurable: true,
  value: { getItem: () => null, setItem() {}, removeItem() {} },
});
Object.assign(globalThis, {
  window: { location: { origin: 'http://127.0.0.1:8765', hash: '' }, innerWidth: 1280, addEventListener() {} },
});
await import('../src/store/pluginsStore');
const { useChatStore } = await import('../src/store/chatStore');
const { useSettingsStore } = await import('../src/store/settingsStore');
const { selectedChat, readChat, sendChat } = await import('../src/pair/chat');
const web = { session_id: 'abc-1', conversation_key: 'web:home', channel: 'web', parent_session_id: '', running: false };
let history: unknown[] = [
  { role: 'user', message_type: 'user_input', content: [{ type: 'text', text: '你好' }, { type: 'image_url', url: 'hidden' }] },
  { role: 'user', message_type: 'dispatch_callback', content: 'hidden' },
  { role: 'assistant', content: 'hidden', tool_calls: [{ name: 'read_file', arguments: { path: 'hidden' } }] },
  { role: 'user', message_type: 'tool_result', content: 'hidden' },
  { role: 'assistant', content: '', thinking: 'hidden', tool_calls: [{ name: 'finish', arguments: { text: '完成', files: 'hidden' } }] },
  { role: 'assistant', content: 'hidden', rejected_draft: true },
];
const sent: Record<string, unknown>[] = [];
globalThis.fetch = async (input, init) => {
  const path = String(input);
  if (path.startsWith('/v1/sessions?')) return Response.json([web]);
  if (path.startsWith('/v1/sessions/abc-1/history?')) return Response.json(history);
  if (path === '/v1/inbound' && init?.method === 'POST') {
    sent.push(JSON.parse(String(init.body)));
    return Response.json({ session_id: 'abc-1', accepted: true, inbound_seq: 5 });
  }
  throw new Error(`Unexpected request ${path}`);
};
const home = { id: 'home', title: '家庭电脑', sessionId: 'abc-1', updatedAt: '' };
useSettingsStore.setState({ isAuthenticated: true });
useChatStore.setState({ conversations: [home], activeConversationId: 'home', viewingChildSessionId: 'child' });
assert.equal(selectedChat(), null);
useChatStore.setState({ viewingChildSessionId: null });
const grant = selectedChat();
assert.ok(grant);
assert.deepEqual(await readChat(grant), { title: '家庭电脑', busy: false, messages: [
  { role: 'user', text: '你好' }, { role: 'assistant', text: '完成' },
] });
history = Array.from({ length: 28 }, (_, i) => ({ role: 'user', content: `item ${i}` }));
assert.equal((await readChat(grant)).messages.length, 20);
history.push({ role: 'assistant', content: '汉'.repeat(20000) }, { role: 'user', content: '\u0001'.repeat(6000) });
const snapshot = await readChat(grant);
assert.ok(Buffer.byteLength(JSON.stringify(snapshot)) < 44 * 1024);
const maySend = () => true;
for (const text of ['', '\n /goal start', '！shell', 'x'.repeat(4097)]) await assert.rejects(sendChat(grant, text, maySend));
web.running = true;
await assert.rejects(sendChat(grant, '忙时拒绝', maySend));
web.running = false;
web.parent_session_id = 'parent';
await assert.rejects(readChat(grant));
web.parent_session_id = '';
web.conversation_key = 'web:elsewhere';
await assert.rejects(sendChat(grant, '会话已变更', maySend));
web.conversation_key = 'web:home';
let authorized = true;
const pending = sendChat(grant, '断线后不得发送', () => authorized);
authorized = false;
await assert.rejects(pending, /连接已断开/);
assert.equal(sent.length, 0);
await sendChat(grant, '下一步', maySend);
assert.equal(sent.length, 1);
assert.equal(sent[0].session_id, web.session_id);
assert.equal(sent[0].conversation_key, web.conversation_key);
assert.equal(sent[0].text, '下一步');
useChatStore.setState({ conversations: [] });
await assert.rejects(readChat(grant));
await assert.rejects(sendChat(grant, '已删除', maySend));
assert.equal(sent.length, 1);
console.log('Paired chat session scope, text projection, payload limits and send checks passed');
