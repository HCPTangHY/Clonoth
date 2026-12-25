// ── Global WebSocket Event Pump ──────────────────────────────────────────────
// [AutoC 2026-06-16] Extracted from chatStore.ts.
// Why: chatStore.ts mixed the realtime connection loop with UI actions and history
// recovery. How: keep WebSocket connection, reconnect state, and event routing here,
// while refreshing server-owned approval rules and receiving Zustand set/get
// as parameters. Purpose: this module owns realtime side effects without importing the store singleton or
// creating store dependency cycles.

import { connectGlobalWS, disconnectGlobalWS, getSessionChildren } from '../api';
import type { SessionTitleFields } from '../api/supervisorClient';
import { refreshActiveNode, useSettingsStore } from './settingsStore';
import { useSessionApprovalStore } from './sessionApprovalStore';
import { dispatchPluginEvent } from './pluginRuntime';
import { reduceChatEvent } from './eventReducer';
import { closeDesktopNotifications, onSessionNotification, reconcileNotifications } from './notifications';
import {
  appendAgentRouteEventLog,
  createReducerEventForChildSession,
  createReducerEventForConversation,
  getChildNodeSessionId,
  getEventPayload,
  isAgentEventRoutedToConversation,
  isConversationGenerating,
  isTerminalTaskEvent,
  maybeUpdateContextUsageFromEvent,
  resolveEventConversationId,
  seedConversationRouteForEvent,
  syncConversationsAfterEvent,
  updateChildNodesByEvent,
  updateGeneratingByEvent,
  updateTaskActivitiesByEvent,
} from './eventRouting';
import {
  _compactedSessionIds,
  getActiveConversation,
  getChildConversationId,
  getStringValue,
  mergeChildNodesFromSessionChildren,
  mergeSessionTitle,
  selectOrderedMessagesFromState,
  sortConversationsByRecency,
} from './chatTypes';
import type { ChatStoreState, ConversationMeta, StoreGetter, StoreSetter } from './chatTypes';
import {
  loadContextUsageIntoStore,
  prefetchSessionPendingApprovals,
  replayPendingApprovals,
  restoreGeneratingStateFromBackend,
} from './sessionRecovery';
import { captureStoreGeneration, isCurrentStoreGeneration, loadSessionHistoryIntoStore } from './historyLoader';
import { MAX_EVENT_LOG } from './eventReducerShared';

let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

// The first title event can arrive before /inbound tells us which session owns the draft.
// Keep only unmatched updates, never create or activate a conversation from an event.
const earlyTitles = new Map<string, ConversationMeta>();

export function receiveSessionTitle(set: StoreSetter, sid: string, row: SessionTitleFields, allowEarly = false) {
  if (!sid || typeof row.title !== 'string') return;
  set(state => {
    const index = state.conversations.findIndex(c => c.sessionId === sid);
    if (index < 0) {
      if (allowEarly) {
        const before = earlyTitles.get(sid) || { id: '', sessionId: sid, title: '', updatedAt: '' };
        earlyTitles.set(sid, mergeSessionTitle(before, row));
        if (earlyTitles.size > 64) earlyTitles.delete(earlyTitles.keys().next().value!);
      }
      return state;
    }
    const current = state.conversations[index];
    const next = mergeSessionTitle(current, row);
    if (next === current) return state;
    const conversations = [...state.conversations];
    conversations[index] = next;
    return { conversations };
  });
}

export function takeEarlyTitle(sid: string): SessionTitleFields {
  const early = earlyTitles.get(sid);
  earlyTitles.delete(sid);
  return early ? { title: early.title, title_revision: early.titleRevision } : {};
}

// Keep every event in wire order while publishing at most one snapshot per
// frame. The timer also works when a hidden tab pauses animation frames.
type StreamUpdate = (state: ChatStoreState) => ChatStoreState;
let pending: StreamUpdate[] = [];
let frame: number | undefined;
let deadline: ReturnType<typeof setTimeout> | undefined;

function clearPending() {
  if (frame !== undefined) cancelAnimationFrame(frame);
  clearTimeout(deadline);
  frame = deadline = undefined;
  pending = [];
}

function flushPending(set: StoreSetter) {
  if (!pending.length) return;
  const updates = pending;
  clearPending();
  set((state) => {
    // Routing only needs the latest log entry. Append to a short private
    // tail here and copy the existing (up to 3000-row) window once per frame.
    const start: ChatStoreState = { ...state, eventLog: [] };
    let next = start;
    for (const update of updates) {
      try { next = update(next); }
      catch (error) { console.warn('Invalid stream event', error); }
    }
    if (next === start) return state;
    if (!next.eventLog.length) return { ...next, eventLog: state.eventLog };
    const startIndex = Math.max(0, state.eventLog.length + next.eventLog.length - MAX_EVENT_LOG);
    const eventLog = state.eventLog.slice(startIndex);
    eventLog.push(...next.eventLog);
    return { ...next, eventLog };
  });
}

function enqueue(update: StreamUpdate, set: StoreSetter) {
  pending.push(update);
  if (pending.length > 1) return;
  const batch = pending;
  const flush = () => { if (pending === batch) flushPending(set); };
  if (typeof requestAnimationFrame === 'function') frame = requestAnimationFrame(flush);
  deadline = setTimeout(flush, 64);
}

function clearReconnectTimer() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// [2026-09-13] /children 兜底轮询：事件驱动之外补齐子节点列表刷新。
// Why: 会话激活期间 /children 只在切换会话/启动/重连时拉取，子节点的创建与
// 终态在页面停留时只能依赖 WS 任务事件，事件丢失时侧边栏长期不同步。
// How: 每 30s 对当前活跃会话拉一次 /children 增量合并（幂等，按 sessionId 覆写）。
// Purpose: 子节点列表在事件遗漏时也能在半分钟内自愈。
// 并发/串会话保护：上一轮未返回时跳过本轮，避免请求堆叠；响应回来后再读一次
// 活跃会话，会话已切换则丢弃结果，避免把子节点写进错误的会话树。
let childrenPollTimer: ReturnType<typeof setInterval> | null = null;
let childrenPollInFlight = false;

function stopChildrenPolling(): void {
  if (childrenPollTimer) {
    clearInterval(childrenPollTimer);
    childrenPollTimer = null;
  }
  childrenPollInFlight = false;
}

async function pollSessionChildren(set: StoreSetter, get: StoreGetter): Promise<void> {
  if (childrenPollInFlight) return;
  const active = getActiveConversation(get());
  const sessionId = active?.sessionId || '';
  if (!active || !sessionId) return;
  const conversationId = active.id;
  childrenPollInFlight = true;
  try {
    const children = await getSessionChildren(sessionId);
    set((state) => {
      // 请求飞行期间用户可能已切换会话：丢弃过期结果，不写错会话。
      if (getActiveConversation(state)?.sessionId !== sessionId) return {};
      return {
        childNodes: mergeChildNodesFromSessionChildren(state.childNodes, children, conversationId),
      };
    });
  } catch {
    // 后端暂不可达时跳过本轮，下个周期重试
  } finally {
    childrenPollInFlight = false;
  }
}

function startChildrenPolling(set: StoreSetter, get: StoreGetter): void {
  // 幂等：重复调用（重连、重复 startEventPump）只保留一个定时器。
  stopChildrenPolling();
  childrenPollTimer = setInterval(() => {
    void pollSessionChildren(set, get);
  }, 30_000);
}

export function stopEventPump(): void {
  // [AutoC 2026-06-16] Stop the realtime connection from one exported function.
  // Why: resetState must close WebSocket without knowing eventPump internals. How:
  // clear the reconnect timer and delegate socket closure to the API client. Purpose:
  // chatStore reset remains small and deterministic.
  clearPending();
  clearReconnectTimer();
  stopChildrenPolling();
  disconnectGlobalWS();
}

export function resetEventPumpState(): void {
  // Logout invalidates cached rules and in-flight reads as well as live events.
  clearPending();
  clearReconnectTimer();
  stopChildrenPolling();
  closeDesktopNotifications();
  earlyTitles.clear();
  useSessionApprovalStore.getState().reset();
}

export function startEventPump(set: StoreSetter, get: StoreGetter): void {
  // [AutoC 2026-06-16] Start the global WebSocket event pump through injected store
  // accessors. Why: importing the store singleton here would create a cycle. How: all
  // store reads and writes go through set/get supplied by chatStore. Purpose: realtime
  // routing, reconnect recovery, and history reconciliation stay behavior-compatible.
  flushPending(set);
  clearReconnectTimer();
  const generation = captureStoreGeneration();
  const currentConnectionStatus = get().connectionStatus;
  if (currentConnectionStatus !== 'open' && currentConnectionStatus !== 'reconnecting') {
    set({ connectionStatus: 'connecting' });
  }
  startChildrenPolling(set, get);

  connectGlobalWS(
    0,
    (event) => {
      if (!isCurrentStoreGeneration(generation)) return;
      // [AutoC 2026-08-22] Plugin event tap: every incoming event reaches plugin
      // subscribers before the store reducer runs, regardless of whether the
      // reducer routes it to a conversation. Slot plugins get reactivity without
      // the host re-rendering for them.
      // Transport/notification frames are not chat events: a read on a second
      // device must not reorder conversations or append a card to the chat.
      // Final replies, notifications and approval changes must observe every
      // earlier delta, even when the browser has not painted the frame yet.
      const streaming = event.type === 'stream_delta' || event.type === 'tool_call_delta';
      if (!streaming) flushPending(set);
      if (event.type === 'notification_ready') {
        void reconcileNotifications(set, get);
        return;
      }
      if (event.type === 'session_notification') {
        onSessionNotification(event, set, get);
        return;
      }
      dispatchPluginEvent(event.type, event.payload);
      if (!isCurrentStoreGeneration(generation)) return;

      if (event.type === 'session_title_changed') {
        receiveSessionTitle(set, event.session_id, event.payload, true);
        return;
      }
      if (event.type === 'history_replaced') {
        const state = get();
        const id = state.conversationIdsBySession[event.session_id];
        if (!id) return;
        _compactedSessionIds.add(event.session_id);
        if (state.activeConversationId === id && !state.viewingChildSessionId) {
          void loadSessionHistoryIntoStore(id, event.session_id, set, get);
          void loadContextUsageIntoStore(event.session_id, set, get);
        }
        return;
      }
      if (event.type === 'node_switch') {
        const state = get();
        if ((state.viewingChildSessionId || getActiveConversation(state)?.sessionId) === event.session_id) {
          void refreshActiveNode(event.session_id).catch(() => {});
        }
      }
      if (event.type === 'workspace_updated') {
        // Workspace changes are metadata, not new turns; never reroute or reorder the chat.
        if (typeof event.payload.name !== 'string') return;
        const workspaceName = event.payload.name.trim();
        const state = get();
        if (!state.viewingChildSessionId && getActiveConversation(state)?.sessionId === event.session_id) {
          useSettingsStore.getState().setSessionWorkspaceName(workspaceName);
        }
        set(current => ({ conversations: current.conversations.map(conv => conv.sessionId === event.session_id
          ? { ...conv, workspaceName: workspaceName || undefined } : conv) }));
        return;
      }

      let shouldReconcileTerminalTask = false;
      let shouldRefreshContextUsage = false;

      maybeUpdateContextUsageFromEvent(event, get);

      const update = (state: ChatStoreState): ChatStoreState => {
        // Waits are transient activity, not conversation updates. Use event identity
        // for replay protection: synthetic approval records use wall-clock sequence numbers.
        if (event.type === 'llm_network_wait') {
          const stamped = reduceChatEvent(state, event) as ChatStoreState;
          if (stamped === state) return state;
          return { ...stamped, taskActivities: updateTaskActivitiesByEvent(state.taskActivities, event) };
        }
        const taskActivities = updateTaskActivitiesByEvent(state.taskActivities, event);
        const stateWithTaskActivity = { ...state, taskActivities };
        const conversationId = resolveEventConversationId(stateWithTaskActivity, event);

        if (!conversationId) {
          return { ...state, connectionStatus: 'open', taskActivities };
        }

        const payload = getEventPayload(event);
        const isAgentChildRoute = isAgentEventRoutedToConversation(stateWithTaskActivity, payload, conversationId);
        const reducerEvent = createReducerEventForConversation(event, payload, conversationId, isAgentChildRoute);
        const routedState = seedConversationRouteForEvent(stateWithTaskActivity, event, conversationId);
        const childNodes = updateChildNodesByEvent(routedState, event, conversationId);

        if (isAgentChildRoute) {
          const childSessionId = getChildNodeSessionId(event, payload);
          let nextState = appendAgentRouteEventLog({ ...routedState, childNodes }, event, conversationId);
          const viewChild = state.viewingChildSessionId;
          const childMatch = viewChild && (
            childSessionId === viewChild
            || event.session_id === viewChild
            || getStringValue(payload.parent_session_id) === viewChild
          );
          const effectiveChildId = childSessionId || viewChild;
          if (effectiveChildId && childMatch) {
            const childConversationId = getChildConversationId(effectiveChildId);
            const childEvent = createReducerEventForChildSession(event, payload, effectiveChildId);
            const reducedChildState = reduceChatEvent(nextState, childEvent);
            nextState = {
              ...(reducedChildState as ChatStoreState),
              conversationIdsBySession: nextState.conversationIdsBySession,
              childSessionMessages: {
                ...nextState.childSessionMessages,
                [effectiveChildId]: selectOrderedMessagesFromState(reducedChildState, childConversationId),
              },
            };
          }
          return {
            ...nextState,
            taskActivities,
            connectionStatus: 'open' as const,
          };
        }

        if (event.type === 'compact_done' && payload.success === true) {
          _compactedSessionIds.add(event.session_id);
          shouldRefreshContextUsage = true;
        }

        const reducedState = reduceChatEvent(routedState, reducerEvent) as ChatStoreState;
        if (reducedState === routedState) return state;
        const conversations = syncConversationsAfterEvent(state.conversations, reducedState, reducerEvent, conversationId);
        const { generatingBySession, activeTaskBySession } = updateGeneratingByEvent({ ...routedState, conversations }, reducerEvent, conversationId);
        const isGenerating = isConversationGenerating(
          conversations,
          state.activeConversationId,
          generatingBySession,
          state.isGenerating,
          state.viewingChildSessionId,
        );

        if (isTerminalTaskEvent(event)) {
          shouldReconcileTerminalTask = true;
        }

        let childSessionMessages = state.childSessionMessages;
        const viewingChild = state.viewingChildSessionId;
        if (viewingChild && conversationId === getChildConversationId(viewingChild)) {
          childSessionMessages = {
            ...childSessionMessages,
            [viewingChild]: selectOrderedMessagesFromState(reducedState, conversationId),
          };
        }

        return {
          ...reducedState,
          conversations,
          generatingBySession,
          activeTaskBySession,
          childNodes,
          childSessionMessages,
          taskActivities,
          connectionStatus: 'open',
          isGenerating,
        };
      };
      if (streaming) return enqueue(update, set);
      set(update);

      if (event.type === 'session_approval_rules_changed') {
        useSessionApprovalStore.getState().refresh();
      }

      if (shouldReconcileTerminalTask) {
        set((state) => ({ conversations: sortConversationsByRecency(state.conversations) }));
        const activeAfterTerminal = getActiveConversation(get());
        if (activeAfterTerminal?.sessionId) {
          void loadContextUsageIntoStore(activeAfterTerminal.sessionId, set, get);
        }
      }

      if (shouldRefreshContextUsage) {
        void loadContextUsageIntoStore(event.session_id, set, get);
      }
    },
    () => {
      if (!isCurrentStoreGeneration(generation)) return;
      const wasReconnecting = get().connectionStatus === 'reconnecting';
      set({ connectionStatus: 'open' });
      if (wasReconnecting) {
        useSessionApprovalStore.getState().refresh();
        const state = get();
        const active = state.conversations.find((conversation) => conversation.id === state.activeConversationId);
        if (state.viewingChildSessionId) {
          const child = state.viewingChildSessionId;
          void restoreGeneratingStateFromBackend(getChildConversationId(child), child, set, get, { reloadHistory: false });
        }
        if (active?.sessionId) {
          void (async () => {
            const pendingApprovalsPromise = prefetchSessionPendingApprovals(active.sessionId);
            await loadSessionHistoryIntoStore(active.id, active.sessionId, set, get);
            if (!isCurrentStoreGeneration(generation) || getActiveConversation(get())?.sessionId !== active.sessionId) return;
            await replayPendingApprovals(active.sessionId, set, get, pendingApprovalsPromise);
            if (!isCurrentStoreGeneration(generation) || getActiveConversation(get())?.sessionId !== active.sessionId) return;
            await restoreGeneratingStateFromBackend(active.id, active.sessionId, set, get, { reloadHistory: false });
          })();
        }
      }
    },
    () => {
      if (!isCurrentStoreGeneration(generation)) return;
      flushPending(set);
      set({ connectionStatus: 'reconnecting' });
      reconnectTimer = setTimeout(() => startEventPump(set, get), 2000);
    },
  );
}
