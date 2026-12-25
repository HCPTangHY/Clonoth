"""Name new Web conversations once. Model work runs in an isolated system task."""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from engine.conversation_store import ConversationStore, is_dynamic_context

NODE = 'system.session_title'
DEFAULT = {'mode': 'first-message', 'max_length': 50}
log = logging.getLogger(__name__)


def _settings(data):
    if (not isinstance(data, dict) or set(data) != set(DEFAULT)
            or data['mode'] not in ('manual', 'first-message', 'model')
            or type(data['max_length']) is not int or not 1 <= data['max_length'] <= 120):
        raise ValueError('请选择标题模式，并将长度设为 1 至 120 的整数。')
    return dict(data)


def _text(value):
    if isinstance(value, list):
        value = ' '.join(p['text'] for p in value if isinstance(p, dict) and p.get('type') == 'text'
                         and isinstance(p.get('text'), str))
    if not isinstance(value, str):
        return ''
    printable = ''.join(c for c in value[:4096] if c.isprintable() or c.isspace() or c == '\u200d')
    return ' '.join(printable.split())


def _first_turn(root, sid):
    # Read only a bounded prefix on explicit request. Never forward files, reasoning or tool output.
    store = ConversationStore(root / 'data/conversations')
    ((path, sig),) = store.history_files([sid])
    if not sig or path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise HTTPException(409, '会话历史不可用。')
    question = answer = ''
    for _, msg in store.history_records(path, min(sig[1], 8 * 1024 * 1024)):
        if is_dynamic_context(msg) or msg.source_task_id == 'compact_summary':
            continue
        if msg.role == 'user':
            prompt = _text(msg.user_prompt_text())
            if not prompt:
                continue
            if question:
                break
            question = prompt
        elif question and msg.role == 'assistant' and msg.message_type in ('', 'assistant'):
            if not msg.tool_calls:
                answer = _text(msg.content)
            elif (isinstance(msg.tool_calls, list) and len(msg.tool_calls) == 1
                  and isinstance(msg.tool_calls[0], dict) and msg.tool_calls[0].get('name') in ('finish', 'ask')):
                args = msg.tool_calls[0].get('arguments')
                if isinstance(args, dict):
                    answer = _text(args.get('text'))
    if not question:
        raise HTTPException(409, '没有可用于生成标题的用户消息。')
    return question, answer


class TitleService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.path = runtime.workspace_root / 'data/session_title/settings.json'
        try:
            self.config = _settings(json.loads(self.path.read_text(encoding='utf-8')))
        except FileNotFoundError:
            self.config = DEFAULT.copy()
        except (OSError, ValueError):
            log.exception('Unable to load title settings; automatic generation disabled')
            self.config = {**DEFAULT, 'mode': 'manual'}
        self.waiting = {}  # owner -> (first entry task, revision, question, limit)
        self.active = {}  # title task -> (owner, revision, limit)
        self.unsubscribe = runtime.subscribe(self.on_event)

    def settings(self):
        return self.config.copy()

    def configure(self, body: dict):
        try:
            config = _settings(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.runtime.workspace_root / 'data/temp'
        temp.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=temp, prefix='session-title-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump(config, file)
                file.flush()
                os.fsync(file.fileno())
            with self.runtime.transaction():
                os.replace(name, self.path)
                self.config = config
        finally:
            Path(name).unlink(missing_ok=True)
        return config

    def _web_root(self, sid):
        info = self.runtime.session_info(sid)
        if info['session_id'] != sid or info['is_child'] or info['channel'] != 'web':
            raise ValueError('not a Web root')
        return info

    def regenerate(self, body: dict):
        sid = body.get('session_id')
        if set(body) != {'session_id'} or not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
            raise HTTPException(422, '会话标识无效。')
        try:
            info = self._web_root(sid)
        except ValueError:
            raise HTTPException(404, '仅支持独立的 Web 会话。') from None
        question, answer = _first_turn(self.runtime.workspace_root, sid)
        with self.runtime.transaction():
            try:
                return self._submit(sid, info['title_revision'], question, answer, self.config['max_length'])
            except ValueError as exc:
                raise HTTPException(409, '会话已变更或已有标题任务，请稍后重试。') from exc

    def _submit(self, sid, revision, question, answer, limit):
        if not self.unsubscribe or self._web_root(sid)['title_revision'] != revision:
            raise ValueError('stale title')
        if any(owner == sid for owner, _, _ in self.active.values()):
            raise ValueError('already generating')
        prompt = json.dumps({'max_length': limit, 'question': question, 'answer': answer}, ensure_ascii=False)
        task = self.runtime.create_system_task(sid, NODE, prompt, f'title:{uuid4()}')
        tid = task['task_id']
        self.active[tid] = sid, revision, limit
        self.waiting.pop(sid, None)
        return {'task_id': tid}

    def _first_input(self, sid, event):
        if not event.get('user_input') or event.get('preempt'):
            return
        try:
            info = self._web_root(sid)
        except ValueError:
            return
        if info['title_source'] != 'new':
            return  # In particular, no inference or migration for legacy conversations.
        mode, limit = self.config['mode'], self.config['max_length']
        question = _text(event.get('text'))
        source = 'manual' if mode == 'manual' else 'first_message'
        title = '' if mode == 'manual' else question[:limit].rstrip()
        saved = self.runtime.update_title(sid, title, source, info['title_revision'])
        if saved and mode == 'model':
            self.waiting[sid] = event['task_id'], saved['title_revision'], question, limit

    def on_event(self, event):
        # Runtime serializes these notifications under its transaction. Only enqueue model
        # work here; the separate system task returns its own terminal event later.
        kind, sid = event['kind'], event.get('session_id', '')
        if kind == 'input_routed':
            self._first_input(sid, event)
        elif kind == 'candidate' and sid in self.waiting:
            candidate = event['candidate']
            entry, revision, question, limit = self.waiting[sid]
            if entry != candidate['entry_task_id']:
                return
            del self.waiting[sid]
            answer = _text(candidate['result'].get('text'))
            if question or answer:
                try:
                    self._submit(sid, revision, question, answer, limit)
                except ValueError:
                    log.debug('Skipped stale or unavailable session title', exc_info=True)
        elif kind == 'task' and event.get('task') and (sid in self.waiting or self.active):
            task = event['task']
            tid = task['task_id']
            if task['status'] not in ('completed', 'failed', 'cancelled', 'lost') or task.get('routing_pending'):
                return
            if sid in self.waiting and self.waiting[sid][0] == tid and not task.get('candidate_digest'):
                del self.waiting[sid]
            if tid in self.active:
                owner, revision, limit = self.active.pop(tid)
                try:
                    result = task['result']
                    if task['status'] == 'completed' and result.get('action') == 'finish':
                        raw = (result.get('result') or {}).get('text')
                        if isinstance(raw, str) and len(raw.strip().splitlines()) == 1:
                            title = _text(raw).strip('“”"')[:limit].strip()
                            if title:
                                self.runtime.update_title(owner, title, 'model', revision)
                finally:
                    self.runtime.forget([tid])
        elif kind == 'session_removed':
            self.waiting.pop(sid, None)
            self._discard([tid for tid, (owner, _, _) in self.active.items() if owner == sid])
        elif kind == 'ready':
            # A restarted supervisor cannot prove a past title revision. Keep the fallback,
            # release only this plugin's unfinished watches, and never re-run the model.
            self._discard([tid for tid in self.runtime.watched_system_tasks(NODE) if tid not in self.active])

    def _discard(self, tasks):
        for tid in tasks:
            self.active.pop(tid, None)
            self.runtime.cancel_system_task(tid)
        if tasks:
            self.runtime.forget(tasks)

    def close(self):
        if self.unsubscribe is not None:
            self.unsubscribe()
            self.unsubscribe = None
            self.waiting.clear()
            if self.active:
                with self.runtime.transaction():
                    self._discard(list(self.active))
