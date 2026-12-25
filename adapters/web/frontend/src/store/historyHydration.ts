// ── History Hydration & Tool Result Parsing ────────────────────────────────
// [AutoC 2026-06-16] Extracted from chatStore.ts. Handles:
//   - Structured history → WsMessage conversion (hydrateStructuredHistory)
//   - Tool result index building from /history responses
//   - History content deduplication for preserve-mode hydration
//   - Block factories (text, thinking, tool)
//   - Message CRUD on ChatState (append, remove)

import type { StructuredMessage, StructuredThinkingBlock } from '../api/supervisorClient';
import type {
  Attachment,
  ChatState,
  MessageStatus,
  NoticeBlock,
  RenderBlock,
  TextBlock,
  ThinkingBlock,
  ToolBlock,
  ToolExecution,
  ToolStatus,
  WsMessage,
} from '../types/message';
import {
  CONTROL_TOOL_NAMES,
  INTERNAL_USER_MESSAGE_TYPES,
  collapseForPreview,
  isRecord,
  stringifyContent,
  truncateForPreview,
  isDispatchResultHistoryMessage,
} from './chatTypes';
import type { HistoryThinkingSegment, HistoryToolCall, HistoryToolResult } from './chatTypes';
import { normalizeResponseInfo, scopedKey } from './eventReducerState';

// ── Tool Argument Summary ──────────────────────────────────────────────────

export function summarizeArguments(toolName: string, args: Record<string, unknown> | undefined): string {
  if (!args || Object.keys(args).length === 0) return '';
  if (CONTROL_TOOL_NAMES.has(toolName) && typeof args.text === 'string') return '';

  return Object.entries(args)
    .slice(0, 3)
    .map(([key, value]) => `${key}: ${truncateForPreview(collapseForPreview(stringifyContent(value)), 80)}`)
    .join(', ');
}

// ── History Tool Result Index ──────────────────────────────────────────────

const INTERNAL_READ_ATTACHMENT_TOOLS = new Set(['read_file', 'read_media']);

function isInternalHistoryReadAttachmentPath(value: string | undefined): boolean {
  const norm = (value || '').replace(/\\/g, '/').replace(/^file:\/\//, '').replace(/^\/+/, '').trim();
  return norm.startsWith('data/attachments/read_file/') || norm.includes('/data/attachments/read_file/');
}

function parseHistoryToolResult(message: StructuredMessage): HistoryToolResult {
  const toolName = message.tool_name || message.name || '';
  const rawContent = stringifyContent(message.content);
  const trimmed = rawContent.trim();
  const rejected = Boolean(message.tool_rejected);
  const status: HistoryToolResult['status'] = rejected || /^ERROR(?:\b|:)/i.test(trimmed) ? 'error' : 'success';
  const isAutoResult = status === 'success' && CONTROL_TOOL_NAMES.has(toolName) && trimmed.toLowerCase() === 'ok';

  const structured = (message as unknown as Record<string, unknown>).tool_result_structured;
  let resolvedResult: unknown;
  if (isAutoResult) {
    resolvedResult = undefined;
  } else if (status === 'error') {
    resolvedResult = rawContent;
  } else if (typeof structured === 'object' && structured !== null) {
    resolvedResult = structured;
  } else {
    try {
      const parsed = JSON.parse(rawContent);
      if (typeof parsed === 'object' && parsed !== null) {
        resolvedResult = parsed;
      } else {
        resolvedResult = truncateForPreview(collapseForPreview(rawContent), 120) || undefined;
      }
    } catch {
      resolvedResult = truncateForPreview(collapseForPreview(rawContent), 120) || undefined;
    }
  }

  const rawInline = message.tool_result_raw_inline || message.raw_inline || rawContent;
  const elapsedMs = typeof message.tool_result_elapsed_ms === 'number'
    ? message.tool_result_elapsed_ms
    : typeof message.elapsed_ms === 'number'
      ? message.elapsed_ms
      : undefined;
  const attachments = INTERNAL_READ_ATTACHMENT_TOOLS.has(toolName)
    ? []
    : mergeHistoryAttachments(
        normalizeHistoryAttachments(message),
        normalizeHistoryAttachmentList(message.tool_attachments, true),
        ...(message.imported === true || message.attachments || message.tool_attachments ? [] : [
          extractHistoryAttachmentsFromValue(structured),
          extractHistoryAttachmentsFromValue(rawContent),
        ]),
      );

  return {
    status,
    rawInline,
    format: message.tool_result_format || message.format || undefined,
    elapsedMs,
    // [2026-09-10] 后端落盘的 tool summary 优先于前端按参数推导的摘要。
    summary: message.tool_result_summary || message.tool_summary || undefined,
    attachments: attachments.length > 0 ? attachments : undefined,
    rejected: rejected || undefined,
    rejectionCode: message.tool_rejection_code || undefined,
    resultVisibility: message.tool_result_visibility || undefined,
    isAutoResult: isAutoResult || undefined,
    result: resolvedResult,
  };
}

export function buildHistoryToolResultIndex(messages: readonly StructuredMessage[]): Map<string, HistoryToolResult> {
  const resultIndex = new Map<string, HistoryToolResult>();
  for (const message of messages) {
    if (message.role !== 'tool' || !message.tool_call_id) continue;
    resultIndex.set(message.tool_call_id, parseHistoryToolResult(message));
  }
  return resultIndex;
}

// Call ids may restart at call_1 every round. Associate each result with the
// last unresolved call of that id, scoped by task when the backend provides it.
function buildScopedHistoryToolResultMaps(messages: readonly StructuredMessage[]) {
  const byAssistant = new Map<number, Map<string, HistoryToolResult>>();
  const pending = new Map<string, number[]>();
  for (const [index, row] of messages.entries()) {
    if (row.role === 'assistant' && row.tool_calls?.length) {
      byAssistant.set(index, new Map());
      for (const call of row.tool_calls) {
        if (!call.id) continue;
        const owners = pending.get(call.id) || [];
        owners.push(index);
        pending.set(call.id, owners);
      }
    } else if (row.role === 'tool' && row.tool_call_id) {
      const owners = pending.get(row.tool_call_id);
      if (!owners) continue;
      for (let i = owners.length - 1; i >= 0; i--) {
        const owner = messages[owners[i]];
        if (row.source_task_id && owner.source_task_id && row.source_task_id !== owner.source_task_id) continue;
        if (row.llm_request_id && owner.llm_request_id && row.llm_request_id !== owner.llm_request_id) continue;
        byAssistant.get(owners[i])!.set(row.tool_call_id, parseHistoryToolResult(row));
        owners.splice(i, 1);
        break;
      }
    } else if (row.role === 'user' && !row.is_preempt && row.message_type !== 'tool_result_attachment') {
      pending.clear();
    }
  }
  return byAssistant;
}

// ── History Tool Call Normalization ─────────────────────────────────────────

export function normalizeHistoryToolCalls(value: StructuredMessage['tool_calls']): HistoryToolCall[] {
  if (!Array.isArray(value)) return [];
  return value.map((toolCall, index) => ({
    id: toolCall.id || `history-tool-${index}`,
    name: toolCall.name || 'unknown',
    arguments: isRecord(toolCall.arguments) ? toolCall.arguments : undefined,
  }));
}

// ── History Thinking Segments ──────────────────────────────────────────────

function getHistoryString(value: unknown): string {
  return typeof value === 'string' ? value : value === undefined || value === null ? '' : String(value);
}

function safeDecodeHistoryPath(value: string): string {
  try { return decodeURIComponent(value); } catch { return value; }
}

function getHistoryAttachmentName(path: string, fallback = '附件'): string {
  const clean = path.replace(/\\/g, '/').split('?')[0].split('#')[0];
  return safeDecodeHistoryPath(clean.split('/').pop() || fallback);
}

function normalizeHistoryAttachmentPath(value: unknown, excludeInternalRead = false): Attachment | null {
  // Strip file:// prefix but preserve leading / for absolute paths —
  // the backend /v1/sessions/{id}/file resolves absolutes and checks
  // workspace containment.
  const path = getHistoryString(value).replace(/^file:\/\//, '').trim();
  if (!path || (excludeInternalRead && isInternalHistoryReadAttachmentPath(path))) return null;
  const imageLike = /\.(png|jpe?g|gif|webp|bmp|svg|avif)$/i.test(path);
  return {
    name: getHistoryAttachmentName(path, imageLike ? '图片' : '附件'),
    type: imageLike ? 'image' : 'file',
    path,
    mime_type: imageLike ? 'image/*' : undefined,
  };
}

function normalizeHistoryAttachmentItem(value: unknown, excludeInternalRead = false): Attachment | null {
  if (typeof value === 'string') return normalizeHistoryAttachmentPath(value, excludeInternalRead);
  if (!isRecord(value)) return null;
  const path = getHistoryString(value.path).replace(/^file:\/\//, '').trim();
  const url = getHistoryString(value.url).trim() || undefined;
  if (!path && !url) return null;
  if (excludeInternalRead && path && isInternalHistoryReadAttachmentPath(path)) return null;
  const name = getHistoryString(value.name) || getHistoryAttachmentName(path || url || '', '附件');
  const mimeType = getHistoryString(value.mime_type) || undefined;
  const type = getHistoryString(value.type) || (mimeType?.startsWith('image/') ? 'image' : undefined);
  return {
    name,
    size: typeof value.size === 'number' && Number.isFinite(value.size) ? value.size : undefined,
    url,
    type,
    path: path || undefined,
    mime_type: mimeType,
  };
}

function normalizeHistoryAttachmentList(value: unknown, excludeInternalRead = false): Attachment[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => normalizeHistoryAttachmentItem(item, excludeInternalRead))
    .filter((item): item is Attachment => Boolean(item));
}

function parseHistoryJsonRecord(value: unknown): Record<string, unknown> | null {
  if (isRecord(value)) return value;
  if (typeof value !== 'string' || !value.trim()) return null;
  try {
    const parsed = JSON.parse(value);
    return isRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function extractHistoryAttachmentsFromValue(value: unknown, depth = 0): Attachment[] {
  if (depth > 5) return [];
  if (typeof value === 'string') {
    const parsed = parseHistoryJsonRecord(value);
    return parsed ? extractHistoryAttachmentsFromValue(parsed, depth + 1) : [];
  }
  if (Array.isArray(value)) {
    return mergeHistoryAttachments(
      ...value
        .filter((item) => isRecord(item))
        .map((item) => extractHistoryAttachmentsFromValue(item, depth + 1)),
    );
  }
  if (!isRecord(value)) return [];

  const direct = mergeHistoryAttachments(
    normalizeHistoryAttachmentList(value.attachments, true),
    normalizeHistoryAttachmentList(value.tool_attachments, true),
    normalizeHistoryAttachmentList(value.tool_result_attachments, true),
  );

  const nested = mergeHistoryAttachments(
    ...['data', 'result', 'output', 'payload'].map((key) => extractHistoryAttachmentsFromValue(value[key], depth + 1)),
  );

  return mergeHistoryAttachments(direct, nested);
}

function normalizeHistoryAttachments(message: StructuredMessage): Attachment[] {
  const attachments: Attachment[] = [];
  const seen = new Set<string>();
  const isToolBridge = message.message_type === 'tool_result_attachment';
  const excludeInternalRead = isToolBridge || message.role === 'tool' || message.role === 'assistant';
  const add = (attachment: Attachment | null) => {
    if (!attachment) return;
    const key = attachment.path || attachment.url || attachment.name;
    if (key && seen.has(key)) return;
    if (key) seen.add(key);
    attachments.push(attachment);
  };

  // Explicit persisted attachments are the validated copies delivered over WS.
  // An explicit empty list also matters: a rejected/missing path must not return.
  if (Array.isArray(message.attachments)) {
    for (const item of message.attachments) add(normalizeHistoryAttachmentItem(item, excludeInternalRead));
    if (message.role === 'assistant') return attachments;
  }
  // Imported content and tool arguments are display-only, even if the list is absent.
  if (message.imported === true) return attachments;

  if (message.role === 'user' && !isToolBridge && Array.isArray(message.content)) {
    for (const part of message.content) {
      if (!isRecord(part)) continue;
      const type = getHistoryString(part.type);
      if (type === 'image_url' && isRecord(part.image_url)) {
        const rawUrl = getHistoryString(part.image_url.url);
        const path = rawUrl.replace(/^file:\/\//, '').replace(/^\/+/, '');
        if (!path && !rawUrl) continue;
        add({
          name: getHistoryAttachmentName(path || rawUrl, '图片'),
          type: 'image',
          path: path.startsWith('data/attachments/') ? path : undefined,
          url: path.startsWith('data/attachments/') ? undefined : rawUrl,
          mime_type: 'image/*',
        });
      }
      if (type === 'text') {
        const text = getHistoryString(part.text);
        const pattern = /\[Attached file:\s*([^|\]]+?)\s*\|\s*type:\s*([^|\]]+?)\s*\|\s*path:\s*([^\]]+?)\]/g;
        for (const match of text.matchAll(pattern)) {
          const path = match[3].trim().replace(/^file:\/\//, '').replace(/^\/+/, '');
          if (!path) continue;
          add({
            name: match[1].trim() || getHistoryAttachmentName(path),
            type: 'file',
            path,
            mime_type: match[2].trim() || undefined,
          });
        }
      }
    }
  }

  if (Array.isArray(message.tool_calls)) {
    for (const toolCall of message.tool_calls) {
      if (!CONTROL_TOOL_NAMES.has(toolCall.name || '')) continue;
      const args = isRecord(toolCall.arguments) ? toolCall.arguments : undefined;
      const paths = args?.attachment_paths;
      if (Array.isArray(paths)) {
        for (const item of paths) add(normalizeHistoryAttachmentItem(item, true));
      }
      const directAttachments = args?.attachments;
      if (Array.isArray(directAttachments)) {
        for (const item of directAttachments) add(normalizeHistoryAttachmentItem(item, true));
      }
    }
  }

  return attachments;
}

function mergeHistoryAttachments(...groups: readonly Attachment[][]): Attachment[] {
  const result: Attachment[] = [];
  const seen = new Set<string>();
  for (const group of groups) {
    for (const attachment of group) {
      const key = attachment.path || attachment.url || attachment.name;
      if (key && seen.has(key)) continue;
      if (key) seen.add(key);
      result.push(attachment);
    }
  }
  return result;
}

function getHistoryTextContent(message: StructuredMessage): string {
  if (!Array.isArray(message.content)) return stringifyContent(message.content);
  return message.content
    .map((part) => (isRecord(part) && getHistoryString(part.type) === 'text' ? getHistoryString(part.text) : ''))
    .filter((text) => text.trim() && !/^\[Attached file:/i.test(text.trim()))
    .join('\n');
}

export function normalizeHistoryThinkingSegments(message: StructuredMessage): HistoryThinkingSegment[] {
  const normalizeBlock = (block: StructuredThinkingBlock): HistoryThinkingSegment | null => {
    const text = typeof block.text === 'string' ? block.text : '';
    if (!text.trim()) return null;
    return {
      text,
      startedAt: block.started_at ?? block.startedAt,
      endedAt: block.ended_at ?? block.endedAt,
    };
  };

  const structuredBlocks = Array.isArray(message.thinking_blocks)
    ? message.thinking_blocks.map(normalizeBlock).filter((block): block is HistoryThinkingSegment => Boolean(block))
    : [];
  if (structuredBlocks.length > 0) return structuredBlocks;

  if (isRecord(message.thinking)) {
    const normalized = normalizeBlock(message.thinking as StructuredThinkingBlock);
    return normalized ? [normalized] : [];
  }

  // [2026-09-10] 统一 reasoning 展示契约：thinking_blocks 优先（上方已返回），
  // thinking / thinking_text 次之，thought_summary 仅用作旧数据兜底。
  const legacyThoughtSummary = (message as unknown as Record<string, unknown>).thought_summary;
  const thoughtSummary = typeof legacyThoughtSummary === 'string' ? legacyThoughtSummary : '';
  const text = typeof message.thinking === 'string' ? message.thinking : message.thinking_text || thoughtSummary;
  if (!text.trim()) return [];

  return [{
    text,
    startedAt: message.reasoning_started_at,
    endedAt: message.reasoning_ended_at,
  }];
}

// ── Control Tool Text Extraction ───────────────────────────────────────────

export function extractControlToolText(toolCalls: readonly HistoryToolCall[]): { text: string; toolName?: string } {
  for (const toolCall of toolCalls) {
    if (!CONTROL_TOOL_NAMES.has(toolCall.name)) continue;
    const text = typeof toolCall.arguments?.text === 'string' ? toolCall.arguments.text : '';
    if (text || toolCall.name !== 'switch_node') {
      return { text, toolName: toolCall.name };
    }
  }
  return { text: '' };
}

function historyToolStatus(
  result: HistoryToolResult | undefined,
  toolName: string,
  isInFlightTailStep = false,
): ToolStatus {
  if (!result) {
    if (isInFlightTailStep && !CONTROL_TOOL_NAMES.has(toolName)) {
      return 'running';
    }
    return 'success';
  }
  return result.status;
}

function isTailInFlightAssistantMessage(
  messages: readonly StructuredMessage[],
  assistantIndex: number,
): boolean {
  for (let i = assistantIndex + 1; i < messages.length; i++) {
    const next = messages[i];
    if (next.role === 'tool') continue;
    if (next.role === 'user' && (next.message_type === 'tool_result_attachment' || next.is_preempt)) continue;
    return false;
  }
  return true;
}

// ── History Tool Execution Factory ─────────────────────────────────────────

export function createHistoryToolExecutions(
  toolCalls: readonly HistoryToolCall[],
  resultIndex: Map<string, HistoryToolResult>,
  messageId: string,
  createdAt: string,
  sessionId: string,
  nodeId?: string,
  taskId?: string,
  isInFlightTailStep = false,
): ToolExecution[] {
  return toolCalls.map((toolCall, index) => {
    const result = toolCall.id ? resultIndex.get(toolCall.id) : undefined;
    const stableId = `${messageId}|history-tool:${toolCall.id || index}`;
    return {
      stableId,
      messageId,
      id: toolCall.id,
      index,
      name: toolCall.name,
      status: historyToolStatus(result, toolCall.name, isInFlightTailStep),
      arguments: toolCall.arguments,
      argumentsText: toolCall.arguments ? JSON.stringify(toolCall.arguments) : undefined,
      summary: result?.summary || summarizeArguments(toolCall.name, toolCall.arguments),
      result: result?.result,
      rawInline: result?.rawInline,
      format: result?.format,
      elapsedMs: result?.elapsedMs,
      attachments: result?.attachments,
      rejected: result?.rejected,
      rejectionCode: result?.rejectionCode,
      resultVisibility: result?.resultVisibility,
      hidden: result?.resultVisibility === 'hidden' || (CONTROL_TOOL_NAMES.has(toolCall.name) && result?.isAutoResult && !result?.rejected),
      taskId,
      nodeId,
      createdAt,
      updatedAt: createdAt,
      eventIds: [`history:${sessionId}:${messageId}:tool:${index}`],
    } satisfies ToolExecution;
  });
}

// ── Block Factories ────────────────────────────────────────────────────────

export function createTextBlock(
  id: string,
  createdAt: string,
  text: string,
  delivery: TextBlock['delivery'] = 'history',
): TextBlock {
  return {
    id,
    kind: 'text',
    text,
    delivery,
    streaming: false,
    createdAt,
    updatedAt: createdAt,
    eventIds: [`${id}:history`],
  };
}

export function createThinkingBlock(
  id: string,
  createdAt: string,
  text: string,
  startedAt?: string,
  endedAt?: string,
): ThinkingBlock {
  return {
    id,
    kind: 'thinking',
    text,
    streaming: false,
    startedAt,
    endedAt,
    createdAt,
    updatedAt: createdAt,
    eventIds: [`${id}:history`],
  };
}

export function createToolBlock(id: string, createdAt: string, toolIds: readonly string[]): ToolBlock {
  return {
    id,
    kind: 'tool',
    toolIds: [...toolIds],
    createdAt,
    updatedAt: createdAt,
    eventIds: [`${id}:history`],
  };
}

// ── Message CRUD ───────────────────────────────────────────────────────────

// Copy each lookup table once per page. Cloning the global tool and message
// tables for every row makes rebuilding a long conversation quadratic.
function historyDraft(state: ChatState, conversationId: string) {
  return {
    ...state,
    messagesById: { ...state.messagesById },
    messageOrderByConversation: { ...state.messageOrderByConversation,
      [conversationId]: [...(state.messageOrderByConversation[conversationId] || [])] },
    toolExecutionsById: { ...state.toolExecutionsById },
    toolExecutionOrder: [...state.toolExecutionOrder],
    toolStableIdByExternalId: { ...state.toolStableIdByExternalId },
    toolStableIdByIndex: { ...state.toolStableIdByIndex },
    assistantMessageByTurn: { ...state.assistantMessageByTurn },
    taskTurnKeys: { ...state.taskTurnKeys },
  };
}

function appendHistoryMessage(
  state: ReturnType<typeof historyDraft>, message: WsMessage, tools: readonly ToolExecution[],
): void {
  const { assistantMessageByTurn, taskTurnKeys } = state;
  for (const tool of tools) {
    if (!state.toolExecutionsById[tool.stableId]) state.toolExecutionOrder.push(tool.stableId);
    state.toolExecutionsById[tool.stableId] = tool;
    if (tool.index !== undefined) state.toolStableIdByIndex[`${message.id}|index:${tool.index}`] = tool.stableId;
    if (tool.id) state.toolStableIdByExternalId[`${message.id}|external:${tool.id}`] = tool.stableId;
  }

  if (message.role === 'assistant' && message.status === 'running_tools') {
    const { taskId, inboundSeq, llmRequestId } = message.source;
    const key = (value: string) => scopedKey(message.conversationId, value);
    const binding = taskId ? key(`task:${taskId}`) : inboundSeq !== undefined ? key(`inbound:${inboundSeq}`) : undefined;
    const turnKey = llmRequestId ? key(`llm:${llmRequestId}`) : binding;
    if (turnKey) {
      assistantMessageByTurn[turnKey] = message.id;
      if (binding) taskTurnKeys[binding] = turnKey;
    }
  }

  const order = state.messageOrderByConversation[message.conversationId] as string[];
  if (!state.messagesById[message.id] || !order.includes(message.id)) order.push(message.id);
  state.messagesById[message.id] = message;
}

export function removeConversationMessages(state: ChatState, conversationId: string): ChatState {
  const removedMessageIds = new Set(state.messageOrderByConversation[conversationId] || []);
  if (removedMessageIds.size === 0) return state;

  const messagesById = { ...state.messagesById };
  for (const messageId of removedMessageIds) delete messagesById[messageId];

  const messageOrderByConversation = { ...state.messageOrderByConversation };
  delete messageOrderByConversation[conversationId];

  const toolExecutionsById = { ...state.toolExecutionsById };
  const toolExecutionOrder = state.toolExecutionOrder.filter((toolId) => {
    const tool = state.toolExecutionsById[toolId];
    if (tool && removedMessageIds.has(tool.messageId)) {
      delete toolExecutionsById[toolId];
      return false;
    }
    return true;
  });

  const approvalBlockById = { ...state.approvalBlockById };
  for (const [approvalId, location] of Object.entries(state.approvalBlockById)) {
    if (removedMessageIds.has(location.messageId)) delete approvalBlockById[approvalId];
  }

  const retained = (index: Readonly<Record<string, string>>, targets: Readonly<Record<string, unknown>>) =>
    Object.fromEntries(Object.entries(index).filter(([, id]) => targets[id]));
  const assistantMessageByTurn = retained(state.assistantMessageByTurn, messagesById);
  return {
    ...state, messagesById, messageOrderByConversation, toolExecutionsById, toolExecutionOrder, approvalBlockById,
    assistantMessageByTurn,
    taskTurnKeys: retained(state.taskTurnKeys, assistantMessageByTurn),
    userMessageByInboundSeq: retained(state.userMessageByInboundSeq, messagesById),
    toolStableIdByExternalId: retained(state.toolStableIdByExternalId, toolExecutionsById),
    toolStableIdByIndex: retained(state.toolStableIdByIndex, toolExecutionsById),
  };
}

// ── Content Deduplication Helpers ──────────────────────────────────────────

function getHistoryEventId(sessionId: string, sourceMessageId: string | undefined, messageId: string): string {
  return `history:${sessionId}:${sourceMessageId || messageId}`;
}

function getMessageTextForHistoryDedupe(message: WsMessage): string {
  return message.blocks
    .filter((block): block is TextBlock => block.kind === 'text')
    .map((block) => block.text)
    .join('\n');
}

function createHistoryContentSignature(role: WsMessage['role'], text: string, attachments: readonly Attachment[]): string | undefined {
  const files = attachments.map(item => item.path || item.url || item.name).sort();
  return text || files.length ? JSON.stringify([role, text, files]) : undefined;
}

// ── Main Hydration Function ────────────────────────────────────────────────

export function hydrateStructuredHistory(
  state: ChatState,
  sessionId: string,
  conversationId: string,
  history: readonly StructuredMessage[],
  preserveExistingMessages: boolean | 'prepend' = false,
): ChatState {
  const scopedResults = buildScopedHistoryToolResultMaps(history);
  const nextState = historyDraft(preserveExistingMessages ? state : removeConversationMessages(state, conversationId), conversationId);
  const existingSourceIds = new Set<string>();
  const existingBySource = new Map<string, WsMessage>();
  const existingMessageIds = new Set<string>();
  const existingContent = new Map<string, WsMessage[]>();
  const liveRequests = new Map<string, WsMessage>();
  const matched = new Set<string>();
  const incomingOrder: string[] = [];
  const unmatchedLivePreemptCounts = new Map<string, number>();
  const historyPrefix = `history:${sessionId}:`;

  const incrementPreemptCount = (key: string) => {
    unmatchedLivePreemptCounts.set(key, (unmatchedLivePreemptCounts.get(key) || 0) + 1);
  };

  const consumeLivePreemptMatch = (taskId: string | undefined, text: string): boolean => {
    const compact = collapseForPreview(text);
    if (!compact) return false;
    const keys = taskId ? [`${taskId}:${compact}`, `:${compact}`] : [`:${compact}`];
    for (const key of keys) {
      const count = unmatchedLivePreemptCounts.get(key) || 0;
      if (count > 0) {
        unmatchedLivePreemptCounts.set(key, count - 1);
        return true;
      }
    }
    if (!taskId) {
      const suffix = `:${compact}`;
      for (const [key, count] of unmatchedLivePreemptCounts.entries()) {
        if (count > 0 && key.endsWith(suffix)) {
          unmatchedLivePreemptCounts.set(key, count - 1);
          return true;
        }
      }
    }
    return false;
  };

  if (preserveExistingMessages) {
    for (const id of nextState.messageOrderByConversation[conversationId] || []) {
      const existingMessage = nextState.messagesById[id];
      if (!existingMessage) continue;
      existingMessageIds.add(existingMessage.id);
      for (const eventId of existingMessage.eventIds || []) {
        if (eventId.startsWith(historyPrefix)) {
          existingSourceIds.add(eventId);
          existingBySource.set(eventId, existingMessage);
        }
      }
      for (const block of existingMessage.blocks) {
        let blockFromHistory = false;
        for (const eventId of block.eventIds || []) {
          if (eventId.startsWith(historyPrefix)) {
            existingSourceIds.add(eventId);
            blockFromHistory = true;
          }
        }
        if (!blockFromHistory && block.kind === 'notice' && block.level === 'preempt') {
          const compact = collapseForPreview(block.text || '追加指令已注入');
          if (compact) {
            incrementPreemptCount(`${existingMessage.source.taskId || ''}:${compact}`);
          }
        }
      }
      if (existingMessage.hydratedFromHistory) continue;
      if (existingMessage.role === 'assistant' && existingMessage.source.llmRequestId) {
        liveRequests.set(existingMessage.source.llmRequestId, existingMessage);
      }
      // A previous page can contain the same text as a later live message.
      // Only source and request IDs can establish an overlap during pagination.
      if (preserveExistingMessages === 'prepend') continue;
      const signature = createHistoryContentSignature(existingMessage.role, getMessageTextForHistoryDedupe(existingMessage), existingMessage.attachments || []);
      if (signature) {
        if (!existingContent.has(signature)) existingContent.set(signature, []);
        existingContent.get(signature)!.push(existingMessage);
      }
    }
  }

  const shouldSkipPreservedHistoryMessage = (
    sourceEventId: string,
    messageId: string,
    role: WsMessage['role'],
    text: string,
    source?: StructuredMessage,
    attachments: Attachment[] = [],
    tools: readonly ToolExecution[] = [],
  ): boolean => {
    if (!preserveExistingMessages) return false;
    const previous = existingBySource.get(sourceEventId) || nextState.messagesById[messageId];
    // Prefer the request identifier. Older records lack it, so match their
    // complete text and attachment identities one-to-one, never just a preview.
    const requestId = role === 'assistant' ? source?.llm_request_id : undefined;
    const signature = existingContent.size ? createHistoryContentSignature(role, text, attachments) : undefined;
    const live = previous || (requestId && liveRequests.get(requestId)) || (signature && existingContent.get(signature)?.find(item =>
      !matched.has(item.id) && !(requestId && item.source.llmRequestId)
      && !(source?.source_task_id && item.source.taskId && source.source_task_id !== item.source.taskId)
      && !(source?.source_inbound_seq && item.source.inboundSeq && source.source_inbound_seq !== item.source.inboundSeq)));
    if (!live) return false;
    if (matched.has(live.id)) return !!previous;
    matched.add(live.id);
    incomingOrder.push(live.id);
    const current = nextState.messagesById[live.id];
    // An in-flight card may have missed tool_call_end during a disconnect.
    // Reconcile only the same invocation and retain the live block identity.
    for (const result of tools) {
      if (!result.id || result.status === 'running' || result.rawInline === undefined) continue;
      const stableId = nextState.toolStableIdByExternalId[`${live.id}|external:${result.id}`];
      const tool = nextState.toolExecutionsById[stableId];
      if (!tool || tool.name !== result.name || ['success', 'error', 'cancelled'].includes(tool.status)) continue;
      nextState.toolExecutionsById[stableId] = {
        ...tool, status: result.status, result: result.result, rawInline: result.rawInline,
        format: result.format, attachments: result.attachments, elapsedMs: result.elapsedMs,
        rejected: result.rejected, rejectionCode: result.rejectionCode, hidden: result.hidden,
      };
    }
    const finishedTools = tools.length > 0 && tools.every(t => t.rawInline !== undefined)
      && current.blocks.every(block => block.kind !== 'tool' || block.toolIds.every(id =>
        ['success', 'error', 'cancelled'].includes(nextState.toolExecutionsById[id]?.status)));
    nextState.messagesById[live.id] = {
      ...current,
      status: finishedTools && (current.status === 'running_tools' || current.status === 'awaiting_approval')
        ? 'completed' : current.status,
      eventIds: previous ? current.eventIds : [...current.eventIds, sourceEventId],
      attachments: Array.isArray(source?.attachments) || !current.attachments?.length ? attachments : current.attachments,
    };
    return true;
  };

  const rememberHydratedHistoryMessage = (sourceEventId: string, messageId: string) => {
    if (!preserveExistingMessages) return;
    if (nextState.messagesById[messageId]) incomingOrder.push(messageId);
    existingSourceIds.add(sourceEventId);
    existingMessageIds.add(messageId);
  };

  let pendingTurnAttachments: Attachment[] = [];

  const flushPendingTurnAttachmentsToLastAssistant = () => {
    if (pendingTurnAttachments.length === 0) return;
    const order = nextState.messageOrderByConversation[conversationId] || [];
    for (let k = order.length - 1; k >= 0; k--) {
      const candidate = nextState.messagesById[order[k]];
      if (!candidate) continue;
      if (candidate.role === 'assistant') {
        nextState.messagesById[candidate.id] = {
          ...candidate,
          attachments: mergeHistoryAttachments(candidate.attachments || [], pendingTurnAttachments),
        };
        pendingTurnAttachments = [];
        return;
      }
      if (candidate.role === 'user' || candidate.role === 'dispatch_callback') break;
    }
    pendingTurnAttachments = [];
  };

  const pushAssistantMessage = (
    sourceMessage: StructuredMessage,
    text: string,
    currentTools: readonly ToolExecution[],
    completionType?: WsMessage['completionType'],
  ) => {
    const createdAt = sourceMessage.created_at || new Date().toISOString();
    const messageId = `message:${conversationId}:history:${sourceMessage.id || nextState.messageOrderByConversation[conversationId]?.length || 0}`;
    const historyEventId = getHistoryEventId(sessionId, sourceMessage.id, messageId);
    const thinkingSegments = normalizeHistoryThinkingSegments(sourceMessage);
    const tools = currentTools.map((tool) => ({
      ...tool,
      llmRequestId: sourceMessage.llm_request_id,
      messageId,
    }));
    const saved = tools.filter(tool => CONTROL_TOOL_NAMES.has(tool.name)).flatMap(tool => tool.attachments || []);
    const ownAttachments = mergeHistoryAttachments(
      saved.length && !sourceMessage.attachments ? saved : normalizeHistoryAttachments(sourceMessage),
      ...tools.filter(tool => !INTERNAL_READ_ATTACHMENT_TOOLS.has(tool.name) && !CONTROL_TOOL_NAMES.has(tool.name))
        .map(tool => tool.attachments || []),
    );
    const isFoldedIntermediateWorkCard = !completionType && !text.trim() && tools.length > 0;
    let attachments: Attachment[] = [];
    if (isFoldedIntermediateWorkCard) {
      if (ownAttachments.length > 0) {
        pendingTurnAttachments = mergeHistoryAttachments(pendingTurnAttachments, ownAttachments);
      }
    } else {
      attachments = mergeHistoryAttachments(pendingTurnAttachments, ownAttachments);
      pendingTurnAttachments = [];
    }
    if (shouldSkipPreservedHistoryMessage(historyEventId, messageId, 'assistant', text, sourceMessage, attachments, tools)) {
      return;
    }
    const rawResponseInfo = normalizeResponseInfo(sourceMessage.response_info);
    const retryNotices = (rawResponseInfo?.notices || []).filter(
      (n) => n.code === 'llm.retry' || n.code === 'llm.reactive_compact',
    );
    const remainingNotices = (rawResponseInfo?.notices || []).filter(
      (n) => n.code !== 'llm.retry' && n.code !== 'llm.reactive_compact',
    );
    const cleanedResponseInfo = rawResponseInfo
      ? {
          ...rawResponseInfo,
          notices: remainingNotices.length > 0 ? remainingNotices : undefined,
        }
      : undefined;

    const blocks: RenderBlock[] = [];

    for (const [index, retryNotice] of retryNotices.entries()) {
      blocks.push({
        id: `${messageId}|block:notice:retry:${index}`,
        kind: 'notice',
        level: 'warning',
        title: retryNotice.label || '模型请求重试',
        text: retryNotice.text,
        eventType: retryNotice.code === 'llm.reactive_compact' ? 'reactive_compact' : 'llm_retry',
        createdAt,
        updatedAt: createdAt,
        eventIds: [historyEventId],
      });
    }

    for (const [index, thinking] of thinkingSegments.entries()) {
      blocks.push(createThinkingBlock(
        `${messageId}|block:thinking:history:${index}`,
        createdAt,
        thinking.text,
        thinking.startedAt,
        thinking.endedAt,
      ));
    }
    const textDelivery: TextBlock['delivery'] = completionType === 'reply'
      ? 'intermediate'
      : completionType === 'finish'
        ? 'final'
        : 'history';
    if (text) {
      blocks.push(createTextBlock(`${messageId}|block:text:history`, createdAt, text, textDelivery));
    }
    if (tools.length > 0) {
      const blockId = `${messageId}|block:tool:history`;
      blocks.push(createToolBlock(blockId, createdAt, tools.map((tool) => tool.stableId)));
      tools.forEach((tool, index) => { tools[index] = { ...tool, blockId }; });
    }

    const hasInFlightTool = tools.some((tool) => tool.status === 'running' || tool.status === 'awaiting_approval');
    const status: MessageStatus = hasInFlightTool ? 'running_tools' : 'completed';
    const message: WsMessage = {
      id: messageId,
      conversationId,
      sessionId,
      role: 'assistant',
      status,
      createdAt,
      updatedAt: createdAt,
      source: {
        storedId: sourceMessage.id,
        inboundSeq: sourceMessage.source_inbound_seq ?? undefined,
        nodeId: sourceMessage.source_node_id || undefined,
        taskId: sourceMessage.source_task_id || undefined,
        llmRequestId: sourceMessage.llm_request_id || undefined,
        provider: sourceMessage.provider || undefined,
        providerMetadata: sourceMessage.provider_metadata,
        // [2026-09-12] 历史 JSONL 里的 response_info 可能是旧形状（notices 非数组），
        // 复用 live 路径的规范化函数，避免 MessageCard 在渲染时抛错。
        responseInfo: cleanedResponseInfo,
        usage: sourceMessage.usage,
      },
      blocks,
      attachments,
      eventIds: [historyEventId],
      hydratedFromHistory: true,
      ...(completionType && { completionType }),
    };

    appendHistoryMessage(nextState, message, tools);
    rememberHydratedHistoryMessage(historyEventId, messageId);
  };

  for (let msgIdx = 0; msgIdx < history.length; msgIdx++) {
    const message = history[msgIdx];
    if (
      message.role === 'system'
      || message.message_type === 'error'
      || message.message_type === 'cancelled'
      || message.message_type === 'summary'
    ) {
      flushPendingTurnAttachmentsToLastAssistant();

      const createdAt = message.created_at || new Date().toISOString();
      const messageId = `message:${conversationId}:history:${message.id || `sys-${nextState.messageOrderByConversation[conversationId]?.length || 0}`}`;
      const historyEventId = getHistoryEventId(sessionId, message.id, messageId);
      const text = getHistoryTextContent(message);

      if (message.message_type === 'error') {
        if (shouldSkipPreservedHistoryMessage(historyEventId, messageId, 'system', text)) continue;
        const noticeBlock: NoticeBlock = {
          id: `${messageId}|block:notice:error`,
          kind: 'notice',
          level: 'error',
          title: '任务失败',
          text: text || '未知错误',
          eventType: 'task_failed',
          createdAt,
          updatedAt: createdAt,
          eventIds: [historyEventId],
        };
        const wsMessage: WsMessage = {
          id: messageId,
          conversationId,
          sessionId,
          role: 'system',
          status: 'failed',
          createdAt,
          updatedAt: createdAt,
          source: {
            nodeId: message.source_node_id || undefined,
            taskId: message.source_task_id || undefined,
          },
          blocks: [noticeBlock],
          eventIds: [historyEventId],
          hydratedFromHistory: true,
        };
        appendHistoryMessage(nextState, wsMessage, []);
        rememberHydratedHistoryMessage(historyEventId, messageId);
        continue;
      }

      if (message.message_type === 'cancelled') {
        if (shouldSkipPreservedHistoryMessage(historyEventId, messageId, 'system', text)) continue;
        const noticeBlock: NoticeBlock = {
          id: `${messageId}|block:notice:cancelled`,
          kind: 'notice',
          level: 'info',
          title: '任务已取消',
          text: text || '任务已手动取消。',
          eventType: 'task_cancelled',
          createdAt,
          updatedAt: createdAt,
          eventIds: [historyEventId],
        };
        const wsMessage: WsMessage = {
          id: messageId,
          conversationId,
          sessionId,
          role: 'system',
          status: 'cancelled',
          createdAt,
          updatedAt: createdAt,
          source: {
            nodeId: message.source_node_id || undefined,
            taskId: message.source_task_id || undefined,
          },
          blocks: [noticeBlock],
          eventIds: [historyEventId],
          hydratedFromHistory: true,
        };
        appendHistoryMessage(nextState, wsMessage, []);
        rememberHydratedHistoryMessage(historyEventId, messageId);
        continue;
      }

      if (message.message_type === 'summary') {
        if (shouldSkipPreservedHistoryMessage(historyEventId, messageId, 'system', text)) continue;
        const isCompactSummary = message.source_task_id === 'compact_summary';
        const summaryBody = isCompactSummary
          ? text.replace(/^\[以下是之前对话的结构化摘要.*?\]\s*/s, '').trim()
          : text.replace(/^\[Task summary.*?\]\s*/s, '').trim();
        const noticeBlock: NoticeBlock = {
          id: `${messageId}|block:notice:${isCompactSummary ? 'compact' : 'turn-summary'}`,
          kind: 'notice',
          level: 'info',
          title: isCompactSummary ? '上下文压缩摘要' : '轮摘要',
          text: summaryBody || text,
          eventType: isCompactSummary ? 'context_compacted' : 'turn_summary',
          createdAt,
          updatedAt: createdAt,
          eventIds: [historyEventId],
        };
        const wsMessage: WsMessage = {
          id: messageId,
          conversationId,
          sessionId,
          role: 'system',
          status: 'completed',
          createdAt,
          updatedAt: createdAt,
          source: {},
          blocks: [noticeBlock],
          eventIds: [historyEventId],
          hydratedFromHistory: true,
        };
        appendHistoryMessage(nextState, wsMessage, []);
        rememberHydratedHistoryMessage(historyEventId, messageId);
      }
      continue;
    }

    if (message.role === 'user') {

      const createdAt = message.created_at || new Date().toISOString();
      const messageId = `message:${conversationId}:history:${message.id || `user-${nextState.messageOrderByConversation[conversationId]?.length || 0}`}`;
      const historyEventId = getHistoryEventId(sessionId, message.id, messageId);
      const text = getHistoryTextContent(message);
      const attachments = normalizeHistoryAttachments(message);

      if (message.message_type === 'tool_result_attachment') {
        if (attachments.length > 0) {
          const order = nextState.messageOrderByConversation[conversationId] || [];
          let targetMsg: WsMessage | undefined;
          for (let k = order.length - 1; k >= 0; k--) {
            const candidate = nextState.messagesById[order[k]];
            if (candidate?.role === 'assistant') { targetMsg = candidate; break; }
            if (candidate?.role === 'user' || candidate?.role === 'dispatch_callback') break;
          }
          const targetHasVisibleReply = Boolean(
            targetMsg && (targetMsg.completionType || targetMsg.blocks.some((b) => b.kind === 'text' && b.text.trim())),
          );
          if (targetMsg && targetHasVisibleReply) {
            nextState.messagesById[targetMsg.id] = {
              ...targetMsg,
              attachments: mergeHistoryAttachments(targetMsg.attachments || [], attachments),
              eventIds: [...targetMsg.eventIds, historyEventId],
            };
          } else {
            pendingTurnAttachments = mergeHistoryAttachments(pendingTurnAttachments, attachments);
          }
        }
        rememberHydratedHistoryMessage(historyEventId, messageId);
        continue;
      }

      if (!message.is_preempt) {
        flushPendingTurnAttachmentsToLastAssistant();
      }

      if (INTERNAL_USER_MESSAGE_TYPES.has(message.message_type || '')) continue;

      const hydratedRole: WsMessage['role'] = isDispatchResultHistoryMessage(message, text) ? 'dispatch_callback' : 'user';
      if (message.is_preempt) {
        const preemptText = text || '追加指令已注入';
        const noticeBlockId = `${messageId}|block:notice:preempt`;
        if (preserveExistingMessages && (
          existingSourceIds.has(historyEventId)
          || existingMessageIds.has(messageId)
          || consumeLivePreemptMatch(message.source_task_id, preemptText)
        )) {
          continue;
        }
        const order = nextState.messageOrderByConversation[conversationId] || [];
        let targetMsg: WsMessage | undefined;
        if (message.source_task_id) {
          let fallbackSameTask: WsMessage | undefined;
          for (let k = order.length - 1; k >= 0; k--) {
            const candidate = nextState.messagesById[order[k]];
            if (candidate?.role !== 'assistant' || candidate.source.taskId !== message.source_task_id) continue;
            if (!fallbackSameTask) fallbackSameTask = candidate;
            if (!createdAt || !candidate.createdAt || candidate.createdAt <= createdAt) {
              targetMsg = candidate;
              break;
            }
          }
          targetMsg = targetMsg || fallbackSameTask;
        }
        if (!targetMsg && !preserveExistingMessages) {
          for (let k = order.length - 1; k >= 0; k--) {
            const candidate = nextState.messagesById[order[k]];
            if (!candidate) continue;
            if (candidate.role === 'assistant') { targetMsg = candidate; break; }
            if (candidate.role === 'user' || candidate.role === 'dispatch_callback') break;
          }
        }
        if (targetMsg) {
          if (!targetMsg.blocks.some((block) => block.id === noticeBlockId)) {
            const noticeBlock: NoticeBlock = {
              id: noticeBlockId,
              kind: 'notice',
              level: 'preempt' as const,
              text: preemptText,
              createdAt,
              updatedAt: createdAt,
              eventIds: [historyEventId],
            };
            const nextEventIds = targetMsg.eventIds.includes(historyEventId)
              ? targetMsg.eventIds
              : [...targetMsg.eventIds, historyEventId];
            nextState.messagesById[targetMsg.id] = {
              ...targetMsg,
              blocks: [...targetMsg.blocks, noticeBlock],
              eventIds: nextEventIds,
            };
          }
          rememberHydratedHistoryMessage(historyEventId, messageId);
          continue;
        }
        if (preserveExistingMessages) {
          rememberHydratedHistoryMessage(historyEventId, messageId);
          continue;
        }
      }
      if (shouldSkipPreservedHistoryMessage(historyEventId, messageId, hydratedRole, text, message, attachments)) continue;
      const userBlocks: RenderBlock[] = [createTextBlock(`${messageId}|block:text:history`, createdAt, text)];
      const wsMessage: WsMessage = {
        id: messageId,
        conversationId,
        sessionId,
        role: hydratedRole,
        status: 'completed',
        createdAt,
        updatedAt: createdAt,
        source: {
          storedId: message.id,
          nodeId: message.child_node_id || message.dispatch_node_id || message.source_node_id || undefined,
          childNodeId: message.child_node_id || message.dispatch_node_id || undefined,
          taskId: message.child_task_id || message.dispatch_task_id || message.source_task_id || undefined,
          childTaskId: message.child_task_id || message.dispatch_task_id || undefined,
          callerNodeId: message.caller_node_id || undefined,
          summary: message.summary || undefined,
          childSessionId: message.child_session_id || undefined,
          llmRequestId: message.llm_request_id || undefined,
          provider: message.provider || undefined,
          providerMetadata: message.provider_metadata,
          usage: message.usage,
          // [2026-08-19] Persist source_inbound_seq so retry button works after refresh.
          inboundSeq: message.source_inbound_seq ?? undefined,
        },
        blocks: userBlocks,
        attachments,
        eventIds: [historyEventId],
        hydratedFromHistory: true,
      };
      appendHistoryMessage(nextState, wsMessage, []);
      rememberHydratedHistoryMessage(historyEventId, messageId);
      continue;
    }

    if (message.role !== 'assistant') continue;

    const pendingMessageId = `message:${conversationId}|history-pending:${message.id || 'assistant'}`;
    const toolCalls = normalizeHistoryToolCalls(message.tool_calls);
    const resultIndex = scopedResults.get(msgIdx) || new Map();
    const inFlightTail = isTailInFlightAssistantMessage(history, msgIdx);
    const currentTools = createHistoryToolExecutions(
      toolCalls,
      resultIndex,
      pendingMessageId,
      message.created_at || new Date().toISOString(),
      sessionId,
      message.source_node_id,
      message.source_task_id || undefined,
      inFlightTail,
    );
    const controlText = extractControlToolText(toolCalls);
    const contentText = getHistoryTextContent(message);
    const displayText = contentText.trim() ? contentText : controlText.text;
    const ctName = controlText.toolName;
    if (ctName) {
      const ctType: WsMessage['completionType'] =
        ctName === 'finish' ? 'finish' : ctName === 'ask' ? 'ask' : (ctName === 'reply' || ctName === 'intermediate_reply') ? 'reply' : undefined;
      pushAssistantMessage(message, controlText.text || displayText, currentTools, ctType);
      continue;
    }

    // [AutoC 2026-08-06] Detect implicit finish: assistant message with text
    // and no tool_calls. In hybrid mode, pure free prose = implicit finish.
    // No forward-looking needed: if the model called tools, tool_calls would
    // be non-empty. A pure-text assistant message in JSONL means the engine
    // accepted it as a terminal response (hybrid implicit finish).
    const implicitFinishType: WsMessage['completionType'] | undefined =
      (displayText.trim() || message.attachments?.length) && toolCalls.length === 0 ? 'finish' : undefined;
    pushAssistantMessage(message, displayText, currentTools, implicitFinishType);
  }

  flushPendingTurnAttachmentsToLastAssistant();
  // Insert recovered gaps before their next matched live row, keeping a newer
  // streaming tail in place when history arrived after socket activity.
  if (preserveExistingMessages === true && incomingOrder.length) {
    const prior = state.messageOrderByConversation[conversationId] || [];
    const known = new Set(prior);
    const before = new Map<string, string[]>();
    let pending: string[] = [];
    for (const id of incomingOrder) {
      if (!known.has(id)) pending.push(id);
      else if (pending.length) {
        before.set(id, pending);
        pending = [];
      }
    }
    const order = prior.flatMap(id => [...(before.get(id) || []), id]);
    // With no common anchor the only live cards may have arrived during the
    // first request. Keep earlier history in front of that live tail.
    const last = incomingOrder[incomingOrder.length - 1];
    const first = prior[0];
    const older = first && last && nextState.messagesById[last].createdAt < nextState.messagesById[first].createdAt;
    nextState.messageOrderByConversation[conversationId] = [...new Set(older ? pending.concat(order) : order.concat(pending))];
  }
  return {
    ...nextState,
    conversationIdsBySession: {
      ...nextState.conversationIdsBySession,
      [sessionId]: conversationId,
    },
  };
}
