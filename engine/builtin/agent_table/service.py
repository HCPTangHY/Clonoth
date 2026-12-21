"""Table policy runs in Supervisor. Member sessions, claims and deliveries belong to the host."""
from __future__ import annotations

import hashlib
import logging
import re
import threading
from pathlib import Path

from engine.node import load_node
from .store import Store, _text

log = logging.getLogger(__name__)
DEFAULT_NODE = 'agent_table.member'
OPEN = {'active', 'paused'}
# ponytail: bound the first version's fan-out and rework; no workflow interpreter.
MAX_MEMBERS, MAX_DEPTH, MAX_ROUNDS, MAX_INPUTS = 8, 3, 3, 96


class TableService:
    def __init__(self, runtime, root: Path, *, background=True):
        self.rt = runtime
        self.root = Path(root)
        self.store = Store(root)
        self.tables = {}
        self.ready = self.closed = self.restarting = False
        self.background = background
        self.wake = threading.Event()
        self.thread = None
        self.unsubscribe = runtime.subscribe(self.on_event)
        try:
            if runtime.ready:
                self.on_event({'kind': 'ready'})
        except Exception:
            self.unsubscribe()
            raise

    def close(self):
        with self.rt.state._lock:
            self.closed = True
            self.unsubscribe()
            self.wake.set()

    def _schedule(self):
        if self.background and self.thread is None:
            self.thread = threading.Thread(target=self._run, name='agent-table', daemon=True)
            self.thread.start()
        self.wake.set()

    def on_event(self, event):
        # Notifications may arrive in the middle of routing, before the receipt
        # or output chain is final. Never recursively advance from a callback.
        kind = event['kind']
        if self.closed:
            return
        if kind == 'ready' and not self.ready:
            self.tables = {t['id']: t for t in self.store.load_all()}
            self.ready = True
        elif kind == 'restart_preparing':
            self.restarting = True
            return
        elif kind == 'restart_aborted':
            self.restarting = False
        elif kind not in ('task', 'session_removed', 'session_cancelled', 'workspace_changed'):
            return
        if self.ready and any(t['status'] in OPEN for t in self.tables.values()):
            if kind == 'task':
                row = event.get('task', {})
                if row.get('status') in ('pending', 'running', 'suspended'):
                    return
                # Ignore unrelated chat traffic; nested worker completions are
                # also followed by a receipt or the receiving member's finish.
                if not self._membership(event.get('session_id'))[0] and not row.get('parents'):
                    return
            self._schedule()

    def _run(self):
        while self.wake.wait():
            self.wake.clear()
            if self.closed:
                return
            try:
                self.tick()
            except Exception:
                log.exception('Table scheduling unavailable')

    def tick(self):
        with self.rt.transaction():
            if self.closed or not self.ready or self.restarting:
                return
            for table in list(self.tables.values()):
                if table['status'] not in OPEN:
                    continue
                try:
                    if not self._valid_sessions(table):
                        self._cancel(table)
                    elif table['status'] == 'active':
                        self._advance(table)
                except Exception as exc:
                    log.exception('Table %s paused', table['id'])
                    table.update(status='paused', error=str(exc))
                    self.store.save(table)

    def _valid_sessions(self, t):
        try:
            owner = self.rt.session_info(t['owner'])
            return (owner['generation'] == t['owner_generation'] and
                    all(self.rt.session_info(m['session_id'])['generation'] == m['generation']
                        for m in t['members']))
        except ValueError:
            return False

    def _membership(self, sid):
        for table in self.tables.values():
            if table['status'] in OPEN:
                for member in table['members']:
                    if member['session_id'] == sid:
                        return table, member
        return None, None

    def _children(self, t):
        owners = {m['session_id'] for m in t['members']}
        return [c for c in self.tables.values() if c['owner'] in owners and c['status'] in OPEN]

    def _summary(self, t):
        data = {k: t[k] for k in ('id', 'name', 'status', 'phase', 'round', 'error')}
        data['position'] = t['position'] + 1 if t['turn'] else None
        return data

    def _read(self, t, args):
        def public(row):
            return {k: v for k, v in row.items() if k != 'request_id'}

        messages = self.store.messages(t, args.get('after', 0), args.get('limit', 50))
        return {**self._summary(t), 'objective': t['objective'],
                'members': [m['name'] for m in t['members']], 'pins': list(t['pins']),
                'messages': [public(m) for m in messages],
                'todos': self.store.todo(t, '', {}, '')['items']}

    def operate(self, actor, tool, args, request_id):
        with self.rt.transaction():
            if self.closed or not self.ready or self.restarting:
                raise ValueError('Table service unavailable')
            sid = actor['session_id']
            if tool == 'manage_table':
                return self._manage(actor, args, request_id)
            t, member = self._membership(sid)
            if tool == 'spawn_table':
                if t and t['status'] != 'active':
                    raise ValueError('parent Table paused')
                return self._spawn(actor, args, request_id, t)
            if member is None or member['generation'] != actor['generation']:
                raise PermissionError('not a member of an open Table')
            name = member['name']
            if tool == 'table_read':
                return {**self._read(t, args), 'you': name}
            if tool == 'table_todo':
                return self.store.todo(t, name, args, request_id)
            if tool == 'table_result':
                return self.store.result(t, args, request_id)
            if tool != 'table_post':
                raise ValueError('unknown Table tool')
            row = self.store.post(t, name, args, request_id)
            if 'pins' in row:
                self.store.save(t)
            elif row['mentions']:
                self._schedule()
            return row

    def _spawn(self, actor, args, request, parent):
        objective = _text(args.get('objective'), 32000)
        name = _text(args.get('name', objective[:64]), 128)
        mode = args.get('context_mode', 'fresh')
        if mode not in ('fresh', 'fork'):
            raise ValueError('invalid initial context mode')
        specs = args.get('members')
        if specs is None:
            count = args.get('count', 3)
            if type(count) is not int or not 1 <= count <= MAX_MEMBERS:
                raise ValueError('count must be 1..8')
            specs = [{'name': chr(65 + i)} for i in range(count)]
        elif 'count' in args or not isinstance(specs, list) or not 1 <= len(specs) <= MAX_MEMBERS:
            raise ValueError('specify 1..8 members or count, not both')
        sid = actor['session_id']
        tid = 'table_' + hashlib.sha256(f'{sid}:{request}'.encode()).hexdigest()[:24]
        if tid in self.tables:
            return self._summary(self.tables[tid])
        depth = parent['depth'] + 1 if parent else 1
        root = parent['root'] if parent else sid
        size = sum(len(t['members']) for t in self.tables.values() if t['status'] in OPEN and t['root'] == root)
        if depth > MAX_DEPTH or size + len(specs) > 32:
            raise ValueError('Table nesting or active member limit reached')
        caller = load_node(self.root, actor['node_id'])
        members = []
        for spec in specs:
            if not isinstance(spec, dict):
                raise ValueError('invalid member')
            label = _text(spec.get('name'), 40)
            node = spec.get('node') or DEFAULT_NODE
            if not re.fullmatch(r'[\w.-]+', label) or label in ('Table', '发布者') or any(m['name'] == label for m in members):
                raise ValueError('invalid or duplicate member name')
            if node != DEFAULT_NODE and (not caller or node not in caller.delegate_targets):
                raise PermissionError('member node is not a delegation target')
            config = load_node(self.root, node)
            if not config or config.type != 'ai' or node.startswith('system.'):
                raise ValueError('invalid member node')
            members.append({'name': label, 'node': node})
        for m in members:
            info = self.rt.ensure_member_session(sid, m['node'], f"{tid}:{m['name']}",
                fork_from=actor.get('runtime_session_id', sid) if mode == 'fork' else '')
            m.update(session_id=info['session_id'], generation=info['generation'])
        table = {'schema_version': 1, 'id': tid, 'name': name, 'objective': objective,
                 'owner': sid, 'owner_generation': actor['generation'], 'origin': actor['task_id'],
                 'depth': depth, 'root': root, 'members': members, 'pins': [], 'cursor': 0,
                 'status': 'active', 'phase': 'discussion', 'round': 1, 'position': 0,
                 'roots': [], 'turn': '', 'error': '', 'inputs': 0, 'started': False}
        self.store.save(table)
        self.tables[tid] = table
        self._schedule()
        return self._summary(table)

    def _manage(self, actor, args, request):
        owned = [t for t in self.tables.values() if t['owner'] == actor['session_id']
                 and t['owner_generation'] == actor['generation']]
        action = args.get('action')
        if action == 'list':
            return {'tables': [self._summary(t) for t in owned]}
        t = next((t for t in owned if t['id'] == args.get('table_id')), None)
        if t is None:
            raise PermissionError('not the Table publisher')
        if action == 'status':
            return {**self._read(t, {}), 'result': self.store.result(t, {}, '')}
        if t['status'] not in OPEN:
            raise ValueError('Table is closed')
        if action == 'cancel':
            self._cancel(t)
        elif action == 'message':
            self.store.post(t, '发布者', {'text': args.get('text'),
                'mentions': [m['name'] for m in t['members']]}, request)
        elif action in ('pause', 'resume'):
            paused = action == 'pause'
            t.update(status='paused' if paused else 'active', error='')
            self.store.save(t)
            self.rt.set_paused(t['roots'], paused)
        else:
            raise ValueError('invalid Table action')
        self._schedule()
        return self._summary(t)

    def _cancel(self, t):
        t['status'] = 'cancelled'
        self.store.save(t)
        for child in self._children(t):
            self._cancel(child)
        for m in t['members']:
            self.rt.state.cancel_session(m['session_id'])
        self.rt.forget(t['roots'])
        self._schedule()

    def _send(self, t, m, key, text):
        if t['inputs'] >= MAX_INPUTS:
            raise ValueError('member input limit reached; inspect the Table before cancelling')
        delivery = f"agent:{t['id']}:{key}:{m['session_id']}"
        result = self.rt.deliver_member(m['session_id'], text, delivery, generation=m['generation'])
        if result.get('strategy') == 'closed':
            raise ValueError('member no longer accepts messages')
        tid = result['task_id']
        if tid not in t['roots']:
            self.rt.watch([tid])
            t['roots'].append(tid)
        t['inputs'] += 1
        return tid

    def _deliver_posts(self, t):
        # The chat log doubles as a durable outbox. Replay after a crash with
        # the same delivery identities, never by guessing from the text.
        while rows := self.store.messages(t, t['cursor'], 100):
            for row in rows:
                for m in t['members']:
                    if m['name'] in row['mentions']:
                        self._send(t, m, f"post:{row['id']}",
                            f"[Table {t['id']} · {row['sender']} · #{row['id']}]\n{row['text']}")
                t['cursor'] = row['id']
            self.store.save(t)

    def _advance(self, t):
        if t['phase'] == 'work':
            if not t['started']:
                for m in t['members']:
                    self._send(t, m, f"work:{t['round']}", self._notice(t, m))
                t['started'] = True
                self.store.save(t)
            # Deferred @ messages join the work tasks instead of starting a
            # separate round before members have received their assignments.
            self._deliver_posts(t)
        snap = self.rt.snapshot(t['roots']) if t['roots'] else None
        if snap and snap['unresolved']:
            raise ValueError('unresolved execution: ' + str(snap['unresolved'][0].get('status')))
        if (snap and snap['busy']) or self._children(t):
            return
        members = t['members']
        if t['phase'] == 'work':
            t.update(phase='review', position=0)
            self.store.save(t)
        if t['turn']:
            row = next(r for r in snap['tasks'] if r['task_id'] == t['turn'])
            result = row.get('result') or {}
            if result.get('action') != 'finish':
                raise ValueError('member did not finish normally')
            text = (result.get('result') or {}).get('text', '')
            if text and text.strip():
                self.store.post(t, members[t['position']]['name'], {'text': text}, 'turn:' + t['turn'])
            t.update(turn='', position=t['position'] + 1)
            self.store.save(t)
        if t['position'] < len(members):
            m = members[t['position']]
            t['turn'] = self._send(t, m, f"{t['phase']}:{t['round']}", self._notice(t, m))
            self.store.save(t)
            return
        if t['phase'] == 'discussion':
            t.update(phase='work', position=0)
            self.store.save(t)
            self._schedule()
            return
        pending = [i for i in self.store.todo(t, '', {}, '')['items'] if i['status'] != 'completed']
        if pending and t['round'] < MAX_ROUNDS:
            t.update(phase='work', started=False, round=t['round'] + 1, position=0)
            self.store.save(t)
            self._schedule()
            return
        # Finish outstanding directed requests before submitting, without
        # restarting every member simply because one person was mentioned.
        before = t['inputs']
        self._deliver_posts(t)
        if t['inputs'] == before:
            self._submit(t, pending)

    @staticmethod
    def _notice(t, m):
        position = '' if t['phase'] == 'work' else f" · 第 {t['position'] + 1}/{len(t['members'])} 位"
        return (f"[Table {t['id']} · {m['name']} · {t['phase']} · 第 {t['round']} 轮{position}]\n"
                f"上级任务：{t['objective']}\n请读取 table_read，核对最新分工和发言。")

    def _submit(self, t, pending):
        doc = self.store.result(t, {}, '')['text']
        status = 'blocked' if pending or not doc.strip() else 'completed'
        text = f"[Table {t['id']} · {status}]\n{doc}"
        if pending:
            text += '\n未完成：' + '、'.join(i['title'] for i in pending)
        if not doc.strip():
            text += '\n未提交结果文档，请检查讨论记录。'
        parent, member = self._membership(t['owner'])
        if parent:
            if parent['status'] == 'paused':
                return
            self._send(parent, member, 'child:' + t['id'], text)
            self.store.save(parent)
        else:
            result = self.rt.queue_result(delivery_id='table:' + t['id'], work_id=t['id'],
                origin_task_id=t['origin'], session_id=t['owner'], target_generation=t['owner_generation'],
                text=text, message_type='dispatch_result')
            if not result.get('ok') or result.get('strategy') == 'closed':
                raise ValueError('publisher no longer accepts results')
        t['status'] = status
        self.store.save(t)
        self.rt.forget(t['roots'])
        self._schedule()
