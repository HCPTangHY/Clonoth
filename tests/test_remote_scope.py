"""Regression tests for session routing and scoped worker discovery during inference."""
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from engine.inference.ai_step import _refresh_remote_tools
from engine.inference.loop_state import _build_loop_state, snapshot_messages
from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import load_node
from providers.tool_format import create_tool_formatter
from supervisor.eventlog import EventLog
from supervisor.session_store import SessionStore
from supervisor.state import SupervisorState
from toolbox import remote_runtime
from toolbox.registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[1]
WORKER = "remote_image_resize"
PHONE = "remote_device_read"
DESKTOP = "remote_computer_wait"
BLOCKED = "remote_image_secret"


def test_policy_follows_live_task_and_persists_on_parent(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config/nodes", tmp_path / "config/nodes")
    state = SupervisorState(workspace_root=tmp_path, eventlog=EventLog(tmp_path / "data/events.jsonl", run_id="rw"),
                            policy=SimpleNamespace())
    state._default_entry_node = lambda: "bootstrap.coder"
    sid = state.get_or_create_session(channel="web", conversation_key="web:rw")
    other = state.get_or_create_session(channel="web", conversation_key="web:other")
    with pytest.raises(ValueError):
        state.get_session_remote_worker_override("missing")
    inherit = {"mode": "inherit", "workers": []}
    assert state.get_session_remote_worker_override(sid) == inherit
    tid = state.execution_runtime.submit_input(sid, "work", "first")["task_id"]
    assert state.assign_next_task(worker_id="engine")["task_id"] == tid
    task = state.tasks[tid]
    assert task.session_id != sid and task.input["parent_session_id"] == sid
    custom = {"mode": "custom", "workers": ["image-01"]}
    saved = state.set_session_remote_worker_override(task.session_id, custom)
    saved["workers"].clear()
    assert state.get_session_remote_worker_override(sid) == custom
    assert state.get_session_remote_worker_override(other) == inherit
    store = SessionStore(tmp_path / "data/sessions.json")
    store.load()
    assert store.remote_worker_override(sid) == custom

    context = dict(session_id=sid, task_id=tid, execution_id=task.execution_id,
                   worker_id=task.worker_id, session_generation=task.session_generation)
    policy = state.remote_workers.session_policy
    task.node_id = "non_managed_node"
    assert policy(context) == (sid, task.session_generation, custom)
    assert state.execution_runtime.remote_task_session(context, frozenset({"bootstrap.coder"})) is None
    for mismatch in ({"worker_id": "other"}, {"execution_id": "stale"}, {"session_id": other},
                     {"session_generation": True}, {"session_generation": 0}, {"task_id": "unknown"}):
        assert policy({**context, **mismatch}) is None
    task.input["_system_task"] = True
    assert policy(context) is None
    task.input["_system_task"] = False
    disabled = {"mode": "disabled", "workers": []}
    state.set_session_remote_worker_override(sid, disabled)
    with monkeypatch.context() as patch:
        def fail(**kwargs):
            raise OSError("disk full")
        patch.setattr(state._session_store, "_flush", fail)
        with pytest.raises(OSError):
            state.set_session_remote_worker_override(sid, inherit)
    assert policy(context)[2] == disabled
    state.set_session_remote_worker_override(sid, inherit)
    assert policy(context)[2] == inherit
    state.cancel_session(sid)
    assert policy(context) is None


@pytest.mark.parametrize("mode", ["native", "fake-native", "json"])
def test_mixed_grants_do_not_rebind_old_plans(tmp_path, monkeypatch, mode):
    node = load_node(ROOT, "bootstrap.coder")
    node.tool_access.deny = [BLOCKED]
    registry = ToolRegistry(workspace_root=tmp_path, tools_dir=tmp_path / "tools")
    tools = [{"name": name, "description": name, "input_schema": {"type": "object"}, "remote": {"scoped": True}}
             for name in (WORKER, PHONE, DESKTOP, BLOCKED)]
    discover = AsyncMock(return_value=tools)
    monkeypatch.setattr(remote_runtime, "list_remote_tools", discover)
    grants = AsyncMock()
    monkeypatch.setattr(remote_runtime, "remote_scope", grants)

    async def run():
        await registry.load_remote_tools("http://test")
        allowed, base = build_node_tool_specs(registry=registry, node=node)
        assert not allowed.intersection({WORKER, PHONE, DESKTOP, BLOCKED})
        formatter = create_tool_formatter(mode)
        content, api_tools = formatter.inject_tool_definitions(base, "base")
        loop = _build_loop_state(
            rctx=SimpleNamespace(supervisor_url="http://test", http=None), node=node, provider=None,
            registry=registry, run_id="test", context_ref="", runtime_cfg={}, streaming=False,
            messages=[{"role": "system", "content": content}], system_prompt=[], is_block_mode=False,
            openai_tools=list(api_tools or []), history=[], collected_attachments=[], tool_produced_attachments=[],
            formatter=formatter, allowed_real_tools=allowed,
        )

        async def step(scope, expected):
            grants.return_value = scope
            await _refresh_remote_tools(loop, base, "base")
            assert loop.remote_scope == expected
            assert loop.allowed_real_tools.intersection({WORKER, PHONE, DESKTOP, BLOCKED}) == set(expected)
            body = json.dumps(loop.openai_tools) if mode != "json" else loop.messages[0]["content"]
            assert {name for name in (WORKER, PHONE, DESKTOP, BLOCKED) if name in body} == set(expected)
            assert snapshot_messages(loop)[0]["content"] == content
            return body

        # An offline/reconnected worker can reuse a name before the next engine reload.
        tools[0] = {**tools[0], "input_schema": {"type": "object", "properties": {"fresh_schema": {"type": "string"}}}}
        worker = {WORKER: "rw:first"}
        discover.return_value = []
        await step(worker, {})  # a stale local spec cannot authorize a new grant
        discover.return_value = tools
        body = await step({**worker, BLOCKED: "rw:first"}, worker)
        assert "fresh_schema" in body
        previous = registry._tool_funcs[WORKER]
        await registry.load_remote_tools("http://test")
        assert registry._tool_funcs[WORKER] is previous
        phone = {PHONE: "phone-grant"}
        desktop = {DESKTOP: "desktop-grant"}
        await step({**worker, **phone}, {**worker, **phone})
        await step({**phone, WORKER: "rw:replacement"}, phone)
        await step({}, {})
        await step({**desktop, PHONE: "another-phone", **worker}, desktop)
        await step({DESKTOP: "another-desktop"}, {})

    asyncio.run(run())
