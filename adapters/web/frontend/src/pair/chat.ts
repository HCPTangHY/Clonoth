import {
  getSessionHistory, getSessionRunningTasks, listSessions, postInbound, type StructuredMessage,
} from '../api/supervisorClient';
import { remoteOrigin } from '../api/connection';
import { useChatStore } from '../store/chatStore';
import { getActiveConversation, isEntryBranchSessionId, titleFromSession } from '../store/chatTypes';
import { extractControlToolText, normalizeHistoryToolCalls } from '../store/historyHydration';
import { useSettingsStore } from '../store/settingsStore';

export type PairSession = { sessionId: string; conversationKey: string; title: string };
export type PairSnapshot = {
  title: string;
  busy: boolean;
  messages: { role: 'user' | 'assistant'; text: string }[];
};

// Only the host picks the conversation. Never derive the target from peer input.
export function selectedChat(): PairSession | null {
  const state = useChatStore.getState();
  const chat = getActiveConversation(state);
  if (remoteOrigin || !useSettingsStore.getState().isAuthenticated || state.viewingChildSessionId || !chat?.id
      || !chat.sessionId || isEntryBranchSessionId(chat.sessionId) || state.childNodes[chat.sessionId]) return null;
  const conversationKey = `web:${chat.id}`;
  return { sessionId: chat.sessionId, conversationKey, title: chat.title.trim() || titleFromSession(conversationKey, chat.sessionId) };
}

function checkLocal({ sessionId, conversationKey }: PairSession): string {
  const state = useChatStore.getState();
  const chat = state.conversations.find(c => c.sessionId === sessionId && `web:${c.id}` === conversationKey);
  if (remoteOrigin || !useSettingsStore.getState().isAuthenticated || !chat || !/^[\w-]+$/.test(sessionId)
      || isEntryBranchSessionId(sessionId) || state.childNodes[sessionId]) throw new Error('共享会话已不可用。');
  return (chat.title.trim() || titleFromSession(conversationKey, sessionId)).slice(0, 96);
}

async function checkSession(session: PairSession) {
  checkLocal(session);
  // A second window can remove a session while the original sidebar is stale.
  for (let offset = 0; offset < 10000; offset += 200) {
    const rows = await listSessions('web', 200, offset);
    const row = rows.find(item => item.session_id === session.sessionId);
    if (row?.channel === 'web' && !row.parent_session_id && row.conversation_key === session.conversationKey) {
      if (typeof row.running === 'boolean') return row.running;
      const tasks = await getSessionRunningTasks(session.sessionId).catch(() => null);
      if (tasks) return tasks.length > 0;
      break;
    }
    if (row || rows.length < 200) break;
  }
  throw new Error('无法确认共享会话，请在电脑上检查。');
}

function publicText(row: StructuredMessage): string {
  if (row.tool_call_id || row.tool_name || row.tool_rejected || row.child_task_id || row.dispatch_task_id
      || ('rejected_draft' in row && row.rejected_draft) || ('is_rejection' in row && row.is_rejection)) return '';
  if (row.message_type && row.message_type !== (row.role === 'user' ? 'user_input' : 'assistant')) return '';
  if (row.tool_calls?.length) {
    // Terminal replies can be stored only as finish/ask arguments. Never serialize the call itself.
    if (row.role !== 'assistant' || row.tool_calls.length !== 1 || row.tool_calls[0]?.name === 'switch_node') return '';
    return extractControlToolText(normalizeHistoryToolCalls(row.tool_calls)).text;
  }
  if (typeof row.content === 'string') return row.content;
  if (!Array.isArray(row.content)) return '';
  return row.content.filter(part => part?.type === 'text' && typeof part.text === 'string'
    && !/^\s*\[(?:Attached file|Invalid image attachment):/i.test(part.text)).map(part => part.text).join('\n');
}

export async function readChat(session: PairSession): Promise<PairSnapshot> {
  const busy = await checkSession(session);
  const history = await getSessionHistory(session.sessionId, 80).catch(() => null);
  if (!history) throw new Error('暂时无法读取共享会话。');
  const snapshot: PairSnapshot = { title: checkLocal(session), busy, messages: [] };
  // Reserve space for the frame envelope and count escaped JSON, not JS string length.
  const encoder = new TextEncoder();
  for (const row of history.reverse()) {
    if (row.role !== 'user' && row.role !== 'assistant') continue;
    const text = publicText(row).trim();
    if (!text) continue;
    snapshot.messages.unshift({ role: row.role, text: text.length > 6000 ? `${text.slice(0, 6000)}…` : text });
    if (encoder.encode(JSON.stringify(snapshot)).length > 43 * 1024) {
      snapshot.messages.shift();
      break;
    }
    if (snapshot.messages.length === 20) break;
  }
  return snapshot;
}

export async function sendChat(session: PairSession, text: string, stillAuthorized: () => boolean): Promise<void> {
  if (typeof text !== 'string' || !text.trim() || text.length > 4096) throw new Error('请输入 1 至 4096 个字符。');
  if (/^[\s\p{C}]*[!\/]/u.test(text.normalize('NFKC')) || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(text)) {
    throw new Error('手机端仅支持普通文字消息。');
  }
  if (await checkSession(session)) throw new Error('请等待当前任务结束后再发送。');
  checkLocal(session);
  // Direct addressing fails on deletion instead of creating a replacement conversation.
  if (!stillAuthorized()) throw new Error('连接已断开或授权已撤销。');
  const result = await postInbound({
    session_id: session.sessionId, conversation_key: session.conversationKey, text: text.trim(),
  }).catch(() => null);
  if (!result || result.session_id !== session.sessionId || !result.accepted || result.handled) {
    throw new Error('消息状态未确认，请先检查会话记录。');
  }
}
