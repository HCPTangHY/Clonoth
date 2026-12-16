// ── Event Reducer Assistant Card Helpers ───────────────────────────────────
// [AutoC 2026-06-16] Assistant card creation, round splitting, and outbound replacement.

import type { SupervisorEvent } from '../types/chat';
import type { ChatState, WsMessage } from '../types/message';
import { TERMINAL_TOOL_STATUSES, type ToolPatch } from './eventReducerShared';
import { getAssistantMessageId, getEventId, getPayload, getSourceInboundSeq, getString, recordEvent } from './eventReducerPayload';
import { finalizeStreamingBlocks, replaceAllTextBlocksWithFinalText, setMessageStatus } from './eventReducerBlocks';
import { buildMessageSource, getConversationId, getTaskNodeInfo, getTurnBinding, getTurnKey, mergeSource, mergeTaskNodeInfo, scopedKey, upsertMessage } from './eventReducerState';

export function recordTaskAndNodeInfo(state: ChatState, event: SupervisorEvent): ChatState {
  const payload = getPayload(event);
  const taskId = getString(payload.task_id);
  let nextState = state;

  if (taskId) {
    const turnKey = getTurnKey(state, event);
    nextState = {
      ...nextState,
      taskTurnKeys: {
        ...nextState.taskTurnKeys,
        [getTurnBinding(state, event)]: turnKey,
      },
    };
  }

  const nodeInfo = getTaskNodeInfo(event);
  if (taskId && (nodeInfo.nodeId || nodeInfo.nodeName)) {
    const nodeKey = scopedKey(event.session_id, taskId);
    nextState = {
      ...nextState,
      nodeByTaskId: {
        ...nextState.nodeByTaskId,
        [nodeKey]: mergeTaskNodeInfo(nextState.nodeByTaskId[nodeKey], nodeInfo),
      },
    };
  }

  return nextState;
}

export function getOrCreateAssistantMessage(
  state: ChatState,
  event: SupervisorEvent,
  turnKey: string,
): { state: ChatState; message: WsMessage } {
  const existingId = state.assistantMessageByTurn[turnKey];
  const existing = existingId ? state.messagesById[existingId] : undefined;
  const eventId = getEventId(event);
  const source = buildMessageSource(state, event);

  if (existing) {
    const nextMessage: WsMessage = {
      ...existing,
      updatedAt: event.ts,
      source: mergeSource(existing.source, source),
      eventIds: recordEvent(existing.eventIds, event),
    };
    // The stream and tool reducers commit the updated message after adding
    // the fragment. Avoid cloning the global message table twice per token.
    if (event.type === 'stream_delta' || event.type === 'tool_call_delta') return { state, message: nextMessage };
    return { state: upsertMessage(state, nextMessage), message: nextMessage };
  }

  const conversationId = getConversationId(state, event);
  const messageId = getAssistantMessageId(conversationId, turnKey);
  const message: WsMessage = {
    id: messageId,
    conversationId,
    sessionId: event.session_id,
    role: 'assistant',
    status: 'pending',
    createdAt: event.ts,
    updatedAt: event.ts,
    source,
    blocks: [],
    eventIds: [eventId],
  };
  const taskId = getString(getPayload(event).task_id);
  const nextState = upsertMessage({
    ...state,
    // A later task completion can omit both request id and inbound sequence.
    taskTurnKeys: taskId ? { ...state.taskTurnKeys, [getTurnBinding(state, event)]: turnKey } : state.taskTurnKeys,
    assistantMessageByTurn: {
      ...state.assistantMessageByTurn,
      [turnKey]: messageId,
    },
  }, message);

  return { state: nextState, message };
}

export function getAssistantMessageByTurn(state: ChatState, turnKey: string): WsMessage | undefined {
  const messageId = state.assistantMessageByTurn[turnKey];
  return messageId ? state.messagesById[messageId] : undefined;
}

export function findOutboundReplacementTarget(state: ChatState, event: SupervisorEvent, turnKey: string): WsMessage | undefined {
  const payload = getPayload(event);
  const conversationId = getConversationId(state, event);
  const directMessage = getAssistantMessageByTurn(state, turnKey);
  const sourceInboundSeq = getSourceInboundSeq(payload);
  const taskId = getString(payload.task_id);
  const nodeId = getString(payload.node_id);
  const actionType = getString(payload.action_type);
  const llmRequestId = getString(payload.llm_request_id);
  const order = state.messageOrderByConversation[conversationId] || [];
  const isTerminalAction = actionType === 'finish' || actionType === 'ask';

  // [AutoC 2026-08-06] Why: explicit terminal actions (finish/ask tool calls) create
  // a new card via card-break, but directMessage points to the pre-break card.
  // Returning directMessage would finalize the OLD card while the finish card spins.
  // However, implicit finish (hybrid free prose, no finish tool) does NOT create a
  // new card — the streaming text IS on directMessage, so we must return it.
  // How: check if directMessage has a finish/ask tool execution. If yes (explicit),
  // skip early return. If no (implicit), return directMessage directly.
  if (llmRequestId && directMessage) {
    if (!isTerminalAction) {
      return directMessage;
    }
    // Explicit finish: directMessage has a finish/ask tool → skip, scan for post-break card
    // Implicit finish: no such tool → directMessage IS the target
    const hasTerminalTool = directMessage.blocks.some((b) =>
      b.kind === 'tool' && b.toolIds.some((tid) => {
        const tool = state.toolExecutionsById[tid];
        return tool && (tool.name === 'finish' || tool.name === 'ask');
      })
    );
    if (!hasTerminalTool) {
      return directMessage;
    }
  }

  let lastMatch: WsMessage | undefined;
  for (let index = order.length - 1; index >= 0; index -= 1) {
    const message = state.messagesById[order[index]];
    if (!message || message.role !== 'assistant') continue;

    if (taskId && message.source.taskId !== taskId && message.source.childTaskId !== taskId) continue;
    if (!taskId && sourceInboundSeq !== undefined && message.source.inboundSeq !== sourceInboundSeq) continue;
    if (!taskId && sourceInboundSeq === undefined && directMessage && message.id !== directMessage.id) continue;
    if (nodeId && message.source.nodeId && message.source.nodeId !== nodeId && message.source.childNodeId !== nodeId) continue;

    // For non-terminal: return first match (backward scan = newest)
    if (!isTerminalAction) return message;

    // For terminal: prefer the card that is NOT yet completed (the post-break card)
    if (!message.roundComplete) return message;
    if (!lastMatch) lastMatch = message;
  }

  return lastMatch || directMessage;
}

export function replaceAssistantTextWithOutbound(message: WsMessage, event: SupervisorEvent, text: string): WsMessage {
  // [AutoC 2026-06-16] Why: outbound final text must not move below existing tool
  // blocks. How: replace the first text block in place and insert missing final text
  // before the first tool block. Purpose: history and live cards keep the stable order
  // thinking → text → tools, so tool rows continue expanding downward.
  return replaceAllTextBlocksWithFinalText(message, event, text);
}

export function shouldBreakCardForNewRound(message: WsMessage): boolean {
  // [2026-06-03] Why: each LLM round (thinking → text → tools) should be its own
  // card, matching hydrateStructuredHistory where each assistant message with content
  // becomes a separate card. How: break on reply/ask completions OR when the previous
  // round's stream has ended (roundComplete). Purpose: live streaming produces the
  // same card boundaries as history reconstruction.
  return message.completionType === 'reply' || message.completionType === 'ask' || message.roundComplete === true;
}

export function allToolsTerminal(state: ChatState, message: WsMessage): boolean {
  // [2026-06-10] Why: Claude does not emit stream_end, so roundComplete is never set.
  // tool_call_start for the next LLM round lands on the same card as the previous
  // round's tools. How: check if every tool on the current message is in a terminal
  // state. If so, a new tool_call_start must belong to a new LLM round. Purpose:
  // providers that skip stream_end still get correct card boundaries.
  for (const block of message.blocks) {
    if (block.kind !== 'tool') continue;
    for (const toolId of block.toolIds) {
      const tool = state.toolExecutionsById[toolId];
      if (!tool) continue;
      if (!tool.status || !TERMINAL_TOOL_STATUSES.has(tool.status)) return false;
    }
  }
  // Only return true if the message actually has tool blocks
  return message.blocks.some((b) => b.kind === 'tool');
}

export function isProviderToolStreamEvent(event: SupervisorEvent): boolean {
  // [2026-06-03] Why: durable tool_call_start/tool_call_end events can be emitted
  // after reply() while still belonging to the same assistant tool-call row, but
  // provider tool_call_delta events mark the streamed start of an LLM response. How:
  // treat only tool_call_delta as a possible post-reply round starter. Purpose: a
  // tool-only streamed next round gets its own card without splitting same-round
  // durable tool lifecycle updates.
  return event.type === 'tool_call_delta';
}

export function hasExistingToolPatchOnMessage(state: ChatState, message: WsMessage, patch: ToolPatch): boolean {
  // [2026-06-03] Why: later args, start, approval, and end events for a tool already
  // rendered on a reply card must update that same tool instead of creating a new
  // card. How: check the reducer's stable external-id and index maps for keys scoped
  // to the current message id. Purpose: card-boundary detection only applies to new
  // tool executions, not existing same-round lifecycle patches.
  const externalKey = patch.id ? `${message.id}|external:${patch.id}` : '';
  const indexKey = patch.index !== undefined ? `${message.id}|index:${patch.index}` : '';
  return Boolean(
    (externalKey && state.toolStableIdByExternalId[externalKey])
    || (indexKey && state.toolStableIdByIndex[indexKey]),
  );
}

export function getOrCreateAssistantMessageForToolPatch(
  state: ChatState,
  event: SupervisorEvent,
  patch: ToolPatch,
): { state: ChatState; message: WsMessage } {
  const turnKey = getTurnKey(state, event);
  const currentMessage = getAssistantMessageByTurn(state, turnKey);

  if (currentMessage && !hasExistingToolPatchOnMessage(state, currentMessage, patch)) {
    // [2026-06-10] Break card in two scenarios:
    // 1. After reply()/ask() or stream_end (roundComplete) — original logic.
    // 2. All existing tools on the card are terminal (success/error) and a new
    //    tool_call_start arrives — this covers providers like Claude that never
    //    emit stream_end, so roundComplete is never set.
    const shouldBreak = shouldBreakCardForNewRound(currentMessage)
      || (event.type === 'tool_call_start' && allToolsTerminal(state, currentMessage));
    if (shouldBreak) {
      return getOrCreateAssistantMessageForRoundStart(state, event);
    }
  }

  return getOrCreateAssistantMessage(state, event, turnKey);
}

export function getOrCreateAssistantMessageForRoundStart(
  state: ChatState,
  event: SupervisorEvent,
): { state: ChatState; message: WsMessage } {
  const turnKey = getTurnKey(state, event);
  const currentMessage = getAssistantMessageByTurn(state, turnKey);

  if (!currentMessage || getString(getPayload(event).llm_request_id) || !shouldBreakCardForNewRound(currentMessage)) {
    return getOrCreateAssistantMessage(state, event, turnKey);
  }

  // Never embed the previous message ID. It already includes the previous
  // turn key, which used to double its length at every request-less boundary.
  const freshTurnKey = scopedKey(currentMessage.conversationId, `round:${getEventId(event)}`);
  const closedMessage = setMessageStatus(finalizeStreamingBlocks(currentMessage, event), 'completed', event);
  const closed = upsertMessage(state, closedMessage);
  return getOrCreateAssistantMessage({
    ...closed,
    taskTurnKeys: { ...closed.taskTurnKeys, [getTurnBinding(state, event)]: freshTurnKey },
  }, event, freshTurnKey);
}
