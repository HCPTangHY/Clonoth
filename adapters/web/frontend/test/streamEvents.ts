// Bundle as an ESM entry like storeLifecycle.test.ts. All events are local.
import assert from 'node:assert/strict';
import type { SupervisorEvent } from '../src/types/chat';
import { createInitialChatState, reduceChatEvent } from '../src/store/eventReducer';
import { selectEventLog } from '../src/store/eventSelectors';
import { MAX_EVENT_LOG, MAX_PROCESSED_IDS } from '../src/store/eventReducerShared';

function event(session: string, seq: number, type: string, payload: Record<string, unknown>): SupervisorEvent {
  return {
    session_id: session, event_id: `ev-${seq}`, seq, type, ts: '2026-12-15T19:00:00Z',
    payload: { conversation_key: `web:${session}`, task_id: 'shared-task', source_inbound_seq: 1, ...payload },
  };
}

// IDs from legacy streams must stay local and bounded without a request id.
let state = createInitialChatState();
for (let i = 0; i < 48; i++) {
  for (const session of ['A', 'B']) {
    const seq = 3 * i + 1;
    const chunk = event(session, seq, 'stream_delta', { type: 'text', content: session });
    state = reduceChatEvent(state, chunk);
    assert.equal(reduceChatEvent(state, chunk), state);
    state = reduceChatEvent(state, event(session, seq + 1, 'stream_delta', { type: 'text', content: '!' }));
    state = reduceChatEvent(state, event(session, seq + 2, 'intermediate_reply', { text: `reply ${i}` }));
  }
}
for (const session of ['A', 'B']) {
  const ids = state.messageOrderByConversation[session];
  assert.equal(ids.length, 48);
  for (const id of ids) {
    assert.ok(id.length < 100);
    const card = state.messagesById[id];
    assert.equal(card.sessionId, session);
    assert.equal(card.completionType, 'reply');
  }
  assert.deepEqual(selectEventLog(state, session, 3).map(row => row.seq), [142, 143, 144]);
}

const giant = '文'.repeat(50_000);
const prior = state;
state = reduceChatEvent(state, event('A', 150, 'tool_call_end', { tool_name: 'writer', summary: giant, result: { giant } }));
const last = state.eventLog[state.eventLog.length - 1];
assert.ok(Buffer.byteLength(last.summary || '') <= 384);
assert.ok(!('payload' in last));
assert.equal(prior.eventLog.length, 288);
assert.equal(prior.processedEventIds[0].size, 88);
for (let seq = 200; seq < 200 + MAX_PROCESSED_IDS + 2; seq++) {
  state = reduceChatEvent(state, event('A', seq, 'debug', {}));
}
assert.equal(state.eventLog.length, MAX_EVENT_LOG);
assert.ok(state.processedEventIds.reduce((sum, page) => sum + page.size, 0) <= MAX_PROCESSED_IDS);
assert.equal(reduceChatEvent(state, event('A', 200 + MAX_PROCESSED_IDS, 'debug', {})), state);

// Drive the real subscription, including the plugin tap and timer teardown.
class FakeSocket {
  static current: FakeSocket;
  readyState = 1;
  onmessage?: (event: { data: string }) => void;
  onclose?: () => void;
  constructor() { FakeSocket.current = this; }
  close() { this.readyState = 3; this.onclose?.(); }
  send() {}
  emit(e: SupervisorEvent) { this.onmessage?.({ data: JSON.stringify(e) }); }
}
const frames = new Map<number, () => void>();
let frameId = 0;
Object.assign(globalThis, {
  WebSocket: FakeSocket,
  requestAnimationFrame: (cb: () => void) => { frames.set(++frameId, cb); return frameId; },
  cancelAnimationFrame: (id: number) => frames.delete(id),
  window: { location: { origin: 'http://localhost:5000', hash: '' }, addEventListener() {}, removeEventListener() {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  fetch: async () => { throw Error('Unexpected network access'); },
});
const { startEventPump, stopEventPump } = await import('../src/store/eventPump');
const { subscribePluginEvent } = await import('../src/store/pluginRuntime');
const { useChatStore: store } = await import('../src/store/chatStore');
const plugins: string[] = [];
const unsubscribe = subscribePluginEvent('stream_delta', payload => plugins.push((payload as { content: string }).content));
let commits = 0;
const detach = store.subscribe(() => { commits++; });
try {
  startEventPump(store.setState, store.getState);
  const ws = FakeSocket.current;
  const first = event('A', 1, 'stream_delta', { type: 'text', content: 'one' });
  commits = 0;
  ws.emit(first);
  ws.emit(event('B', 1, 'stream_delta', { type: 'text', content: 'other' }));
  ws.emit(first);
  ws.emit(event('A', 2, 'stream_delta', { type: 'text', content: ' two' }));
  assert.deepEqual(plugins, ['one', 'other', 'one', ' two']);
  assert.equal(commits, 0);
  assert.equal(frames.size, 1);
  frames.get(frameId)!();
  assert.equal(commits, 1);
  const s = store.getState();
  assert.deepEqual(s.eventLog.map(e => `${e.sessionId}:${e.seq}`), ['A:1', 'B:1', 'A:2']);
  const block = s.messagesById[s.messageOrderByConversation.A[0]].blocks[0];
  assert.ok(block.kind === 'text' && block.text === 'one two');
  const patch = { id: 'call', index: 0, name: 'demo', event: 'tool_call_args_delta' };
  ws.emit(event('A', 3, 'tool_call_delta', { ...patch, delta: '{"p":' }));
  ws.emit(event('A', 4, 'tool_call_delta', { ...patch, delta: '123}' }));
  frames.get(frameId)!();
  const tool = () => Object.values(store.getState().toolExecutionsById)[0];
  assert.equal(tool().argumentsText, '{"p":123}');
  assert.equal(tool().arguments, undefined);
  ws.emit(event('A', 5, 'tool_call_delta', { ...patch, event: 'tool_call_done' }));
  ws.emit(event('A', 6, 'intermediate_reply', { text: 'sent', attachments: [{ path: 'data/attachments/s/example.png' }] }));
  assert.equal(frames.size, 0);
  assert.deepEqual(tool().arguments, { p: 123 });
  const reply = store.getState().messagesById[s.messageOrderByConversation.A[0]];
  assert.equal(reply.attachments?.[0].path, 'data/attachments/s/example.png');
  assert.ok(reply.eventIds.includes('ev-6'));
  ws.emit(event('A', 7, 'stream_delta', { type: 'text', content: 'in flight' }));
  ws.close();
  assert.equal(store.getState().lastSeqBySession.A, 7);
  assert.equal(store.getState().connectionStatus, 'reconnecting');
  startEventPump(store.setState, store.getState);
  FakeSocket.current.emit(event('B', 8, 'stream_delta', { type: 'text', content: 'hidden tab' }));
  await new Promise(resolve => setTimeout(resolve, 100));
  assert.equal(store.getState().lastSeqBySession.B, 8);
  FakeSocket.current.emit(event('A', 9, 'stream_delta', { type: 'text', content: 'late' }));
  const stale = frames.get(frameId)!;
  store.getState().resetState();
  stale();
  assert.equal(store.getState().eventLog.length, 0);
  assert.equal(frames.size, 0);
} finally {
  stopEventPump();
  detach();
  unsubscribe();
}
console.log('Stream batch, replay, attachment, log retention and teardown checks passed');
