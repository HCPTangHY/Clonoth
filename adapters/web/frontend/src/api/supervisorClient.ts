// [2026-05-16] Real Supervisor API client — zero mock.
import type { NodeDef, SupervisorEvent } from '../types';

import { apiBase as API, remoteOrigin, serverOrigin, storedToken } from './connection';
import { instanceFetch, instanceSocket, isInstance } from './instance';
import hostAssets from './hostAssets.json';

export function supervisorSocketUrl(origin: string): string {
  const url = new URL('/v1/ws', origin);
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('Clonoth 需要通过本地服务或 HTTPS 页面连接后端');
  }
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return url.href;
}

// ── Helper ──

/**
 * Low-level fetch with auto-injected auth and API prefix.
 * Does NOT throw on !ok — callers decide how to handle errors.
 */
function _fetch(path: string, init?: RequestInit): Promise<Response> {
  const token = getStoredAdminToken();
  if (token) {
    const merged = { ...init };
    merged.headers = { ...authHeaders(token), ...(merged.headers || {}) };
    init = merged;
  }
  return instanceFetch(`${API}${path}`, { ...init, redirect: 'error', credentials: 'omit' });
}

/** Authenticated fetch that throws on non-ok responses. */
async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  const resp = await _fetch(path, init);
  if (!resp.ok) {
    let detail = '';
    try { const j = await resp.json(); detail = j.detail || ''; } catch { /* ignore */ }
    throw new Error(`${resp.status}${detail ? ` ${detail}` : ''}`);
  }
  return resp;
}

function authHeaders(token: string): Record<string, string> {
  return { Authorization: `Bearer ${token}` };
}

/**
 * [2026-06-16] Read stored Admin Token for web-only protected write endpoints.
 * Why: several existing UI helpers do not accept a token parameter, but the backend
 * now requires Admin Token on high-risk web writes. How: read the same localStorage
 * key used by the settings login flow and return an empty string when storage is
 * unavailable. Purpose: authenticated browser sessions keep working without changing
 * every existing call site.
 */
export function getStoredAdminToken(): string {
  try {
    return storedToken() || '';
  } catch {
    return '';
  }
}

/**
 * [AutoC 2026-08-22] Authenticated passthrough for plugin slot scripts.
 * Why: the slot api whitelist cannot anticipate every backend capability a
 * plugin needs; each addition previously required host code and a rebuild.
 * How: expose one request function that injects auth and the /v1 prefix,
 * throwing on non-ok like apiFetch, and return parsed JSON (null when the
 * response has no body). Purpose: plugins reach any endpoint the web UI can
 * reach without host changes.
 */
export async function pluginApiRequest(path: string, init?: RequestInit): Promise<unknown> {
  const resp = await apiFetch(path, init);
  // Session files are opaque bytes even if their extension is JSON or XML.
  // Parsing here would change the contents before an IDE save or download.
  if (/^\/sessions\/[^/?]+\/file(?:\?|$)/.test(path)) return resp.blob();
  // [AutoC 2026-08-24] Parse by content type instead of assuming JSON: the
  // session file endpoint streams raw file bytes (text, images), and plugins
  // rendering previews need the body in its natural shape. JSON stays parsed;
  // text-like bodies come back as strings; everything else is a Blob so the
  // plugin can decide (object URL for images, blob.text() as a fallback).
  const ct = resp.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    try {
      return await resp.json();
    } catch {
      return null;
    }
  }
  if (ct.startsWith('text/') || ct.includes('javascript') || ct.includes('xml') || ct.includes('json')) {
    return resp.text();
  }
  return resp.blob();
}

// ── Attachment upload ──

export interface UploadedAttachment {
  path: string;
  name: string;
  size: number;
  mime_type: string;
  type: 'image' | 'file';
}

export async function uploadAttachment(
  file: File,
  conversationKey: string,
): Promise<UploadedAttachment> {
  const form = new FormData();
  form.append('file', file);
  const resp = await _fetch(
    `/attachments/upload?conversation_key=${encodeURIComponent(conversationKey)}`,
    { method: 'POST', body: form },
  );
  if (!resp.ok) {
    let detail = '';
    try { const j = await resp.json(); detail = j.detail || ''; } catch { /* ignore */ }
    throw new Error(`Upload failed: ${resp.status}${detail ? ` ${detail}` : ''}`);
  }
  return resp.json();
}

import type { SessionApprovalRules, SessionApprovalState } from '../store/sessionApprovalRules';

export async function getSessionApprovalRules(sessionId: string): Promise<SessionApprovalState> {
  const resp = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/approval_rules`, {
    headers: authHeaders(getStoredAdminToken()),
  });
  if (!resp.ok) throw new Error(`读取会话审批规则失败 (${resp.status})`);
  return resp.json();
}

export async function updateSessionApprovalRules(
  sessionId: string, rules: SessionApprovalRules | null,
): Promise<SessionApprovalState> {
  const resp = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/approval_rules`, {
    method: rules === null ? 'DELETE' : 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(getStoredAdminToken()) },
    ...(rules === null ? {} : { body: JSON.stringify(rules) }),
  });
  if (!resp.ok) throw new Error(`保存会话审批规则失败 (${resp.status})`);
  return resp.json();
}

export interface SessionTitleFields {
  title?: string;
  title_source?: string;
  title_revision?: string;
}

export async function updateSessionTitle(sessionId: string, title: string): Promise<SessionTitleFields> {
  const response = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/title`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title }),
    signal: AbortSignal.timeout(30000),
  });
  const row = await response.json();
  if (row?.session_id !== sessionId || typeof row.title !== 'string' || !row.title.trim()) {
    throw new Error('服务器未确认标题变更。');
  }
  return row;
}

export async function regenerateSessionTitle(sessionId: string): Promise<void> {
  const response = await apiFetch('/plugins/session_title/regenerate', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ session_id: sessionId }),
    signal: AbortSignal.timeout(30000),
  });
  if (!(await response.json())?.task_id) throw new Error('服务器未确认生成任务。');
}

// Creates no task. Composer plugins use this before their own API submission.
export async function getOrCreateWebSession(conversationKey: string, entryNodeId: string): Promise<SessionTitleFields & { session_id: string }> {
  return (await apiFetch('/sessions/get_or_create', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ channel: 'web', conversation_key: conversationKey, entry_node_id: entryNodeId }),
  })).json();
}

// ── Inbound (send message) ──

let clientRequestSequence = 0;
/** Request identity, not a credential; also works on non-HTTPS installations. */
export function createClientRequestId(): string {
  return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `web-${Date.now()}-${++clientRequestSequence}-${Math.random().toString(36).slice(2)}`;
}

export async function postInbound(params: {
  conversation_key: string;
  text: string;
  message_id?: string;
  attachments?: any[];
  use_context?: boolean;
  entry_node_id?: string;
  provider_override?: Record<string, unknown> | null;
  approval_rules?: SessionApprovalRules;
  // [AutoC 2026-06-18] Optional direct target session for the System session browser.
  // Why: arbitrary existing sessions cannot always be addressed by web conversation_key.
  // How: include session_id and Admin Token when the temporary session view sends a
  // message. Purpose: operators can talk in the selected session without adding it to
  // the sidebar or accidentally creating a new web session.
  session_id?: string;
}): Promise<SessionTitleFields & { session_id: string; inbound_seq: number; accepted: boolean; handled?: boolean; text?: string }> {
  const token = getStoredAdminToken();
  const requestId = params.message_id || createClientRequestId();
  const resp = await apiFetch('/inbound', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(token ? authHeaders(token) : {}) },
    body: JSON.stringify({
      channel: 'web',
      conversation_key: params.conversation_key,
      message_id: requestId,
      request_id: requestId,
      user_input: true,
      text: params.text,
      attachments: params.attachments ?? [],
      use_context: params.use_context ?? true,
      use_branch: false,
      entry_node_id: params.entry_node_id,
      ...(params.provider_override ? { provider_override: params.provider_override } : {}),
      ...(params.approval_rules ? { approval_rules: params.approval_rules } : {}),
      ...(params.session_id ? { session_id: params.session_id } : {}),
    }),
  });
  return resp.json();
}

// ── WebSocket events ──

// [2026-06-03] Global Supervisor WebSocket replaces per-session polling.
// Why: a browser tab can display several web sessions while more than one task is
// running, so closing or replacing the socket per active session loses events from
// the other sessions. How: keep one long-lived /v1/ws connection and let the store
// route each SupervisorEvent by event.session_id. Purpose: realtime delivery no
// longer depends on the fragile in-memory polling buffer or on the selected chat.
let _globalWs: WebSocket | ReturnType<typeof instanceSocket> | null = null;
let lastSocketActivity = 0;

// The Supervisor sends a ping every 30 seconds on an idle stream. Allow two
// missed heartbeats before replacing a socket the WebView still reports open.
export function needsSocketRecovery(): boolean {
  return !_globalWs || _globalWs.readyState >= 2 || Date.now() - lastSocketActivity > 65_000;
}
let _globalWsReconnectTimer: ReturnType<typeof setTimeout> | null = null;
let _globalWsReconnectDelay = 1000;

export function connectGlobalWS(
  lastSeq: number,
  onEvent: (event: SupervisorEvent) => void,
  onOpen?: () => void,
  onDisconnect?: () => void,
): void {
  // [2026-06-03] Why: loadStartup and sendMessage can both request realtime setup.
  // How: do not open a second socket while one is CONNECTING or OPEN. Purpose:
  // global event delivery stays single-copy while the connection remains long-lived.
  const readyState = _globalWs?.readyState;
  if (readyState === 0 || readyState === 1) {
    return;
  }

  disconnectGlobalWS();

  const _wsToken = getStoredAdminToken();
  const ws = isInstance(remoteOrigin) ? instanceSocket(remoteOrigin, _wsToken)
    : new WebSocket(supervisorSocketUrl(serverOrigin || window.location.origin));
  _globalWs = ws;
  lastSocketActivity = Date.now();

  ws.onopen = () => {
    if (_globalWs !== ws) return;
    lastSocketActivity = Date.now();
    // [2026-06-03] Why: /v1/ws uses a global sequence cursor, unlike the old
    // per-session endpoint. How: authenticate via first-frame JSON before
    // sending the latest known EventLog seq so JWT never leaks into URL logs.
    _globalWsReconnectDelay = 1000;
    if (_wsToken) {
      ws.send(JSON.stringify({ type: 'auth', token: _wsToken }));
    }
    ws.send(JSON.stringify({ last_seq: Math.max(0, lastSeq || 0), notification_sync: true }));
    onOpen?.();
  };

  ws.onmessage = (msgEvent: MessageEvent<string>) => {
    if (_globalWs !== ws) return;
    lastSocketActivity = Date.now();
    try {
      const data = JSON.parse(msgEvent.data);
      if (data.type === 'ping') return;
      onEvent(data as SupervisorEvent);
    } catch {
      // [2026-06-03] Why: the global stream is append-only and should tolerate
      // malformed frames. How: ignore the bad frame only. Purpose: one malformed
      // payload cannot stop future session events.
    }
  };

  ws.onclose = () => {
    if (_globalWs === ws) _globalWs = null;
    onDisconnect?.();
    // [2026-06-03] Reconnect is handled by the store's onDisconnect callback
    // (startGlobalWebSocket). The transport layer only tracks backoff delay.
    _globalWsReconnectDelay = Math.min(_globalWsReconnectDelay * 2, 30000);
  };

  ws.onerror = () => {
    // [2026-06-03] Why: network errors should share the same cleanup and reconnect
    // callback as normal disconnects. How: close the socket and let onclose run.
    // Purpose: the store has one recovery path for long-lived global realtime.
    ws.close();
  };
}

export function disconnectGlobalWS(): void {
  // [2026-06-03] Why: resetState and tests still need an explicit cleanup point.
  // How: clear the pending reconnect marker and close only the global socket.
  // Purpose: ordinary task completion never calls this, but full teardown remains safe.
  if (_globalWsReconnectTimer) { clearTimeout(_globalWsReconnectTimer); _globalWsReconnectTimer = null; }
  if (_globalWs) {
    _globalWs.onclose = null;
    _globalWs.close();
    _globalWs = null;
  }
}

export function connectSessionWS(
  sessionId: string,
  lastSeq: number,
  onEvent: (event: SupervisorEvent) => void,
  onOpen?: () => void,
  onDisconnect?: () => void,
): void {
  // [2026-06-03] Compatibility wrapper. Why: the legacy chatStore still imports the
  // old per-session helper. How: route it through the global WebSocket and filter by
  // session id at the client boundary. Purpose: avoid keeping two WebSocket designs
  // while chatStore has moved to all-session realtime delivery.
  connectGlobalWS(
    lastSeq,
    (event) => { if (event.session_id === sessionId) onEvent(event); },
    onOpen,
    onDisconnect,
  );
}

export function disconnectSessionWS(): void {
  // [2026-06-03] Compatibility wrapper. Why: existing legacy call sites still call
  // disconnectSessionWS during teardown. How: delegate to the global cleanup helper.
  // Purpose: reset paths remain functional without reintroducing per-session sockets.
  disconnectGlobalWS();
}

// ── Health ──

export interface HealthState {
  status: string;
  run_id?: string;
  workspace_root?: string;
  started_at?: string;
  uptime_seconds?: number;
}

export async function checkHealth(signal?: AbortSignal): Promise<HealthState> {
  const resp = await apiFetch('/health', { signal });
  return resp.json();
}

export interface AdminApproval {
  approval_id: string;
  session_id?: string;
  operation: string;
  details?: Record<string, unknown>;
  status?: string;
  fingerprint?: string;
  requested_at?: string;
  decided_at?: string | null;
  decision?: 'allow' | 'deny' | null;
  comment?: string | null;
  tool_call_id?: string | null;
  node_id?: string | null;
  task_id?: string | null;
}

export interface AdminState {
  sessions: number;
  approvals: Record<string, number>;
  tasks: Record<string, number>;
  pending_approvals: AdminApproval[];
  engine_runtime: Record<string, unknown>;
}

export interface ActiveTask {
  task_id: string;
  session_id: string;
  node_id: string | null;
  status: 'running' | 'pending' | 'suspended';
  kind: 'node' | 'tool';
  created_at: string;
  updated_at: string;
  worker_id: string | null;
  caller_task_id: string | null;
  // [AutoC 2026-06-04] Why: the active-task modal should identify work without
  // downloading the full task input. How: mirror the backend's capped preview and
  // explicit cancellation flag. Purpose: UI rows can show context and disable
  // duplicate cancellation requests from typed data.
  input_summary: string;
  cancel_requested: boolean;
  current_phase: string;
  current_detail: string;
}

export interface AdminNode extends NodeDef {
  tool_access?: unknown;
  skills?: unknown;
  source?: 'system' | 'user';
}

export interface AdminTool {
  name: string;
  file?: string;
  description?: string;
  input_schema?: Record<string, unknown>;
  timeout_sec?: number;
  has_spec?: boolean;
}



export interface AdminCreatePayload {
  id: string;
  content: string;
}

async function readRawConfig(path: string, token: string): Promise<string> {
  // [2026-06-02] Shared raw-config reader for the expanded Settings tabs.
  // Why: nodes, tools, skills, MCP clients, schedules, policy, and runtime all expose
  // the same {content:string} shape. How: centralize bearer auth and response
  // unwrapping in one helper. Purpose: page code edits text without duplicating API
  // response handling or accidentally returning the wrapper object.
  const resp = await apiFetch(path, { headers: authHeaders(token), cache: 'no-store' });
  const json = await resp.json();
  if (typeof json.content !== 'string') throw new Error('服务未返回配置内容，请重新读取。');
  return json.content;
}

async function writeRawConfig(path: string, token: string, content: string, previous?: string): Promise<any> {
  // [2026-06-02] Shared raw-config writer for the expanded Settings tabs.
  // Why: every raw editor saves through the same {content:string} backend model. How:
  // send JSON with the admin bearer header in one helper. Purpose: the UI can add new
  // raw-backed pages without reimplementing method, headers, and payload shape.
  const resp = await apiFetch(path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify({ content, previous }),
  });
  return resp.json();
}

const pathPart = (value: string): string => encodeURIComponent(value);

export async function getAdminState(token: string): Promise<AdminState> {
  // [2026-06-01] Fetch the protected Supervisor snapshot for the chat dashboard.
  // Why: the new right rail needs session, approval, task, and engine worker counts.
  // How: call /v1/admin/state with the existing bearer token helper. Purpose: keep
  // dashboard polling inside the API client instead of scattering endpoint strings.
  const resp = await apiFetch('/admin/state', { headers: authHeaders(token) });
  return resp.json();
}

export async function fetchActiveTasks(_token = ''): Promise<ActiveTask[]> {
  // Auth is auto-injected by _fetch from stored token.
  const resp = await _fetch('/admin/tasks/active');
  if (!resp.ok) throw new Error(`Failed to fetch active tasks: ${resp.status}`);
  return resp.json();
}

export async function cancelTask(_adminToken: string, taskId: string): Promise<void> {
  // Auth is auto-injected by _fetch from stored token.
  const resp = await _fetch(`/tasks/${encodeURIComponent(taskId)}/cancel`, {
    method: 'POST',
  });
  if (!resp.ok) throw new Error(`Cancel failed: ${resp.status}`);
}

// ── Async tools (2026-09-02) ──
// Supervisor 影子清单：engine 在启动/完成/失败时上报，重启后 running → lost。
export interface AsyncToolEntry {
  async_id: string;
  tool_name: string;
  session_id: string;
  task_id: string;
  node_id: string;
  worker_id: string;
  args_summary: string;
  upgraded_from: string;
  status: 'running' | 'done' | 'failed' | 'lost';
  cancel_requested?: boolean;
  started_at: string;
  finished_at: string;
  elapsed_sec: number | null;
  error: string;
}

export async function fetchAsyncTools(): Promise<AsyncToolEntry[]> {
  const resp = await _fetch('/admin/async_tools');
  if (!resp.ok) throw new Error(`Failed to fetch async tools: ${resp.status}`);
  return resp.json();
}

export async function cancelAsyncTool(asyncId: string): Promise<void> {
  const resp = await _fetch(`/admin/async_tools/${encodeURIComponent(asyncId)}/cancel`, {
    method: 'POST',
  });
  if (!resp.ok) throw new Error(`Cancel failed: ${resp.status}`);
}

// ── Admin auth ──

export interface AuthStatus {
  mode: 'setup' | 'jwt' | 'token';
  setup_completed: boolean;
  jwt_available: boolean;
}

export async function getAuthStatus(): Promise<AuthStatus | null> {
  try {
    const resp = await instanceFetch(`${API}/admin/auth/status`, { redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(9000) });
    if (!resp.ok) return null;
    const status = await resp.json();
    return ['setup', 'jwt', 'token'].includes(status?.mode) ? status : null;
  } catch { return null; }
}

// Only an explicit rejection is grounds to discard a saved credential.
export async function checkAdminAuth(token: string): Promise<boolean | null> {
  try {
    const resp = await instanceFetch(`${API}/admin/auth/check`, { headers: authHeaders(token), redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(9000) });
    if (resp.status === 401) return false;
    return resp.ok ? true : null;
  } catch { return null; }
}

export async function loginWithCredentials(
  username: string, password: string,
): Promise<{ ok: boolean; token?: string; error?: string }> {
  try {
    const resp = await instanceFetch(`${API}/admin/auth/login`, {
      redirect: 'error', credentials: 'omit',
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    if (!resp.ok) {
      const d = await resp.json().catch(() => ({}));
      if (resp.status === 401) return { ok: false, error: '用户名或密码错误。' };
      if (resp.status === 429) return { ok: false, error: '登录尝试过多，请稍后重试。' };
      return { ok: false, error: d.detail || '登录失败' };
    }
    const d = await resp.json();
    return { ok: true, token: d.token };
  } catch {
    return { ok: false, error: '连接失败' };
  }
}

export async function setupAuth(
  username: string, password: string,
): Promise<{ ok: boolean; token?: string; error?: string }> {
  try {
    const resp = await instanceFetch(`${API}/admin/auth/setup`, {
      redirect: 'error', credentials: 'omit',
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    if (!resp.ok) {
      const d = await resp.json().catch(() => ({}));
      return { ok: false, error: d.detail || '设置失败' };
    }
    const d = await resp.json();
    return { ok: true, token: d.token };
  } catch {
    return { ok: false, error: '连接失败' };
  }
}

// ── Nodes ──

export interface InstanceAccess {
  enabled: boolean;
  state: 'off' | 'connecting' | 'online' | 'reconnecting' | 'error';
  address: string;
  relay: string;
  clients: number;
}

export async function instanceAccess(settings?: {enabled: boolean; relay?: string}): Promise<InstanceAccess> {
  const response = await apiFetch('/admin/instance-access', settings && {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(settings),
  });
  return response.json();
}

export type WorkerPolicy = 'global' | 'session' | 'disabled';
export interface RemoteDevice {
  worker_id: string;
  worker_name: string;
  namespace: string;
  online: boolean;
  transport: 'direct' | 'relay';
  mode: WorkerPolicy;
  tools: string[];
  disabled_tools: string[];
  revision?: string;
  definitions?: Record<string, { description: string; input_schema: object }>;
  max_concurrency: number;
  running_calls: number;
  last_seen_at: string;
  legacy: boolean;
  revoked: boolean;
  version: string;
  platform: string;
  changes: string[];
}

export interface DeviceList {
  workers: RemoteDevice[];
  enabled?: boolean;
  has_key?: boolean;
  default_mode?: 'global' | 'session';
}

export type WorkerAction =
  | { action: 'settings'; enabled: boolean }
  | { action: 'settings'; default_mode: 'global' | 'session' }
  | { action: 'rotate' }
  | { action: 'update'; worker_id: string; revision: string; mode: WorkerPolicy; disabled_tools: string[]; max_concurrency: number }
  | { action: 'disconnect' | 'revoke'; worker_id: string };

export interface WorkerOverride {
  mode: 'inherit' | 'custom' | 'disabled';
  workers: string[];
}

export async function remoteDevices(): Promise<DeviceList> {
  const list = await (await apiFetch('/remote/devices', { cache: 'no-store' })).json();
  if (!Array.isArray(list?.workers)) throw new Error('无法读取远程设备列表。');
  return list;
}

export async function manageWorker(action: WorkerAction): Promise<{ ok: true; token?: string }> {
  const result = await (await apiFetch('/admin/remote-workers', {
    method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(action),
  })).json();
  if (!result?.ok || (action.action === 'rotate' && !result.token)) throw new Error('设备设置未保存。');
  return result;
}

export async function sessionWorkers(sessionId: string, edit?: WorkerOverride): Promise<WorkerOverride> {
  const response = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/remote_worker_override`, {
    cache: 'no-store', ...(!edit ? {} : edit.mode === 'inherit' ? { method: 'DELETE' } : {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(edit),
    }),
  });
  const result = await response.json();
  if (!Array.isArray(result?.workers) || !['inherit', 'custom', 'disabled'].includes(result.mode)) {
    throw new Error('无法读取会话的远程设备设置。');
  }
  return result;
}

export async function getNodes(token: string): Promise<AdminNode[]> {
  const resp = await apiFetch('/admin/config/nodes', { headers: authHeaders(token) });
  return resp.json();
}

export function getConfigRaw(token: string): Promise<string> {
  return readRawConfig('/admin/config/config/raw', token);
}

export function updateConfigRaw(token: string, yaml: string): Promise<any> {
  return writeRawConfig('/admin/config/config/raw', token, yaml);
}

// ── Multi-provider config ──

export interface ProviderConfigPublic {
  base_url: string;
  model: string;
  api_key_present: boolean;
  api_key_redacted: string;
}

export interface FallbackEntryPublic {
  provider: string;
  model?: string;
  base_url?: string;
  api_key_present?: boolean;
  api_key_redacted?: string;
  [key: string]: any;
}

export interface FallbackEntryUpdate {
  provider: string;
  model?: string;
  _source_index?: number;
}

export interface ProvidersResponse {
  active_provider: string;
  providers: Record<string, ProviderConfigPublic>;
  fallbacks: FallbackEntryPublic[];
  registered: string[];
}

export async function getProviders(token: string): Promise<ProvidersResponse> {
  const resp = await apiFetch('/config/providers', { headers: authHeaders(token) });
  return resp.json();
}

export async function upsertProvider(
  token: string,
  name: string,
  data: { base_url?: string; api_key?: string; model?: string },
): Promise<ProvidersResponse> {
  const resp = await apiFetch(`/config/providers/${encodeURIComponent(name)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify(data),
  });
  return resp.json();
}

export async function deleteProvider(token: string, name: string): Promise<ProvidersResponse> {
  const resp = await apiFetch(`/config/providers/${encodeURIComponent(name)}`, {
    method: 'DELETE',
    headers: authHeaders(token),
  });
  return resp.json();
}

export async function setActiveProvider(token: string, provider: string): Promise<ProvidersResponse> {
  const resp = await apiFetch('/config/active-provider', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify({ provider }),
  });
  return resp.json();
}

export async function updateFallbacks(
  token: string,
  fallbacks: FallbackEntryUpdate[],
): Promise<ProvidersResponse> {
  const resp = await apiFetch('/config/fallbacks', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify({ fallbacks }),
  });
  return resp.json();
}

// A settings tab may be reopened before its previous PUT completes.
let runtimeWrite: Promise<unknown> | undefined;

export async function getRuntimeRaw(token: string): Promise<string> {
  if (runtimeWrite) await runtimeWrite;
  return readRawConfig('/admin/config/runtime/raw', token);
}

export async function updateRuntimeRaw(token: string, yaml: string, previous?: string): Promise<void> {
  const write = writeRawConfig('/admin/config/runtime/raw', token, yaml, previous);
  runtimeWrite = write;
  try {
    await write;
  } finally {
    if (runtimeWrite === write) runtimeWrite = undefined;
  }
}

export function getPolicyRaw(token: string): Promise<string> {
  return readRawConfig('/admin/config/policy/raw', token);
}

export function updatePolicyRaw(token: string, yaml: string): Promise<any> {
  return writeRawConfig('/admin/config/policy/raw', token, yaml);
}

export function getSchedulesRaw(token: string): Promise<string> {
  return readRawConfig('/admin/config/schedules/raw', token);
}

export function updateSchedulesRaw(token: string, yaml: string): Promise<any> {
  return writeRawConfig('/admin/config/schedules/raw', token, yaml);
}

export function getNodeRaw(token: string, nodeId: string): Promise<string> {
  return readRawConfig(`/admin/config/nodes/${pathPart(nodeId)}/raw`, token);
}

export function updateNodeRaw(token: string, nodeId: string, yaml: string): Promise<any> {
  return writeRawConfig(`/admin/config/nodes/${pathPart(nodeId)}/raw`, token, yaml);
}

export async function createNode(token: string, data: AdminCreatePayload): Promise<any> {
  // [2026-06-02] Create raw-backed node files through the existing admin endpoint.
  // Why: the backend currently accepts an id plus complete YAML content instead of a
  // higher-level template object. How: keep the wrapper close to that contract while
  // pages may build the content from a selected template. Purpose: node creation stays
  // compatible with Supervisor without adding another server schema.
  const resp = await apiFetch('/admin/config/nodes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify(data),
  });
  return resp.json();
}

export async function deleteNode(token: string, nodeId: string): Promise<any> {
  const resp = await apiFetch(`/admin/config/nodes/${pathPart(nodeId)}`, {
    method: 'DELETE',
    headers: authHeaders(token),
  });
  return resp.json();
}

export async function getTools(token: string): Promise<AdminTool[]> {
  const resp = await apiFetch('/admin/config/tools', { headers: authHeaders(token) });
  return resp.json();
}

export function getToolRaw(token: string, name: string): Promise<string> {
  return readRawConfig(`/admin/config/tools/${pathPart(name)}/raw`, token);
}

export function updateToolRaw(token: string, name: string, script: string): Promise<any> {
  return writeRawConfig(`/admin/config/tools/${pathPart(name)}/raw`, token, script);
}

export async function createTool(token: string, data: AdminCreatePayload): Promise<any> {
  const resp = await apiFetch('/admin/config/tools', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify(data),
  });
  return resp.json();
}

export async function deleteTool(token: string, name: string): Promise<any> {
  const resp = await apiFetch(`/admin/config/tools/${pathPart(name)}`, {
    method: 'DELETE',
    headers: authHeaders(token),
  });
  return resp.json();
}

export async function restartEngine(token: string): Promise<any> {
  // [2026-06-02] Expose restart as an explicit engine-only wrapper for Settings.
  // Why: the UI must not guess the RestartIn payload each time. How: send the
  // backend-required target and a Chinese reason string with admin auth. Purpose: the
  // dangerous action remains behind a confirm dialog while the API contract is fixed.
  const resp = await apiFetch('/admin/restart', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify({ target: 'engine', reason: '用户从设置页面请求重启引擎' }),
  });
  return resp.json();
}

export async function reloadConfig(token: string): Promise<any> {
  const resp = await apiFetch('/config/reload', {
    method: 'POST',
    headers: authHeaders(token),
  });
  return resp.json();
}

export async function reloadTools(token: string): Promise<any> {
  const resp = await apiFetch('/tools/reload', {
    method: 'POST',
    headers: authHeaders(token),
  });
  return resp.json();
}

export async function getAllToolNames(token: string): Promise<string[]> {
  // [2026-06-01] Why: approval preferences must list the backend's complete tool
  // set instead of a stale frontend constant. How: call the protected Supervisor
  // all-tool-names endpoint with the existing bearer header helper. Purpose: the
  // client settings page can show recommended tools plus every other tool returned
  // by the running server, while failed auth still falls back in the UI.
  const resp = await apiFetch('/admin/config/all-tool-names', { headers: authHeaders(token) });
  return resp.json();
}

// ── Model config ──

export async function getModelConfig(token: string): Promise<{
  model: string;
  base_url: string;
  api_key_present: boolean;
  api_key?: string;
}> {
  const resp = await apiFetch('/config/openai/secret', { headers: authHeaders(token) });
  return resp.json();
}

export async function updateModelConfig(
  token: string,
  params: { model?: string; base_url?: string; api_key?: string },
): Promise<any> {
  const resp = await apiFetch('/config/openai', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify(params),
  });
  return resp.json();
}

export type SessionProviderOverride = Record<string, unknown>;

export async function getSessionProviderOverride(sessionId: string, token: string): Promise<SessionProviderOverride> {
  // [2026-06-01] Fetch session-scoped provider overrides.
  // Why: the right panel must show the effective session model/base_url instead of
  // only the global OpenAI defaults. How: call Supervisor's admin-protected
  // provider_override endpoint with the same bearer token used by config APIs.
  // Purpose: model edits can affect only the selected session.
  const resp = await apiFetch(`/sessions/${sessionId}/provider_override`, { headers: authHeaders(token) });
  return resp.json();
}

export async function updateSessionProviderOverride(
  sessionId: string,
  token: string,
  params: SessionProviderOverride,
): Promise<SessionProviderOverride> {
  // [2026-06-01] Save session-scoped provider overrides.
  // Why: global model updates are too broad for the requested session panel. How:
  // PUT the complete override object, preserving fields the compact editor does not
  // touch. Purpose: allow per-session model, provider, api_key, and base_url edits.
  const resp = await apiFetch(`/sessions/${sessionId}/provider_override`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify(params),
  });
  return resp.json();
}

export async function clearSessionProviderOverride(sessionId: string, token: string): Promise<SessionProviderOverride> {
  // [2026-06-01] Clear session-scoped provider overrides.
  // Why: the session panel needs a direct way back to node/global defaults. How:
  // call DELETE on the same provider_override resource. Purpose: avoid saving empty
  // model fields that would be hard to distinguish from inherited defaults.
  const resp = await apiFetch(`/sessions/${sessionId}/provider_override`, {
    method: 'DELETE',
    headers: authHeaders(token),
  });
  return resp.json();
}

export interface SessionWorkspace {
  name?: string;
  path?: string | null;
}

export async function getSessionWorkspace(sessionId: string, token: string): Promise<SessionWorkspace> {
  // [2026-08-10] Fetch session-scoped workspace {name, path}.
  // Why: the session panel must show which workspace the AI operates on. How: call
  // the admin-protected workspace endpoint with the same bearer token. Purpose:
  // users can see and edit the active workspace per session.
  const resp = await apiFetch(`/sessions/${sessionId}/workspace`, { headers: authHeaders(token) });
  return resp.json();
}

export async function updateSessionWorkspace(
  sessionId: string,
  token: string,
  params: SessionWorkspace,
): Promise<SessionWorkspace> {
  // [2026-08-10] Save session-scoped workspace.
  // Why: set_workspace from the chat persists through supervisor; the panel needs
  // the same direct edit path. How: PUT {name, path} to the workspace endpoint.
  // Purpose: users can switch or bind the session workspace from the settings UI.
  const resp = await apiFetch(`/sessions/${sessionId}/workspace`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    body: JSON.stringify(params),
  });
  return resp.json();
}

export async function clearSessionWorkspace(sessionId: string, token: string): Promise<SessionWorkspace> {
  // [2026-08-10] Clear session-scoped workspace.
  // Why: the panel needs a direct way back to the default workspace_root. How:
  // call DELETE on the same workspace resource. Purpose: unset the workspace and
  // let all file tools fall back to workspace_root again.
  const resp = await apiFetch(`/sessions/${sessionId}/workspace`, {
    method: 'DELETE',
    headers: authHeaders(token),
  });
  return resp.json();
}

// ── Approvals ──

export async function decideApproval(
  approvalId: string,
  decision: 'allow' | 'deny',
  comment = '',
): Promise<any> {
  // [2026-06-16] Attach stored Admin Token to approval decisions.
  // Why: the backend now protects this high-risk write endpoint. How: read the
  // saved settings token once and spread auth headers only when it exists. Purpose:
  // avoid sending an empty Bearer header while preserving unauthenticated failure.
  const _token = getStoredAdminToken();
  const resp = await apiFetch(`/approvals/${approvalId}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(_token ? authHeaders(_token) : {}) },
    body: JSON.stringify({ decision, comment: comment || `${decision} via web` }),
  });
  return resp.json();
}

// ── Cancel ──

export async function cancelActiveTasks(sessionId: string): Promise<any> {
  const resp = await apiFetch(`/sessions/${sessionId}/cancel_active_tasks`, { method: 'POST' });
  return resp.json();
}

// ── Retry ──

export async function retryInbound(
  sessionId: string,
  credential: { inboundSeq?: number; messageId?: string },
  newText?: string,
): Promise<{
  ok: boolean;
  new_inbound_seq?: number;
  source_inbound_seq?: number;
  truncated_messages?: number;
  error?: string;
}> {
  // [2026-08-20] message_id 是通用凭证（JSONL 每条消息都有）；inboundSeq 用于实时消息。
  const payload: Record<string, unknown> = {};
  if (credential.inboundSeq) payload.source_inbound_seq = credential.inboundSeq;
  if (credential.messageId) payload.message_id = credential.messageId;
  if (newText !== undefined) payload.new_text = newText;
  const resp = await apiFetch(`/sessions/${sessionId}/retry`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return resp.json();
}

// ── Pending approvals ──

export async function getSessionPendingApprovals(sessionId: string): Promise<any[]> {
  try {
    const resp = await _fetch(`/sessions/${sessionId}/pending_approvals`);
    if (!resp.ok) return [];
    return resp.json();
  } catch {
    return [];
  }
}

// ── Preempt ──

export async function preemptTask(
  taskId: string, message?: string, attachments?: any[],
  sessionId?: string, requestId: string = createClientRequestId(),
): Promise<{ ok: boolean; handled?: boolean; text?: string; session_id?: string; inbound_seq?: number }> {
  // This is the authenticated Web composer, not an internal worker callback.
  // Control replies have their own inbound identity and must not finish the old task.
  const body: Record<string, unknown> = { user_input: true, request_id: requestId };
  if (sessionId) body.session_id = sessionId;
  if (message) body.message = message;
  if (attachments && attachments.length > 0) body.attachments = attachments;
  const resp = await apiFetch(`/tasks/${encodeURIComponent(taskId)}/preempt`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return resp.json();
}

// ── Reset conversation ──

export async function resetConversation(conversationKey: string): Promise<any> {
  // [2026-06-16] Attach stored Admin Token to conversation reset.
  // Why: reset changes the web session mapping and is now admin-protected. How: use
  // getStoredAdminToken and omit Authorization when no token is saved. Purpose:
  // keep the existing one-argument API helper compatible with protected backend use.
  const _token = getStoredAdminToken();
  const resp = await apiFetch('/conversations/reset', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(_token ? authHeaders(_token) : {}) },
    body: JSON.stringify({ conversation_key: conversationKey }),
  });
  return resp.json();
}

// ── Active node ──

export interface ActiveNodeResponse {
  node_id: string;
  session_id?: string;
  effective_provider?: string;
  effective_model?: string;
  effective_base_url?: string;
  node_provider?: string;
  node_model?: string;
}

export async function getActiveNode(sessionId: string): Promise<ActiveNodeResponse> {
  const resp = await apiFetch(`/sessions/${sessionId}/active_node`);
  return resp.json();
}

export async function switchNode(sessionId: string, targetNodeId: string): Promise<ActiveNodeResponse & { ok: boolean; target_node_id: string; error?: string }> {
  if (!targetNodeId.trim()) throw new Error('请选择目标节点。');
  const resp = await apiFetch(`/sessions/${sessionId}/switch_node`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target_node_id: targetNodeId }),
  });
  return resp.json();
}

// ── App config (public, no auth needed) ──

export interface AppConfigPublic {
  version?: number;
  provider: string;
  openai: { model: string; base_url: string; api_key_present?: boolean; api_key?: string };
  // [2026-06-07] Provider name → default model mapping for all configured providers.
  provider_models?: Record<string, string>;
}

export async function getConfig(): Promise<AppConfigPublic> {
  const resp = await apiFetch('/config');
  return resp.json();
}

export function getAppConfig(): Promise<AppConfigPublic> {
  // [2026-06-02] Keep the historical helper as an alias to getConfig.
  // Why: Header and session panels already call getAppConfig. How: delegate to the
  // route-named wrapper instead of duplicating fetch logic. Purpose: both old and new
  // settings code share one public config contract.
  return getConfig();
}

// ── List sessions ──

export interface SessionNotification {
  last_notification_seq: number;
  last_notification_type: string;
  last_notification_at: string;
  last_read_seq: number;
  pending_approvals: number;
}

export async function getSessionNotification(sessionId: string): Promise<SessionNotification> {
  return (await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/notification`)).json();
}

export async function markSessionRead(sessionId: string, seq: number): Promise<SessionNotification> {
  return (await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/read`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ seq }),
  })).json();
}

export interface SessionListItem extends SessionTitleFields {
  member_session?: boolean;
  notification?: SessionNotification;
  running?: boolean;
  session_id: string;
  conversation_key: string;
  channel: string;
  parent_session_id?: string;
  workspace_name?: string;
  created_at: string;
  updated_at: string;
}

export async function listSessions(channel = 'web', limit = 50, offset = 0): Promise<SessionListItem[]> {
  // Only a successful empty page means end of list. A failed page must never imply deletion.
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (channel) params.set('channel', channel);
  const resp = await apiFetch(`/sessions?${params}`, { signal: AbortSignal.timeout(10000) });
  const rows = await resp.json();
  if (!Array.isArray(rows) || rows.some(row => !row?.session_id || typeof row.session_id !== 'string'
    || typeof row.conversation_key !== 'string' || (channel && row.channel !== channel))) {
    throw new Error('会话列表响应无效。');
  }
  return rows;
}

// [2026-09-02] Why: /v1/sessions caps one page at 200 rows, so a single call can
// silently drop older sessions once the registry grows past the cap. How: loop with
// offset pagination until a short page signals the end. Purpose: the sidebar and the
// system session browser always see the complete list instead of a truncated prefix.
export async function listAllSessions(channel = '', pageSize = 200, maxPages = 50): Promise<SessionListItem[]> {
  const all: SessionListItem[] = [];
  for (let page = 0; page < maxPages; page += 1) {
    const batch = await listSessions(channel, pageSize, page * pageSize);
    all.push(...batch);
    if (batch.length < pageSize) return all;
  }
  throw new Error('会话列表超过分页上限，无法确认完整列表。');
}

export async function pluginDownloadResponse(path: string, type: string, signal: AbortSignal, ticket = false) {
  if (!/^\/[^/]/.test(path) || /[\\#\x00-\x1f]/.test(path)) throw new Error('下载地址无效。');
  const response = await apiFetch(path, { method: ticket ? 'POST' : 'GET', signal, cache: 'no-store' });
  if (response.headers.get('content-type')?.split(';')[0].trim() !== (ticket ? 'application/json' : type)) {
    await response.body?.cancel();
    throw new Error('下载文件的类型与预期不符。');
  }
  return response;
}

export interface ContextWindowResponse {
  session_id: string;
  prompt_tokens: number;
  effective_tokens: number;
  compact_threshold: number;
  utilization: number;
  source: string;
  message_count: number;
  // [AutoC 2026-08-24] 缓存字段：后端快照响应已携带 usage 子字典，
  // 前端类型此前缺失导致 JSON 解析后字段被丢弃，首次进入会话时
  // 缓存率无法播种。
  usage?: Record<string, unknown> | null;
}

export async function getContextWindow(sessionId: string): Promise<ContextWindowResponse> {
  // [2026-06-05] Why: the chat composer needs an initial context-token snapshot
  // before the next LLM call produces a WebSocket update. How: call the dedicated
  // session endpoint with an encoded path segment and return the backend JSON shape.
  // Purpose: chatStore has one typed API wrapper for context-window hydration.
  const resp = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/context_window`);
  return resp.json();
}

export interface CompactSessionResponse {
  status: string;
  session_id?: string;
  keep_recent?: number;
  inbound_seq?: number;
}

export async function compactSession(sessionId: string, keepRecent = 6): Promise<CompactSessionResponse> {
  // [2026-06-06] Why: manual context compression should be invoked through one
  // typed client helper instead of inline fetch calls in UI components. How: POST
  // keep_recent as JSON to the session compact endpoint with the session id encoded
  // as one path segment. Purpose: the ContextPopover can stay focused on UI state.
  // [2026-06-16] Why: the backend now requires Admin Token for this web-only write.
  // How: read the stored token and include auth headers only when a token exists.
  // Purpose: preserve existing callers while protecting manual compaction.
  const _token = getStoredAdminToken();
  const resp = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/compact`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(_token ? authHeaders(_token) : {}) },
    body: JSON.stringify({ keep_recent: keepRecent }),
  });
  return resp.json();
}

// ── Delete session ──

export async function deleteSession(sessionId: string): Promise<{ ok: boolean }> {
  try {
    // [2026-06-16] Attach stored Admin Token to session deletion.
    // Why: deleting a session removes server and conversation-store state. How: build
    // the DELETE request with Authorization only when the settings token is present.
    // Purpose: keep unauthenticated deletion blocked without emitting an empty token.
    const resp = await _fetch(`/sessions/${sessionId}`, { method: 'DELETE' });
    if (!resp.ok) return { ok: false };
    return resp.json();
  } catch {
    return { ok: false };
  }
}

// ── Session messages (legacy, flat text) ──

export async function getSessionMessages(sessionId: string, limit = 200): Promise<{ role: string; content: string }[]> {
  try {
    const resp = await _fetch(`/sessions/${sessionId}/messages?limit=${limit}`);
    if (!resp.ok) return [];
    return resp.json();
  } catch {
    return [];
  }
}

// ── Structured history (ConversationStore) ──

export interface StructuredThinkingBlock {
  text: string;
  started_at?: string;
  ended_at?: string;
  // [AutoC 2026-06-04] Why: mixed backend versions may serialize structured
  // thinking timestamps in camelCase. How: type both naming conventions. Purpose:
  // history hydration keeps elapsed-time headers instead of falling back to length.
  startedAt?: string;
  endedAt?: string;
}

export interface StructuredMessage {
  imported?: true;
  id: string;
  role: string;
  content: string | Array<Record<string, unknown>>;
  attachments?: Array<{ name?: string; size?: number; url?: string; type?: string; path?: string; mime_type?: string }>;
  message_type?: string;
  created_at?: string;
  source_node_id?: string;
  // [AutoC 2026-06-03] Why: dispatch-result history rows need the same structured
  // child navigation metadata as realtime WebSocket payloads. How: expose the
  // selected backend metadata fields returned by /history. Purpose: the UI can show
  // a child-session jump button after page refresh without parsing callback text.
  source_task_id?: string;
  // [AutoC 2026-06-04] Why: history rows may be correlated with live request cards
  // after request-scoped streaming. How: type the optional backend request id.
  // Purpose: future hydration can reconcile one persisted assistant row with one
  // request card without falling back to task-level matching.
  llm_request_id?: string;
  child_session_id?: string;
  // [AutoC 2026-06-04] Why: dispatch_result history now uses explicit child/caller
  // metadata and summary. How: expose the new fields while keeping legacy dispatch_*
  // fields typed for old rows. Purpose: TypeScript callers can render refreshed
  // callback cards from structure instead of localized content text.
  child_task_id?: string;
  child_node_id?: string;
  caller_node_id?: string;
  summary?: string;
  dispatch_task_id?: string;
  dispatch_node_id?: string;
  // [AutoC 2026-06-04] Why: historical reasoning needs the same timing metadata as
  // live ThinkingBlock cards. How: accept the new backend thinking_blocks array while
  // keeping flat string/object thinking for old rows. Purpose: refreshed history can
  // render elapsed thinking time instead of falling back to character counts.
  thinking?: string | StructuredThinkingBlock;
  thinking_text?: string;
  thinking_blocks?: StructuredThinkingBlock[];
  // Clonoth format: {id, name, arguments(object)}
  tool_calls?: Array<{ id?: string; name: string; arguments?: Record<string, unknown> }>;
  tool_call_id?: string;
  tool_name?: string;
  name?: string;
  tool_rejected?: boolean;
  tool_rejection_code?: string;
  tool_result_visibility?: string;
  tool_result_structured?: Record<string, unknown>;
  raw_inline?: string;
  tool_result_raw_inline?: string;
  format?: string;
  tool_result_format?: string;
  elapsed_ms?: number;
  tool_result_elapsed_ms?: number;
  tool_summary?: string;
  tool_result_summary?: string;
  tool_attachments?: Array<{ name?: string; size?: number; url?: string; type?: string; path?: string; mime_type?: string }>;
  provider?: string;
  tool_mode?: string;
  provider_metadata?: Record<string, unknown>;
  response_info?: import('../types/message').ResponseInfo;
  usage?: Record<string, unknown>;
  tool_call_ids?: string[];
  // [thinking-time 2026-06-01] Precise reasoning timing from backend meta.
  reasoning_started_at?: string;
  reasoning_ended_at?: string;
  // [2026-06-06] Preempt message flag from meta.preempt.
  is_preempt?: boolean;
  // [2026-08-19] source_inbound_seq for retry button after history hydration.
  source_inbound_seq?: number;
}

export interface ChildSessionInfo {
  member_session?: boolean;
  // [2026-06-03] Why: child session rows come from sessions.json, not chat history.
  // How: mirror the backend's snake_case response so chatStore can normalize it into
  // ChildNodeState. Purpose: refresh can restore child-node status and navigation.
  session_id: string;
  parent_session_id?: string;
  route_parent_session_id?: string;
  node_id?: string;
  context_key?: string;
  context_mode?: string;
  status?: string;
  task_id?: string;
  started_at?: string;
  updated_at?: string;
  completed_at?: string;
}

export interface HistoryPageResponse {
  member_session?: boolean;
  notification_seq?: number;
  messages: StructuredMessage[];
  total: number;
  has_more: boolean;
}

export async function getSessionHistory(sessionId: string, limit = 0, taskId?: string, offset = 0): Promise<StructuredMessage[]> {
  const page = await getSessionHistoryPage(sessionId, limit, offset, taskId);
  return page.messages;
}

export async function getSessionHistoryPage(
  sessionId: string, limit = 0, offset = 0, taskId?: string, signal?: AbortSignal,
): Promise<HistoryPageResponse> {
  let path = `/sessions/${encodeURIComponent(sessionId)}/history?limit=${limit}&offset=${offset}`;
  if (taskId) path += `&task_id=${encodeURIComponent(taskId)}`;
  const data = await (await apiFetch(path, { signal })).json();
  // Older supervisors returned the array directly. A malformed or failed page
  // must never be mistaken for the end of the conversation.
  const messages = Array.isArray(data) ? data : data?.messages;
  if (!Array.isArray(messages) || !messages.every(row => row && typeof row.role === 'string')) {
    throw new Error('历史消息格式异常');
  }
  const total = data.total ?? offset + messages.length;
  const hasMore = data.has_more ?? (total > offset + messages.length);
  if (!Number.isSafeInteger(total) || total < messages.length || typeof hasMore !== 'boolean'
      || (hasMore && !messages.length)) throw new Error('历史分页信息异常');
  return { messages, total, has_more: hasMore, notification_seq: data.notification_seq, member_session: data.member_session };
}

// Keep the child-session API. Its caller distinguishes 404 from a transient failure.
export const getSessionHistoryStrict = getSessionHistory;

export async function getSessionChildren(sessionId: string, memberId?: string): Promise<ChildSessionInfo[]> {
  try {
    // [2026-06-03] Why: child-session metadata is stored in the supervisor registry,
    // while /history only returns messages. How: call the dedicated read-only endpoint
    // and tolerate missing older backends by returning an empty array. Purpose: the web
    // app can be deployed independently while still restoring childNodes when possible.
    const query = memberId ? `?member_id=${encodeURIComponent(memberId)}` : '';
    const resp = await _fetch(`/sessions/${encodeURIComponent(sessionId)}/children${query}`);
    if (!resp.ok) return [];
    return resp.json();
  } catch {
    return [];
  }
}

// ── Running tasks (for reconnect state recovery) ──

export interface RunningTaskInfo {
  task_id: string;
  session_id?: string;
  parent_session_id?: string;
  branch_session_id?: string;
  node_id?: string;
  status?: string;
  is_user_entry?: boolean;
  source_inbound_seq?: number | null;
  current_phase?: string;
  current_detail?: string;
  execution_id?: string;
}

export async function getSessionRunningTasks(sessionId: string): Promise<RunningTaskInfo[]> {
  // An unavailable snapshot cannot tell us that a live task has stopped.
  const resp = await apiFetch(`/sessions/${sessionId}/running_tasks`);
  const data = await resp.json();
  if (!Array.isArray(data.tasks)) throw new Error('运行任务列表格式无效');
  return data.tasks;
}

// ── Legacy compat exports ──

export const sendInbound = postInbound;

// ----------------------------------------------------------------
//  Workspace file tree
// ----------------------------------------------------------------

export interface FileTreeNode {
  name: string;
  path: string;
  type: 'directory' | 'file' | 'error';
  children?: FileTreeNode[];
  truncated?: boolean;
  size?: number;
  error?: string;
}

export interface WorkspaceTreeResponse {
  workspace_path: string;
  sub_path: string;
  depth: number;
  tree: FileTreeNode;
}

export async function getWorkspaceTree(
  sessionId: string,
  token: string,
  opts: { subPath?: string; depth?: number } = {},
): Promise<WorkspaceTreeResponse> {
  const params = new URLSearchParams();
  if (sessionId) params.set('session_id', sessionId);
  if (opts.subPath) params.set('sub_path', opts.subPath);
  if (opts.depth) params.set('depth', String(opts.depth));
  const resp = await apiFetch(`/workspace/tree?${params}`, { headers: authHeaders(token) });
  return resp.json();
}

// ── Plugin capability listing ──

// [AutoC 2026-08-22] Plugin manifest types for the three-tier client contribution
// model (panels / slots / styles) declared in backend PLUGIN_META and served by
// GET /v1/plugins. Why: adapters discover what plugins offer at runtime instead
// of compiling against them. How: transparent pass-through types; the store
// normalizes them into lookup structures.
export interface PluginPanelDecl {
  id: string;
  slot?: string;
  /** False keeps the panel addressable without a duplicate automatic Header entry. */
  standalone?: boolean;
  title?: string;
  entry: string;
  /** [AutoC 2026-08-24] Take over a built-in overlay (e.g. 'files') instead of
   * appearing as a standalone header entry. */
  replaces?: string;
  /** [AutoC 2026-08-27] Settings-tab icon (Material Symbol name); falls back to 'extension'. */
  icon?: string;
  /** [AutoC 2026-08-27] Registry priority for the target overlayId. Higher wins
   * against other contributions (host built-ins sit at 0). Default 50. */
  priority?: number;
  /** [AutoC 2026-08-28] Settings-tab sort key: tabs order by (order, key).
   * Registration order fluctuates with hook mount timing; this pins it. */
  order?: number;
}

export interface PluginSlotDecl {
  slot_id: string;
  slot: string;
  script: string;
  priority?: number;
  mode?: string;
}

export interface PluginAnnotatorDecl {
  id: string;
  script: string;
  priority?: number;
}

export interface PluginWebManifest {
  panels?: PluginPanelDecl[];
  slots?: PluginSlotDecl[];
  annotators?: PluginAnnotatorDecl[];
  styles?: string;
}

export interface PluginRouteEntry {
  method: string;
  path: string;
  summary?: string;
}

export interface PluginRouteRecord {
  owner: string;
  prefix: string;
  public?: boolean;
  description?: string;
  mounted?: boolean;
  routes?: PluginRouteEntry[];
}

export interface PluginListItem {
  name: string;
  version: string;
  description: string;
  author: string;
  module: string;
  hooks: string[];
  tools: string[];
  routes: PluginRouteRecord[];
  web: PluginWebManifest | null;
}

export async function listPlugins(): Promise<PluginListItem[]> {
  const resp = await apiFetch('/plugins', { cache: 'no-store' });
  const data = await resp.json();
  const plugins: PluginListItem[] = Array.isArray(data?.plugins) ? data.plugins : [];
  if (remoteOrigin) await Promise.all(plugins.map(filterHostAssets));
  return plugins;
}

// Only reviewed scripts/styles can enter the shared client origin. Panel
// documents have their own sandbox and do not use these host privileges.
async function filterHostAssets(plugin: PluginListItem) {
  const web = plugin.web;
  if (!web) return;
  const pinned = Object.prototype.hasOwnProperty.call(hostAssets, plugin.name) ? hostAssets[plugin.name as keyof typeof hostAssets] : [];
  async function trusted(text: string) {
    if (!pinned.length || typeof text !== 'string' || !crypto.subtle) return false;
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    return pinned.includes(Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join(''));
  }
  for (const items of [web.slots, web.annotators]) {
    if (!items) continue;
    await Promise.all(items.map(async item => { if (!await trusted(item.script)) item.script = ''; }));
  }
  if (web.styles && !await trusted(web.styles)) web.styles = '';
}
