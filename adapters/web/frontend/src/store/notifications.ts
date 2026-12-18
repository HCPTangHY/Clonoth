import {
  getSessionNotification, listAllSessions, markSessionRead,
  type SessionNotification,
} from '../api/supervisorClient';
import { desktopHost, desktopWindowId, remoteOrigin } from '../api/connection';
import { android, androidCall, androidSend } from '../api/android';
import type { SupervisorEvent } from '../types/chat';
import {
  getActiveConversation, isEntryBranchSessionId, loadTitleCache, normalizeConversationKey,
  titleFromSession, type ChatStoreState, type StoreGetter, type StoreSetter,
} from './chatTypes';
import { captureStoreGeneration, isCurrentStoreGeneration, loadSessionHistoryIntoStore } from './historyLoader';
import { useViewStore } from './viewStore';

const EMPTY: SessionNotification = {
  last_notification_seq: 0, last_notification_type: '', last_notification_at: '',
  last_read_seq: 0, pending_approvals: 0,
};
const LABELS: Record<string, string> = {
  finish: '有新的回复', ask: '等待你的回复', fail: '任务失败', approval: '等待审批',
  goal_completed: '目标已完成', goal_blocked: '目标执行受阻', goal_needs_user: '目标需要你处理',
};

export function unreadKind(row?: SessionNotification): string {
  if (!row) return '';
  if (row.pending_approvals > 0) return 'approval';
  return row.last_notification_seq > row.last_read_seq ? row.last_notification_type : '';
}

export function readableSeq(state: ChatStoreState, sid: string): number {
  const row = state.notifications[sid];
  if (!sid || !row || state.viewingChildSessionId || getActiveConversation(state)?.sessionId !== sid) return 0;
  return row.last_notification_seq > row.last_read_seq && state.deliveredSeq[sid] === row.last_notification_seq
    ? row.last_notification_seq : 0;
}

export function noticeLabel(kind: string): string {
  return LABELS[kind] || '有新的回复';
}

export function unreadCount(state: ChatStoreState): number {
  return state.conversations.filter((conv) => unreadKind(state.notifications[conv.sessionId])).length;
}

const DESKTOP_PREF = 'clonoth_desktop_notifications';
export const nativeNotices = !!desktopHost?.Notice;

export async function setNotificationsEnabled(enabled: boolean): Promise<boolean> {
  // The desktop host owns its notification preference and mirrors it to storage.
  if (nativeNotices) return false;
  if (enabled) {
    const permission = android ? await androidCall('permission', remoteOrigin) : await Notification.requestPermission();
    if (permission !== 'granted') return false;
  }
  localStorage.setItem(DESKTOP_PREF, enabled ? 'on' : 'off');
  if (!enabled) closeDesktopNotifications();
  return true;
}

export function desktopEnabled(): boolean {
  try {
    return (android || (typeof Notification !== 'undefined' && Notification.permission === 'granted'))
      && localStorage.getItem(DESKTOP_PREF) === 'on';
  } catch { return false; }
}

const desktop = new Map<string, Notification>();
function closeNotice(sid: string): void {
  desktop.get(sid)?.close();
  desktop.delete(sid);
}

export function closeDesktopNotifications(): void {
  if (android && remoteOrigin) androidSend('clear', remoteOrigin);
  for (const sid of desktop.keys()) closeNotice(sid);
}

function alertDesktop(sid: string, kind: string, get: StoreGetter, eventId: string): void {
  // A desktop window can be visible behind another application. The native
  // host checks the foreground window again and applies each preference.
  const NativeNotice = desktopHost?.Notice;
  const background = () => NativeNotice
    ? document.hidden || !document.hasFocus()
    : desktopEnabled() && document.visibilityState === 'hidden';
  if (!background()) return;
  const generation = captureStoreGeneration();
  // Allow the visible tab to acknowledge first. No popups on history recovery.
  const row = get().notifications[sid];
  setTimeout(() => {
    if (!isCurrentStoreGeneration(generation) || !background()) return;
    const state = get();
    const current = state.notifications[sid];
    if (!current || current.last_notification_seq !== row.last_notification_seq || unreadKind(current) !== kind) return;
    const conv = state.conversations.find((c) => c.sessionId === sid);
    if (!conv) return;
    try {
      // System notifications can be seen on a lock screen: never include reply or tool text.
      if (android) return androidSend('notify', remoteOrigin);
      const options: NotificationOptions = { body: noticeLabel(kind), tag: `clonoth:${sid}` };
      if (NativeNotice) {
        options.data = { clonothEvent: eventId, session: sid, kind };
        closeNotice(sid);
      } else if (desktopWindowId) options.data = { clonothEvent: eventId };
      const notice = new (NativeNotice || Notification)('Clonoth', options);
      desktop.set(sid, notice);
      notice.onclose = () => { if (desktop.get(sid) === notice) desktop.delete(sid); };
      notice.onclick = () => {
        notice.close();
        if (!isCurrentStoreGeneration(generation) || !get().conversations.some((c) => c.sessionId === sid)) return;
        window.focus();
        useViewStore.getState().closeSettings();
        get().selectConversation(conv.id);
      };
    } catch { /* Some mobile browsers expose Notification but require Web Push. */ }
  }, 600);
}

// An acknowledgement response may race a newer reply or an approval decision.
// Never replace the rest of the session with a snapshot from an older request.
function mergeRead(set: StoreSetter, sid: string, row: SessionNotification, generation: number): void {
  if (!isCurrentStoreGeneration(generation)) return;
  set((state) => {
    const old = state.notifications[sid];
    if (!old || old.last_read_seq >= row.last_read_seq) return state;
    const next = { ...old, last_read_seq: row.last_read_seq };
    if (!unreadKind(next)) closeNotice(sid);
    return { notifications: { ...state.notifications, [sid]: next } };
  });
}

export async function acknowledge(sid: string, seq: number, set: StoreSetter): Promise<void> {
  const generation = captureStoreGeneration();
  const row = await markSessionRead(sid, seq);
  mergeRead(set, sid, row, generation);
}

// Run after the server has subscribed the socket. This covers both a disconnect
// and the startup gap between the first list request and WS authentication.
export async function reconcileNotifications(set: StoreSetter, get: StoreGetter): Promise<void> {
  const generation = captureStoreGeneration();
  const before = get();
  const rows = await listAllSessions('web');
  if (!isCurrentStoreGeneration(generation)) return;
  const titles = loadTitleCache();
  set((state) => {
    const notifications = { ...state.notifications };
    const generatingBySession = { ...state.generatingBySession };
    const conversations = [...state.conversations];
    const conversationIdsBySession = { ...state.conversationIdsBySession };
    const known = new Set(conversations.map((c) => c.id));
    const original = new Set(before.conversations.map((c) => c.id));
    for (const row of rows) {
      const sid = row.session_id;
      if (!row.notification || row.parent_session_id || isEntryBranchSessionId(sid)) continue;
      const id = normalizeConversationKey(row.conversation_key) || sid;
      if (!known.has(id)) {
        if (original.has(id)) continue; // Deleted while the request was in flight.
        conversations.push({ id, sessionId: sid, title: titles[id] || titleFromSession(row.conversation_key, sid),
          updatedAt: row.updated_at, workspaceName: row.workspace_name });
        conversationIdsBySession[sid] = id;
        known.add(id);
      }
      if (before.notifications[sid] === state.notifications[sid]) notifications[sid] = row.notification;
      if (before.generatingBySession[sid] === state.generatingBySession[sid]
        && before.activeTaskBySession[sid] === state.activeTaskBySession[sid]) generatingBySession[sid] = !!row.running;
      if (!unreadKind(notifications[sid])) closeNotice(sid);
    }
    return { notifications, generatingBySession, conversations, conversationIdsBySession };
  });
  const state = get();
  const active = getActiveConversation(state);
  const sid = active?.sessionId;
  if (active && sid && !state.viewingChildSessionId && (state.notifications[sid]?.last_notification_seq || 0)
    > Math.max(before.notifications[sid]?.last_notification_seq || 0, state.deliveredSeq[sid] || 0)) {
    await loadSessionHistoryIntoStore(active.id, sid, set, get);
  }
}

export function onSessionNotification(event: SupervisorEvent, set: StoreSetter, get: StoreGetter): void {
  const sid = event.session_id;
  const { cause, notification_seq: seq, pending_approvals: pending, source_id: source } = event.payload;
  const state = get();
  const conv = state.conversations.find((c) => c.sessionId === sid);
  if (!conv) { void reconcileNotifications(set, get); return; }
  if (cause === 'read') {
    const generation = captureStoreGeneration();
    // A global WS event never contains the identity or read position of a user.
    void getSessionNotification(sid).then((row) => mergeRead(set, sid, row, generation)).catch(() => {});
    return;
  }
  const old = state.notifications[sid] || EMPTY;
  if (cause === 'approval' || cause === 'decided') {
    if (!Number.isInteger(pending) || pending < 0 || pending === old.pending_approvals) return;
    set({ notifications: { ...state.notifications, [sid]: { ...old, pending_approvals: pending } } });
    if (pending > old.pending_approvals) alertDesktop(sid, 'approval', get, event.event_id);
    if (!pending) closeNotice(sid);
    return;
  }
  if (!Object.prototype.hasOwnProperty.call(LABELS, cause) || !Number.isSafeInteger(seq) || seq <= old.last_notification_seq) return;
  const next = { ...old, last_notification_seq: seq, last_notification_type: cause, last_notification_at: event.ts };
  const delivered = cause.startsWith('goal_') || state.messageOrderByConversation[conv.id]?.some(
    (id) => state.messagesById[id]?.eventIds.includes(source),
  );
  set({ notifications: { ...state.notifications, [sid]: next },
    deliveredSeq: delivered ? { ...state.deliveredSeq, [sid]: seq } : state.deliveredSeq });
  if (!delivered && conv.id === state.activeConversationId) void loadSessionHistoryIntoStore(conv.id, sid, set, get);
  alertDesktop(sid, cause, get, event.event_id);
}
