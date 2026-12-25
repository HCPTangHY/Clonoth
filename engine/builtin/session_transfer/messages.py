"""Portable messages: no live provider state, local grants or dispatch identities."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from pathlib import PurePosixPath
from uuid import uuid4

from engine.conversation_store import Message, is_dynamic_context

# Do not copy arbitrary plugin/provider metadata (prompt snapshots, replay IDs,
# signatures, output file handles, inbound sequence numbers, etc.) between hosts.
_DISPLAY = frozenset('''provider tool_mode reasoning thinking_text thought_summary reasoning_started_at
    reasoning_ended_at control_tool_name control_tool_status tool_result_raw_inline tool_result_format
    tool_result_elapsed_ms tool_result_visibility tool_result_summary tool_rejected tool_rejection_code
    rejected_draft is_rejection rejection_source rejection_code preempt child_node_id caller_node_id'''.split())
_FILE_MARKER = re.compile(r'(\[Attached file:\s*[^|\]]+\|\s*type:\s*[^|\]]+\|\s*path:\s*)([^\]]+)\]')


def _structured_files(value, depth=0) -> Iterator:
    """Compatibility with older tool results without tool_result_attachments."""
    if depth > 5:
        return
    if isinstance(value, str) and 'attachments' in value:
        try:
            value = json.loads(value)
        except ValueError:
            return
    if isinstance(value, list):
        for item in value:
            yield from _structured_files(item, depth + 1)
    if isinstance(value, dict):
        for key in ('attachments', 'tool_attachments', 'tool_result_attachments'):
            if isinstance(value.get(key), list):
                yield from value[key]
        for key in ('data', 'result', 'output', 'payload'):
            if key in value:
                yield from _structured_files(value[key], depth + 1)


def _attachments(msg: Message, resolve: Callable[[str], str | None]) -> dict:
    """Follow only explicit attachment records and image parts, never text or tool arguments."""
    meta = {}
    mapped = {}

    def convert(item):
        if isinstance(item, str):
            item = {'path': item}
        if not isinstance(item, dict) or not isinstance(item.get('path'), str):
            return None
        path = item['path'].removeprefix('file://').replace('\\', '/')
        if path not in mapped:
            mapped[path] = resolve(path)
        if not mapped[path]:
            return None
        name = str(item.get('name') or path).replace('\\', '/')
        name = PurePosixPath(name).name[:255]
        mime = str(item.get('mime_type') or '')[:128]
        return {'path': mapped[path], 'name': name, 'mime_type': mime,
                'type': 'image' if item.get('type') == 'image' or mime.startswith('image/') else 'file'}

    for field in ('attachments', 'tool_result_attachments'):
        items = msg.meta.get(field)
        if field == 'tool_result_attachments' and items is None and 'tool_result_structured' in msg.meta:
            items = list(_structured_files(msg.meta['tool_result_structured']))
        if isinstance(items, list):
            meta[field] = [a for item in items if (a := convert(item))]

    if not isinstance(msg.content, list):
        return meta

    def marker(match):
        # Rewrite only references already authenticated by their structured record.
        path = match[2].strip().removeprefix('file://').replace('\\', '/')
        dest = mapped.get(path)
        return match[1] + dest + ']' if dest else '[附件未迁移]'

    parts = []
    for part in msg.content:
        if not isinstance(part, dict):
            raise ValueError('invalid message part')
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            parts.append({'type': 'text', 'text': _FILE_MARKER.sub(marker, part['text'])})
        elif part.get('type') == 'image_url' and isinstance(part.get('image_url'), dict):
            url = part['image_url'].get('url')
            att = convert({'path': url, 'type': 'image'}) if isinstance(url, str) and url.startswith('file://') else None
            if att:
                parts.append({'type': 'image_url', 'image_url': {'url': 'file://' + att['path']}})
                saved = meta.setdefault('attachments', [])
                if not any(a['path'] == att['path'] for a in saved):
                    saved.append(att)
            else:
                parts.append({'type': 'text', 'text': '[图片未迁移]'})
        else:
            raise ValueError('unsupported message part')
    # build_multimodal_content adds this suffix for text-only providers. Rebuild
    # it from the relocated image parts, not from paths supplied in the text.
    if parts and parts[0]['type'] == 'text':
        text, marker, tail = parts[0]['text'].rpartition('\n[Attached images: ')
        if marker and tail.endswith(']') and '\n' not in tail:
            paths = [p['image_url']['url'].removeprefix('file://') for p in parts if p['type'] == 'image_url']
            parts[0]['text'] = text + (marker + ', '.join(paths) + ']' if paths else '')
    msg.content = parts
    return meta


def first_user_title(msg: Message) -> str:
    """Only use the main user's own text, never a summary, callback or file body."""
    title = ' '.join(msg.user_prompt_text()[:512].split())[:50].rstrip()
    return title if all(c.isprintable() or c == '\u200d' for c in title) else ''


def is_portable_record(row: dict) -> bool:
    return not (is_dynamic_context(row) or row.get('ephemeral') or row.get('role') == 'system'
                or row.get('message_type') == 'system')


def portable_message(row: dict, resolve: Callable[[str], str | None]) -> Message | None:
    """Apply the same allowlist on both sides; an archive is never a trusted snapshot."""
    if not isinstance(row, dict) or not isinstance(row.get('meta', {}), dict):
        raise ValueError('invalid message')
    if not is_portable_record(row):
        return None
    if row.get('role') not in ('user', 'assistant', 'tool') or not isinstance(row.get('content'), (str, list)):
        raise ValueError('invalid message role/content')
    if not all(isinstance(row.get(k, ''), str) for k in (
        'id', 'name', 'source_task_id', 'source_node_id', 'created_at', 'message_type', 'tool_call_id',
    )):
        raise ValueError('invalid message fields')
    msg = Message.from_dict(row)
    if not isinstance(msg.tool_calls, list) or any(not isinstance(c, dict) or not isinstance(c.get('id', ''), str)
                                                   or not isinstance(c.get('name', ''), str) for c in msg.tool_calls):
        raise ValueError('invalid tool calls')
    msg.response_info = {}
    meta = {k: v for k, v in msg.meta.items() if k in _DISPLAY and isinstance(v, (str, int, float, bool))}
    for field in ('llm_request_id', 'child_session_id', 'child_task_id', 'dispatch_task_id'):
        value = msg.meta.get(field)
        if isinstance(value, str) and value:
            meta[field] = value
    for field in ('tool_call_ids', 'compressed_task_ids'):
        values = msg.meta.get(field)
        if isinstance(values, list):
            meta[field] = [v for v in values if isinstance(v, str)]
    usage = msg.meta.get('usage')
    if isinstance(usage, dict):
        meta['usage'] = {k: v for k, v in usage.items() if isinstance(v, (int, float))}
    meta.update(_attachments(msg, resolve))
    msg.meta = meta
    return msg


def reidentify(msg: Message, sessions: dict[str, str], identifiers: dict[str, str]) -> None:
    """Re-key references consistently across the tree. Native call IDs are local to their tool batch."""
    def new_id(old: str) -> str:
        if old not in identifiers:
            identifiers[old] = str(uuid4())
        return identifiers[old]

    msg.id = str(uuid4())
    if msg.source_task_id and msg.source_task_id != 'compact_summary':
        msg.source_task_id = new_id(msg.source_task_id)
    meta = msg.meta
    meta['imported'] = True
    for key in ('child_task_id', 'dispatch_task_id', 'llm_request_id'):
        if key in meta:
            meta[key] = new_id(meta[key])
    if 'compressed_task_ids' in meta:
        meta['compressed_task_ids'] = [new_id(v) for v in meta['compressed_task_ids']]
    child = meta.pop('child_session_id', None)
    if child in sessions:
        meta['child_session_id'] = sessions[child]
