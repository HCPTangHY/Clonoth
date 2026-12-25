// Bundle with the same offline esbuild command as storeLifecycle.test.ts.
import assert from 'node:assert/strict';
import type { StructuredMessage } from '../src/api/supervisorClient';
import { getSessionHistoryPage } from '../src/api/supervisorClient';
import { createInitialChatState, reduceChatEvent } from '../src/store/eventReducer';
import { createStoreBase, type ChatStoreState, type StoreSetter } from '../src/store/chatTypes';
import { hydrateStructuredHistory } from '../src/store/historyHydration';
import {
  invalidateStoreGeneration, loadMoreHistoryIntoStore, loadSessionHistoryIntoStore, resetHistoryPagination,
} from '../src/store/historyLoader';

const stamp = '2026-12-01T00:00:00Z';
const user = (id: string): StructuredMessage => ({ id, role: 'user', content: id, created_at: stamp });
function reply(id: string, path: string, text = 'same'): StructuredMessage {
  return { id, role: 'assistant', content: '', created_at: stamp, llm_request_id: id,
    tool_calls: [{ id: `call-${id}`, name: 'intermediate_reply', arguments: { text, attachment_paths: ['old.png'] } }],
    attachments: [{ path }] };
}
const live = reduceChatEvent(createInitialChatState(), {
  session_id: 's', seq: 1, ts: stamp, event_id: 'e1', type: 'intermediate_reply',
  payload: { conversation_key: 'web:a', text: 'same', llm_request_id: 'first', task_id: 't', attachments: [{ path: 'first.png' }] },
});
const history = [user('initial'), reply('first', 'first.png'), reply('second', 'second.png'), reply('third', 'third.png', '')];
const merged = hydrateStructuredHistory(live, 's', 'a', history, true);
const replayed = hydrateStructuredHistory(merged, 's', 'a', history, true);
const cards = replayed.messageOrderByConversation.a.map(id => replayed.messagesById[id]);
assert.equal(cards[0].role, 'user');
assert.deepEqual(cards.slice(1).map(m => m.attachments?.map(file => file.path)), [['first.png'], ['second.png'], ['third.png']]);
assert.equal(cards[3].completionType, 'reply');
assert.equal(live.messageOrderByConversation.a.length, 1);
const older = history.slice(1, 3).map(m => ({ ...m, llm_request_id: undefined }));
assert.equal(hydrateStructuredHistory(live, 's', 'a', older, true).messageOrderByConversation.a.length, 2);

const fresh = () => ({ ...createInitialChatState(), ...createStoreBase(),
  conversations: [{ id: 'a', sessionId: 's', title: 'A', updatedAt: stamp }], activeConversationId: 'a',
} as ChatStoreState);
let state = fresh();
const get = () => state;
const set: StoreSetter = patch => { state = { ...state, ...(typeof patch === 'function' ? patch(state) : patch) }; };
const page = (messages: StructuredMessage[], total: number, has_more: boolean) => Response.json({ messages, total, has_more });
const read = () => loadSessionHistoryIntoStore('a', 's', set, get);
const more = () => loadMoreHistoryIntoStore(set, get);
let respond: (offset: number) => Promise<Response> | Response = () => new Response(null, { status: 503 });
const offsets: number[] = [];
const originalFetch = globalThis.fetch;
globalThis.fetch = async input => {
  const url = new URL(String(input), 'https://example.invalid');
  if (url.pathname.endsWith('/children')) return Response.json([]);
  const offset = Number(url.searchParams.get('offset'));
  offsets.push(offset);
  return respond(offset);
};
try {
  await read();
  assert.ok(state.historyError);
  assert.equal(state.historyFullyLoaded, false);
  const tool: StructuredMessage = { id: 'tool', role: 'assistant', content: '', created_at: stamp,
    tool_calls: [{ id: 'call_1', name: 'demo' }] };
  const result: StructuredMessage = { id: 'result', role: 'tool', tool_call_id: 'call_1', tool_name: 'demo',
    created_at: stamp, content: 'ok', tool_attachments: [{ path: 'output.png' }] };
  const done: StructuredMessage = { id: 'done', role: 'assistant', content: 'finished', created_at: stamp };
  // Imported rows can display original arguments/text, but only rehomed files are accessible.
  for (const copied of [undefined, [], [{ path: 'copied.png' }]]) {
    const explicit = !!copied?.length;
    const imported = hydrateStructuredHistory(createInitialChatState(), 's', 'a', [
      { ...user('input'), imported: true, attachments: copied && [], content: [
        { type: 'text', text: 'read [Attached file: local | type: text/plain | path: data/attachments/local.txt]' },
        { type: 'image_url', image_url: { url: 'file:///data/attachments/local.png' } },
      ] },
      { ...reply('answer', ''), imported: true, attachments: copied },
      { ...tool, imported: true },
      { ...result, imported: true, attachments: copied, tool_attachments: explicit ? [{ path: 'saved.png' }] : copied,
        content: '{"attachments":["local.txt"]}', tool_result_structured: { attachments: ['private.txt'] } },
      { ...done, imported: true },
    ]);
    const paths = (id: string) => (imported.messagesById[`message:a:history:${id}`].attachments || []).map(a => a.path);
    assert.deepEqual(paths('input'), []);
    assert.deepEqual(paths('answer'), explicit ? ['copied.png'] : []);
    assert.deepEqual(paths('done'), explicit ? ['copied.png', 'saved.png'] : []);
  }
  const inFlight = hydrateStructuredHistory(createInitialChatState(), 's', 'a', [tool]);
  const recovered = hydrateStructuredHistory(inFlight, 's', 'a', [tool, result, done], true);
  assert.equal(recovered.toolExecutionsById[recovered.toolExecutionOrder[0]].status, 'success');
  assert.equal(recovered.messagesById['message:a:history:tool'].status, 'completed');
  assert.equal(recovered.messagesById['message:a:history:done'].attachments?.[0].path, 'output.png');
  respond = () => page([result, done], 4, true);
  await more();
  assert.equal(state.historyError, null);
  respond = () => Response.json({ messages: null });
  await more();
  assert.ok(state.historyError);
  assert.equal(state.historyLoadedCount, 2);
  assert.equal(state.historyFullyLoaded, false);
  respond = () => page([user('start'), tool], 4, false);
  await more();
  assert.deepEqual(offsets, [0, 0, 2, 2]);
  assert.equal(state.historyFullyLoaded, true);
  const tools = Object.values(state.toolExecutionsById);
  assert.equal(tools.length, 1);
  assert.equal(tools[0].status, 'success');
  assert.equal(tools[0].rawInline, 'ok');
  assert.deepEqual(state.messagesById['message:a:history:done'].attachments?.map(a => a.path), ['output.png']);

  // A result can arrive while the server reads an older page. Rebuilding the
  // shared turn must retain the live tool result and the original card.
  for (const withTask of [true, false]) {
    state = { ...fresh(), ...resetHistoryPagination() };
    const metadata = withTask ? { source_task_id: 'task', source_inbound_seq: 17 } : {};
    respond = () => page([{ ...tool, ...metadata, llm_request_id: 'live' }], 2, true);
    await read();
    const id = state.toolExecutionOrder[0];
    let release!: (value: Response) => void;
    respond = () => new Promise(resolve => { release = resolve; });
    const pending = more();
    state = reduceChatEvent(state, {
      session_id: 's', seq: 7, ts: stamp, event_id: 'end-7', type: 'tool_call_end',
      payload: { conversation_key: 'web:a', llm_request_id: 'live', ...(withTask && { task_id: 'task' }),
        tool_name: 'demo', tool_call_id: 'call_1', status: 'success', raw_inline: 'updated' },
    }) as ChatStoreState;
    assert.equal(state.toolExecutionsById[id].status, 'success', 'live result must update the hydrated call');
    release(page([user('start')], 2, false));
    await pending;
    assert.equal(state.toolExecutionsById[id].status, 'success', 'pagination replaced a live result');
    assert.equal(state.toolExecutionsById[id].rawInline, 'updated');
    assert.deepEqual(state.messageOrderByConversation.a, ['message:a:history:start', 'message:a:history:tool']);
    assert.deepEqual(state.toolExecutionOrder, [id]);
  }

  // Delayed results can still arrive after abort (e.g. response body was already read).
  for (const action of ['switch', 'refresh', 'logout']) {
    state = fresh();
    respond = () => page([user('current')], 2, true);
    await read();
    let release!: (value: Response) => void;
    respond = () => new Promise(resolve => { release = resolve; });
    const pending = more();
    if (action === 'logout') invalidateStoreGeneration();
    if (action !== 'refresh') state = { ...fresh(), ...resetHistoryPagination() };
    respond = () => page([user('replacement')], 1, false);
    await read();
    release(page([user('stale')], 2, false));
    await pending;
    assert.deepEqual(state.messageOrderByConversation.a, ['message:a:history:replacement'], action);
    assert.equal(state.historyLoadedCount, 1);
    assert.equal(state.isLoadingMoreHistory, false);
  }
  respond = () => Response.json([user('legacy')]);
  assert.equal((await getSessionHistoryPage('s')).messages[0].id, 'legacy');
  console.log('History paging, retries, stale loads, attachment identity and cross-page tool hydration passed');
} finally {
  globalThis.fetch = originalFetch;
  invalidateStoreGeneration();
}
