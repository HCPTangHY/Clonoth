"""核对并分叉或截断会话历史。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from engine.conversation_store import ConversationStore, Message, is_dynamic_context
from .workspace import web_root


class HistoryPoint(BaseModel):
    role: str = Field(pattern='^(user|assistant)$')
    message_id: str = Field(default='', max_length=256)
    source_inbound_seq: int | None = Field(default=None, gt=0)
    llm_request_id: str = Field(default='', max_length=512)
    version: str | None = Field(default=None, max_length=256)

    def matches(self, msg: Message) -> bool:
        if msg.role != self.role or is_dynamic_context(msg):
            return False
        if self.message_id:
            return self.message_id == msg.id
        if self.role == 'user':
            return bool(self.source_inbound_seq and self.source_inbound_seq == msg.meta.get('source_inbound_seq'))
        return bool(self.llm_request_id and self.llm_request_id == msg.meta.get('llm_request_id'))


def _checked_file(st, sid, store):
    """Called under the scheduler lock both before reading and just before publishing."""
    from ..session_transfer.archive import _snapshot

    web_root(st, sid)
    related = {row['id'] for row in _snapshot(st, sid, True)}
    if any(t.get('session_id') in related and t.get('status') == 'running' for t in st._async_tools.values()):
        raise HTTPException(409, '会话仍有后台工具在运行，请稍后重试。')
    # _snapshot checks live tasks. Restored inbound records can outlive a completed
    # task without a reply or acknowledgement; they do not indicate an active writer.
    if st._find_active_compactor_for_target_locked(sid):
        raise HTTPException(409, '会话正在压缩，请稍后重试。')
    (path, sig), = store.history_files([sid])
    if not sig or path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise HTTPException(409, '会话历史不可用，请刷新后重试。')
    return path, sig


def _cutoff(path: Path, point: HistoryPoint, fork: bool):
    """Count physical rows and retain the original byte offset. Never cut a tool batch in half."""
    from ..session_transfer.archive import MAX_LINE
    from ..session_transfer.messages import is_portable_record

    count = copied = 0
    keep = offset = None
    pending = set()
    owner = ''
    with path.open('rb') as stream:
        while line := stream.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE or not line.endswith(b'\n'):
                raise HTTPException(409, '历史记录不完整或单条消息过大。')
            if not line.strip():
                continue
            row = json.loads(line)
            msg = Message.from_dict(row)
            portable = is_portable_record(row)
            if portable and point.matches(msg):
                if keep is not None:
                    raise HTTPException(409, '定位到多条消息，请刷新后重试。')
                if msg.role == 'user':
                    if (msg.message_type not in ('', 'user_input') or msg.source_task_id == 'compact_summary'
                            or msg.meta.get('preempt') or msg.meta.get('child_session_id') or pending):
                        raise HTTPException(409, '请选择独立的用户消息。')
                elif (msg.message_type not in ('', 'assistant') or len(msg.tool_calls) > 1
                      or any(c.get('name') not in ('finish', 'ask') or not c.get('id') for c in msg.tool_calls)):
                    raise HTTPException(409, '请选择本轮最终回复。')
                include = fork or msg.role == 'assistant'
                keep = count + int(include)
                offset = stream.tell() if include else stream.tell() - len(line)
            elif keep is not None and count == keep and point.role == 'assistant':
                if msg.role == 'tool' and msg.tool_call_id in pending and msg.source_task_id == owner:
                    keep += 1
                    offset = stream.tell()
                elif pending or (portable and (msg.role != 'user' or msg.message_type not in ('', 'user_input')
                                               or msg.meta.get('preempt'))):
                    raise HTTPException(409, '该回复处于任务中间，请选择完整轮次的末尾。')
            if keep is None or count < keep:
                copied += int(portable)
                if msg.role == 'assistant':
                    pending = {c['id'] for c in msg.tool_calls if c.get('id')}
                    owner = msg.source_task_id
                elif msg.role == 'tool' and msg.source_task_id == owner:
                    pending.discard(msg.tool_call_id)
            count += 1
    if keep is None:
        raise HTTPException(409, '消息已压缩、已删除或尚未保存，请刷新后重试。')
    if pending:
        raise HTTPException(409, '工具结果不完整，无法在此处操作。')
    return keep, count - keep, offset, copied


def edit_history(session_id: str, operation: str, point: HistoryPoint, request: Request):
    """Preview without a version; only commit the exact reviewed prefix on confirmation."""
    from ..session_transfer import archive, _temp

    if operation not in ('fork', 'truncate'):
        raise HTTPException(404, '未知操作。')
    st = request.app.state.state
    store = ConversationStore(st.workspace_root / 'data/conversations')
    with st._lock:
        path, sig = _checked_file(st, session_id, store)
    fork = operation == 'fork'
    try:
        keep, removed, offset, copied = _cutoff(path, point, fork)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, FileNotFoundError) as exc:
        raise HTTPException(409, '会话历史不完整或已改变，请刷新后重试。') from exc
    version = f'{operation}:{point.role}:{sig}:{offset}'

    def check():
        if _checked_file(st, session_id, store) != (path, sig) or point.version not in (None, version):
            raise HTTPException(409, '确认期间会话已变化，请重新选择消息。')

    with st._lock:
        check()
    if not fork and not removed:
        raise HTTPException(409, '该回复之后没有可删除的消息。')
    if point.version is None:
        return {'version': version, 'keep': copied if fork else keep, 'remove': removed}

    directory = _temp(st)
    if fork:
        def configure(info):
            check()  # publish_session holds st._lock. Never accept settings from the client or archive.
            source = st.sessions[session_id]
            name = source.title or ' '.join(source.conversation_key.removeprefix('web:').split())
            if not name or any(not c.isprintable() and c != '\u200d' for c in name):
                name = '新对话'
            info.title = f'分叉 · {name}'[:120].rstrip()
            info.title_source = 'fork'
            info.workspace = dict(source.workspace)
            info.entry_node_id = source.entry_node_id
            info.provider_override = {k: v for k, v in source.provider_override.items()
                                      if k in ('provider', 'model') and isinstance(v, str)}

        try:
            with tempfile.TemporaryFile(dir=directory) as output:
                archive.export_bundle(st, session_id, True, False, output, prefix_rows=keep)
                result = archive.import_bundle(st, output, directory, configure=configure)
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, '源会话记录格式异常，无法分叉。') from exc
        return {**result, 'workspace_name': st.sessions[result['session_id']].workspace.get('name', '')}

    # Stage outside the scheduler lock. Keep original bytes, including provider-specific fields.
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        staged = Path(temp) / 'prefix.jsonl'
        with path.open('rb') as src, staged.open('xb') as dst:
            remaining = offset
            while remaining:
                block = src.read(min(remaining, archive.CHUNK))
                if not block:
                    raise HTTPException(409, '历史记录已变化。')
                dst.write(block)
                remaining -= len(block)
            dst.flush()
            os.fsync(dst.fileno())
        with st._lock:
            check()
            os.replace(staged, path)
            store.invalidate_cache(session_id)
            st._purge_context_usage_for_session(session_id)
            st.eventlog.append(session_id=session_id, component='supervisor', type_='history_replaced',
                               payload={'session_id': session_id, 'removed': removed})
    return {'removed': removed}
