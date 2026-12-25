"""Version 1 session bundles. A ZIP member name is never used as a destination path."""
from __future__ import annotations

import io
from itertools import islice
import json
import os
import re
import shutil
import stat
import struct
import tempfile
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from fastapi import HTTPException

from engine.attachments import _resolve_attachment_path
from engine.conversation_store import ConversationStore
from .messages import first_user_title, portable_message, reidentify

MIB = 1024 * 1024
MAX_BYTES = 512 * MIB
MAX_MEMBERS = 4096
MAX_SESSIONS = 256
MAX_LINE = 8 * MIB
MAX_MESSAGES = 200_000
CHUNK = 256 * 1024
_FILE_NAME = re.compile(r'attachments/[0-9]{1,4}\.[a-z0-9]{1,12}')


def _limit(ok):
    if not ok:
        raise HTTPException(413, '会话包超出大小或数量限制，请减少附件或子会话。')


def _lines(stream):
    while line := stream.readline(MAX_LINE + 1):
        _limit(len(line) <= MAX_LINE)
        if line.strip():
            yield json.loads(line)


_encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _encode(obj):
    return (_encoder.encode(obj) + '\n').encode()


def _snapshot(st, root_id, children):
    # Hold the scheduler lock only to capture the registry, not during file I/O.
    with st._lock:
        registry = st._session_store._registry
        busy = st._task_referenced_session_ids_locked()
        busy.update(a.session_id for a in st.approvals.values() if a.status == 'pending')
        rows = []
        todo = [(root_id, '')]
        seen = set()
        for sid, parent in todo:
            raw = registry.get(sid)
            if not raw or raw.get('reset') or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
                raise HTTPException(404, '会话不存在或已经清理。')
            if sid in seen:
                raise ValueError('invalid child mapping')
            seen.add(sid)
            if sid in busy or st._is_entry_branch_session_locked(sid) or st._entry_branch_ids_for_parent_locked(sid):
                raise HTTPException(409, '会话仍有任务、审批或未合并的分支，请在结束后重试。')
            rows.append({'id': sid, 'parent': parent, 'node': raw.get('node_id') or '',
                         'status': raw.get('terminal_status') or 'completed', 'channel': raw.get('channel') or 'unknown'})
            if not parent and raw.get('title'):
                rows[-1]['title'] = raw['title']
            if children:
                for child in sorted(st.parent_children.get(sid, ())):
                    entry = registry.get(child)
                    if entry and not entry.get('reset') and entry.get('parent_session_id') == sid:
                        todo.append((child, sid))
                        _limit(len(todo) <= MAX_SESSIONS)
        return rows


def export_bundle(st, sid: str, attachments: bool, children: bool, output, *, prefix_rows: int | None = None) -> None:
    rows = _snapshot(st, sid, children)
    root = st.workspace_root.resolve()
    store = ConversationStore(root / 'data/conversations')
    ids = [row['id'] for row in rows]
    before = store.history_files(ids)
    total = count = 0
    files = {}
    missing = set()

    def collect(path):
        nonlocal total
        if not attachments or not path.startswith('data/attachments/') or path.startswith('data/attachments/read_file/'):
            return None
        if path in files:
            return files[path][0]
        if path in missing:
            return None
        _limit(len(files) + len(missing) + len(rows) + 1 < MAX_MEMBERS)
        try:
            src = _resolve_attachment_path(path, root)
            if src != root / path or not src.is_file() or src.is_relative_to(root / 'data/attachments/read_file'):
                raise ValueError('unsafe or unavailable file')
            if st.policy.evaluate_read_file(path=str(src), workspace=root).safety_level != 'auto':
                raise ValueError('restricted file')
            info = src.stat()
        except (OSError, RuntimeError, ValueError):
            missing.add(path)
            return None
        suffix = src.suffix.lower()
        if not re.fullmatch(r'\.[a-z0-9]{1,12}', suffix):
            suffix = '.bin'
        name = f'attachments/{len(files)}{suffix}'
        total += info.st_size
        _limit(total <= MAX_BYTES)
        files[path] = (name, src, info)
        return name

    # Batch short rows into bounded writes; attachments are already stored verbatim.
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=1, allowZip64=False) as archive:
        for i, (path, sig) in enumerate(before):
            with io.BufferedWriter(archive.open(f'history/{i}.jsonl', 'w'), CHUNK) as dst:
                if sig is None:
                    continue
                if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
                    raise ValueError('unsafe conversation path')
                with path.open('rb') as stream:
                    # Local forks copy an exact prefix of the root, never the later attachment set.
                    for row in islice(_lines(stream), prefix_rows if i == 0 else None):
                        msg = portable_message(row, collect)
                        if msg is None:
                            continue
                        line = _encode(msg.to_dict())
                        total += len(line)
                        count += 1
                        _limit(count <= MAX_MESSAGES and len(line) <= MAX_LINE and total <= MAX_BYTES)
                        dst.write(line)
        if not count:
            raise HTTPException(409, '该会话没有可导出的消息。')
        for name, src, info in files.values():
            with src.open('rb') as file:
                actual = os.fstat(file.fileno())
                if not os.path.samestat(info, actual) or actual.st_nlink != 1 or actual.st_size != info.st_size:
                    raise HTTPException(409, '导出期间附件发生变化，请重试。')
                entry = ZipInfo(name)
                entry.compress_type = ZIP_STORED
                with archive.open(entry, 'w') as dst:
                    remaining = info.st_size
                    while remaining:
                        buf = file.read(min(CHUNK, remaining))
                        if not buf:
                            raise HTTPException(409, '导出期间附件发生变化，请重试。')
                        remaining -= len(buf)
                        dst.write(buf)
                if os.fstat(file.fileno()).st_mtime_ns != info.st_mtime_ns:
                    raise HTTPException(409, '导出期间附件发生变化，请重试。')
        manifest = _encode({'version': 1, 'sessions': rows, 'missing': len(missing)})
        _limit(len(manifest) <= MIB and total + len(manifest) <= MAX_BYTES)
        archive.writestr('manifest.json', manifest)
    _limit(output.tell() <= MAX_BYTES)
    if before != store.history_files(ids) or rows != _snapshot(st, sid, children):
        raise HTTPException(409, '导出期间会话发生变化，请重试。')


def _check_directory(stream):
    # v1 writes an ordinary single-volume ZIP without a comment or ZIP64. Bound
    # the central directory before ZipFile allocates a Python object per member.
    size = stream.seek(0, os.SEEK_END)
    _limit(size <= MAX_BYTES)
    if size < 22:
        raise ValueError('not a ZIP')
    stream.seek(-22, os.SEEK_END)
    magic, disk, first, here, count, length, offset, comment = struct.unpack('<4s4H2IH', stream.read(22))
    if magic != b'PK\x05\x06' or disk or first or comment or here != count or offset + length + 22 != size:
        raise ValueError('invalid ZIP directory')
    _limit(count <= MAX_MEMBERS and length <= MIB)
    if size >= 42:
        stream.seek(-42, os.SEEK_END)
        if stream.read(4) == b'PK\x06\x07':
            raise ValueError('ZIP64 is not supported')
    stream.seek(0)


def _manifest(archive):
    members = archive.infolist()
    _limit(len(members) <= MAX_MEMBERS and sum(m.file_size for m in members) <= MAX_BYTES)
    if len(members) != len(set(archive.namelist())):
        raise ValueError('duplicate members')
    for m in members:
        if (m.filename != m.orig_filename or m.flag_bits & 1 or m.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or stat.S_IFMT(m.external_attr >> 16) not in (0, stat.S_IFREG)):
            raise ValueError('invalid member type')
    _limit(archive.getinfo('manifest.json').file_size <= MIB)
    manifest = json.loads(archive.read('manifest.json'))
    if not isinstance(manifest, dict) or manifest.get('version') != 1:
        raise HTTPException(400, '不支持的会话包版本。')
    rows = manifest['sessions']
    if not isinstance(rows, list) or not rows:
        raise ValueError('empty session tree')
    _limit(len(rows) <= MAX_SESSIONS)
    ids = {}
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and len(row[k]) <= 256
                                               for k in ('id', 'parent', 'node', 'channel', 'status')):
            raise ValueError('invalid session record')
        if not row['id'] or row['id'] in ids or (row['parent'] not in ids if i else row['parent'] != ''):
            raise ValueError('invalid session tree')
        if row['node'] == '__entry_branch__':
            raise ValueError('invalid child')
        ids[row['id']] = ('child_' if i else '') + str(uuid4())
    names = set(archive.namelist()) - {'manifest.json'}
    for i in range(len(rows)):
        names.remove(f'history/{i}.jsonl')
    if not all(_FILE_NAME.fullmatch(name) for name in names):
        raise ValueError('unexpected file')
    missing = manifest.get('missing', 0)
    if not isinstance(missing, int) or not 0 <= missing <= MAX_MEMBERS:
        raise ValueError('invalid count')
    return rows, ids, names, missing


def publish_session(st, rows, ids, key: str, *, history: Path | None = None, files: Path | None = None,
                    imported_title: str | None = None, configure=None):
    """Publish the registry last. Never replay inbound events, tasks, or approvals."""
    from supervisor._helpers import SessionInfo, _now
    from supervisor.session_store import _session_info_to_entry

    now = _now()
    sid = ids[rows[0]['id']]
    info = SessionInfo(sid, 'web', key, now, now)
    if imported_title is not None:
        info.title = imported_title
        info.title_source = 'imported'
    entries = {}
    children = {}
    for row in rows[1:]:
        child, parent = ids[row['id']], ids[row['parent']]
        node = row['node'] or 'unknown'
        context = 'archive:' + child
        children[parent, node, context] = child
        entries[child] = dict(session_id=child, parent_session_id=parent, archive_root=sid, is_child=True, node_id=node,
                              channel='internal', conversation_key=key, context_key=context, context_mode='archive',
                              created_at=now.isoformat(), last_active_at=now.isoformat(),
                              terminal_status=row['status'] if row['status'] in ('cancelled', 'failed') else 'completed')
    data = st.workspace_root.resolve() / 'data'
    moves = [(p, data / 'conversations' / p.name) for p in history.iterdir()] if history else []
    if files and files.exists():
        moves.append((files, data / 'attachments' / sid))
    store = st._session_store
    with st._lock:
        # Only a local caller may configure workspace, entry node and provider.
        if configure is not None:
            configure(info)
        entries[sid] = _session_info_to_entry(info)
        if key in st.conversation_map or entries.keys() & store._registry.keys():
            raise HTTPException(409, '会话标识冲突，请重试。')
        moved = []
        try:
            for src, dest in moves:
                if dest.parent.resolve() != dest.parent or os.path.lexists(dest):
                    raise HTTPException(409, '会话文件目录不可用。')
                dest.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dest)
                moved.append((src, dest))
            store._registry.update(entries)
            store._flush(raise_errors=True)
        except BaseException:
            for item in entries:
                store._registry.pop(item, None)
            for src, dest in reversed(moved):
                dest.rename(src)
            raise
        st.sessions[sid] = info
        st.conversation_map[key] = sid
        st.child_session_map.update(children)
        for (parent, _, _), child in children.items():
            st.parent_children.setdefault(parent, set()).add(child)
        return info.title_fields()


def import_bundle(st, stream, temp_dir, *, configure=None):
    _check_directory(stream)
    with tempfile.TemporaryDirectory(dir=temp_dir, prefix='.transfer-') as tmp, ZipFile(stream) as archive:
        rows, ids, names, missing = _manifest(archive)
        title = rows[0].get('title', '')
        if not isinstance(title, str) or len(title) > 120 or any(not c.isprintable() and c != '\u200d' for c in title):
            raise ValueError('invalid session title')
        title = title.strip()
        sid = ids[rows[0]['id']]
        key = 'web:conv-' + str(uuid4())
        history, files = Path(tmp) / 'history', Path(tmp) / 'files'
        history.mkdir()
        references = {}

        def resolve(name):
            if name not in names:
                raise ValueError('unknown attachment')
            if name not in references:
                filename = uuid4().hex + Path(name).suffix
                references[name] = f'data/attachments/{sid}/{filename}'
            return references[name]

        identifiers = {}
        count = total = 0
        for i, new_id in enumerate(ids.values()):
            with archive.open(f'history/{i}.jsonl') as src, (history / f'{new_id}.jsonl').open('xb') as dst:
                for row in _lines(src):
                    msg = portable_message(row, resolve)
                    if msg is None:
                        continue
                    if not i and not title:
                        title = first_user_title(msg)
                    reidentify(msg, ids, identifiers)
                    line = _encode(msg.to_dict())
                    count += 1
                    total += len(line)
                    _limit(count <= MAX_MESSAGES and len(line) <= MAX_LINE and total <= MAX_BYTES)
                    dst.write(line)
        if not count or names != references.keys():
            raise ValueError('empty history or unreferenced files')
        if references:
            files.mkdir()
        for name, path in references.items():
            total += archive.getinfo(name).file_size
            _limit(total <= MAX_BYTES)
            _resolve_attachment_path(path, st.workspace_root)
            with archive.open(name) as src, (files / Path(path).name).open('xb') as dst:
                shutil.copyfileobj(src, dst, CHUNK)
        fields = publish_session(st, rows, ids, key, history=history, files=files, imported_title=title,
                                 configure=configure)
        return dict(session_id=sid, conversation_key=key, channel='web', source_channel=rows[0]['channel'],
                    messages=count, children=len(rows) - 1, attachments=len(references), missing=missing, **fields)
