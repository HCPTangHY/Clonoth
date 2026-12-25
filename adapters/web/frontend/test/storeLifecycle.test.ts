// [2026-10-02] 真实 store 的登出/重登生命周期检查（Web 登出并发修复的回归用例）。
// Why: 前一版只有纯函数级的离线断言，没有覆盖「resetState 正在被调用时还有请求在飞」
// 这一条真实链路——它是登出后旧会话重新出现在侧边栏、事件泵重启、子会话历史回填的根因。
// How: 装一套假的浏览器环境（WebSocket / localStorage / window / fetch / setInterval），
// 然后 await import 真实的 zustand store（chatStore），用假后端驱动 loadStartup /
// viewChildSession / resetState 的真实流程。Purpose: 不联网、不用真浏览器、不碰真实 auth，
// 也能验证「登出一次 = 零 socket 零轮询」「重登一次 = 一条 socket + 一个轮询」以及
// reset 之前发出的 startup/parent/child 响应被世代守卫丢弃。
//
// Run（需要 node_modules；复用 Vite 自带的 esbuild，不引入任何依赖）：
//   node_modules/.bin/esbuild test/storeLifecycle.test.ts --bundle --platform=node \
//     --format=esm --outfile=/tmp/clonoth-store-lifecycle.mjs \
//   && node /tmp/clonoth-store-lifecycle.mjs
import assert from 'node:assert/strict';

// ── 假浏览器环境（必须在导入 store 之前装好） ───────────────────────────────

function defineGlobal(name: string, value: unknown): void {
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
}

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];

  /** 仍处于 CONNECTING/OPEN 的 socket，等价于真实浏览器里“还活着”的连接。 */
  static get live(): FakeWebSocket[] {
    return FakeWebSocket.instances.filter((socket) => socket.readyState !== 3);
  }

  url: string;
  readyState = 0;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.readyState = 3;
  }
}

const storage = new Map<string, string>();
const fakeLocalStorage = {
  getItem: (key: string) => (storage.has(key) ? storage.get(key)! : null),
  setItem: (key: string, value: string) => { storage.set(key, String(value)); },
  removeItem: (key: string) => { storage.delete(key); },
  clear: () => { storage.clear(); },
  key: (index: number) => [...storage.keys()][index] ?? null,
  get length() { return storage.size; },
};

const fakeWindow: Record<string, any> = {
  location: { protocol: 'http:', host: 'localhost:5173', origin: 'http://localhost:5173', hash: '' },
  history: {
    replaceState(_state: unknown, _title: string, url: string) {
      fakeWindow.location.hash = url.startsWith('#') ? url : '';
    },
  },
  addEventListener: () => {},
  removeEventListener: () => {},
  setTimeout: (handler: () => void, delay?: number) => setTimeout(handler, delay),
  clearTimeout: (id: ReturnType<typeof setTimeout>) => clearTimeout(id),
};

// 假定时器：真 setInterval 会让脚本挂 30 秒，这里只登记句柄，用来断言“恰有一个轮询”。
const intervals = new Map<number, () => void>();
let nextIntervalId = 1;
defineGlobal('setInterval', (handler: () => void) => {
  const id = nextIntervalId++;
  intervals.set(id, handler);
  return id;
});
defineGlobal('clearInterval', (id: number) => { intervals.delete(id); });

type StubResponse = {
  ok: boolean;
  status: number;
  headers: { get: (name: string) => string | null };
  json: () => Promise<unknown>;
  text: () => Promise<string>;
  blob: () => Promise<unknown>;
};

function json(body: unknown, status = 200): StubResponse {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => 'application/json' },
    json: async () => body,
    text: async () => JSON.stringify(body),
    blob: async () => body,
  };
}

type FetchHandler = (url: string, init?: RequestInit) => StubResponse | Promise<StubResponse>;

const sessionRow = (sessionId: string) => ({
  session_id: sessionId,
  conversation_key: `web:${sessionId}`,
  channel: 'web',
  created_at: '2026-10-02T00:00:00Z',
  updated_at: '2026-10-02T00:00:00Z',
});

// 默认后端：所有读接口都返回“空但合法”的响应，单个用例只覆盖自己关心的那一条。
const defaultHandler: FetchHandler = (url) => {
  if (url.startsWith('/v1/sessions?')) return json([]);
  if (url.includes('/history')) return json({ messages: [], total: 0, has_more: false });
  if (url.includes('/context_window')) {
    return json({
      session_id: 's', prompt_tokens: 0, effective_tokens: 1, compact_threshold: 100,
      utilization: 0.01, source: 'test', message_count: 0,
    });
  }
  if (url.includes('/children')) return json([]);
  if (url.includes('/pending_approvals')) return json([]);
  if (url.includes('/running_tasks')) return json({ tasks: [] });
  return json({});
};

const requests: string[] = [];
let handler: FetchHandler = defaultHandler;

defineGlobal('fetch', (input: unknown, init?: RequestInit) => {
  const url = typeof input === 'string'
    ? input
    : input instanceof URL
      ? input.href
      : String((input as { url?: string })?.url ?? '');
  requests.push(url);
  return Promise.resolve().then(() => handler(url, init));
});

defineGlobal('window', fakeWindow);
defineGlobal('localStorage', fakeLocalStorage);
defineGlobal('WebSocket', FakeWebSocket);

// ── 真实 store（在假环境装好之后才求值） ────────────────────────────────────

// pluginsStore 与 pluginRuntime 互相引用（pluginsStore 在模块顶层订阅 plugin 事件）。
// esbuild 的单文件 bundle 里循环依赖的初始化顺序由“第一个被访问的模块”决定：从
// chatStore 进入会让 pluginsStore 在 pluginRuntime 的事件总线建立之前订阅而抛错。
// 浏览器里也是 pluginsStore 先完成（它持有订阅），这里显式复现同样的顺序，
// 只影响测试的加载顺序，不改变任何生产代码语义。
await import('../src/store/pluginsStore');
const { useChatStore, ensureComposerSession } = await import('../src/store/chatStore');
const { useSettingsStore } = await import('../src/store/settingsStore');

// ── helpers ────────────────────────────────────────────────────────────────

function deferred(): { promise: Promise<void>; resolve: () => void } {
  let release!: () => void;
  const promise = new Promise<void>((resolve) => { release = resolve; });
  return { promise, resolve: release };
}

/** 让出若干轮事件循环：真实的 loadStartup 会串起多个 await 的 HTTP 往返。 */
async function flush(rounds = 16): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise<void>((resolve) => setImmediate(resolve));
  }
}

const sessionScans = () => requests.filter((url) => url.startsWith('/v1/sessions?')).length;
const liveIntervals = () => intervals.size;
const resetEnvironment = (): void => {
  useChatStore.getState().resetState();
  FakeWebSocket.instances.length = 0;
  intervals.clear();
  requests.length = 0;
  storage.clear();
  useSettingsStore.getState().setAvailableNodes([{ id: 'demo', type: 'ai', switchable: true }]);
  handler = defaultHandler;
  fakeWindow.location.hash = '';
};

const checks: Array<[string, () => void | Promise<void>]> = [];
const check = (name: string, run: () => void | Promise<void>) => checks.push([name, run]);

// ── cases ──────────────────────────────────────────────────────────────────

check('logout then relogin leaves zero sockets, then exactly one socket and one poll timer', async () => {
  resetEnvironment();
  handler = (url) => (url.startsWith('/v1/sessions?') ? json([sessionRow('sess-1')]) : defaultHandler(url));

  // 首次登录（MainApp 挂载 → loadStartup）
  useChatStore.getState().loadStartup();
  await flush();
  let state = useChatStore.getState();
  assert.deepEqual(state.conversations.map((conversation) => conversation.id), ['sess-1']);
  assert.equal(state.activeConversationId, 'sess-1');
  assert.equal(FakeWebSocket.live.length, 1);
  assert.equal(liveIntervals(), 1);

  // 登出（GeneralSettingsPage → resetState）
  useChatStore.getState().resetState();
  state = useChatStore.getState();
  assert.deepEqual(state.conversations, []);
  assert.deepEqual(state.childSessionMessages, {});
  assert.equal(state.activeConversationId, null);
  assert.equal(FakeWebSocket.live.length, 0);
  assert.equal(liveIntervals(), 0);

  // 重新登录：重新拉列表，并只建立一条连接 + 一个轮询
  requests.length = 0;
  useChatStore.getState().loadStartup();
  await flush();
  state = useChatStore.getState();
  assert.deepEqual(state.conversations.map((conversation) => conversation.id), ['sess-1']);
  assert.equal(sessionScans(), 1);
  assert.equal(FakeWebSocket.live.length, 1);
  assert.equal(FakeWebSocket.instances.length, 2);
  assert.equal(liveIntervals(), 1);
});

check('repeated loadStartup is idempotent (one scan, one socket, one poll timer)', async () => {
  resetEnvironment();
  handler = (url) => (url.startsWith('/v1/sessions?') ? json([sessionRow('sess-1')]) : defaultHandler(url));

  useChatStore.getState().loadStartup();
  useChatStore.getState().loadStartup();
  useChatStore.getState().loadStartup();
  await flush();

  assert.equal(sessionScans(), 1);
  assert.equal(FakeWebSocket.instances.length, 1);
  assert.equal(liveIntervals(), 1);
  assert.deepEqual(useChatStore.getState().conversations.map((conversation) => conversation.id), ['sess-1']);
});

check('a startup response that lands after logout cannot write sessions or restart the pump', async () => {
  resetEnvironment();
  const gate = deferred();
  handler = async (url) => {
    if (url.startsWith('/v1/sessions?')) {
      await gate.promise;
      return json([sessionRow('stale-session')]);
    }
    return defaultHandler(url);
  };

  useChatStore.getState().loadStartup();
  await flush();
  assert.equal(sessionScans(), 1);
  // 列表还没回来：事件泵尚未启动。
  assert.equal(FakeWebSocket.instances.length, 0);

  useChatStore.getState().resetState();
  assert.equal(FakeWebSocket.live.length, 0);
  assert.equal(liveIntervals(), 0);

  gate.resolve();
  await flush();

  const state = useChatStore.getState();
  assert.deepEqual(state.conversations, []);
  assert.equal(state.activeConversationId, null);
  assert.equal(FakeWebSocket.instances.length, 0);
  assert.equal(liveIntervals(), 0);
});

check('parent history that lands after logout cannot refill the cleared store', async () => {
  resetEnvironment();
  const gate = deferred();
  let historyRequests = 0;
  handler = async (url) => {
    if (url.startsWith('/v1/sessions?')) return json([sessionRow('sess-1')]);
    if (url.includes('/sessions/sess-1/history')) {
      historyRequests += 1;
      await gate.promise;
      return json({
        messages: [{
          id: 'm1', role: 'assistant', content: '上一个账号的消息', created_at: '2026-10-02T00:00:00Z',
        }],
        total: 1,
        has_more: false,
      });
    }
    return defaultHandler(url);
  };

  useChatStore.getState().loadStartup();
  await flush();
  // 列表已落库、事件泵已建立，历史第一页还在飞。
  assert.equal(FakeWebSocket.live.length, 1);
  assert.equal(historyRequests, 1);

  useChatStore.getState().resetState();
  gate.resolve();
  await flush();

  const state = useChatStore.getState();
  assert.deepEqual(state.conversations, []);
  assert.deepEqual(state.messagesById, {});
  assert.deepEqual(state.messageOrderByConversation, {});
  assert.equal(state.activeConversationId, null);
});

check('context usage and running tasks arriving after logout cannot repopulate state', async () => {
  resetEnvironment();
  const { loadContextUsageIntoStore, restoreGeneratingStateFromBackend } = await import('../src/store/sessionRecovery');
  const gate = deferred();
  handler = async (url) => {
    if (url.includes('/context_window')) {
      await gate.promise;
      return defaultHandler(url);
    }
    if (url.includes('/running_tasks')) {
      await gate.promise;
      return json({ tasks: [{ task_id: 'old-task', is_user_entry: true }] });
    }
    return defaultHandler(url);
  };
  const contextLoad = loadContextUsageIntoStore('old-session', useChatStore.setState, useChatStore.getState);
  const taskLoad = restoreGeneratingStateFromBackend('old-conv', 'old-session', useChatStore.setState, useChatStore.getState);
  await flush();
  useChatStore.getState().resetState();
  gate.resolve();
  await Promise.all([contextLoad, taskLoad]);
  assert.deepEqual(useChatStore.getState().contextUsageBySession, {});
  assert.deepEqual(useChatStore.getState().generatingBySession, {});
  assert.deepEqual(useChatStore.getState().activeTaskBySession, {});
});

check('network wait follows live tasks across parallel branches, replay, cancellation and recovery', async () => {
  resetEnvironment();
  const { waitingTaskForSession } = await import('../src/store/eventRouting');
  const { restoreGeneratingStateFromBackend } = await import('../src/store/sessionRecovery');
  const { getState, setState } = useChatStore;
  const waiting = (session = 's') => waitingTaskForSession(getState().taskActivities, session);
  const restore = () => restoreGeneratingStateFromBackend('s', 's', setState, getState, { reloadHistory: false });
  const live = { task_id: 'a', is_user_entry: true, status: 'running' };
  handler = (url) => url.startsWith('/v1/sessions?') ? json([sessionRow('s')])
    : url.endsWith('/running_tasks') ? json({ tasks: [live] }) : defaultHandler(url);
  getState().loadStartup();
  await flush();
  const ws = FakeWebSocket.live[0];
  const emit = (seq: number, task: string, type: string, waiting?: boolean, execution = 'current') => {
    FakeWebSocket.live[0].onmessage?.({ data: JSON.stringify({
      type, seq, event_id: `e${seq}`, session_id: 's', ts: '2026-12-17T00:00:00Z',
      payload: { task_id: task, execution_id: execution, node_id: 'main', waiting,
        parent_session_id: 's', branch_session_id: `branch-${task}`, source_inbound_seq: 1 },
    }) });
  };
  emit(1, 'a', 'task_started');
  emit(2, 'b', 'task_started');
  // Synthetic approval replays may have advanced lastSeqBySession beyond any real wire seq.
  setState({ lastSeqBySession: { s: Date.now() } });
  const messages = getState().messagesById;
  emit(3, 'a', 'llm_network_wait', true);
  emit(4, 'b', 'llm_network_wait', true);
  assert.equal(waiting(), 'a');
  assert.equal(waiting('other'), undefined);
  assert.equal(getState().messagesById, messages);
  emit(5, 'b', 'task_completed');
  assert.equal(waiting(), 'a');
  assert.equal(getState().activeTaskBySession.s, 'a');
  emit(6, 'a', 'llm_network_wait', false, 'old');
  assert.equal(waiting(), 'a');
  emit(7, 'a', 'llm_network_wait', false);
  emit(3, 'a', 'llm_network_wait', true);
  assert.equal(waiting(), undefined);
  assert.equal(getState().generatingBySession.s, true);

  const snapshot = () => json({ tasks: [{ ...live, current_phase: 'network_wait' }] });
  handler = snapshot;
  await restore();
  assert.equal(waiting(), 'a');
  handler = () => json({}, 503);
  await restore();
  assert.equal(waiting(), 'a');
  const gate = deferred();
  handler = async () => { await gate.promise; return snapshot(); };
  const stale = restore();
  emit(8, 'a', 'llm_network_wait', false);
  gate.resolve();
  await stale;
  assert.equal(waiting(), undefined);
  emit(9, 'a', 'llm_network_wait', true);
  const { startEventPump } = await import('../src/store/eventPump');
  ws.close();
  ws.onclose?.();
  handler = (url) => url.endsWith('/running_tasks') ? json({ tasks: [live] }) : defaultHandler(url);
  startEventPump(setState, getState);
  FakeWebSocket.live[0].onopen?.();
  await flush();
  assert.equal(waiting(), undefined);
  assert.equal(getState().generatingBySession.s, true);
  emit(10, 'a', 'llm_network_wait', true);
  assert.equal(waiting(), 'a');
  emit(11, 'a', 'task_cancelled');
  assert.equal(waiting(), undefined);
  emit(12, 'c', 'task_started');
  emit(13, 'c', 'llm_network_wait', true);
  assert.equal(waiting(), 'c');
  await getState().cancelCurrentTask();
  assert.equal(waiting(), undefined);
});

check('child history that lands after logout cannot refill childSessionMessages', async () => {
  resetEnvironment();
  const gate = deferred();
  let childHistoryRequests = 0;
  handler = async (url) => {
    if (url.includes('/sessions/child-stale/history')) {
      childHistoryRequests += 1;
      await gate.promise;
      return json({
        messages: [{
          id: 'c1', role: 'assistant', content: '子会话旧输出', created_at: '2026-10-02T00:00:00Z',
        }],
        total: 1,
        has_more: false,
      });
    }
    return defaultHandler(url);
  };

  useChatStore.getState().viewChildSession('child-stale');
  await flush();
  assert.equal(childHistoryRequests, 1);
  // 进入子会话时先落空数组（加载中），此时历史还在飞。
  assert.deepEqual(useChatStore.getState().childSessionMessages['child-stale'], []);

  useChatStore.getState().resetState();
  gate.resolve();
  await flush();

  const state = useChatStore.getState();
  assert.deepEqual(state.childSessionMessages, {});
  assert.deepEqual(state.childSessionEmpty, {});
  assert.deepEqual(state.childSessionLoadFailed, {});
  assert.equal(state.viewingChildSessionId, null);
});

check('a startup that reached no sessions still lets the next login establish one pump', async () => {
  resetEnvironment();
  // 后端不可达：列表请求失败时，loadStartup 仍要建立事件流。
  handler = () => { throw new Error('network down'); };
  useChatStore.getState().loadStartup();
  await flush();
  assert.deepEqual(useChatStore.getState().conversations, []);
  assert.equal(FakeWebSocket.live.length, 1);
  assert.equal(liveIntervals(), 1);

  useChatStore.getState().resetState();
  assert.equal(FakeWebSocket.live.length, 0);
  assert.equal(liveIntervals(), 0);

  // 重试：后端恢复后重新登录，列表与连接都回到正常状态。
  handler = (url) => (url.startsWith('/v1/sessions?') ? json([sessionRow('sess-2')]) : defaultHandler(url));
  useChatStore.getState().loadStartup();
  await flush();
  assert.deepEqual(useChatStore.getState().conversations.map((conversation) => conversation.id), ['sess-2']);
  assert.equal(FakeWebSocket.live.length, 1);
  assert.equal(liveIntervals(), 1);
});

check('session approval reads are isolated, save failure keeps confirmed rules, reset drops stale reads', async () => {
  resetEnvironment();
  const { useSessionApprovalStore } = await import('../src/store/sessionApprovalStore');
  const { compileApprovalPreset } = await import('../src/store/sessionApprovalRules');
  const a = compileApprovalPreset('yolo');
  const b = compileApprovalPreset('manual');
  const gate = deferred();
  handler = async (url, init) => {
    if (init?.method === 'PUT') return json({ detail: 'save rejected' }, 403);
    if (url.endsWith('/A/approval_rules')) await gate.promise;
    return json({ rules: url.includes('/A/') ? a : b, effective_rules: url.includes('/A/') ? a : b, source_session_id: 'source' });
  };
  const pending = useSessionApprovalStore.getState().load('A');
  await useSessionApprovalStore.getState().load('B');
  assert.deepEqual(useSessionApprovalStore.getState().sessions.B.value?.effective_rules, b);
  gate.resolve();
  await pending;
  assert.deepEqual(useSessionApprovalStore.getState().sessions.A.value?.effective_rules, a);
  await useSessionApprovalStore.getState().save('B', a);
  assert.deepEqual(useSessionApprovalStore.getState().sessions.B.value?.effective_rules, b);
  assert.match(useSessionApprovalStore.getState().sessions.B.error, /403/);
  const late = deferred();
  handler = async () => { await late.promise; return json({ rules: a, effective_rules: a, source_session_id: 'A' }); };
  const read = useSessionApprovalStore.getState().load('A');
  useSessionApprovalStore.getState().reset();
  late.resolve(); await read;
  assert.deepEqual(useSessionApprovalStore.getState().sessions, {});
});

check('new chats validate preferences, ignore list order and never reuse another session’s node', async () => {
  resetEnvironment();
  const settings = useSettingsStore.getState;
  const nodes = [
    { id: 'ide.goal_reviewer', type: 'ai', switchable: false },
    { id: 'other', type: 'ai', switchable: true, delegate_targets: ['child'] },
    { id: 'child', type: 'ai', switchable: true },
    { id: 'assistant', type: 'ai', switchable: true },
  ];
  const key = 'clonoth_entry_node';
  storage.set(key, 'ide.goal_reviewer');
  settings().setAvailableNodes(nodes);
  assert.deepEqual(settings().availableNodes.map(n => n.id), ['other', 'child', 'assistant']);
  assert.equal(settings().entryNodeId, '');
  assert.equal(storage.has(key), false);
  settings().setActiveNode('ide.goal_reviewer');
  const sent: Record<string, unknown>[] = [];
  handler = (url, init) => {
    if (url !== '/v1/inbound') return defaultHandler(url);
    const body = JSON.parse(String(init?.body));
    sent.push(body);
    return json({ session_id: body.conversation_key, inbound_seq: sent.length, accepted: true });
  };
  const chat = useChatStore.getState;
  await assert.rejects(chat().sendMessage('no choice'), /请先选择/);
  assert.equal(sent.length, 0);
  settings().setAvailableNodes([nodes[0], nodes[1]]);
  assert.equal(settings().entryNodeId, 'other');
  await chat().sendMessage('single eligible node');
  assert.equal(sent[0].entry_node_id, 'other');
  settings().setAvailableNodes(nodes);
  assert.equal(settings().entryNodeId, '');
  await chat().sendMessage('existing session without preference');
  assert.equal('entry_node_id' in sent[1], false);
  settings().setEntryNodeId('other');
  settings().setAvailableNodes([...nodes].reverse());
  assert.equal(settings().entryNodeId, 'other');
  assert.equal(storage.get(key), 'other');
  await chat().sendMessage('initialization hint for existing session');
  assert.equal(sent[2].entry_node_id, 'other');
  chat().createConversation();
  settings().setPendingEntryNodeId('assistant');
  await chat().sendMessage('one chat only');
  assert.equal(sent[3].entry_node_id, 'assistant');
  assert.equal(settings().pendingEntryNodeId, '');
  chat().createConversation();
  await chat().sendMessage('saved preference');
  assert.equal(sent[4].entry_node_id, 'other');
  settings().setEntryNodeId('');
  settings().setAvailableNodes(nodes);
  assert.equal(storage.has(key), false);
  assert.equal(settings().entryNodeId, '');
  await settings().setAdminToken(null);
  resetEnvironment();
});

check('pre-created composer sessions bind at creation, never via a forced switch', async () => {
  resetEnvironment();
  const settings = useSettingsStore.getState;
  settings().setAvailableNodes([{ id: 'a', type: 'ai', switchable: true }, { id: 'b', type: 'ai', switchable: true }]);
  await assert.rejects(ensureComposerSession('draft', () => true), /请先选择/);
  assert.equal(requests.length, 0);
  settings().setEntryNodeId('a');
  settings().setPendingEntryNodeId('b');
  handler = (url, init) => {
    if (url === '/v1/sessions/get_or_create') {
      assert.equal(JSON.parse(String(init?.body)).entry_node_id, 'b');
      return json({ session_id: 'prepared' });
    }
    assert.equal(url, '/v1/sessions/prepared/approval_rules');
    return json({});
  };
  assert.equal(await ensureComposerSession('draft', () => true), 'prepared');
  resetEnvironment();
});

check('temporary sends wait for acceptance, keep navigation and reject an unsuccessful preempt', async () => {
  resetEnvironment();
  const chat = useChatStore.getState;
  useChatStore.setState({ viewingChildSessionId: 'child', viewingChildConversationKey: 'external:child' });
  await assert.rejects(chat().sendMessage('pending lookup'), /只读/);
  useChatStore.setState({ viewingMemberSession: true });
  await assert.rejects(chat().sendMessage('direct member input'), /只读/);
  await assert.rejects(chat().preemptCurrentTask('direct member interrupt'), /只读/);
  useChatStore.setState({ viewingMemberSession: false });
  const gate = deferred();
  handler = async (url, init) => {
    if (url === '/v1/inbound') {
      const body = JSON.parse(String(init?.body));
      assert.equal(body.session_id, 'child');
      assert.equal(body.conversation_key, 'external:child');
      await gate.promise;
      return json({ accepted: true, session_id: 'child', inbound_seq: 101 });
    }
    if (url === '/v1/tasks/t1/preempt') return json({ ok: false });
    return defaultHandler(url);
  };
  const sending = chat().sendMessage('child message');
  await flush();
  assert.equal(chat().isGenerating, false);
  assert.equal(chat().generatingBySession.child, undefined);
  assert.equal(chat().childSessionMessages.child, undefined);
  useChatStore.setState({ viewingChildSessionId: 'other', viewingChildConversationKey: 'external:other' });
  gate.resolve();
  await sending;
  assert.equal(chat().viewingChildSessionId, 'other');
  assert.equal(chat().childSessionMessages.child.length, 1);
  assert.equal(chat().conversations.length, 0);
  assert.equal(chat().isGenerating, false);
  await assert.rejects(chat().preemptCurrentTask('no task'), /任务不可用/);
  useChatStore.setState({ activeTaskBySession: { other: 't1' } });
  await assert.rejects(chat().preemptCurrentTask('not accepted'), /未确认/);
  resetEnvironment();
});

check('logout discards late message receipts without reopening the conversation or socket', async () => {
  resetEnvironment();
  const gate = deferred();
  handler = async url => {
    if (url !== '/v1/inbound') return defaultHandler(url);
    await gate.promise;
    return json({ accepted: true, session_id: 'old', inbound_seq: 123 });
  };
  const sending = useChatStore.getState().sendMessage('old account');
  await flush();
  assert.equal(useChatStore.getState().activeConversationId, null);
  assert.equal(useChatStore.getState().conversations.length, 0);
  useChatStore.getState().resetState();
  gate.resolve();
  await sending;
  assert.equal(useChatStore.getState().conversations.length, 0);
  assert.equal(FakeWebSocket.live.length, 0);
  resetEnvironment();
});

check('first inbound includes sparse defaults but later messages never overwrite session rules', async () => {
  resetEnvironment();
  const { useClientPrefsStore } = await import('../src/store/clientPrefsStore');
  useClientPrefsStore.setState({ approvalLevel: 'smart', autoApproveTools: { search_web: false, read_file: true } });
  const bodies: Record<string, any>[] = [];
  handler = (url, init) => {
    if (url === '/v1/inbound') {
      bodies.push(JSON.parse(String(init?.body)));
      return json({ session_id: 'new-session', inbound_seq: bodies.length, accepted: true });
    }
    if (url.endsWith('/approval_rules')) return json({ rules: null, effective_rules: null, source_session_id: null });
    return defaultHandler(url);
  };
  await useChatStore.getState().sendMessage('first');
  await useChatStore.getState().sendMessage('second');
  assert.equal(bodies.length, 2);
  assert.equal(bodies[0].approval_rules.default_action, 'allow');
  assert.equal(bodies[0].approval_rules.rules.length, 4);
  assert.equal('approval_rules' in bodies[1], false);
  resetEnvironment();
});

check('server titles supersede cache, delayed lists and PUTs; renaming does not reorder or reload the chat', async () => {
  resetEnvironment();
  const { reconcileNotifications } = await import('../src/store/notifications');
  const { getState: get, setState: set } = useChatStore;
  const key = 'clonoth_conversation_titles';
  const cached = JSON.stringify({ 'conv-old': '浏览器旧标题' });
  storage.set(key, cached);
  const rows = [sessionRow('conv-old'), { ...sessionRow('B'), title: '已有标题', title_revision: '9' },
    { ...sessionRow('C'), title: '', title_source: 'new', title_revision: '0' },
    { ...sessionRow('D'), title: '', title_source: 'manual', title_revision: '1' }];
  handler = url => url.startsWith('/v1/sessions?') ? json(rows) : defaultHandler(url);
  get().loadStartup(); await flush();
  const before = get();
  assert.deepEqual(before.conversations.map(c => c.title), ['conv-old', '已有标题', '新对话', '新对话']);
  assert.equal(requests.some(url => url.endsWith('/title')), false);
  const current = () => get().conversations[1];
  const gate = deferred();
  const edit = { session_id: 'B', title: '手动修改', title_source: 'manual', title_revision: '10' };
  handler = async (url, init) => {
    if (url.startsWith('/v1/sessions?')) { await gate.promise; return json(rows); }
    if (url !== '/v1/sessions/B/title') return defaultHandler(url);
    assert.equal(init?.method, 'PUT');
    assert.deepEqual(JSON.parse(String(init?.body)), { title: edit.title });
    await gate.promise;
    return json(edit);
  };
  const delayed = reconcileNotifications(set, get, 'sidebar');
  const saving = get().renameConversation('B', '  手动修改  ');
  await flush();
  assert.equal(current().title, '已有标题');
  const socket = FakeWebSocket.live[0];
  const emit = (title: string, revision: string) => socket.onmessage?.({ data: JSON.stringify({
    type: 'session_title_changed', session_id: 'B', event_id: revision, ts: new Date().toISOString(),
    payload: { ...edit, title, title_revision: revision },
  }) });
  emit('另一个客户端', '11');
  emit('重放旧事件', '9');
  gate.resolve(); await Promise.all([delayed, saving]);
  assert.equal(current().title, '另一个客户端');
  assert.equal(current().updatedAt, before.conversations[1].updatedAt);
  assert.equal(get().messagesById, before.messagesById);
  assert.equal(get().eventLog, before.eventLog);
  handler = () => json({ detail: '保存失败' }, 500);
  await assert.rejects(get().renameConversation('B', '修改失败'), /保存失败/);
  assert.equal(current().title, '另一个客户端');
  handler = () => json({ ...edit, title_revision: '12' });
  await get().renameConversation('B', '手动修改');
  assert.equal(current().title, '手动修改');
  handler = () => json(rows.map(row => row.session_id === 'B' ? { ...row, title: '重连后', title_revision: '13' } : row));
  await reconcileNotifications(set, get);
  assert.equal(current().title, '重连后');
  assert.equal(storage.get(key), cached);
  resetEnvironment();
});

check('a title event preceding the first inbound response is applied to the accepted Web session only', async () => {
  resetEnvironment();
  const get = useChatStore.getState;
  get().loadStartup(); await flush();
  const gate = deferred();
  handler = async url => {
    if (url !== '/v1/inbound') return defaultHandler(url);
    await gate.promise;
    return json({ accepted: true, session_id: 'new-sid', inbound_seq: 42, title: '旧值', title_revision: '1' });
  };
  const sending = get().sendMessage('不应由客户端截取');
  await flush();
  for (const sid of ['unknown', 'new-sid']) {
    FakeWebSocket.live[0].onmessage?.({ data: JSON.stringify({
      type: 'session_title_changed', session_id: sid, event_id: sid, seq: 31,
      payload: { session_id: sid, title: `已生成：${sid}`, title_revision: '2', title_source: 'model' },
    }) });
  }
  assert.equal(get().conversations.length, 0);
  gate.resolve(); await sending;
  assert.deepEqual(get().conversations.map(c => c.title), ['已生成：new-sid']);
  resetEnvironment();
});

check('sidebar polling merges only complete Web snapshots and does not reload history or delete on the server', async () => {
  resetEnvironment();
  const { reconcileNotifications } = await import('../src/store/notifications');
  const { getState: get, setState: set } = useChatStore;
  const poll = () => reconcileNotifications(set, get, 'sidebar');
  const rows = ['A', 'B', 'C'].map(sessionRow);
  handler = url => url.startsWith('/v1/sessions?') ? json(rows) : defaultHandler(url);
  get().loadStartup(); await flush();
  requests.length = 0;
  const initial = get();
  await poll();
  assert.equal(get(), initial);
  handler = () => json([], 503);
  await poll();
  handler = url => url.includes('offset=200') ? json([], 502)
    : json(Array.from({ length: 200 }, (_, i) => sessionRow('new' + i)));
  await poll();
  assert.equal(get(), initial);
  const updated_at = '2026-10-03T00:00:00Z';
  handler = () => json([rows[0], { ...rows[1], updated_at, workspace_name: 'work' }, sessionRow('D'),
    { ...sessionRow('child'), parent_session_id: 'A' }, sessionRow('branch_45')]);
  await poll();
  assert.deepEqual(get().conversations.map(c => c.id), ['B', 'A', 'D']);
  assert.equal(get().conversations[0].workspaceName, 'work');
  assert.equal(get().conversations[1], initial.conversations[0]);
  assert.equal(get().conversationIdsBySession.C, undefined);
  assert.equal(get().conversationIdsBySession.D, 'D');
  assert.equal(get().activeConversationId, 'A');
  const merged = get();
  await poll();
  assert.equal(get(), merged);
  set({ conversations: [...get().conversations, { id: 'draft', title: 'draft', sessionId: '', updatedAt: updated_at }] });
  handler = () => json([]);
  await poll();
  assert.deepEqual(get().conversations.map(c => c.id), ['A', 'draft']);
  assert.ok(requests.every(url => url.startsWith('/v1/sessions?')
    && new URL(url, 'http://localhost').searchParams.get('channel') === 'web'));
});

check('sidebar polls do not overlap, undo live changes or cross logout', async () => {
  resetEnvironment();
  const { reconcileNotifications } = await import('../src/store/notifications');
  const { getState: get, setState: set } = useChatStore;
  const poll = () => reconcileNotifications(set, get, 'sidebar');
  const rows = ['A', 'B'].map(sessionRow);
  handler = url => url.startsWith('/v1/sessions?') ? json(rows) : defaultHandler(url);
  get().loadStartup(); await flush();
  const gate = deferred();
  handler = async () => { await gate.promise; return json(rows); };
  const first = poll();
  await poll();
  assert.equal(sessionScans(), 2);
  const updatedAt = '2026-10-04T00:00:00Z';
  set({ conversations: [{ ...get().conversations[0], workspaceName: 'live', updatedAt },
    { id: 'local', sessionId: 'local', title: 'local', updatedAt }] });
  gate.resolve(); await first;
  assert.deepEqual(get().conversations.map(c => c.id), ['A', 'local']);
  assert.equal(get().conversations[0].workspaceName, 'live');
  assert.equal(get().conversations[0].updatedAt, updatedAt);
  const late = deferred();
  handler = async () => { await late.promise; return json(rows); };
  const last = poll();
  get().resetState();
  late.resolve(); await last;
  assert.deepEqual(get().conversations, []);
});

check('notification recovery, delivery before read, approval priority and cross-device read', async () => {
  resetEnvironment();
  const { unreadCount, readableSeq, unreadKind, desktopEnabled } = await import('../src/store/notifications');
  const row = { last_notification_seq: 5, last_read_seq: 0, last_notification_type: 'finish',
    pending_approvals: 0, last_notification_at: '' };
  handler = (url) => {
    if (url.startsWith('/v1/sessions?')) return json([{ ...sessionRow('A'), notification: row }, sessionRow('B')]);
    if (url.endsWith('/notification')) return json({ ...row, last_read_seq: 8 });
    return defaultHandler(url);
  };
  useChatStore.getState().loadStartup(); await flush();
  const get = useChatStore.getState;
  const socket = FakeWebSocket.live[0];
  const emit = (type: string, payload: object, id: string) => socket.onmessage?.({ data: JSON.stringify({
    type, payload, session_id: 'A', event_id: id, seq: 8, ts: new Date().toISOString(),
  }) });
  assert.equal(desktopEnabled(), false);
  assert.equal(unreadCount(get()), 1);
  assert.equal(readableSeq(get(), 'A'), 0); // Empty history must not clear an offline result.
  emit('outbound_message', { action_type: 'finish', text: 'answer', task_id: 'T' }, 'reply');
  emit('session_notification', { cause: 'finish', notification_seq: 8, source_id: 'reply' }, 'notice');
  assert.equal(readableSeq(get(), 'A'), 8);
  useChatStore.setState({ viewingChildSessionId: 'child' });
  assert.equal(readableSeq(get(), 'A'), 0);
  useChatStore.setState({ viewingChildSessionId: null });
  emit('session_notification', { cause: 'approval', pending_approvals: 1 }, 'approval');
  emit('session_notification', { cause: 'read' }, 'read'); await flush();
  assert.equal(readableSeq(get(), 'A'), 0);
  assert.equal(unreadKind(get().notifications.A), 'approval');
  emit('session_notification', { cause: 'decided', pending_approvals: 0 }, 'decision');
  assert.equal(unreadCount(get()), 0);
  emit('session_notification', { cause: 'finish', notification_seq: 8, source_id: 'reply' }, 'duplicate');
  assert.equal(unreadCount(get()), 0);
  resetEnvironment();
  assert.deepEqual(get().notifications, {});
});

// ── runner ────────────────────────────────────────────────────────────────

let failed = 0;
for (const [name, run] of checks) {
  try {
    await run();
    console.log(`ok   ${name}`);
  } catch (error) {
    failed += 1;
    console.error(`FAIL ${name}\n     ${error instanceof Error ? error.message : String(error)}`);
  }
}
console.log(failed === 0 ? `ALL ${checks.length} CHECKS PASSED` : `${failed} of ${checks.length} CHECKS FAILED`);
if (failed > 0) process.exitCode = 1;
