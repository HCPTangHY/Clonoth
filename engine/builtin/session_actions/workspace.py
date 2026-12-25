"""从已有 Web 主会话取得工作区绑定。"""
from uuid import uuid4

from fastapi import HTTPException, Request


def web_root(st, sid):
    info = st.sessions.get(sid)
    entry = st._session_store._registry.get(sid, {})
    if (not info or not entry or info.channel != 'web' or entry.get('is_child') or entry.get('parent_session_id')
            or entry.get('reset') or st._is_entry_branch_session_locked(sid)):
        raise HTTPException(404, '仅支持独立的 Web 对话。')
    return info


def new_in_workspace(session_id: str, body: dict, request: Request, entry_node_id: str = ''):
    from ..session_transfer.archive import publish_session

    st = request.app.state.state
    name = body.get('workspace_name')
    key, sid = 'web:conv-' + str(uuid4()), str(uuid4())

    def configure(info):
        source = web_root(st, session_id)
        if not isinstance(name, str) or not name or source.workspace.get('name') != name:
            raise HTTPException(409, '工作区已变化，请刷新列表。')
        info.workspace = dict(source.workspace)
        info.title_source = 'new'
        if entry_node_id:
            try:
                info.entry_node_id = st.validate_entry_node(entry_node_id)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    # Publish the workspace binding and session together; no unbound fallback on errors.
    fields = publish_session(st, [{'id': sid}], {sid: sid}, key, configure=configure)
    return dict(channel='web', session_id=sid, conversation_key=key, workspace_name=name, **fields)
