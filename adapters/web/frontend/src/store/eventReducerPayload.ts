// ── Event Reducer Payload and ID Helpers ───────────────────────────────────
// [AutoC 2026-06-16] Payload parsing, ID generation, JSON helpers, and small utilities.

import type { SupervisorEvent } from '../types/chat';
import type { Attachment } from '../types/message';
import type { EventPayload } from './eventReducerShared';

export function getPayload(event: SupervisorEvent): EventPayload {
  return getRecord(event.payload) || {};
}

export function getRecord(value: unknown): Record<string, unknown> | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return undefined;
  }
  return value as Record<string, unknown>;
}

export function getString(value: unknown): string {
  return typeof value === 'string' ? value : value === undefined || value === null ? '' : String(value);
}

export function getNumber(value: unknown): number | undefined {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : undefined;
  }
  return undefined;
}

export function getBoolean(value: unknown): boolean | undefined {
  return typeof value === 'boolean' ? value : undefined;
}

export function getSourceInboundSeq(payload: EventPayload): number | undefined {
  const seq = getNumber(payload.source_inbound_seq);
  return seq !== undefined && seq > 0 ? seq : undefined;
}

export function hasSourceInboundSeq(payload: EventPayload): boolean {
  return getSourceInboundSeq(payload) !== undefined;
}

export function isInternalReadAttachmentPath(value: string | undefined): boolean {
  const norm = (value || '').replace(/\\/g, '/').replace(/^file:\/\//, '').replace(/^\/+/, '').trim();
  return norm.startsWith('data/attachments/read_file/') || norm.includes('/data/attachments/read_file/');
}

function attachmentName(path: string): string {
  const name = path.replace(/\\/g, '/').split(/[?#]/)[0].split('/').pop() || '附件';
  try { return decodeURIComponent(name); } catch { return name; }
}

export function getAttachments(value: unknown, excludeInternalRead = false): Attachment[] {
  if (!Array.isArray(value)) {
    return [];
  }

  const result: Attachment[] = [];
  for (const item of value) {
    if (typeof item === 'string') {
      const path = item.replace(/^file:\/\//, '').trim();
      if (!path || (excludeInternalRead && isInternalReadAttachmentPath(path))) continue;
      const imageLike = /\.(apng|avif|bmp|gif|jpe?g|png|svg|webp)$/i.test(path);
      result.push({
        name: attachmentName(path),
        type: imageLike ? 'image' : 'file',
        path,
        mime_type: imageLike ? 'image/*' : undefined,
      });
      continue;
    }
    const record = getRecord(item);
    if (!record) continue;
    const path = getString(record.path).replace(/^file:\/\//, '').trim();
    const url = getString(record.url).trim();
    if (!path && !url) continue;
    if (excludeInternalRead && path && isInternalReadAttachmentPath(path)) continue;
    const mimeType = getString(record.mime_type) || undefined;
    result.push({
      name: getString(record.name) || attachmentName(path || url),
      size: getNumber(record.size),
      url: url || undefined,
      type: getString(record.type) || (mimeType?.startsWith('image/') ? 'image' : undefined),
      path: path || undefined,
      mime_type: mimeType,
    });
  }
  return result;
}

export function normalizeConversationKey(value: string): string {
  if (!value) {
    return '';
  }
  return value.startsWith('web:') ? value.slice(4) : value;
}

export function getEventId(event: SupervisorEvent): string {
  return event.event_id || `${event.session_id}:${event.seq}:${event.type}`;
}

export function getUserMessageId(conversationId: string, inboundSeq: number): string {
  return `message:${conversationId}:user:inbound:${inboundSeq}`;
}

export function getAssistantMessageId(conversationId: string, turnKey: string): string {
  return `message:${conversationId}:assistant:${turnKey}`;
}

// The first fragment identifies its block. The log/dedupe window already
// tracks every transient event. Keep durable delivery IDs for notifications.
export function recordEvent(ids: string[], event: SupervisorEvent): string[] {
  const id = getEventId(event);
  if (ids.length && (event.type === 'stream_delta' || event.type === 'tool_call_delta' || ids[ids.length - 1] === id)) return ids;
  return appendUnique(ids, id);
}

export function appendUnique<T>(items: readonly T[], ...incoming: T[]): T[] {
  const next = [...items];
  for (const item of incoming) {
    if (!next.includes(item)) {
      next.push(item);
    }
  }
  return next;
}

export function stringifyJson(value: Record<string, unknown>): string {
  try {
    return JSON.stringify(value);
  } catch {
    return '';
  }
}

export function parseJsonRecord(value: string | undefined): Record<string, unknown> | undefined {
  if (!value) {
    return undefined;
  }

  try {
    return getRecord(JSON.parse(value));
  } catch {
    return undefined;
  }
}
