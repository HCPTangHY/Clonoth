"""Regression guards for automatic, manual and API compact triggers.

Covers:
- automatic compact respects the session breaker; budget skips are not generation failures
- oversized/batched planner reasons emit the new events, never legacy truncation
- explicit compact_context and API requests bypass automatic cooldown
- API compact guards against concurrent dispatch before and after planning
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.builtin import compact as builtin_compact  # noqa: E402
from engine.compact import (  # noqa: E402
    _MAX_CONSECUTIVE_FAILURES,
    _compact_failures,
    _compact_retry_at,
    is_compact_circuit_open,
    record_compact_failure,
    record_compact_success,
)
from engine.compact_flow import CompactPlan  # noqa: E402
from engine.inference import pseudo_handlers  # noqa: E402
from engine.protocol import ACTION_DISPATCH  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_circuit_breaker():
    _compact_failures.clear()
    _compact_retry_at.clear()
    yield
    _compact_failures.clear()
    _compact_retry_at.clear()


@pytest.fixture
def workspace():
    base = ROOT / "data/temp"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="compact-guards-", dir=base) as directory:
        yield Path(directory)


def _event_pairs(rctx):
    return [(call.args[0], call.args[1]) for call in rctx.emit_event.await_args_list]


def _auto_state(sid: str, **overrides):
    defaults = dict(
        compacted=False,
        compact_threshold=1,
        compact_keep_recent=1,
        last_prompt_tokens=10,
        messages=[{"role": "user", "content": "history " * 50}],
        node=SimpleNamespace(id="main"),
        rctx=SimpleNamespace(
            child_session_id="",
            parent_session_id="",
            session_id=sid,
            conversation_store=None,
            emit_event=AsyncMock(),
        ),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _manual_state(sid: str, **overrides):
    defaults = dict(
        compact_keep_recent=2,
        messages=[{"role": "user", "content": "history " * 50}],
        node=SimpleNamespace(id="main"),
        rctx=SimpleNamespace(
            child_session_id="",
            parent_session_id="",
            session_id=sid,
            emit_event=AsyncMock(),
        ),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _pseudo_call(keep_recent: int | None = None):
    args = {} if keep_recent is None else {"keep_recent": keep_recent}
    return SimpleNamespace(name="compact_context", arguments=args, id="call-compact")


# ── automatic trigger ────────────────────────────────────────────────────────


def test_auto_breaker_open_does_not_plan_or_dispatch():
    sid = "guard-auto-open"
    for _ in range(_MAX_CONSECUTIVE_FAILURES):
        record_compact_failure(sid)
    ls = _auto_state(sid)
    planner = AsyncMock(return_value=CompactPlan(status="dispatch"))
    with patch.object(builtin_compact, "prepare_compaction", planner):
        result = asyncio.run(builtin_compact._check_and_compact(SimpleNamespace(step=0, extra={}), ls))
    assert result is None
    planner.assert_not_awaited()
    assert ls.compacted is False
    assert _event_pairs(ls.rctx) == []


def test_auto_cooldown_expires_and_retry_failure_restarts_it():
    sid = 'guard-auto-retry'
    ls = _auto_state(sid)
    ctx = SimpleNamespace(step=0, extra={})
    planner = AsyncMock(return_value=CompactPlan(status='failed', reason='retry failed'))
    with patch('engine.compact.monotonic', return_value=100.0) as clock, \
            patch.object(builtin_compact, 'prepare_compaction', planner):
        for _ in range(3):
            record_compact_failure(sid)
        assert not is_compact_circuit_open('other')
        clock.return_value = 399.999
        asyncio.run(builtin_compact._check_and_compact(ctx, ls))
        planner.assert_not_awaited()
        clock.return_value = 400.0
        assert not is_compact_circuit_open(sid)
        asyncio.run(builtin_compact._check_and_compact(ctx, ls))
        planner.assert_awaited_once()
        assert is_compact_circuit_open(sid)
        clock.return_value = 699.999
        assert is_compact_circuit_open(sid)
        clock.return_value = 700.0
        assert not is_compact_circuit_open(sid)
        record_compact_failure(sid)
        record_compact_success(sid)
        assert sid not in _compact_retry_at and sid not in _compact_failures
        record_compact_failure(sid)
        assert not is_compact_circuit_open(sid)


def test_auto_too_large_skip_only_emits_skip_event():
    sid = "guard-auto-large"
    ls = _auto_state(sid)
    plan = CompactPlan(status="skip", reason="too_large:segment-1")
    with patch.object(builtin_compact, "prepare_compaction", AsyncMock(return_value=plan)):
        result = asyncio.run(builtin_compact._check_and_compact(SimpleNamespace(step=0, extra={}), ls))
    assert result is None
    assert ls.compacted is True
    assert sid not in _compact_failures
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_skipped"]
    assert events[0][1]["reason"] == "too_large:segment-1"


def test_auto_failed_plan_records_failure_once():
    sid = "guard-auto-failed"
    ls = _auto_state(sid)
    plan = CompactPlan(status="failed", reason="empty summary")
    with patch.object(builtin_compact, "prepare_compaction", AsyncMock(return_value=plan)):
        result = asyncio.run(builtin_compact._check_and_compact(SimpleNamespace(step=0, extra={}), ls))
    assert result is None
    assert ls.compacted is True
    assert _compact_failures.get(sid) == 1
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_failed"]
    assert events[0][1]["error"] == "empty summary"


def test_auto_benign_skip_does_not_count_failure():
    sid = "guard-auto-benign"
    ls = _auto_state(sid)
    plan = CompactPlan(status="skip", reason="only 1 segments, nothing to compress")
    with patch.object(builtin_compact, "prepare_compaction", AsyncMock(return_value=plan)):
        result = asyncio.run(builtin_compact._check_and_compact(SimpleNamespace(step=0, extra={}), ls))
    assert result is None
    assert ls.compacted is True
    assert _compact_failures.get(sid, 0) == 0
    assert _event_pairs(ls.rctx) == []


def test_auto_batched_dispatch_emits_batched_event_without_truncation_event():
    sid = "guard-auto-batched"
    ls = _auto_state(sid)
    dispatch_input = {"instruction": "batched summary", "_compact_dispatch": True}
    plan = CompactPlan(status="dispatch", reason="batched:2/3", dispatch_input=dispatch_input)
    with patch.object(builtin_compact, "prepare_compaction", AsyncMock(return_value=plan)), \
            patch.object(builtin_compact, "_persist_ctx", return_value="ctx-batched"):
        result = asyncio.run(builtin_compact._check_and_compact(SimpleNamespace(step=0, extra={}), ls))
    assert result is not None
    assert result.action == ACTION_DISPATCH
    assert result.target_node == "system.compactor"
    assert result.context_ref == "ctx-batched"
    assert result.dispatch_input == dispatch_input
    assert ls.compacted is True
    assert _compact_failures.get(sid, 0) == 0
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_batched", "compact_start"]
    assert events[0][1]["reason"] == "batched:2/3"
    assert all(name != "ptl_truncated" for name, _ in events)


# ── manual pseudo-tool trigger ───────────────────────────────────────────────


def test_manual_bypasses_cooldown_without_clearing_it_on_dispatch():
    sid = "guard-manual-open"
    for _ in range(_MAX_CONSECUTIVE_FAILURES):
        record_compact_failure(sid)
    ls = _manual_state(sid)
    planner = AsyncMock(return_value=CompactPlan(status="dispatch"))
    with patch.object(pseudo_handlers, 'prepare_compaction', planner), \
            patch.object(pseudo_handlers, '_persist_ctx', return_value='ctx'), \
            patch.object(pseudo_handlers, '_emit_pseudo_tool_result') as emit_result:
        result = asyncio.run(pseudo_handlers._handle_pseudo_compact(ls, _pseudo_call(), 1))
    assert result.action == ACTION_DISPATCH
    planner.assert_awaited_once()
    assert emit_result.call_args.args[2] == 'compacting...'
    assert is_compact_circuit_open(sid)
    assert _compact_failures.get(sid) == _MAX_CONSECUTIVE_FAILURES


def test_manual_too_large_skip_only_emits_skip_event():
    sid = "guard-manual-large"
    ls = _manual_state(sid)
    plan = CompactPlan(status="skip", reason="too_large:old-summary")
    with patch.object(pseudo_handlers, "prepare_compaction", AsyncMock(return_value=plan)), \
            patch.object(pseudo_handlers, "_emit_pseudo_tool_result") as emit_result:
        result = asyncio.run(pseudo_handlers._handle_pseudo_compact(ls, _pseudo_call(), 2))
    assert result is None
    assert sid not in _compact_failures
    assert emit_result.call_args.args[2] == "skipped: too_large:old-summary"
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_start", "compact_skipped"]
    assert events[1][1]["reason"] == "too_large:old-summary"


def test_manual_failed_plan_counts_failure_and_returns_failed_result():
    sid = "guard-manual-failed"
    ls = _manual_state(sid)
    plan = CompactPlan(status="failed", reason="summary rejected")
    with patch.object(pseudo_handlers, "prepare_compaction", AsyncMock(return_value=plan)), \
            patch.object(pseudo_handlers, "_emit_pseudo_tool_result") as emit_result:
        result = asyncio.run(pseudo_handlers._handle_pseudo_compact(ls, _pseudo_call(), 2))
    assert result is None
    assert _compact_failures.get(sid) == 1
    assert emit_result.call_args.args[2] == "failed: summary rejected"
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_start", "compact_failed"]
    assert events[1][1]["error"] == "summary rejected"


def test_manual_exception_counts_failure_and_reports_error():
    sid = "guard-manual-error"
    ls = _manual_state(sid)
    planner = AsyncMock(side_effect=RuntimeError("planner boom"))
    with patch.object(pseudo_handlers, "prepare_compaction", planner), \
            patch.object(pseudo_handlers, "_emit_pseudo_tool_result") as emit_result:
        result = asyncio.run(pseudo_handlers._handle_pseudo_compact(ls, _pseudo_call(), 2))
    assert result is None
    assert _compact_failures.get(sid) == 1
    assert emit_result.call_args.args[2] == "failed: planner boom"
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_start", "compact_failed"]
    assert events[1][1]["error"] == "planner boom"


def test_manual_benign_skip_does_not_count_failure():
    sid = "guard-manual-benign"
    ls = _manual_state(sid)
    plan = CompactPlan(status="skip", reason="only 1 real segments, nothing to compress")
    with patch.object(pseudo_handlers, "prepare_compaction", AsyncMock(return_value=plan)), \
            patch.object(pseudo_handlers, "_emit_pseudo_tool_result") as emit_result:
        result = asyncio.run(pseudo_handlers._handle_pseudo_compact(ls, _pseudo_call(), 2))
    assert result is None
    assert _compact_failures.get(sid, 0) == 0
    assert emit_result.call_args.args[2].startswith("skipped: only 1 real segments")
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_start"]


def test_manual_batched_dispatch_emits_batched_event_and_returns_dispatch():
    sid = "guard-manual-batched"
    ls = _manual_state(sid)
    dispatch_input = {
        "instruction": "batched summary",
        "_compact_dispatch": True,
        "_compact_compress_count": 1,
        "_compact_boundary_id": "m2",
        "_compact_boundary_fp": "fp",
        "_compact_range_digest": "digest",
    }
    plan = CompactPlan(status="dispatch", reason="batched:1/2", dispatch_input=dispatch_input)
    with patch.object(pseudo_handlers, "prepare_compaction", AsyncMock(return_value=plan)), \
            patch.object(pseudo_handlers, "_persist_ctx", return_value="ctx-manual"), \
            patch.object(pseudo_handlers, "_emit_pseudo_tool_result") as emit_result:
        result = asyncio.run(pseudo_handlers._handle_pseudo_compact(ls, _pseudo_call(3), 4))
    assert result is not None
    assert result.action == ACTION_DISPATCH
    assert result.target_node == "system.compactor"
    assert result.context_ref == "ctx-manual"
    assert result.dispatch_input == dispatch_input
    assert _compact_failures.get(sid, 0) == 0
    assert emit_result.call_args.args[2] == "compacting..."
    events = _event_pairs(ls.rctx)
    assert [name for name, _ in events] == ["compact_start", "compact_batched"]
    assert events[1][1]["reason"] == "batched:1/2"
    assert all(name != "ptl_truncated" for name, _ in events)


# ── API trigger ──────────────────────────────────────────────────────────────


def _api_client(workspace: Path):
    from fastapi.testclient import TestClient
    from supervisor import admin_api
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    token = "offline-compact-guard-token"
    state = SupervisorState(
        workspace_root=workspace,
        eventlog=EventLog(workspace / "data" / "events.jsonl", "compact-guard"),
        policy=PolicyEngine(workspace_root=workspace),
    )
    sid = state.get_or_create_session(channel="discord", conversation_key="compact-guard:1")
    app = create_app(
        state=state,
        process_manager=None,
        config_store=ConfigStore(path=workspace / "data" / "config.yaml"),
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    return state, sid, client, headers, admin_api, token


def _post_compact(client, sid: str, headers: dict[str, str], keep_recent: int = 2):
    return client.post(
        f"/v1/sessions/{sid}/compact",
        json={"keep_recent": keep_recent},
        headers=headers,
    )


def _compactor_tasks(state):
    return [
        task for task in state.tasks.values()
        if str(getattr(task, "node_id", "") or "") == "system.compactor"
    ]


def test_api_bypasses_cooldown_but_only_starts_one_task(workspace):
    state, sid, client, headers, admin_api, token = _api_client(workspace)
    for _ in range(_MAX_CONSECUTIVE_FAILURES):
        record_compact_failure(sid)
    plan = CompactPlan(status='dispatch', dispatch_input={
        'instruction': 'sum', '_compact_dispatch': True, 'target_session_id': sid,
    })
    with patch.object(admin_api, '_admin_token', token), \
            patch.object(admin_api, '_web_auth', None), \
            patch('engine.compact_flow.prepare_compaction', AsyncMock(return_value=plan)) as planner:
        first = _post_compact(client, sid, headers).json()
        second = _post_compact(client, sid, headers).json()
    assert first['status'] == 'dispatch' and first['task_id']
    assert second['reason'] == 'compactor_active'
    assert second['active_task_id'] == first['task_id']
    planner.assert_awaited_once()
    assert len(_compactor_tasks(state)) == 1
    assert is_compact_circuit_open(sid)


def test_api_active_compactor_does_not_create_duplicate_task(workspace):
    from supervisor.types import TaskKind

    state, sid, client, headers, admin_api, token = _api_client(workspace)
    generation = state._current_session_generation_locked(sid)
    active = state._create_task_locked(
        session_id=sid,
        session_generation=generation,
        kind=TaskKind.node,
        node_id="system.compactor",
        input_data={"_compact_apply_to_session_id": sid},
    )
    before = len(state.tasks)
    with patch.object(admin_api, "_admin_token", token), \
            patch.object(admin_api, "_web_auth", None), \
            contextlib.redirect_stdout(io.StringIO()):
        response = _post_compact(client, sid, headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "skip"
    assert payload["reason"] == "compactor_active"
    assert payload["active_task_id"] == active.task_id
    assert payload["task_id"] == ""
    assert len(state.tasks) == before
    assert [task.task_id for task in _compactor_tasks(state)] == [active.task_id]


def test_api_failed_plan_records_failure_without_creating_task(workspace):
    state, sid, client, headers, admin_api, token = _api_client(workspace)
    plan = CompactPlan(status="failed", reason="summary empty or rejected")
    before = len(state.tasks)
    with patch.object(admin_api, "_admin_token", token), \
            patch.object(admin_api, "_web_auth", None), \
            contextlib.redirect_stdout(io.StringIO()), \
            patch("engine.compact_flow.prepare_compaction", AsyncMock(return_value=plan)):
        response = _post_compact(client, sid, headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["reason"] == "summary empty or rejected"
    assert payload["task_id"] == ""
    assert len(state.tasks) == before
    assert _compact_failures.get(sid) == 1
    assert not is_compact_circuit_open(sid)


def test_api_too_large_skip_does_not_trip_breaker_or_create_task(workspace):
    state, sid, client, headers, admin_api, token = _api_client(workspace)
    plan = CompactPlan(status="skip", reason="too_large:old-summary")
    before = len(state.tasks)
    with patch.object(admin_api, "_admin_token", token), \
            patch.object(admin_api, "_web_auth", None), \
            contextlib.redirect_stdout(io.StringIO()), \
            patch("engine.compact_flow.prepare_compaction", AsyncMock(return_value=plan)):
        response = _post_compact(client, sid, headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "skip"
    assert payload["reason"] == "too_large:old-summary"
    assert len(state.tasks) == before
    assert sid not in _compact_failures


def test_api_benign_skip_does_not_count_failure(workspace):
    state, sid, client, headers, admin_api, token = _api_client(workspace)
    plan = CompactPlan(status="skip", reason="only 1 real segments, nothing to compress")
    before = len(state.tasks)
    with patch.object(admin_api, "_admin_token", token), \
            patch.object(admin_api, "_web_auth", None), \
            contextlib.redirect_stdout(io.StringIO()), \
            patch("engine.compact_flow.prepare_compaction", AsyncMock(return_value=plan)):
        response = _post_compact(client, sid, headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "skip"
    assert len(state.tasks) == before
    assert _compact_failures.get(sid, 0) == 0


def test_api_rechecks_active_compactor_after_planning(workspace):
    from supervisor.types import TaskKind

    state, sid, client, headers, admin_api, token = _api_client(workspace)
    plan = CompactPlan(
        status="dispatch",
        reason="batched:1/2",
        dispatch_input={"instruction": "sum", "_compact_dispatch": True, "target_session_id": sid},
    )

    async def _plan_during_race(**kwargs):
        with state._lock:
            state._create_task_locked(
                session_id=sid, session_generation=state._current_session_generation_locked(sid),
                kind=TaskKind.node, node_id='system.compactor',
                input_data={'_compact_apply_to_session_id': sid},
            )
        return plan

    before = len(state.tasks)
    with patch.object(admin_api, "_admin_token", token), \
            patch.object(admin_api, "_web_auth", None), \
            contextlib.redirect_stdout(io.StringIO()), \
            patch('engine.compact_flow.prepare_compaction', side_effect=_plan_during_race):
        response = _post_compact(client, sid, headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "skip"
    assert payload['reason'] == 'compactor_active'
    assert payload['task_id'] == ''
    assert len(state.tasks) == before + 1
    assert [t.task_id for t in _compactor_tasks(state)] == [payload['active_task_id']]


def test_api_batched_dispatch_carries_exact_range_fields(workspace):
    state, sid, client, headers, admin_api, token = _api_client(workspace)
    dispatch_input = {
        "instruction": "batched summary",
        "_compact_dispatch": True,
        "target_session_id": sid,
        "_compact_keep_recent": 2,
        "_compact_compress_count": 1,
        "_compact_boundary_id": "m2",
        "_compact_boundary_fp": "fp-m2",
        "_compact_range_digest": "digest-range",
    }
    plan = CompactPlan(status="dispatch", reason="batched:1/2", dispatch_input=dispatch_input)
    with patch.object(admin_api, "_admin_token", token), \
            patch.object(admin_api, "_web_auth", None), \
            contextlib.redirect_stdout(io.StringIO()), \
            patch("engine.compact_flow.prepare_compaction", AsyncMock(return_value=plan)):
        response = _post_compact(client, sid, headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "dispatch"
    task_id = payload["task_id"]
    assert task_id
    task = state.tasks[task_id]
    assert task.node_id == "system.compactor"
    assert task.input["_compact_apply_to_session_id"] == sid
    assert task.input["_compact_compress_count"] == 1
    assert task.input["_compact_boundary_id"] == "m2"
    assert task.input["_compact_boundary_fp"] == "fp-m2"
    assert task.input["_compact_range_digest"] == "digest-range"
    assert task.input["context_mode"] == "fresh"
    assert task.input["use_context"] is False
    assert _compact_failures.get(sid, 0) == 0
