"""Web views of publisher-owned tables. No worker claim or member read cursor."""
from __future__ import annotations

from fastapi import HTTPException, Query

from .service import OPEN
from .store import _check_retry, _signature, _text


def _visible(service, sid):
    """Resolve the tree from the publisher, never from a client-supplied member id."""
    if not service.ready or service.closed or service.restarting:
        raise HTTPException(503, 'Table service unavailable')
    try:
        info = service.rt.session_info(sid)
    except ValueError:
        raise HTTPException(404, 'session not found') from None
    if info['session_id'] != sid:
        raise HTTPException(404, 'session not found')

    # The live membership index deliberately excludes completed teams. For history,
    # follow persisted parent-member bindings (including their original generations).
    parents = {(sid, info['generation']): None}
    tables = (t for t in service.tables.values() if t['root'] == sid)
    visible = {}
    for t in sorted(tables, key=lambda row: row['depth']):
        owner = (t['owner'], t['owner_generation'])
        if owner not in parents:
            continue
        parent = parents[owner]
        if t['usage_root'] != (parent['usage_root'] if parent else t['id']):
            continue
        if t['status'] in OPEN and ((parent and parent['status'] not in OPEN) or not service._valid_sessions(t)):
            continue
        visible[t['id']] = (t, parent['id'] if parent else '')
        for m in t['members']:
            parents[m['session_id'], m['generation']] = t
    return visible


def _lookup(service, sid, tid):
    row = _visible(service, sid).get(tid)
    if not row:
        raise HTTPException(404, 'Table not found')
    return row


def _summary(service, t, parent_id, todos=None):
    state = service.rt.state
    if todos is None:
        todos = service.store.todo(t, '', {}, '')['items']
    # A finished turn is not a finished membership. Do not build execution
    # snapshots (including model outputs and evidence) just to show presence.
    busy = set()
    if t['status'] == 'active':
        for tid in t['roots']:
            task = state.tasks.get(tid)
            if task and task.status.value in ('pending', 'running', 'suspended'):
                busy.add(task.session_id)
    members = []
    for member in t['members']:
        status = t['status']
        if status == 'active':
            status = 'running' if member['session_id'] in busy else 'waiting'
        members.append({**{k: member[k] for k in ('name', 'node', 'session_id')}, 'status': status})
    first = state.sessions.get(members[0]['session_id'])
    created = t.get('created_at') or (first.created_at.isoformat() if first else '')
    return {**service._summary(t), 'parent_id': parent_id, 'root_id': t['usage_root'],
            'parent_member_id': t['owner'] if parent_id else '', 'created_at': created, 'members': members,
            'done': sum(item['status'] == 'completed' for item in todos), 'total': len(todos)}


def register_web_routes(router, service):
    @router.get('/tables')
    def tables(session_id: str):
        with service.rt.transaction():
            rows = [_summary(service, t, parent) for t, parent in _visible(service, session_id).values()]
            return {'tables': sorted(rows, key=lambda row: row['created_at'], reverse=True)}

    @router.get('/tables/{table_id}')
    def detail(table_id: str, session_id: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
        with service.rt.transaction():
            t, parent = _lookup(service, session_id, table_id)
            data = service._read(t, {'after': after, 'limit': limit})
            root = service.tables[t['usage_root']]
            return {**data, **_summary(service, t, parent, data['todos']),
                    'has_more': after + len(data['messages']) < service.store.last_message_id(t),
                    'result': service.store.result(t, {}, ''),
                    'notes': service.store.result(t, {'document': 'notes'}, ''),
                    **{k: dict(root.get(k, {})) for k in ('usage', 'member_usage', 'first_request_usage')}}

    @router.post('/tables/{table_id}')
    def control(table_id: str, session_id: str, body: dict):
        action = body.get('action')
        keys = {'action', 'request_id'}
        if action == 'message':
            keys.update(('text', 'mentions'))
            if 'mentions' in body and not isinstance(body['mentions'], list):
                raise HTTPException(422, 'mentions must be a list')
        if action not in ('message', 'pause', 'resume', 'cancel') or body.keys() - keys:
            raise HTTPException(422, 'invalid Table action or arguments')
        with service.rt.transaction():
            t, _ = _lookup(service, session_id, table_id)
            try:
                # Separate namespace from model tool calls. Persist control retries too:
                # a late retry of pause after resume must not pause the team again.
                request = 'web:' + _text(body.get('request_id'), 128)
                signature = _signature('web', body)
                seen = t.get('_web_requests', {})
                if _check_retry(seen, request, signature):
                    return service._summary(t)
                if t['status'] not in OPEN:
                    raise HTTPException(409, 'Table is closed')
                args = {**body, 'table_id': table_id}
                result = service._manage(t['owner'], t['owner_generation'], args, request)
                updated = {**seen, request: signature}
                service.store.save({**t, '_web_requests': updated})
                t['_web_requests'] = updated
                return result
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
