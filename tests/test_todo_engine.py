"""Offline Todo integration: plugin loader -> registry -> ASGI -> request copy.

Run: TMPDIR=$PWD/data/temp python3.11 -B -m pytest -q tests/test_todo_engine.py
Only the test policy decision and supervisor task/node records are simulated;
Todo routes, tool authorization, JSONL, request hooks and payloads are real.
"""
from __future__ import annotations

import io
import json
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine.context import EngineContext
from engine.conversation_store import ConversationStore, Message
from engine.hooks.loader import drop_plugin_module, load_single_plugin, plugin_module_key
from engine.hooks.registry import HookRegistry
from engine.inference import llm_call
from engine.inference.pseudo_tools import build_node_tool_specs
from engine.node import Node, ToolAccess
from engine.runner import _message_to_history_dict
from providers import AnthropicProvider, GeminiAIStudioProvider, OpenAIProvider, OpenAIResponsesProvider
from providers.base import ProviderResponse
from providers.tool_format import repair_tool_result_pairing_with_stats
from toolbox.registry import ToolRegistry
from test_plugins_migration import State
from test_provider_history_contract import RecordingProvider, loop_state

TOOLS = {"read_todos", "update_todos"}


@pytest_asyncio.fixture
async def case(tmp_path, monkeypatch):
    node = Node(id="test-node", type="ai", tool_access=ToolAccess(mode="all"))
    records = {
        "main": {"node_id": node.id},
        "branch": {"node_id": "__entry_branch__", "parent_session_id": "main"},
        "child": {"node_id": node.id, "parent_session_id": "branch", "is_child": True},
        "worker": {"node_id": node.id, "parent_session_id": "main", "is_child": True},
    }
    state = State(tmp_path, records, {})  # No workspace names, paths or directories.
    state.session_generations.update(main=3, child=7, worker=7)
    for task_id, sid, child, caller, generation in (
        ("main-task", "main", "", "", 3),
        ("branch-task", "branch", "", "", 3),
        ("child-task", "branch", "child", "main-task", 3),
        ("worker-task", "worker", "", "main-task", 7),
    ):
        inp = {"child_session_id": child, "context_mode": "fork"} if child else {}
        if task_id == "worker-task":
            inp["_dispatch_origin"] = {"parent_session_id": "main"}
        state.tasks[task_id] = SimpleNamespace(
            task_id=task_id, session_id=sid, session_generation=generation,
            input=inp, node_id=node.id, caller_task_id=caller,
            worker_id="test-worker", status="running", cancel_requested=False,
        )
    monkeypatch.setattr("engine.node.load_node", lambda *_: node)
    registry = ToolRegistry(workspace_root=tmp_path, tools_dir=tmp_path / "tools")
    hooks = HookRegistry()
    context = EngineContext(hooks=hooks)
    context.contributions.mount("tools", registry)
    load_single_plugin(hooks, ROOT / "plugins", "ide", context=context, process="engine")
    todo = sys.modules[plugin_module_key("ide") + ".todo"]
    monkeypatch.setattr(llm_call, "hook_registry", hooks)
    router = APIRouter(prefix="/v1/plugins/ide")
    todo.add_routes(router)
    app = FastAPI()
    app.state.state = state
    app.include_router(router)
    requests = []

    async def record(request):
        requests.append((request.method, request.url.path))

    store = ConversationStore(tmp_path / "conversations")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://offline.test",
                                     event_hooks={"request": [record]}) as http:
            def rctx(task_id="main-task"):
                task = state.tasks[task_id]
                return SimpleNamespace(
                    workspace_root=tmp_path, workspace=None, workspace_name="",
                    session_id=task.session_id, child_session_id=task.input.get("child_session_id", ""),
                    task_id=task_id, worker_id=task.worker_id, session_generation=task.session_generation,
                    task_context={}, is_system_task=False, conversation_store=store,
                    http=http, supervisor_url="http://offline.test",
                    # Exercise authorize/request_guard, not execute(_authorized=True).
                    request_op=AsyncMock(return_value={"safety_level": "auto"}),
                    check_cancelled=AsyncMock(return_value=False),
                    wait_for_approval=AsyncMock(side_effect=AssertionError("unexpected approval wait")),
                )

            yield SimpleNamespace(root=tmp_path, node=node, state=state, registry=registry,
                                  hooks=hooks, context=context, todo=todo, store=store,
                                  http=http, requests=requests, rctx=rctx)
    finally:
        hooks.unload_plugin("ide")
        drop_plugin_module("ide")


async def prepare(case, messages, rctx=None, provider=None):
    result, action = await llm_call.prepare_request_history(
        messages, node=case.node, provider=provider, rctx=rctx or case.rctx(),
    )
    assert action is None
    return result


async def execute(case, rctx, name, arguments):
    result = await case.registry.execute(name=name, arguments=arguments, ctx=rctx)
    rctx.request_op.assert_awaited_with("tool_call", {"tool_name": name, "arguments": arguments})
    rctx.wait_for_approval.assert_not_awaited()
    assert not hasattr(rctx, "_registry_approval")  # grant is per invocation
    return result


def persist(case, sid, rows):
    for row in rows:
        case.store.append(sid, row)
    return [_message_to_history_dict(row) for row in case.store.load(sid)]


@pytest.mark.asyncio
@pytest.mark.parametrize("task_id,sid", [
    ("main-task", "main"), ("branch-task", "main"),
    ("child-task", "child"), ("worker-task", "worker"),
])
async def test_registered_tools_manage_session_todos_without_dynamic_tail_injection(case, task_id, sid):
    ctx = case.rctx(task_id)
    history = [{"role": "user", "content": "work on my task"}]
    # Preparing LLM requests never fetches todos or appends a dynamic tail row.
    assert await prepare(case, history, ctx) == history
    assert case.requests == []

    empty = await execute(case, ctx, "read_todos", {})
    assert empty["ok"]
    data = empty["data"]["todos"]
    assert json.loads(empty["data"]["result"]) == data
    assert (data["schema_version"], data["session_id"], data["revision"], data["items"]) == (2, sid, 0, [])
    assert "workspace" not in data

    # Stateless update_todos creates and returns the full list without expected_session_id / expected_revision.
    updated = await execute(case, ctx, "update_todos", {
        "items": [{"title": "local work"}, {"title": "second step", "status": "in_progress"}],
    })
    assert updated["ok"]
    assert json.loads(updated["data"]["result"]) == updated["data"]["todos"]
    assert updated["data"]["todos"]["revision"] == 1
    assert [(i["id"], i["status"]) for i in updated["data"]["todos"]["items"]] == [("1", "pending"), ("2", "in_progress")]
    panel = await case.http.get("/v1/plugins/ide/todos", params={"session_id": sid})
    assert panel.status_code == 200
    assert panel.json() == updated["data"]["todos"]

    before_reqs = len(case.requests)
    assert await prepare(case, history, ctx) == history
    assert len(case.requests) == before_reqs

    # Incremental append updates status by short ID and appends a new item without CAS parameters.
    appended = await execute(case, ctx, "update_todos", {
        "mode": "append",
        "items": [{"id": "1", "status": "completed"}, {"id": "2", "status": "completed"}, {"title": "third step"}],
    })
    assert appended["ok"]
    assert [(i["id"], i["status"]) for i in appended["data"]["todos"]["items"]] == [
        ("1", "completed"), ("2", "completed"), ("3", "pending"),
    ]
    all_done = await execute(case, ctx, "update_todos", {
        "mode": "append", "items": [{"id": "3", "status": "completed"}],
    })
    assert all_done["ok"] and all_done["data"]["todos"]["revision"] == 3
    replaced = await execute(case, ctx, "update_todos", {
        "items": [{"title": "brand new plan"}],
    })
    assert replaced["ok"]
    assert [(i["id"], i["title"]) for i in replaced["data"]["todos"]["items"]] == [("1", "brand new plan")]
    cleared = await execute(case, ctx, "update_todos", {"items": []})
    assert cleared["ok"] and cleared["data"]["todos"]["items"] == []
    for other in {"main", "child", "worker"} - {sid}:
        response = await case.http.get("/v1/plugins/ide/todos", params={"session_id": other})
        assert response.json()["items"] == []
    assert history == [{"role": "user", "content": "work on my task"}]
    assert not list((case.root / "conversations").glob("*.jsonl"))


@pytest.mark.asyncio
async def test_fork_preserves_cache_warm_prefix_and_isolates_child_todos(case):
    main_ctx = case.rctx("main-task")
    main_plan = await execute(case, main_ctx, "update_todos", {"items": [{"title": "parent step"}]})
    assert main_plan["ok"]
    parent_history = [
        {"role": "user", "content": "parent instruction"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "update_todos", "arguments": {"items": [{"title": "parent step"}]}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "update_todos", "content": main_plan["data"]["result"]},
    ]
    parent_prepared = await prepare(case, parent_history, main_ctx)
    inherited = deepcopy(parent_prepared)
    ctx = case.rctx("child-task")
    request = await prepare(case, inherited, ctx)
    # Cache-warm fork: child's prepared history matches parent's exact prefix with no tail mutation.
    assert request == parent_prepared
    assert inherited == parent_prepared

    child_read = await execute(case, ctx, "read_todos", {})
    assert child_read["ok"] and child_read["data"]["todos"]["session_id"] == "child"
    assert child_read["data"]["todos"]["items"] == []

    # Even if an explicit parent session_id is supplied, it is rejected; stateless writes go to child.
    rejected = await execute(case, ctx, "update_todos", {
        "expected_session_id": "main", "items": [{"title": "must not copy parent plan"}],
    })
    assert not rejected["ok"] and "409" in rejected["error"]
    accepted = await execute(case, ctx, "update_todos", {
        "items": [{"title": "child-only work"}],
    })
    assert accepted["ok"] and accepted["data"]["todos"]["session_id"] == "child"
    assert [i["title"] for i in case.todo.read_list(case.root, "main")["items"]] == ["parent step"]
    assert [i["title"] for i in case.todo.read_list(case.root, "child")["items"]] == ["child-only work"]


@pytest.mark.asyncio
async def test_legacy_todo_rows_are_stripped_and_compaction_reads_on_demand(case):
    history = persist(case, "main", [
        Message(id="user", role="user", content="continue", message_type="user_input"),
        Message(id="legacy", role="user", content="OLD_TODO_SENTINEL",
                message_type="dynamic_context", meta={"_ide_todos": True, "_dynamic": True}),
        Message(id="reply", role="assistant", content="working"),
    ])
    original = deepcopy(history)
    path = case.root / "conversations/main.jsonl"
    disk = path.read_bytes()
    first = await prepare(case, history)
    assert [m["role"] for m in first] == ["user", "assistant"]
    assert "OLD_TODO_SENTINEL" not in str(first)
    assert case.requests == []

    update = await execute(case, case.rctx(), "update_todos", {
        "items": [{"title": "new plan", "status": "in_progress"}],
    })
    assert update["ok"]
    second = await prepare(case, history)
    assert second == first  # Updating todos never mutates or appends to prepared history.
    assert history == original and path.read_bytes() == disk

    # Simulate compaction replacing history, then reading full todos back on demand via read_todos.
    case.store.replace_all("main", [Message(id="compact", role="user", content="compressed work", message_type="summary")])
    compacted_disk = path.read_bytes()
    compacted = [_message_to_history_dict(row) for row in case.store.load("main")]
    request = await prepare(case, compacted)
    assert request == compacted and len(request) == 1
    reread = await execute(case, case.rctx(), "read_todos", {})
    assert reread["ok"]
    assert [(i["id"], i["title"], i["status"]) for i in reread["data"]["todos"]["items"]] == [
        ("1", "new plan", "in_progress"),
    ]
    assert path.read_bytes() == compacted_disk


@pytest.mark.asyncio
@pytest.mark.parametrize("access,system", [
    (ToolAccess(mode="none"), False),
    (ToolAccess(mode="all", deny=["read_todos"]), False),
    (ToolAccess(mode="allowlist", allow=["update_todos"]), False),
    (ToolAccess(mode="allowlist", allow=sorted(TOOLS), deny=["read_todos"]), False),
    (ToolAccess(mode="all"), True),
])
async def test_tool_access_and_system_task_restrictions_remain_enforced(case, access, system):
    case.node.tool_access = access
    ctx = case.rctx()
    ctx.is_system_task = system
    if system:
        case.state.tasks[ctx.task_id].input["_system_task"] = True
    else:
        allowed, specs = build_node_tool_specs(registry=case.registry, node=case.node)
        assert "read_todos" not in allowed
        assert "read_todos" not in {s["function"]["name"] for s in specs}
    history = [{"role": "user", "content": "instruction"},
               {"role": "user", "content": "old", "_ide_todos": True, "_dynamic": True},
               {"role": "user", "content": "restored old", "_meta": {"_ide_todos": True}}]
    before = deepcopy(history)
    assert await prepare(case, history, ctx) == [history[0]]
    assert not case.requests
    assert history == before
    # Exposure filtering is not the security boundary: direct tool calls still deny.
    denied = await execute(case, ctx, "read_todos", {})
    assert not denied["ok"] and "403" in denied["error"]


@pytest.mark.asyncio
async def test_multi_step_responses_prefix_and_implicit_breakpoint_stay_intact(case):
    step1_history = [
        {"role": "user", "content": "inspect repo"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "name": "read_file", "arguments": {"path": "a.py"}}],
         "_meta": {"tool_mode": "native"}},
        {"role": "tool", "tool_call_id": "call-1", "name": "read_file", "content": "print(1)"},
    ]
    step2_history = step1_history + [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-2", "name": "read_file", "arguments": {"path": "b.py"}}],
         "_meta": {"tool_mode": "native"}},
        {"role": "tool", "tool_call_id": "call-2", "name": "read_file", "content": "print(2)"},
    ]
    p1 = await prepare(case, step1_history)
    await execute(case, case.rctx(), "update_todos", {"items": [{"title": "step 1", "status": "completed"}]})
    p2 = await prepare(case, step2_history)
    assert case.requests == [("PATCH", "/v1/plugins/ide/todos/task/main-task")]

    responses_provider = OpenAIResponsesProvider(
        http=object(), api_key="offline", base_url="https://offline.test", model="gpt-6.3-astra",
    )
    payload1 = responses_provider.build_payload(p1, tool_mode="native")
    payload2 = responses_provider.build_payload(p2, tool_mode="native")
    # Every item in step 1's input stays an exact prefix of step 2's input, and the
    # final item is the real function_call_output (preserving implicit cache breakpoint).
    assert payload1["input"][-1]["type"] == "function_call_output"
    assert payload2["input"][-1]["type"] == "function_call_output"
    assert payload2["input"][:len(payload1["input"])] == payload1["input"]


@pytest.mark.asyncio
async def test_primary_and_fallback_share_identical_request_without_mutating_loop_messages(case):
    history = persist(case, "main", [Message(id="user", role="user", content="continue")])
    before = deepcopy(history)
    disk = (case.root / "conversations/main.jsonl").read_bytes()
    primary = RecordingProvider([ProviderResponse(ok=False, status_code=503, error="offline failure")])
    fallback = RecordingProvider()
    ls = loop_state(case.root, primary, messages=history)
    ctx = case.rctx()
    ctx.begin_llm_request = lambda: "test-request"
    ctx.emit_event = AsyncMock()
    ctx.check_preempted = AsyncMock(return_value={})
    ls.rctx, ls.node = ctx, case.node
    response = await llm_call._call_llm_with_retry(ls, 0)
    assert not response.ok
    updated = await execute(case, ctx, "update_todos", {
        "items": [{"title": "updated before fallback"}],
    })
    assert updated["ok"]
    response = await llm_call.call_provider_once(ls, 0, fallback)
    assert response.ok
    assert primary.calls[0][0] == fallback.calls[0][0] == history
    assert ls.provider is primary and history == before
    assert (case.root / "conversations/main.jsonl").read_bytes() == disk


@pytest.mark.asyncio
async def test_native_parallel_results_and_image_stay_at_real_tail_in_real_payloads(case):
    image = case.root / "data/attachments/pixel.png"
    image.parent.mkdir(parents=True)
    with io.BytesIO() as encoded:
        Image.new("RGB", (2, 2), "white").save(encoded, format="PNG")
        image.write_bytes(encoded.getvalue())
    image_url = "file://data/attachments/pixel.png"
    calls = [{"id": f"call-{i}", "name": "lookup", "arguments": {"i": i}} for i in range(2)]
    history = persist(case, "main", [
        Message(id="user", role="user", content="inspect"),
        Message(id="call", role="assistant", content="", tool_calls=calls, meta={"tool_mode": "native"}),
        *[Message(id=f"result-{i}", role="tool", tool_call_id=f"call-{i}", name="lookup", content=f"found {i}") for i in range(2)],
        Message(id="image", role="user", message_type="tool_result_attachment", content=[
            {"type": "text", "text": "tool image"},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]),
    ])
    original = deepcopy(history)
    path = case.root / "conversations/main.jsonl"
    disk = path.read_bytes()
    prepared = await prepare(case, history)
    assert [m["role"] for m in prepared] == ["user", "assistant", "tool", "tool", "user"]
    assert [m["tool_call_id"] for m in prepared if m["role"] == "tool"] == ["call-0", "call-1"]
    assert prepared[-1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    _, stats = repair_tool_result_pairing_with_stats(prepared, native_results=True)
    assert not any(stats.values())
    for cls in (OpenAIProvider, AnthropicProvider, GeminiAIStudioProvider):
        provider = cls(http=object(), api_key="offline", base_url="https://offline.test", model="test")
        payload = provider.build_payload(prepared, tool_mode="native")
        assert "_ide_todos" not in str(payload)
        if cls is OpenAIProvider:
            rows = payload["messages"]
            assert [m["tool_call_id"] for m in rows if m["role"] == "tool"] == ["call-0", "call-1"]
            assert rows[-1]["content"][1]["type"] == "image_url"
        else:
            rows = payload["messages"] if cls is AnthropicProvider else payload["contents"]
            parts = [p for row in rows for p in row["content" if cls is AnthropicProvider else "parts"]]
            result_positions = [i for i, p in enumerate(parts) if p.get("type") == "tool_result" or "functionResponse" in p]
            image_positions = [i for i, p in enumerate(parts) if p.get("type") == "image" or "inlineData" in p]
            assert len(result_positions) == 2 and len(image_positions) == 1
            assert max(result_positions) < image_positions[0]
    assert history == original and path.read_bytes() == disk


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [ToolAccess(mode="all"), ToolAccess(mode="allowlist", allow=sorted(TOOLS))])
async def test_model_tool_specs_and_loader_unload_reload_are_reversible(case, access):
    case.node.tool_access = access
    allowed, specs = build_node_tool_specs(registry=case.registry, node=case.node)
    by_name = {spec["function"]["name"]: spec["function"] for spec in specs}
    assert TOOLS <= allowed and TOOLS <= by_name.keys()
    schema = by_name["update_todos"]["parameters"]
    assert set(schema["required"]) == {"items"}
    assert set(schema["properties"]) == {"mode", "items"}
    assert "required" not in schema["properties"]["items"]["items"]
    assert "workspace_path" not in schema["properties"]
    for cls in (OpenAIProvider, AnthropicProvider, GeminiAIStudioProvider):
        provider = cls(http=object(), api_key="offline", base_url="https://offline.test", model="test")
        payload = provider.build_payload([{"role": "user", "content": "hi"}], tools=specs, tool_mode="native")
        assert "update_todos" in str(payload)
    # Plain 'mode' parameter on a plugin tool is NOT hijacked as an action selector.
    assert "mode" not in schema["required"]
    assert schema["properties"]["mode"]["enum"] == ["replace", "append"]
    assert "before_step" not in case.hooks.list_hooks()
    assert len(case.hooks.list_hooks()["before_llm_call"]) == 4
    history = [{"role": "user", "content": "instruction"}]
    assert await prepare(case, history) == history
    assert not case.requests
    case.registry.reload()
    assert all(case.registry.get_spec(name) for name in TOOLS)
    case.hooks.unload_plugin("ide")
    assert not case.hooks.list_hooks() and not case.hooks.list_plugins()
    case.registry.reload()
    assert all(case.registry.get_spec(name) is None for name in TOOLS)
    assert await prepare(case, history) == history
    assert not case.requests
    # Reload the actual package, not just register_engine directly.
    old_module = sys.modules[plugin_module_key("ide")]
    load_single_plugin(case.hooks, ROOT / "plugins", "ide", context=case.context, process="engine")
    assert sys.modules[plugin_module_key("ide")] is not old_module
    assert set(case.hooks.list_hooks()["before_llm_call"]) == {"_expand_file_mentions", "refresh_goal_context", "review_cache_blocks", "refresh_context"}
    assert all(case.registry.get_spec(name) for name in TOOLS)
    assert await prepare(case, history) == history
