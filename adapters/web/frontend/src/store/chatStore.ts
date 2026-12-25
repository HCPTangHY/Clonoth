// ── Zustand Chat Store — Actions & Startup Loading ──────────────────────────
// [AutoC 2026-06-16] Refactored into four files.
// Why: chatStore.ts had grown to own realtime event pumping, session recovery,
// history loading, and store actions at the same time. How: WebSocket logic moved
// to eventPump.ts, reconnect/session recovery moved to sessionRecovery.ts, and
// history hydration helpers moved to historyLoader.ts. Purpose: this file now owns
// only startup session loading and the Zustand useChatStore action surface.
import { create } from 'zustand';
import { useClientPrefsStore } from './clientPrefsStore';
import { refreshActiveNode, useSettingsStore } from './settingsStore';
import { clearComposerDrafts } from './composerModes';
import { clearPluginStates } from './pluginRuntime';
import { compileApprovalPreset } from './sessionApprovalRules';
import { useSessionApprovalStore } from './sessionApprovalStore';

import {
  cancelActiveTasks,
  deleteSession,
  listAllSessions,
  postInbound,
  preemptTask,
  retryInbound,
  uploadAttachment,
  getOrCreateWebSession,
  updateSessionApprovalRules,
  updateSessionProviderOverride,
  updateSessionTitle,
  getStoredAdminToken,
} from '../api/supervisorClient';
import type { Attachment } from '../types/message';
import { createInitialChatState } from './eventReducer';
import { getUserMessageId } from './eventReducerPayload';
import { upsertMessage } from './eventReducerState';

// ── Re-exports from chatTypes (public API surface) ─────────────────────────
export type {
  ChatStoreState,
  ChildNodeState,
  ChildNodeStatus,
  ConnectionStatus,
  ContextUsageState,
  ConversationMeta,
  StoreSetter,
  StoreGetter,
  TaskActivity,
  TaskActivityPhase,
} from './chatTypes';
import type { ChatStoreState, StoreSetter, StoreGetter } from './chatTypes';
import {
  conversationFromSession,
  createConversationId,
  createConversationMeta,
  createStoreBase,
  getActiveConversation,
  getChildConversationId,
  getConversationIdFromHash,
  getStringValue,
  isEntryBranchSessionId,
  isReadOnlyChild,
  isRecord,
  loadLastActiveConversationId,
  mergeSessionTitle,
  normalizeContextUsage,
  normalizeConversationKey,
  saveLastActiveConversationId,
  selectOrderedMessagesFromState,
  setHashForConversation,
  sortConversationsByRecency,
  titleFromSession,
  upsertConversationMeta,
} from './chatTypes';
import {
  isConversationGenerating,
  restoreNetworkWaits,
  selectChildNodesFromState,
  selectHasActiveChildNodesFromState,
} from './eventRouting';
import { removeConversationMessages } from './historyHydration';
import { receiveSessionTitle, resetEventPumpState, startEventPump, stopEventPump, takeEarlyTitle } from './eventPump';
import {
  loadContextUsageIntoStore,
  prefetchSessionPendingApprovals,
  replayPendingApprovals,
  restoreGeneratingStateFromBackend,
} from './sessionRecovery';
import {
  loadMoreHistoryIntoStore,
  resetHistoryPagination,
  captureStoreGeneration,
  invalidateStoreGeneration,
  isCurrentStoreGeneration,
  loadChildSessionHistoryIntoStore,
  loadSessionHistoryIntoStore,
} from './historyLoader';

// ── Module-level State ─────────────────────────────────────────────────────

// Only a new draft may consume its one-off selection. Existing sessions can
// receive an optional initialization hint but never need a client preference.
function newConversationEntry(explicit?: string): string {
  const { pendingEntryNodeId, entryNodeId } = useSettingsStore.getState();
  const node = explicit?.trim() || pendingEntryNodeId || entryNodeId;
  if (!node) throw new Error('请先选择新对话的入口节点。');
  return node;
}

let startupLoaded = false;

// Session setup must finish before a plugin can start model work. Failed setup
// leaves no task, and retries reuse the same conversation/session identity.
const composerSessions = new Map<string, Promise<string>>();
export async function ensureComposerSession(conversationId: string, isCurrent: () => boolean): Promise<string> {
  const existing = useChatStore.getState().conversations.find(item => item.id === conversationId);
  if (existing?.sessionId) return existing.sessionId;
  let pending = composerSessions.get(conversationId);
  if (!pending) {
    const settings = useSettingsStore.getState();
    const nodeId = newConversationEntry();
    const override = settings.pendingProviderOverride;
    const defaults = useClientPrefsStore.getState();
    const rules = compileApprovalPreset(defaults.approvalLevel, defaults.autoApproveTools);
    pending = (async () => {
      const result = await getOrCreateWebSession(`web:${conversationId}`, nodeId);
      if (!isCurrent()) throw new Error('会话已切换，目标未提交。');
      if (override) {
        const saved = await updateSessionProviderOverride(result.session_id, getStoredAdminToken(), override);
        useSettingsStore.getState().setSessionProviderOverride(saved);
        useSettingsStore.getState().setPendingProviderOverride(null);
      }
      if (!isCurrent()) throw new Error('会话已切换，目标未提交。');
      await updateSessionApprovalRules(result.session_id, rules);
      if (!isCurrent()) throw new Error('会话已切换，目标未提交。');
      receiveSessionTitle(useChatStore.setState, result.session_id, result, true);
      return result.session_id;
    })();
    composerSessions.set(conversationId, pending);
  }
  try { return await pending; }
  catch (error) { composerSessions.delete(conversationId); throw error; }
}

export function bindComposerSession(conversationId: string, sessionId: string, activate: boolean): void {
  const state = useChatStore.getState();
  useChatStore.setState(current => ({
    conversations: upsertConversationMeta(current.conversations, {
      id: conversationId, sessionId, updatedAt: new Date().toISOString(),
    }),
    conversationIdsBySession: { ...current.conversationIdsBySession, [sessionId]: conversationId },
    ...(activate ? { activeConversationId: conversationId, ...(conversationId === state.activeConversationId ? {} : resetHistoryPagination()) } : {}),
  }));
  receiveSessionTitle(useChatStore.setState, sessionId, takeEarlyTitle(sessionId));
  if (activate) {
    useSettingsStore.getState().setPendingEntryNodeId('');
    setHashForConversation(conversationId);
    saveLastActiveConversationId(conversationId);
  }
  void useSessionApprovalStore.getState().load(sessionId);
  startEventPump(useChatStore.setState, useChatStore.getState);
}

type UploadedMessageAttachment = {
  name: string;
  size: number;
  type?: string;
  path?: string;
  url?: string;
  mime_type?: string;
};

async function uploadMessageAttachments(
  attachments: readonly Attachment[] | undefined,
  conversationKey: string,
): Promise<UploadedMessageAttachment[] | undefined> {
  if (!attachments || attachments.length === 0) return undefined;
  return Promise.all(
    attachments.map(async (attachment: Attachment) => {
      if (attachment.file) {
        const result = await uploadAttachment(attachment.file, conversationKey);
        if (!result?.path) throw new Error('服务器未返回附件路径。');
        return {
          name: result.name,
          size: result.size,
          type: result.type,
          path: result.path,
          mime_type: result.mime_type,
        };
      }
      return {
        name: attachment.name || attachment.path?.split('/').pop() || '附件',
        size: attachment.size ?? 0,
        type: attachment.type,
        path: attachment.path,
        url: attachment.url?.startsWith('blob:') ? undefined : attachment.url,
        mime_type: attachment.mime_type,
      };
    }),
  );
}

// Merge a newly created server session without replacing drafts or restarting the event pump.
export function openWebSession(row: unknown) {
  if (!isRecord(row) || row.channel !== 'web' || row.parent_session_id || row.member_session
      || typeof row.session_id !== 'string' || !row.session_id || isEntryBranchSessionId(row.session_id)
      || typeof row.conversation_key !== 'string' || !row.conversation_key.startsWith('web:')) {
    throw new Error('无效的 Web 会话。');
  }
  const { session_id: sessionId, conversation_key: key } = row;
  const id = normalizeConversationKey(key);
  const current = useChatStore.getState();
  const existing = current.conversations.find(c => c.id === id);
  if (!id || (existing && existing.sessionId !== sessionId)
      || (current.conversationIdsBySession[sessionId] && current.conversationIdsBySession[sessionId] !== id)) {
    throw new Error('会话标识冲突，请刷新列表。');
  }
  if (!existing) {
    useChatStore.setState(state => ({
      conversations: sortConversationsByRecency(upsertConversationMeta(state.conversations, {
        id, sessionId, title: titleFromSession(key, sessionId), updatedAt: new Date().toISOString(),
        workspaceName: typeof row.workspace_name === 'string' ? row.workspace_name : undefined,
      })),
      conversationIdsBySession: { ...state.conversationIdsBySession, [sessionId]: id },
    }));
  }
  receiveSessionTitle(useChatStore.setState, sessionId, row);
  receiveSessionTitle(useChatStore.setState, sessionId, takeEarlyTitle(sessionId));
  useChatStore.getState().selectConversation(id);
}

async function loadStartupSessions(set: StoreSetter, get: StoreGetter) {
  if (startupLoaded) return;
  startupLoaded = true;
  // [2026-10-02] 捕获 store 世代：resetState（登出）会让这一轮的所有异步结果作废。
  // Why: 登出与启动列表/首个会话历史会并发；旧响应若写回就会把上一个账号的会话
  // 列表/消息填进已清空的 store，并重新拉一条事件泵（登出后仍有 socket 与轮询）。
  // How: 每次 await 之后比对世代，不匹配就整轮退出（不写 store、不启泵）。
  // Purpose: 登出即彻底断开，重新登录只由新的一轮 startup 建立连接。
  const storeGeneration = captureStoreGeneration();

  // [2026-09-02] Why: a fixed 50-row page could hide older web conversations once
  // the registry grows. How: paginate channel=web until a short page ends the scan.
  // Purpose: the sidebar always reflects every web session, not just the newest 50.
  let serverSessions: Awaited<ReturnType<typeof listAllSessions>> = [];
  try {
    serverSessions = await listAllSessions('web');
  } catch {
    // 请求飞行期间登出：旧世代不得重启事件泵。
    if (!isCurrentStoreGeneration(storeGeneration)) return;
    // [2026-10-02] 启动列表失败（后端刚重启/网络抖动）不能把启动流程锁死。
    // Why: startupLoaded 在函数开头就被置 true，这里直接 throw 会让本次挂载
    // 既没有会话列表、也没有事件流，且后续 loadStartup 全部被短路。How: 复位
    // 启动标记并启动事件泵（WS 自带重连与历史恢复）。Purpose: 重登/重载后
    // 事件流一定建立，列表与历史可被下一次挂载或重连恢复补上。
    startupLoaded = false;
    startEventPump(set, get);
    return;
  }
  // [2026-10-02] 登出后旧响应必须整体丢弃：不写回旧会话列表、不重启事件泵。
  if (!isCurrentStoreGeneration(storeGeneration)) return;
  const userSessions = (serverSessions || []).filter((session) =>
    !isEntryBranchSessionId(session.session_id)
    && !session.parent_session_id && !session.member_session
  );
  if (userSessions.length === 0) {
    startEventPump(set, get);
    return;
  }

  const seenConversationIds = new Set<string>();
  const conversations = userSessions.flatMap((session) => {
    const conversationId = normalizeConversationKey(session.conversation_key) || session.session_id;
    if (seenConversationIds.has(conversationId)) return [];
    seenConversationIds.add(conversationId);
    return [mergeSessionTitle(conversationFromSession(session), takeEarlyTitle(session.session_id))];
  });

  const sortedConversations = sortConversationsByRecency(conversations);
  set((state) => ({
    conversations: sortedConversations,
    notifications: Object.fromEntries(userSessions.filter((s) => s.notification).map((s) => [s.session_id, s.notification!])),
    generatingBySession: Object.fromEntries(userSessions.filter((s) => s.running).map((s) => [s.session_id, true])),
    activeConversationId: state.activeConversationId || null,
    conversationIdsBySession: sortedConversations.reduce<Record<string, string>>((acc, conversation) => {
      if (conversation.sessionId) acc[conversation.sessionId] = conversation.id;
      return acc;
    }, { ...state.conversationIdsBySession }),
  }));

  startEventPump(set, get);

  const hashConvId = getConversationIdFromHash();
  const persistedActiveId = loadLastActiveConversationId();
  const currentActive = hashConvId || persistedActiveId || get().activeConversationId;
  const activeConv = (currentActive
    ? sortedConversations.find((c) => c.id === currentActive)
    : null) || sortedConversations[0] || null;
  if (activeConv) {
    const current = get().activeConversationId;
    set({ activeConversationId: activeConv.id, ...(current === activeConv.id ? {} : resetHistoryPagination()) });
    saveLastActiveConversationId(activeConv.id);
  }
  if (activeConv?.sessionId) {
    void loadContextUsageIntoStore(activeConv.sessionId, set, get);
    const pendingApprovalsPromise = prefetchSessionPendingApprovals(activeConv.sessionId);
    await loadSessionHistoryIntoStore(activeConv.id, activeConv.sessionId, set, get);
    // 历史加载期间登出：后续的两个恢复请求属于旧账号，不再发出。
    if (!isCurrentStoreGeneration(storeGeneration) || get().activeConversationId !== activeConv.id) return;
    await replayPendingApprovals(activeConv.sessionId, set, get, pendingApprovalsPromise);
    if (!isCurrentStoreGeneration(storeGeneration) || get().activeConversationId !== activeConv.id) return;
    void restoreGeneratingStateFromBackend(activeConv.id, activeConv.sessionId, set, get, { reloadHistory: false });
  }
}

// ── Zustand Store Definition ───────────────────────────────────────────────

export const useChatStore = create<ChatStoreState>((set, get) => ({
  ...createInitialChatState(),
  ...createStoreBase(),

  resetState: () => {
    // [AutoC 2026-06-16] Reset realtime side effects through eventPump.
    // Why: reconnect timers, WebSocket state, and auto-approval state now live outside
    // chatStore.ts. How: stop the socket pump, reset pump-local state, then reset
    // startupLoaded here. Purpose: resetState preserves previous behavior without
    // reaching into module internals.
    stopEventPump();
    resetEventPumpState();
    // [2026-10-02] 递增 store 世代：作废 reset 之前发出的 startup/parent/child
    // 历史响应（含子会话请求序号表）。Why: 登出清空缓存后，在飞的旧响应仍会
    // 写回旧会话/旧消息，child 历史还会重建 childSessionMessages。How: 世代
    // 在 historyLoader 里统一比较（parent 与 child 两条路径共用）。Purpose:
    // 登出后 store 只接受重新登录后的响应。
    invalidateStoreGeneration();
    composerSessions.clear();
    clearComposerDrafts();
    clearPluginStates();
    startupLoaded = false;
    set({
      ...createInitialChatState(),
      ...createStoreBase(),
    });
  },

  selectConversation: (id) => {
    const state = get();
    if (id !== state.activeConversationId) useSettingsStore.getState().setPendingEntryNodeId('');
    const target = state.conversations.find((conversation) => conversation.id === id);
    const targetIsGenerating = target?.sessionId ? Boolean(state.generatingBySession[target.sessionId]) : false;
    setHashForConversation(id);
    saveLastActiveConversationId(id);
    set({
      activeConversationId: id,
      viewingChildSessionId: null,
      viewingChildConversationKey: null,
      contextUsage: target?.sessionId ? state.contextUsageBySession[target.sessionId] || null : null,
      isGenerating: targetIsGenerating,
      ...(id === state.activeConversationId ? {} : resetHistoryPagination()),
    });
    if (target?.sessionId) {
      const isConnected = state.connectionStatus === 'open';
      if (id !== state.activeConversationId) {
        void restoreGeneratingStateFromBackend(id, target.sessionId, set, get, { reloadHistory: false });
      }
      const hasExistingMessages = Boolean(state.messageOrderByConversation[id]?.length);
      const unreadNotLoaded = (state.notifications[target.sessionId]?.last_notification_seq || 0)
        > (state.deliveredSeq[target.sessionId] || 0);
      if (targetIsGenerating && isConnected && hasExistingMessages && !unreadNotLoaded
          && id === state.activeConversationId && state.historyLoadedCount > 0 && !state.historyError) {
        void loadContextUsageIntoStore(target.sessionId, set, get);
        void replayPendingApprovals(target.sessionId, set, get);
        return;
      }
      void (async () => {
        // Fetch pending approvals in parallel with history so large history payloads
        // never delay rendering approval buttons after hydration completes.
        const generation = captureStoreGeneration();
        const pendingApprovalsPromise = prefetchSessionPendingApprovals(target.sessionId);
        await loadSessionHistoryIntoStore(target.id, target.sessionId, set, get);
        if (!isCurrentStoreGeneration(generation) || get().activeConversationId !== id) return;
        await replayPendingApprovals(target.sessionId, set, get, pendingApprovalsPromise);
      })();
      void loadContextUsageIntoStore(target.sessionId, set, get);
    }
  },

  selectChildNodes: (conversationId) => {
    return selectChildNodesFromState(get(), conversationId);
  },

  selectHasActiveChildNodes: (conversationId) => {
    return selectHasActiveChildNodesFromState(get(), conversationId);
  },

  viewChildSession: (sessionId, taskId, conversationKey, memberSession) => {
    const trimmed = sessionId.trim();
    if (!trimmed) return;
    const trimmedTaskId = taskId?.trim() || null;
    const trimmedConversationKey = conversationKey?.trim() || null;
    set((state) => ({
      viewingChildSessionId: trimmed,
      viewingMemberSession: memberSession ?? state.childNodes[trimmed]?.memberSession,
      viewingChildConversationKey: trimmedConversationKey,
      viewingChildTaskId: trimmedTaskId,
      childSessionMessages: {
        ...state.childSessionMessages,
        [trimmed]: [],
      },
      // [2026-09-13] 进入子会话视图时重置空态标记，历史加载完成后重新写入。
      childSessionEmpty: {
        ...state.childSessionEmpty,
        [trimmed]: false,
      },
      // [2026-10-02] 同时复位失败标记：viewChildSession 既是首次进入，也是重试入口，
      // 重试期间视图必须回到“加载中”，不能停在上一轮的失败态。
      childSessionLoadFailed: {
        ...state.childSessionLoadFailed,
        [trimmed]: false,
      },
      contextUsage: state.contextUsageBySession[trimmed] || state.contextUsage,
    }));
    void loadChildSessionHistoryIntoStore(trimmed, set, trimmedTaskId || undefined);
    void loadContextUsageIntoStore(trimmed, set, get);
    // [2026-09-05] Why: entering a running child task from the active-tasks panel
    // showed an idle composer. The child session's generating flags are only set
    // by events flowing through the pump while viewing it; entering after the
    // task started receives nothing, so generatingBySession[child] stayed false
    // and submission fell back to plain inbound instead of preempt. How: query
    // the backend's running-tasks list on entry, same recovery used after a
    // WebSocket reconnect. Purpose: the composer immediately reflects the
    // child's real running state (stop / preempt) without waiting for events.
    void restoreGeneratingStateFromBackend(
      getChildConversationId(trimmed),
      trimmed,
      set,
      get,
      { reloadHistory: false },
    );
  },

  exitChildSession: () => {
    const active = getActiveConversation(get());
    set({
      viewingChildSessionId: null,
      viewingChildConversationKey: null,
      viewingChildTaskId: null,
      contextUsage: active?.sessionId ? get().contextUsageBySession[active.sessionId] || null : null,
    });
    if (active?.sessionId) {
      void loadContextUsageIntoStore(active.sessionId, set, get);
    }
  },

  createConversation: () => {
    const current = get().activeConversationId;
    if (current) {
      useSettingsStore.getState().setPendingEntryNodeId('');
      setHashForConversation(null);
      saveLastActiveConversationId(null);
      set({
        ...resetHistoryPagination(),
        activeConversationId: null,
        viewingChildSessionId: null,
        viewingChildConversationKey: null,
        contextUsage: null,
      });
      return '';
    }
    const meta = createConversationMeta();
    setHashForConversation(meta.id);
    saveLastActiveConversationId(meta.id);
    set((state) => ({
      conversations: upsertConversationMeta(state.conversations, meta),
      ...resetHistoryPagination(),
      activeConversationId: meta.id,
      viewingChildSessionId: null,
      viewingChildConversationKey: null,
    }));
    return meta.id;
  },

  deleteConversation: (id, source) => {
    const wasActive = get().activeConversationId === id;
    const conversation = get().conversations.find((item) => item.id === id);
    if (source !== 'remote' && conversation?.sessionId) {
      void deleteSession(conversation.sessionId).catch(() => undefined);
    }

    set((state) => {
      const conversations = state.conversations.filter((item) => item.id !== id);
      const activeConversationId = state.activeConversationId === id ? conversations[0]?.id || null : state.activeConversationId;
      if (state.activeConversationId === id) {
        setHashForConversation(activeConversationId);
        saveLastActiveConversationId(activeConversationId);
      }
      const nextChatState = removeConversationMessages(state, id);
      const notifications = { ...state.notifications };
      const deliveredSeq = { ...state.deliveredSeq };
      if (conversation?.sessionId) {
        delete notifications[conversation.sessionId];
        delete deliveredSeq[conversation.sessionId];
      }
      const conversationIdsBySession = Object.fromEntries(
        Object.entries(nextChatState.conversationIdsBySession).filter(([, conversationId]) => conversationId !== id),
      );
      const childNodes = Object.fromEntries(
        Object.entries(state.childNodes).filter(([, child]) => child.parentConversationId !== id),
      );

      const generatingBySession = conversation?.sessionId
        ? { ...state.generatingBySession, [conversation.sessionId]: false }
        : state.generatingBySession;

      return {
        ...nextChatState,
        ...(wasActive ? resetHistoryPagination() : {}),
        notifications,
        deliveredSeq,
        conversationIdsBySession,
        conversations,
        activeConversationId,
        viewingChildSessionId: state.viewingChildSessionId && (childNodes[state.viewingChildSessionId] || state.viewingChildConversationKey)
          ? state.viewingChildSessionId
          : null,
        viewingChildConversationKey: state.viewingChildSessionId && (childNodes[state.viewingChildSessionId] || state.viewingChildConversationKey)
          ? state.viewingChildConversationKey
          : null,
        generatingBySession,
        childNodes,
        contextUsage: (() => {
          if (activeConversationId === state.activeConversationId) return state.contextUsage;
          const nextConversation = conversations.find((item) => item.id === activeConversationId);
          return nextConversation?.sessionId ? state.contextUsageBySession[nextConversation.sessionId] || null : null;
        })(),
        isGenerating: isConversationGenerating(conversations, activeConversationId, generatingBySession, false, state.viewingChildSessionId),
      };
    });
    const nextId = get().activeConversationId;
    if (wasActive && nextId) get().selectConversation(nextId);
  },

  renameConversation: async (id, newTitle) => {
    const title = newTitle.trim();
    if (!title || [...title].length > 120) throw new Error('标题应为 1 至 120 个字符。');
    const sid = get().conversations.find(c => c.id === id)?.sessionId;
    if (!sid) throw new Error('请先发送消息，创建会话后再编辑标题。');
    const generation = captureStoreGeneration();
    const saved = await updateSessionTitle(sid, title);
    if (isCurrentStoreGeneration(generation)) receiveSessionTitle(set, sid, saved);
  },

  sendMessage: async (text, attachments, entryNodeId, providerOverride, onUploaded) => {
    const trimmed = text.trim();
    if (!trimmed && !attachments?.length) return;

    // Reserve a destination without navigating away from the welcome draft.
    const state = get();
    if (isReadOnlyChild(state)) throw new Error('当前会话只读，不能直接发送消息。');
    const generation = captureStoreGeneration();
    const temporary = state.viewingChildSessionId;
    const conversationId = temporary ? getChildConversationId(temporary) : state.activeConversationId || createConversationId();
    const conversationKey = temporary ? state.viewingChildConversationKey || temporary : `web:${conversationId}`;
    const first = !temporary && !getActiveConversation(state)?.sessionId;
    const entry = first ? newConversationEntry(entryNodeId)
      : entryNodeId?.trim() || (!temporary && useSettingsStore.getState().entryNodeId) || undefined;
    const defaults = useClientPrefsStore.getState();
    const rules = first ? compileApprovalPreset(defaults.approvalLevel, defaults.autoApproveTools) : undefined;
    const uploaded = await uploadMessageAttachments(attachments, conversationKey);
    if (!isCurrentStoreGeneration(generation)) return;
    onUploaded?.();
    const result = await postInbound({
      conversation_key: conversationKey, text: trimmed, attachments: uploaded, use_context: true,
      entry_node_id: entry, provider_override: providerOverride ?? undefined,
      approval_rules: rules, session_id: temporary || undefined,
    });
    if (!isCurrentStoreGeneration(generation)) return;
    if (result?.accepted !== true || !result.session_id) throw new Error('服务器未确认接收消息。');
    const { session_id: sessionId, inbound_seq: inboundSeq } = result;
    const now = new Date().toISOString();
    const visible = !get().viewingChildSessionId && get().activeConversationId === state.activeConversationId;
    const activate = !temporary && !state.activeConversationId && visible;
    set(current => {
      // The WebSocket may have already delivered this inbound before the POST returned.
      const id = getUserMessageId(conversationId, inboundSeq);
      const insert = inboundSeq > 0 && !current.messagesById[id];
      const messages = insert ? upsertMessage(current, {
        id, conversationId, sessionId, role: 'user', status: 'completed', createdAt: now, updatedAt: now,
        source: { inboundSeq }, attachments: uploaded || [], eventIds: [],
        blocks: [{ id: `${id}|block:text:optimistic`, kind: 'text', text: trimmed, delivery: 'final',
          streaming: false, createdAt: now, updatedAt: now, eventIds: [] }],
      }) : current;
      const conversations = temporary ? current.conversations : upsertConversationMeta(current.conversations, {
        id: conversationId, sessionId, updatedAt: now,
      });
      const activeConversationId = activate ? conversationId : current.activeConversationId;
      const generatingBySession = {
        ...current.generatingBySession,
        [sessionId]: result.handled ? Boolean(current.activeTaskBySession[sessionId]) : true,
      };
      return {
        ...messages, conversations, activeConversationId, generatingBySession,
        ...(activate ? resetHistoryPagination() : {}),
        userMessageByInboundSeq: insert ? { ...current.userMessageByInboundSeq, [inboundSeq]: id } : current.userMessageByInboundSeq,
        childSessionMessages: temporary ? {
          ...current.childSessionMessages, [sessionId]: selectOrderedMessagesFromState(messages, conversationId),
        } : current.childSessionMessages,
        conversationIdsBySession: { ...current.conversationIdsBySession, [sessionId]: conversationId },
        lastSeqBySession: { ...current.lastSeqBySession, [sessionId]: current.lastSeqBySession[sessionId] || 0 },
        isGenerating: isConversationGenerating(conversations, activeConversationId, generatingBySession, false, current.viewingChildSessionId),
      };
    });
    if (!temporary) {
      receiveSessionTitle(set, sessionId, result);
      receiveSessionTitle(set, sessionId, takeEarlyTitle(sessionId));
    }
    if (activate) {
      setHashForConversation(conversationId);
      saveLastActiveConversationId(conversationId);
    }
    if (!temporary && visible) {
      if (first) useSettingsStore.getState().setPendingEntryNodeId('');
      else if (entry && !useSettingsStore.getState().activeNodeId) {
        // A legacy unbound session can acquire its first binding without changing sessionId.
        void refreshActiveNode(sessionId).catch(() => {});
      }
      if (providerOverride) useSettingsStore.getState().setSessionProviderOverride(providerOverride);
      void useSessionApprovalStore.getState().load(sessionId);
    }
    startEventPump(set, get);
  },

  retryMessage: async (messageId: string, newText?: string) => {
    const state = get();
    if (isReadOnlyChild(state)) return;
    const message = state.messagesById[messageId];
    if (!message || message.role !== 'user') return;
    const inboundSeq = message.source.inboundSeq;
    // [2026-08-20] history 消息 id 是 message:{cid}:history:{后端UUID}，拆出原始 id 作凭证；
    // 实时消息 id 是前端生成的，此时靠 inboundSeq。
    const rawMessageId = message.id.includes(':history:')
      ? (message.id.split(':history:').pop() || message.id)
      : message.id;
    if (!inboundSeq && !rawMessageId) return;

    // [2026-08-26] sessionId 优先取消息自身：子会话（临时会话）视图下
    // activeConversation 是父会话，用它会把重试发进父会话——父会话的
    // 分支合并查找能命中子会话消息，还会删掉全部分支 JSONL 再把子会话
    // 原文作为新 inbound 注入父会话，两边串台。消息属于哪个 session
    // 就在哪个 session 内重试。
    const sessionId = message.sessionId || getActiveConversation(state)?.sessionId || '';
    if (!sessionId) return;

    try {
      const result = await retryInbound(sessionId, { inboundSeq, messageId: rawMessageId }, newText);
      if (!result.ok) {
        // [2026-08-26] 失败不再静默：console.error 被 public/error-overlay.js 劫持，
        // 会以全局弹窗形式展示后端 detail（如子会话守卫的 400）。
        console.error(`[retry] 重试请求失败：${result.error || '未知错误'}`);
        return;
      }

      // Remove all messages from the retried message onward in the UI
      const conversationId = message.conversationId;
      const order = state.messageOrderByConversation[conversationId] || [];
      const retryIndex = order.indexOf(messageId);
      if (retryIndex >= 0) {
        const idsToRemove = new Set(order.slice(retryIndex));
        set((current) => {
          const messagesById = { ...current.messagesById };
          for (const id of idsToRemove) delete messagesById[id];
          const newOrder = (current.messageOrderByConversation[conversationId] || []).filter(
            (id) => !idsToRemove.has(id),
          );
          const toolExecutionsById = { ...current.toolExecutionsById };
          const toolExecutionOrder = current.toolExecutionOrder.filter((tid) => {
            const tool = current.toolExecutionsById[tid];
            if (tool && idsToRemove.has(tool.messageId)) {
              delete toolExecutionsById[tid];
              return false;
            }
            return true;
          });
          return {
            messagesById,
            messageOrderByConversation: { ...current.messageOrderByConversation, [conversationId]: newOrder },
            toolExecutionsById,
            toolExecutionOrder,
            isGenerating: true,
            generatingBySession: { ...current.generatingBySession, [sessionId]: true },
          };
        });
      }
    } catch (err) {
      // [2026-08-26] 空改捕获后转发：apiFetch 对非 2xx 抛错（含后端 detail），
      // 转发给 console.error 使全局错误弹窗可见。
      console.error(`[retry] 重试请求失败：${err instanceof Error ? err.message : String(err)}`);
    }
  },

  cancelCurrentTask: async () => {
    const current = get();
    if (isReadOnlyChild(current)) return;
    const activeConversation = getActiveConversation(current);
    const sessionId = current.viewingChildSessionId || activeConversation?.sessionId || '';
    if (!sessionId) return;

    try {
      await cancelActiveTasks(sessionId);
    } catch {}

    set((state) => {
      const nextActiveTask = { ...state.activeTaskBySession };
      delete nextActiveTask[sessionId];
      return {
        isGenerating: false,
        generatingBySession: {
          ...state.generatingBySession,
          [sessionId]: false,
        },
        activeTaskBySession: nextActiveTask,
        taskActivities: restoreNetworkWaits(state.taskActivities, sessionId, []),
      };
    });
  },

  preemptCurrentTask: async (message, attachments, onUploaded) => {
    const state = get();
    if (isReadOnlyChild(state)) throw new Error('当前会话只读，不能追加消息。');
    const generation = captureStoreGeneration();
    const sessionId = state.viewingChildSessionId || getActiveConversation(state)?.sessionId;
    const taskId = sessionId && state.activeTaskBySession[sessionId];
    if (!sessionId || !taskId) throw new Error('当前任务不可用，请稍后重试。');
    const conversationKey = state.viewingChildSessionId ? state.viewingChildConversationKey || sessionId : `web:${state.activeConversationId}`;
    const uploaded = await uploadMessageAttachments(attachments, conversationKey);
    if (!isCurrentStoreGeneration(generation)) return;
    onUploaded?.();
    const result = await preemptTask(taskId, message, uploaded, sessionId);
    if (result?.ok !== true) throw new Error('服务器未确认接收追加消息。');
  },

  updateContextUsage: (data) => {
    const contextUsage = normalizeContextUsage(data);
    if (!contextUsage) return;

    const payload = isRecord(data) ? data : {};
    const sessionId = getStringValue(payload.session_id) || getStringValue(payload.sessionId);

    // [AutoC 2026-08-24] 会话级缓存命中率 EMA：从 payload.usage 读统一字段
    // cached_prompt_tokens（provider 层归一化），与 prompt_tokens 计算本轮
    // 命中率，再与既有值做指数移动平均（alpha=0.3）。上游未上报时保留旧值。
    const usageRaw = isRecord(payload.usage) ? payload.usage : null;
    const promptTokens = usageRaw && typeof usageRaw.prompt_tokens === 'number' ? usageRaw.prompt_tokens : 0;
    const cachedTokens = usageRaw && typeof usageRaw.cached_prompt_tokens === 'number' ? usageRaw.cached_prompt_tokens : 0;
    const instantRate = promptTokens > 0 && cachedTokens > 0 ? cachedTokens / promptTokens : null;

    set((state) => {
      const active = getActiveConversation(state);
      // EMA 更新：有本轮命中率时与既有值平滑，无则沿用
      const existing = sessionId ? state.contextUsageBySession[sessionId] : state.contextUsage;
      const prevRate = existing?.cacheHitRate ?? null;
      const nextRate = instantRate !== null
        ? (prevRate !== null ? prevRate * 0.7 + instantRate * 0.3 : instantRate)
        : prevRate;
      const merged = { ...contextUsage, cacheHitRate: nextRate };

      const nextBySession = sessionId
        ? { ...state.contextUsageBySession, [sessionId]: merged }
        : state.contextUsageBySession;
      const shouldDisplay = !sessionId || active?.sessionId === sessionId;
      return {
        contextUsageBySession: nextBySession,
        contextUsage: shouldDisplay ? merged : state.contextUsage,
      };
    });
  },

  loadStartup: () => {
    void loadStartupSessions(set, get);
  },

  loadMoreHistory: () => loadMoreHistoryIntoStore(set, get),
}));
