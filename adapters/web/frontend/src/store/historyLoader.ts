// ── Session History Loading Helpers ──────────────────────────────────────────
// [AutoC 2026-06-16] Extracted from chatStore.ts.
// Why: history hydration and child-session history loading are independent of the
// Zustand action definitions. How: keep backend history reads and hydration writes
// here, receiving Zustand set/get from callers. Purpose: chatStore.ts stays focused
// on user actions while history recovery remains testable and cycle-free.

import {
  getSessionChildren,
  getSessionHistoryPage,
  type StructuredMessage,
} from '../api/supervisorClient';
import { hydrateStructuredHistory } from './historyHydration';
import {
  getActiveConversation,
  getChildConversationId,
  mergeChildNodesFromSessionChildren,
  selectOrderedMessagesFromState,
  shouldPreserveConversationMessagesDuringHistoryLoad,
} from './chatTypes';
import type { ChatStoreState, StoreGetter, StoreSetter } from './chatTypes';

export const HISTORY_PAGE_SIZE = 80;

// The viewport has one parent history cursor. An initial page, refresh or logout
// invalidates any earlier request, even if the user switches A → B → A.
let parentRequest: AbortController | undefined;
let retryLatest = false;
let boundary: StructuredMessage[] = [];

export function resetHistoryPagination() {
  parentRequest?.abort();
  parentRequest = undefined;
  boundary = [];
  retryLatest = false;
  return { historyLoadedCount: 0, historyTotal: 0, historyFullyLoaded: false, isLoadingMoreHistory: false, historyError: null };
}

// Retain only the incomplete turn at the oldest edge. A result, its preceding
// tool call and the next visible attachment destination may span several pages.
function leadingTurn(rows: StructuredMessage[]): StructuredMessage[] {
  const end = rows.findIndex(row => row.role === 'system' || (row.role === 'user'
    && !row.is_preempt && row.message_type !== 'tool_result_attachment'));
  return end < 0 ? rows : rows.slice(0, end);
}

// [2026-10-02] Store 世代守卫：resetState（登出）让 reset 之前发出的历史请求全部失效。
// Why: 登出会清空会话/消息缓存，但仍在飞的 parent 历史分页响应与 child 历史响应
// 回来时照样 set 进 store —— 上一个账号的会话消息会重新填满已清空的 store
// （child 历史还会重建 childSessionMessages 那一格）。How: reset 时递增世代并
// 清空子请求序号表，每次加载在入口捕获当时的世代，写回前比对世代；不匹配直接丢弃。
// Purpose: 只有属于当前 store 世代的响应能落库，登出后的旧响应绝对写不回来。
let storeGeneration = 0;

export function captureStoreGeneration(): number {
  return storeGeneration;
}

export function isCurrentStoreGeneration(generation: number): boolean {
  return generation === storeGeneration;
}

export function invalidateStoreGeneration(): void {
  storeGeneration += 1;
  resetHistoryPagination();
  // 旧世代里的子会话请求序号已无意义（视图与缓存都被清空），一并清掉。
  latestChildSessionLoadBySession.clear();
}

// [2026-10-02] 子会话历史请求序号：只有“同一 session 的最新一次请求”能写回 store。
// Why: 重试与首次加载可能同时在飞，或用户快速在 A/B 子会话之间来回切换，先发的
// 请求后返回就会用旧响应覆盖新响应（串会话/回退到旧内容）。How: 每个 session 记录
// 最新序号，响应回来先比对，过期直接丢弃。Purpose: 异步结果只落到自己那一格。
let childSessionLoadSeq = 0;
const latestChildSessionLoadBySession = new Map<string, number>();

function beginChildSessionLoad(sessionId: string): number {
  const token = ++childSessionLoadSeq;
  latestChildSessionLoadBySession.set(sessionId, token);
  return token;
}

function isLatestChildSessionLoad(sessionId: string, token: number): boolean {
  if (latestChildSessionLoadBySession.get(sessionId) !== token) return false;
  // 消费掉序号，映射只保留在飞请求，避免长时间运行后无限增长。
  latestChildSessionLoadBySession.delete(sessionId);
  return true;
}

export async function loadSessionHistoryIntoStore(
  conversationId: string,
  sessionId: string,
  set: StoreSetter,
  get: StoreGetter,
  older = false,
): Promise<boolean> {
  const initial = get();
  const isActive = () => get().activeConversationId === conversationId && getActiveConversation(get())?.sessionId === sessionId;
  if (!isActive()) return false;
  parentRequest?.abort();
  const request = new AbortController();
  parentRequest = request;
  const current = () => parentRequest === request && isActive();
  const offset = older ? initial.historyLoadedCount : 0;
  // A reconnect should retain the page window that the user was reading.
  const limit = older ? HISTORY_PAGE_SIZE : Math.min(10000, Math.max(HISTORY_PAGE_SIZE, initial.historyLoadedCount));
  set({ isLoadingMoreHistory: true, historyError: null });
  try {
    const [page, children] = await Promise.all([
      getSessionHistoryPage(sessionId, limit, offset, undefined, request.signal),
      older ? [] : getSessionChildren(sessionId),
    ]);
    if (!current()) return false;
    const state = get();
    const loadedSeq = page.notification_seq ?? 0;
    const delivered = state.deliveredSeq[sessionId] || 0;
    const history = page.messages;
    let hydrated: ChatStoreState;
    let nextBoundary: StructuredMessage[];
    if (older) {
      // Offsets are relative to the tail. A new message during a request can
      // make the older page overlap the first loaded page.
      if (page.total < initial.historyTotal) {
        return loadSessionHistoryIntoStore(conversationId, sessionId, set, get);
      }
      const overlap = page.total - initial.historyTotal;
      if (overlap >= history.length && page.has_more) {
        set({ historyLoadedCount: offset + overlap, historyTotal: page.total });
        return loadSessionHistoryIntoStore(conversationId, sessionId, set, get, true);
      }
      const preceding = overlap ? history.slice(0, Math.max(0, history.length - overlap)) : history;
      const rows = preceding.concat(boundary);
      // Reuse the reconciliation path for a shared turn. A tool may already
      // have finished or received an approval while this page was in flight.
      const rebuilt = hydrateStructuredHistory(state, sessionId, conversationId, rows, 'prepend');
      const existing = state.messageOrderByConversation[conversationId] || [];
      const known = new Set(existing);
      const added = (rebuilt.messageOrderByConversation[conversationId] || []).filter(id => !known.has(id));
      const tools = new Set(state.toolExecutionOrder);
      hydrated = {
        ...state,
        messagesById: rebuilt.messagesById,
        messageOrderByConversation: { ...state.messageOrderByConversation, [conversationId]: [...added, ...existing] },
        toolExecutionsById: rebuilt.toolExecutionsById,
        toolStableIdByExternalId: rebuilt.toolStableIdByExternalId,
        toolStableIdByIndex: rebuilt.toolStableIdByIndex,
        toolExecutionOrder: [...rebuilt.toolExecutionOrder.filter(id => !tools.has(id)), ...state.toolExecutionOrder],
      };
      nextBoundary = leadingTurn(rows);
    } else {
      const preserve = shouldPreserveConversationMessagesDuringHistoryLoad(state, conversationId, sessionId)
        || loadedSeq < delivered || (state.lastSeqBySession[sessionId] !== initial.lastSeqBySession[sessionId]);
      hydrated = hydrateStructuredHistory(state, sessionId, conversationId, history, preserve) as ChatStoreState;
      nextBoundary = leadingTurn(history);
    }
    boundary = page.has_more ? nextBoundary : [];
    retryLatest = false;
    set({
      ...hydrated,
      childNodes: older ? state.childNodes : mergeChildNodesFromSessionChildren(state.childNodes, children, conversationId),
      deliveredSeq: !older && loadedSeq > delivered && history.length
        ? { ...state.deliveredSeq, [sessionId]: loadedSeq } : state.deliveredSeq,
      historyFullyLoaded: !page.has_more,
      historyLoadedCount: offset + history.length,
      historyTotal: page.total,
      isLoadingMoreHistory: false,
      historyError: null,
    });
    return true;
  } catch {
    if (!current()) return false;
    retryLatest = !older;
    set({ isLoadingMoreHistory: false, historyError: older ? '加载更早的消息失败' : '加载历史消息失败' });
    return false;
  } finally {
    if (parentRequest === request) parentRequest = undefined;
  }
}

export async function loadMoreHistoryIntoStore(set: StoreSetter, get: StoreGetter): Promise<void> {
  const state = get();
  const active = getActiveConversation(state);
  if (!active?.sessionId || state.viewingChildSessionId || state.isLoadingMoreHistory
      || (state.historyFullyLoaded && !state.historyError)) return;
  await loadSessionHistoryIntoStore(active.id, active.sessionId, set, get, !retryLatest && state.historyLoadedCount > 0);
}

export async function loadChildSessionHistoryIntoStore(
  sessionId: string,
  set: StoreSetter,
  taskId?: string,
): Promise<void> {
  // [AutoC 2026-06-16] Load a child agent session into its derived child conversation.
  // Why: viewing a child node uses a separate message list keyed by child session id.
  // How: fetch structured history, hydrate it under child:<session>, and cache ordered
  // messages in childSessionMessages. Purpose: the child view stays isolated from the
  // parent conversation while using the same hydration code.
  const storeGenerationAtEntry = captureStoreGeneration();
  const loadToken = beginChildSessionLoad(sessionId);

  let history: StructuredMessage[];
  let memberSession: boolean;
  try {
    // Direct links from the activity monitor need not have a /children row.
    const page = await getSessionHistoryPage(sessionId, 200, 0, taskId);
    history = page.messages;
    memberSession = page.member_session === true;
  } catch (error) {
    if (!isCurrentStoreGeneration(storeGenerationAtEntry)) return;
    if (!isLatestChildSessionLoad(sessionId, loadToken)) return;
    // 404 表示该子会话确实不存在（已被 TTL 清理）：这是“无记录”，重试也没意义。
    // 其余错误（网络/5xx/响应异常）记为失败，视图给重试入口。
    const notFound = error instanceof Error && /^404\b/.test(error.message);
    set((state) => ({
      // 保留已有缓存：失败不能把上一个成功结果或事件流实时累积的消息抹掉。
      childSessionMessages: {
        ...state.childSessionMessages,
        [sessionId]: state.childSessionMessages[sessionId] || [],
      },
      childSessionEmpty: {
        ...state.childSessionEmpty,
        [sessionId]: notFound,
      },
      childSessionLoadFailed: {
        ...state.childSessionLoadFailed,
        [sessionId]: !notFound,
      },
    }));
    return;
  }

  // 请求飞行期间登出（resetState）了：旧世代的历史不能重新填满清空后的 store。
  if (!isCurrentStoreGeneration(storeGenerationAtEntry)) return;
  if (!isLatestChildSessionLoad(sessionId, loadToken)) return;

  const conversationId = getChildConversationId(sessionId);
  try {
    set((state) => {
      const hydrated = hydrateStructuredHistory(state, sessionId, conversationId, history, false);
      return {
        ...hydrated,
        ...(state.viewingChildSessionId === sessionId ? {
          viewingMemberSession: state.viewingMemberSession || memberSession,
        } : {}),
        childSessionMessages: {
          ...state.childSessionMessages,
          [sessionId]: selectOrderedMessagesFromState(hydrated, conversationId),
        },
        // [2026-09-13] 记录空结果：区分“还在加载”与“已确认无记录”，子会话
        // 视图据此显示明确提示（会话已被 TTL 清理或本身无输出）。
        childSessionEmpty: {
          ...state.childSessionEmpty,
          [sessionId]: history.length === 0,
        },
        childSessionLoadFailed: {
          ...state.childSessionLoadFailed,
          [sessionId]: false,
        },
      };
    });
  } catch {
    // [2026-10-02] 历史体损坏导致 hydration 抛错时，也必须落一个终态，
    // 否则视图永远停在“正在加载子会话记录…”。
    set((state) => ({
      childSessionLoadFailed: {
        ...state.childSessionLoadFailed,
        [sessionId]: true,
      },
    }));
  }
}
