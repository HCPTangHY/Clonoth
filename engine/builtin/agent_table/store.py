"""Table storage. The Supervisor serializes calls; no Engine writes these files."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from bisect import bisect_right
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from clonoth_runtime import sync_parent_directory


def _replace(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(text.encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_parent_directory(path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _text(value, limit: int, *, empty=False) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError(f'invalid text (maximum {limit} characters)')
    return value


def _id(value) -> int:
    if type(value) is not int or value < 1:
        raise ValueError('expected a positive integer id')
    return value


def _signature(sender: str, args: dict) -> str:
    return hashlib.sha256(json.dumps([sender, args], sort_keys=True).encode()).hexdigest()


def _check_retry(requests: dict, request_id: str, signature: str) -> bool:
    if request_id not in requests:
        return False
    if requests[request_id] != signature:
        raise ValueError('request id reused with different arguments')
    return True


class Store:
    def __init__(self, root: Path):
        self.root = Path(root) / 'data' / 'tables'
        # Rebuildable offsets, not a second copy of the chat history.
        self._indexes: dict[Path, tuple[list[int], dict[str, int], dict[str, list[int]]]] = {}

    def _dir(self, table: dict) -> Path:
        tid = table.get('id')
        if not isinstance(tid, str) or not re.fullmatch(r'table_[a-zA-Z0-9_-]+', tid):
            raise ValueError('invalid table id')
        return self.root / tid

    def load_all(self) -> list[dict]:
        tables = []
        for path in sorted(self.root.glob('table_*/table.json')):
            table = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(table, dict) or self._dir(table) != path.parent:
                raise ValueError(f'invalid table record: {path.name}')
            tables.append(table)
        return tables

    def save(self, table: dict) -> None:
        _replace(self._dir(table) / 'table.json', json.dumps(table, ensure_ascii=False))

    def _index(self, path: Path) -> tuple[list[int], dict[str, int], dict[str, list[int]]]:
        offsets, requests, excluded = self._indexes.setdefault(path, ([0], {}, {}))
        size = path.stat().st_size if path.exists() else 0
        if size < offsets[-1]:
            raise ValueError('chat history truncated')
        if size != offsets[-1]:
            with path.open('rb') as f:
                f.seek(offsets[-1])
                while line := f.readline():
                    row = json.loads(line)
                    if not line.endswith(b'\n') or row['id'] != len(offsets) or row['request_id'] in requests:
                        raise ValueError('inconsistent chat history')
                    requests[row['request_id']] = row['id']
                    offsets.append(f.tell())
                    # Own posts and explicit mentions are not passive unread messages.
                    for name in {row['sender'], *row.get('mentions', [])}:
                        excluded.setdefault(name, []).append(row['id'])
        return offsets, requests, excluded

    def unread(self, table: dict, member: dict) -> int:
        offsets, _, excluded = self._index(self._dir(table) / 'messages.jsonl')
        cursor = member.get('read_after', 0)
        skip = excluded.get(member['name'], [])
        return len(offsets) - 1 - cursor - (len(skip) - bisect_right(skip, cursor))

    def last_message_id(self, table: dict) -> int:
        offsets, _, _ = self._index(self._dir(table) / 'messages.jsonl')
        return len(offsets) - 1

    def messages(self, table: dict, after=0, limit=50) -> list[dict]:
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('invalid chat page')
        path = self._dir(table) / 'messages.jsonl'
        offsets, _, _ = self._index(path)
        if after >= len(offsets) - 1:
            return []
        with path.open('rb') as f:
            f.seek(offsets[after])
            return [json.loads(f.readline()) for _ in range(min(limit, len(offsets) - 1 - after))]

    def post(self, table: dict, sender: str, args: dict, request_id: str) -> dict:
        path = self._dir(table) / 'messages.jsonl'
        offsets, requests, _ = self._index(path)
        pin = args.get('pin')
        unpin = args.get('unpin')
        if pin is not None or unpin is not None:
            if (pin is not None and unpin is not None) or any(args.get(k) for k in ('text', 'mentions', 'reply_to')):
                raise ValueError('pin or unpin must be a separate operation')
            if request_id in requests:
                raise ValueError('request id reused with different arguments')
            signature = _signature(sender, args)
            mid = _id(pin if pin is not None else unpin)
            if mid >= len(offsets):
                raise ValueError('unknown message id')
            pins = table.setdefault('pins', [])
            saved = table.setdefault('_pin_requests', {})
            if not _check_retry(saved, request_id, signature):
                if pin is not None and mid not in pins:
                    pins.append(mid)
                elif unpin is not None and mid in pins:
                    pins.remove(mid)
                saved[request_id] = signature
            return {'id': mid, 'pins': list(pins), 'mentions': []}
        if request_id in table.get('_pin_requests', {}):
            raise ValueError('request id reused with different arguments')
        text = _text(args.get('text'), 32000)
        mentions = args.get('mentions')
        if mentions is None:
            mentions = []
        names = {row['name'] for row in table['members']}
        if not isinstance(mentions, list) or any(not isinstance(n, str) or n not in names for n in mentions):
            raise ValueError('unknown member in mentions')
        reply = args.get('reply_to')
        if reply is not None and _id(reply) >= len(offsets):
            raise ValueError('unknown reply target')
        payload = {'sender': sender, 'text': text, 'mentions': list(dict.fromkeys(mentions)), 'reply_to': reply}
        if request_id in requests:
            row = self.messages(table, requests[request_id] - 1, 1)[0]
            if any(row[k] != v for k, v in payload.items()):
                raise ValueError('request id reused with different arguments')
            return row
        row = {'id': len(offsets), 'request_id': request_id, **payload,
               'created_at': datetime.now(timezone.utc).isoformat()}
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('ab') as f:
            f.write((json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        # The next index lookup consumes this row exactly as it would on restart.
        if row['id'] == 1:
            sync_parent_directory(path)
        return row

    def todo(self, table: dict, member: str, args: dict, request_id: str) -> dict:
        path = self._dir(table) / 'todos.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            data = {'items': [], 'revision': 0, 'requests': {}}
        items, revision = data['items'], data['revision']
        action = args.get('action') or 'list'
        if action == 'list':
            return {'items': items, 'revision': revision}
        if member not in {m['name'] for m in table['members']}:
            raise PermissionError('not a member')
        signature = _signature(member, args)
        if _check_retry(data['requests'], request_id, signature):
            return {'items': items, 'revision': revision}
        if args.get('revision') is not None and args['revision'] != revision:
            raise ValueError('stale todo revision')
        by_id = {t['id']: t for t in items}
        if action == 'create':
            if len(items) >= 200:
                raise ValueError('too many todos')
            item = {'id': len(items) + 1, 'title': _text(args.get('title'), 500), 'owner': '',
                    'note': '', 'status': 'pending', 'depends_on': []}
            items.append(item)
        else:
            item = by_id.get(_id(args.get('id')))
            if not item:
                raise ValueError('unknown todo id')
            if item['owner'] and item['owner'] != member:
                raise PermissionError('todo belongs to another member')
            if item['status'] == 'completed':
                raise ValueError('todo already completed')
            if action == 'claim':
                item.update(owner=member, status='in_progress')
            elif action in ('release', 'complete'):
                if item['owner'] != member:
                    raise PermissionError('claim this todo first')
                if action == 'release':
                    item.update(owner='', status='pending')
                elif any(by_id[i]['status'] != 'completed' for i in item['depends_on']):
                    raise ValueError('unfinished dependencies')
                else:
                    item['status'] = 'completed'
            elif action != 'update':
                raise ValueError('unknown todo action')
        if args.get('note') is not None:
            item['note'] = _text(args['note'], 4000, empty=True)
        if action in ('create', 'update'):
            if args.get('title') is not None:
                item['title'] = _text(args['title'], 500)
            deps = args.get('depends_on')
            if deps is not None:
                if not isinstance(deps, list) or any(_id(i) not in by_id for i in deps):
                    raise ValueError('invalid dependency')
                item['depends_on'] = list(dict.fromkeys(deps))
                try:
                    TopologicalSorter({t['id']: t['depends_on'] for t in items}).prepare()
                except CycleError as exc:
                    raise ValueError('dependency cycle') from exc
        data['revision'] += 1
        data['requests'][request_id] = signature
        _replace(path, json.dumps(data, ensure_ascii=False))
        return {'items': items, 'revision': data['revision']}

    def result(self, table: dict, args: dict, request_id: str) -> dict:
        document = args.get('document', 'result')
        if document not in ('result', 'notes'):
            raise ValueError('document must be result or notes')
        path = self._dir(table) / ('notes.md' if document == 'notes' else 'result.md')
        # A patch may no longer match after it is applied. Store its signature
        # atomically with the text, and accept old headers for full-text writes.
        try:
            raw = path.read_bytes().decode('utf-8')
        except FileNotFoundError:
            text, revision, last_request, last_signature = '', 0, '', None
        else:
            header, sep, text = raw.partition('\n')
            match = re.fullmatch(r'<!-- table-result (\d+) ([0-9a-f]{64})(?: ([0-9a-f]{64}))? -->', header)
            if not match or not sep:
                raise ValueError('invalid result header')
            revision, last_request, last_signature = int(match[1]), match[2], match[3]

        edit = {k: _text(args[k], 200000, empty=True) for k in ('text', 'append', 'search', 'replace')
                if args.get(k) is not None}
        if not edit:
            return {'text': text, 'revision': revision}
        if edit.keys() not in ({'text'}, {'append'}, {'search', 'replace'}):
            raise ValueError('specify text, append, or search and replace')
        if type(args.get('revision')) is not int:
            raise ValueError('missing or stale result revision')
        identity = hashlib.sha256(request_id.encode()).hexdigest()
        signature = _signature(document, edit) if 'text' not in edit else None
        if identity == last_request:
            if (args['revision'] != revision - 1 or signature != last_signature
                    or ('text' in edit and edit['text'] != text)):
                raise ValueError('request id reused with different arguments')
            return {'text': text, 'revision': revision}
        if args['revision'] != revision:
            raise ValueError('missing or stale result revision')

        if 'text' in edit:
            text = edit['text']
        elif 'append' in edit:
            if not edit['append']:
                raise ValueError('append must not be empty')
            text += edit['append']
        else:
            search = edit['search']
            start = text.find(search)
            if not search or start < 0 or text.find(search, start + 1) >= 0:
                raise ValueError('search must match exactly once')
            text = text.replace(search, edit['replace'], 1)
        _text(text, 200000, empty=True)
        revision += 1
        suffix = f' {signature}' if signature else ''
        _replace(path, f'<!-- table-result {revision} {identity}{suffix} -->\n{text}')
        return {'text': text, 'revision': revision}
