"""Regression tests for exact compact write-back and failure handling.

Covers:
- no secondary keep_recent shrinkage on write-back (engine + ConversationStore)
- anchored write-back replaces only the summarized range and keeps concurrent
  additions / unhandled segments
- anchor/digest mismatch refuses write-back instead of guessing
- empty/rejected summaries never overwrite history with fixed placeholder text
- entry branch sync stops at the summarized boundary while preserving tails
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.compact import (  # noqa: E402
    _compact_failures,
    _format_compact_summary,
    _format_messages_for_summary,
    apply_compact_summary,
    compact_message_fingerprint,
    compact_range_digest,
    is_compact_circuit_open,
    record_compact_success,
)
from engine.compact_flow import prepare_compaction  # noqa: E402
from engine.conversation_store import ConversationStore, Message, MessageType  # noqa: E402
from supervisor.session import SessionMixin  # noqa: E402
from supervisor.task_router import TaskRouterMixin  # noqa: E402
from supervisor.types import TaskStatus  # noqa: E402
from test_engine_history_migration import (  # noqa: E402
    SUM_HEADER_EN,
    _hist,
    _make_state,
    _stored,
    _task,
    _text_task,
)

SUMMARY_BODY = "交付摘要" + "摘要细节" * 120


def _make_router_state(workspace: Path) -> SimpleNamespace:
    state = _make_state(workspace)
    for name in (
        "_apply_compact_result_locked",
        "_apply_standalone_compact_result_locked",
        "_resume_compact_parent_locked",
        "_sync_compact_to_branches",
    ):
        setattr(state, name, types.MethodType(getattr(TaskRouterMixin, name), state))
    state._event_task_snapshot = lambda *args, **kwargs: None
    return state


def _seed_parent_rows() -> list[Message]:
    rows = [
        _stored(
            "old-s", "user", SUM_HEADER_EN + "\n\n" + "OLD SUMMARY " * 40,
            task="compact_summary", mtype=MessageType.SUMMARY,
            meta={"compressed_task_ids": ["t-old"]},
        ),
    ]
    for i in range(3):
        rows.append(_stored(
            f"t{i}-u", "user", f"QUESTION{i} " + "u" * 400,
            task=f"t{i}", mtype=MessageType.USER_INPUT,
        ))
        rows.append(_stored(f"t{i}-a", "assistant", f"ANSWER{i} " + "a" * 400, task=f"t{i}"))
    return rows


def _dispatch_fields(rows: list[Message], boundary_id: str, compress_count: int) -> dict:
    boundary_idx = next(i for i, m in enumerate(rows) if m.id == boundary_id)
    replaced = rows[: boundary_idx + 1]
    return {
        "_compact_compress_count": compress_count,
        "_compact_boundary_id": boundary_id,
        "_compact_boundary_fp": compact_message_fingerprint(rows[boundary_idx]),
        "_compact_range_digest": compact_range_digest(replaced),
    }


def _add_compactor(
    state: SimpleNamespace,
    parent_sid: str,
    *,
    action: str = "finish",
    text: str = SUMMARY_BODY,
    caller_fields: dict | None = None,
) -> SimpleNamespace:
    caller_kwargs = {
        "_compact_dispatch_pending": True,
        "_compact_target_session_id": parent_sid,
        "_compact_keep_recent": 1,
        "_compact_threshold_tokens": 0,
    }
    caller_kwargs.update(caller_fields or {})
    caller = _task("caller", parent_sid, TaskStatus.suspended, **caller_kwargs)
    caller.waiting_for_task_id = "comp"
    compactor = _task("comp", parent_sid, TaskStatus.completed)
    compactor.node_id = "system.compactor"
    compactor.caller_task_id = "caller"
    compactor.waiting_for_task_id = None
    compactor.result = (
        {"action": "finish", "result": {"text": text}}
        if action == "finish"
        else {"action": action, "error": "simulated failure"}
    )
    caller.waiting_for_task_id = compactor.task_id
    state.tasks = {"caller": caller, "comp": compactor}
    return state


def _ids(store: ConversationStore, sid: str) -> list[str]:
    return [m.id for m in store.load(sid)]


# ── engine.compact pure function ────────────────────────────────────────────


def test_apply_compact_summary_never_secondary_shrinks_kept_segments():
    messages = []
    for i in range(4):
        messages.extend(_text_task(f"t{i}", size=20_000, msgs=2))

    # Before the fix, the post-summary progressive loop shrank keep_recent
    # from 2 to 1 once the (large) summary pushed the result over the budget,
    # dropping t2 even though t2 was never summarized.
    result = apply_compact_summary(
        messages, "S" * 60_000, keep_recent=2, threshold_tokens=200_000,
    )

    assert result[0]["_meta"]["source_task_id"] == "compact_summary"
    assert [m["id"] for m in result[1:]] == [
        "t2-u", "t2-a", "t3-u", "t3-a",
    ]
    assert set(result[0]["_meta"]["compressed_task_ids"]) == {"t0", "t1"}


def test_apply_compact_summary_anchor_preserves_unhandled_and_concurrent_rows():
    rows = _seed_parent_rows()
    messages = []
    for m in rows:
        d = {"id": m.id, "role": m.role, "content": m.content}
        meta = dict(m.meta or {})
        if m.source_task_id:
            meta["source_task_id"] = m.source_task_id
        if m.message_type:
            d["message_type"] = m.message_type
            meta.setdefault("message_type", m.message_type)
        d["_meta"] = meta
        messages.append(d)
    fields = _dispatch_fields(rows, "t1-a", 2)
    # Concurrent addition after dispatch must survive.
    concurrent = _hist("concurrent-u", "user", "late question", task="t9")
    messages.append(concurrent)

    result = apply_compact_summary(
        messages,
        "S" * 400,
        keep_recent=1,
        compress_count=fields["_compact_compress_count"],
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    assert result[0]["_meta"]["source_task_id"] == "compact_summary"
    assert [m["id"] for m in result[1:]] == ["t2-u", "t2-a", "concurrent-u"]
    assert set(result[0]["_meta"]["compressed_task_ids"]) == {"t-old", "t0", "t1"}


def _row_dict(m: Message) -> dict:
    d = {"id": m.id, "role": m.role, "content": m.content}
    meta = dict(m.meta or {})
    if m.source_task_id:
        meta["source_task_id"] = m.source_task_id
    if m.message_type:
        d["message_type"] = m.message_type
        meta.setdefault("message_type", m.message_type)
    d["_meta"] = meta
    return d


def test_apply_compact_summary_refuses_missing_anchor_or_changed_range():
    rows = [_row_dict(m) for m in _seed_parent_rows()]
    fields = _dispatch_fields(_seed_parent_rows(), "t1-a", 2)

    missing = apply_compact_summary(
        rows, "S" * 400,
        boundary_id="not-there",
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )
    assert missing is rows

    changed = list(rows)
    changed[1] = _hist("t0-u", "user", "CHANGED " + "z" * 400, task="t0")
    refused = apply_compact_summary(
        changed, "S" * 400,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )
    assert refused is changed


def test_format_messages_for_summary_keeps_long_old_summary_tail_sentinel():
    tail_sentinel = "OLD-SUMMARY-TAIL-SENTINEL"
    old_summary = SUM_HEADER_EN + "\n\n" + ("S" * 21_000) + tail_sentinel
    messages = [
        {"id": "old-s", "role": "user", "content": old_summary,
         "message_type": "summary",
         "_meta": {"source_task_id": "compact_summary", "message_type": "summary"}},
        {"id": "t0-u", "role": "user", "content": "question zero",
         "message_type": "user_input", "_meta": {"source_task_id": "t0"}},
        {"id": "t0-a", "role": "assistant", "content": "answer zero",
         "_meta": {"source_task_id": "t0"}},
        {"id": "t1-u", "role": "user", "content": "question one",
         "message_type": "user_input", "_meta": {"source_task_id": "t1"}},
        {"id": "t1-a", "role": "assistant", "content": "answer one",
         "_meta": {"source_task_id": "t1"}},
    ]
    assert len(old_summary) > 20_000

    # Total formatted text stays far below the planner's 300,000 budget, so the
    # old summary tail must reach the compactor verbatim (previously cut at 20k).
    rendered = _format_messages_for_summary(messages)
    assert len(rendered) < 300_000
    assert tail_sentinel in rendered

    plan = asyncio.run(prepare_compaction(
        messages, target_session_id="sid_sentinel", node_id="n", keep_recent=1,
    ))
    assert plan.status == "dispatch"
    assert len(plan.conversation_text) < 300_000
    assert tail_sentinel in plan.conversation_text
    assert tail_sentinel in plan.dispatch_input["instruction"]


def test_format_messages_for_summary_max_message_chars_override():
    messages = [{"id": "m", "role": "user", "content": "x" * 30_000}]

    # Default: no per-message truncation, so replaced text cannot be lost silently.
    default_rendered = _format_messages_for_summary(messages)
    assert "x" * 30_000 in default_rendered
    assert "x" * 20_000 in default_rendered

    unlimited = _format_messages_for_summary(messages, max_message_chars=0)
    assert "x" * 30_000 in unlimited

    bounded = _format_messages_for_summary(messages, max_message_chars=1000)
    assert "x" * 1000 in bounded
    assert "x" * 1001 not in bounded


def test_planner_dispatch_fields_drive_anchored_writeback_with_dynamic_rows(router_env):
    state, store = router_env
    parent = "sess_planner_integration"
    rows = _seed_parent_rows()
    # Insert a persisted dynamic-context row inside t1: it is omitted from the
    # formatted summary text but must still match the planner's range digest.
    dynamic_row = _stored(
        "t1-dyn", "user", "DYNAMIC_BODY_SHOULD_NOT_BE_SUMMARIZED",
        task="t1", mtype=MessageType.DYNAMIC_CONTEXT,
        meta={"message_type": MessageType.DYNAMIC_CONTEXT, "_dynamic": True},
    )
    rows.insert(3, dynamic_row)  # between t1-u and t1-a
    store.append_batch(parent, rows)
    compact_dicts = [_row_dict(m) for m in rows]

    plan = asyncio.run(prepare_compaction(
        compact_dicts, target_session_id=parent, node_id="main",
        keep_recent=1, threshold_tokens=0, max_summary_chars=300_000,
    ))
    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_compress_count"] == 2
    assert plan.dispatch_input["_compact_boundary_id"] == "t1-a"
    assert "DYNAMIC_BODY_SHOULD_NOT_BE_SUMMARIZED" not in plan.conversation_text

    # Concurrent new turn appended while compactor is running.
    store.append(parent, _stored("late-u", "user", "late question", task="t9", mtype=MessageType.USER_INPUT))
    caller_fields = {
        "_compact_keep_recent": plan.dispatch_input["_compact_keep_recent"],
        "_compact_compress_count": plan.dispatch_input["_compact_compress_count"],
        "_compact_boundary_id": plan.dispatch_input["_compact_boundary_id"],
        "_compact_boundary_fp": plan.dispatch_input["_compact_boundary_fp"],
        "_compact_range_digest": plan.dispatch_input["_compact_range_digest"],
        "_compact_threshold_tokens": plan.dispatch_input["_compact_threshold_tokens"],
    }
    _add_compactor(state, parent, caller_fields=caller_fields)

    state._apply_compact_result_locked(state.tasks["comp"])

    persisted = store.load(parent)
    assert persisted[0].message_type == MessageType.SUMMARY
    assert [m.id for m in persisted[1:]] == ["t2-u", "t2-a", "late-u"]
    assert set(persisted[0].meta["compressed_task_ids"]) == {"t-old", "t0", "t1"}
    assert state.tasks["caller"].input["resume_data"]["success"] is True


def _caller_fields_from_plan(plan) -> dict:
    keys = (
        "_compact_keep_recent", "_compact_compress_count",
        "_compact_boundary_id", "_compact_boundary_fp",
        "_compact_range_digest", "_compact_threshold_tokens",
    )
    return {k: plan.dispatch_input[k] for k in keys}


def test_engine_wrapped_dispatch_result_matches_raw_store(router_env):
    from engine.runner import _message_to_history_dict
    state, store = router_env

    def _dispatch_rows():
        rows = _seed_parent_rows()
        rows[4] = _stored(
            "t1-result", "user", "child result raw body",
            task="t1", mtype="dispatch_result",
            meta={"child_node_id": "child_node", "child_task_id": "child_task"},
        )
        return rows

    rows = _dispatch_rows()
    history_dicts = [_message_to_history_dict(m) for m in rows]
    assert history_dicts[4]["content"].startswith("<dispatch_result")
    assert rows[4].content == "child result raw body"

    plan = asyncio.run(prepare_compaction(
        history_dicts, target_session_id="sess_wrap_ok", node_id="main",
        keep_recent=1, threshold_tokens=0,
    ))
    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_boundary_id"] == "t1-result"

    # Unchanged store content: wrapped engine view and raw stored row must match.
    store.append_batch("sess_wrap_ok", rows)
    store.append("sess_wrap_ok", _stored("late-u", "user", "late", task="t9", mtype=MessageType.USER_INPUT))
    _add_compactor(state, "sess_wrap_ok", caller_fields=_caller_fields_from_plan(plan))
    state._apply_compact_result_locked(state.tasks["comp"])
    persisted = store.load("sess_wrap_ok")
    assert persisted[0].message_type == MessageType.SUMMARY
    assert [m.id for m in persisted[1:]] == ["t2-u", "t2-a", "late-u"]
    assert set(persisted[0].meta["compressed_task_ids"]) == {"t-old", "t0", "t1"}

    # Real content change in the summarized range must still refuse write-back.
    tampered = _dispatch_rows()
    tampered[4] = _stored(
        "t1-result", "user", "TAMPERED result body",
        task="t1", mtype="dispatch_result",
        meta={"child_node_id": "child_node", "child_task_id": "child_task"},
    )
    store.append_batch("sess_wrap_tampered", tampered)
    before_ids = _ids(store, "sess_wrap_tampered")
    _add_compactor(state, "sess_wrap_tampered", caller_fields=_caller_fields_from_plan(plan))
    state._apply_compact_result_locked(state.tasks["comp"])
    assert _ids(store, "sess_wrap_tampered") == before_ids
    assert 'sess_wrap_tampered' not in _compact_failures
    assert state.tasks['caller'].input['resume_data']['skipped']
    assert state.tasks["caller"].input["resume_data"]["success"] is False


def test_engine_wrapped_list_callbacks_match_raw_store_with_attachment_suffix(router_env):
    from engine.runner import _message_to_history_dict
    state, store = router_env

    def _rows(async_text="callback async body\n[Attached images: /tmp/a.png]"):
        rows = _seed_parent_rows()
        rows[3] = _stored(
            "t1-dispatch", "user", [{"type": "text", "text": "callback dispatch body"}],
            task="t1", mtype="dispatch_result",
            meta={"child_node_id": "n", "child_task_id": "c"},
        )
        rows[4] = _stored(
            "t1-async", "user", [{"type": "text", "text": async_text}],
            task="t1", mtype="async_tool_result",
            meta={"child_node_id": "n", "child_task_id": "c"},
        )
        return rows

    rows = _rows()
    history_dicts = [_message_to_history_dict(m) for m in rows]
    assert history_dicts[3]["content"][0]["text"].startswith("<dispatch_result kind=\"dispatch\">")
    assert history_dicts[4]["content"][0]["text"].endswith("[Attached images: /tmp/a.png]")
    assert rows[4].content == [{"type": "text", "text": "callback async body\n[Attached images: /tmp/a.png]"}]

    plan = asyncio.run(prepare_compaction(
        history_dicts, target_session_id="sess_list_ok", node_id="main",
        keep_recent=1, threshold_tokens=0,
    ))
    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_boundary_id"] == "t1-async"

    store.append_batch("sess_list_ok", rows)
    store.append("sess_list_ok", _stored("late-u", "user", "late", task="t9", mtype=MessageType.USER_INPUT))
    _add_compactor(state, "sess_list_ok", caller_fields=_caller_fields_from_plan(plan))
    state._apply_compact_result_locked(state.tasks["comp"])
    persisted = store.load("sess_list_ok")
    assert persisted[0].message_type == MessageType.SUMMARY
    assert [m.id for m in persisted[1:]] == ["t2-u", "t2-a", "late-u"]
    assert set(persisted[0].meta["compressed_task_ids"]) == {"t-old", "t0", "t1"}

    # Attachment suffix change is a real content change -> must still refuse.
    tampered = _rows("callback async body\n[Attached images: /tmp/b.png]")
    store.append_batch("sess_list_suffix_changed", tampered)
    before_ids = _ids(store, "sess_list_suffix_changed")
    _add_compactor(state, "sess_list_suffix_changed", caller_fields=_caller_fields_from_plan(plan))
    state._apply_compact_result_locked(state.tasks["comp"])
    assert _ids(store, "sess_list_suffix_changed") == before_ids
    assert 'sess_list_suffix_changed' not in _compact_failures
    assert state.tasks['caller'].input['resume_data']['skipped']
    assert state.tasks["caller"].input["resume_data"]["success"] is False


# ── ConversationStore write-back ────────────────────────────────────────────


@pytest.fixture()
def router_env(tmp_path: Path):
    _compact_failures.clear()
    state = _make_router_state(tmp_path)
    store = ConversationStore(tmp_path / "data" / "conversations")
    yield state, store
    _compact_failures.clear()


def test_anchored_writeback_replaces_exact_range_and_keeps_concurrent_message(router_env):
    state, store = router_env
    parent = "sess_parent"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    fields = _dispatch_fields(rows, "t1-a", 2)
    # Concurrent new turn appended while compactor is running.
    store.append(parent, _stored("late-u", "user", "late question", task="t9", mtype=MessageType.USER_INPUT))
    _add_compactor(state, parent, caller_fields=fields)

    state._apply_compact_result_locked(state.tasks["comp"])

    persisted = store.load(parent)
    assert persisted[0].message_type == MessageType.SUMMARY
    assert persisted[0].content.endswith(SUMMARY_BODY)
    assert [m.id for m in persisted[1:]] == ["t2-u", "t2-a", "late-u"]
    assert set(persisted[0].meta["compressed_task_ids"]) == {"t-old", "t0", "t1"}
    caller = state.tasks["caller"]
    assert caller.status == TaskStatus.pending
    assert caller.input["resume_data"]["success"] is True
    assert caller.input["resume_data"]["after"] < caller.input["resume_data"]["before"]


def test_legacy_writeback_does_not_secondary_shrink_kept_segments(router_env):
    state, store = router_env
    parent = "sess_legacy"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    store.append(parent, _stored("t3-u", "user", "q3", task="t3", mtype=MessageType.USER_INPUT))

    # Before the fix, the old progressive loop dropped t2 once the large
    # summary pushed the result over the kept budget.
    result = state._apply_compact_via_conv_store_locked(
        parent, "S" * 70_000, keep_recent=2, threshold_tokens=100_000, compress_count=2,
    )

    assert result["after"] < result["before"]
    persisted = store.load(parent)
    assert persisted[0].message_type == MessageType.SUMMARY
    assert [m.id for m in persisted[1:]] == ["t2-u", "t2-a", "t3-u"]


def test_exhausted_overflow_keeps_history_and_does_not_trip_breaker(router_env):
    state, store = router_env
    sid = 'sess_exhausted'
    store.append_batch(sid, _seed_parent_rows())
    before = store._path(sid).read_bytes()
    _add_compactor(state, sid, action='fail')
    state.tasks['comp'].result['error'] = 'compact_input_overflow: attempts=3'
    state._apply_compact_result_locked(state.tasks['comp'])
    assert store._path(sid).read_bytes() == before
    assert sid not in _compact_failures
    resume = state.tasks['caller'].input['resume_data']
    assert not resume['success'] and resume['skipped']
    assert resume['error'] == 'compact_input_overflow'


def test_invalid_summary_leaves_history_untouched_and_counts_failure(router_env):
    state, store = router_env
    parent = "sess_rejected"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    before = store._path(parent).read_bytes()
    fields = _dispatch_fields(rows, "t1-a", 2)
    _add_compactor(state, parent, text="too short", caller_fields=fields)

    state._apply_compact_result_locked(state.tasks["comp"])

    assert store._path(parent).read_bytes() == before
    assert _compact_failures.get(parent) == 1
    assert not is_compact_circuit_open(parent)
    caller = state.tasks["caller"]
    assert caller.status == TaskStatus.pending
    assert caller.input["resume_data"]["success"] is False
    assert not any(e.get("type_") == "compact_done" for e in state.eventlog.events)
    assert not any("generation failed" in str(m.content) for m in store.load(parent))


@pytest.mark.parametrize('error', ['compact_write_failed', 'no_reduction'])
def test_writeback_failure_counts_once_and_resumes_all_waiters(router_env, error):
    from engine.inference.resume_builder import _emit_compact_done

    state, store = router_env
    sid = 'writeback-' + error
    rows = _seed_parent_rows()
    store.append_batch(sid, rows)
    original = store._path(sid).read_bytes()
    # Replacing the existing summary alone leaves the message count unchanged.
    boundary = 'old-s' if error == 'no_reduction' else 't1-a'
    fields = _dispatch_fields(rows, boundary, 1)
    with patch.object(ConversationStore, 'replace_all', side_effect=OSError('disk full')) as write:
        for count in (1, 2, 3):
            _add_compactor(state, sid, caller_fields=fields)
            waiter = _task('other', sid, TaskStatus.suspended, _compact_dispatch_pending=True,
                           _compact_target_session_id=sid, _compact_coalesced=True)
            waiter.waiting_for_task_id = 'comp'
            state.tasks['other'] = waiter
            state._apply_compact_result_locked(state.tasks['comp'])
            caller = state.tasks['caller']
            assert caller.status == waiter.status == TaskStatus.pending
            primary = caller.input['resume_data']
            assert not primary['success'] and not primary.get('skipped') and primary['error'] == error
            assert waiter.input['resume_data'] == {**primary, 'deduped': True}
            assert _compact_failures[sid] == count
            assert len(state.eventlog.of_type('system_notice')) == count
            assert is_compact_circuit_open(sid) == (count == 3)
        assert write.call_count == (3 if error == 'compact_write_failed' else 0)
    assert store._path(sid).read_bytes() == original

    # The engine has its own process-local counter. Only the primary resume feeds it.
    record_compact_success(sid)
    ctx = SimpleNamespace(session_id=sid, emit_event=AsyncMock())
    with patch('engine.inference.resume_builder.get_bus'):
        for task in (caller, waiter):
            asyncio.run(_emit_compact_done(resume_data=task.input['resume_data'],
                                           node=SimpleNamespace(id='main'), rctx=ctx))
    assert _compact_failures[sid] == 1
    ctx.emit_event.assert_awaited_once()
    assert not ctx.emit_event.call_args.args[1]['success']


def test_standalone_write_failure_emits_failure_not_skip(router_env):
    state, store = router_env
    sid = 'standalone-write-error'
    rows = _seed_parent_rows()
    store.append_batch(sid, rows)
    task = _task('api', sid, TaskStatus.completed, **_dispatch_fields(rows, 't1-a', 2))
    task.node_id = 'system.compactor'
    task.result = {'action': 'finish', 'result': {'text': SUMMARY_BODY}}
    with patch.object(ConversationStore, 'replace_all', side_effect=OSError('disk full')):
        state._apply_standalone_compact_result_locked(task, sid)
    assert _compact_failures[sid] == 1
    failed, = state.eventlog.of_type('compact_failed')
    assert not failed['payload']['success'] and failed['payload']['error'] == 'compact_write_failed'
    assert not state.eventlog.of_type('compact_done') and not state.eventlog.of_type('compact_skipped')


def test_anchor_missing_refuses_writeback_without_counting_model_failure(router_env):
    state, store = router_env
    parent = "sess_missing"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    before = _ids(store, parent)
    fields = _dispatch_fields(rows, "t1-a", 2)
    fields["_compact_boundary_id"] = "t1-a-gone"
    _add_compactor(state, parent, caller_fields=fields)

    state._apply_compact_result_locked(state.tasks["comp"])

    assert _ids(store, parent) == before
    assert parent not in _compact_failures
    resume = state.tasks['caller'].input['resume_data']
    assert not resume['success'] and resume['skipped']
    assert resume['error'] == 'anchor_missing_or_range_changed'


def test_concurrent_summary_rewrite_is_not_overwritten(router_env):
    state, store = router_env
    parent = "sess_race"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    fields = _dispatch_fields(rows, "t1-a", 2)
    _add_compactor(state, parent, caller_fields=fields)

    concurrent = _stored(
        "concurrent-summary", "user", SUM_HEADER_EN + "\n\nCONCURRENT " + "c" * 300,
        task="compact_summary", mtype=MessageType.SUMMARY,
    )
    store.replace_all(parent, [concurrent] + rows)

    state._apply_compact_result_locked(state.tasks["comp"])

    assert _ids(store, parent) == ["concurrent-summary"] + [m.id for m in rows]
    assert parent not in _compact_failures
    assert state.tasks['caller'].input['resume_data']['skipped']
    assert state.tasks["caller"].input["resume_data"]["success"] is False


def test_standalone_invalid_summary_never_writes_placeholder_and_trips_breaker(router_env):
    state, store = router_env
    sid = "sess_api"
    rows = _seed_parent_rows()
    store.append_batch(sid, rows)
    before = _ids(store, sid)

    task = _task("cmp", sid, TaskStatus.completed)
    task.node_id = "system.compactor"
    task.result = {"action": "finish", "result": {"text": "tiny"}}
    state.tasks = {task.task_id: task}

    state._apply_standalone_compact_result_locked(task, sid)

    assert _ids(store, sid) == before
    assert _compact_failures.get(sid) == 1
    assert state.eventlog.of_type("compact_failed")[0]["session_id"] == sid
    assert not state.eventlog.of_type("compact_done")
    assert not any("generation failed" in str(m.content) for m in store.load(sid))


def test_standalone_anchored_success_replaces_exact_range(router_env):
    state, store = router_env
    sid = "sess_api_ok"
    rows = _seed_parent_rows()
    store.append_batch(sid, rows)
    fields = _dispatch_fields(rows, "t1-a", 2)
    store.append(sid, _stored("late-u", "user", "late", task="t9", mtype=MessageType.USER_INPUT))

    task = _task(
        "cmp", sid, TaskStatus.completed,
        _compact_keep_recent=1,
        _compact_threshold_tokens=0,
        **fields,
    )
    task.node_id = "system.compactor"
    task.result = {"action": "finish", "result": {"text": SUMMARY_BODY}}
    state.tasks = {task.task_id: task}

    state._apply_standalone_compact_result_locked(task, sid)

    persisted = store.load(sid)
    assert persisted[0].message_type == MessageType.SUMMARY
    assert [m.id for m in persisted[1:]] == ["t2-u", "t2-a", "late-u"]
    assert not state.eventlog.of_type("compact_failed")
    assert state.eventlog.of_type("compact_done")[0]["payload"]["success"] is True
    assert not is_compact_circuit_open(sid)
    record_compact_success(sid)


def test_child_session_sync_only_replaces_summarized_prefix(router_env):
    state, store = router_env
    parent, child = "sess_child_parent", "child_1"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    store.append_batch(child, rows + [
        _stored("c-extra", "user", "child local ask", task="t9", mtype=MessageType.USER_INPUT),
    ])
    child_task = _task("childtask", parent, TaskStatus.running, child_session_id=child)
    fields = _dispatch_fields(rows, "t1-a", 2)
    _add_compactor(state, parent, caller_fields=fields)
    state.tasks[child_task.task_id] = child_task

    state._apply_compact_result_locked(state.tasks["comp"])

    parent_now = store.load(parent)
    child_now = store.load(child)
    assert [m.id for m in parent_now[1:]] == ["t2-u", "t2-a"]
    assert child_now[0].message_type == MessageType.SUMMARY
    assert child_now[0].id != parent_now[0].id
    assert [m.id for m in child_now[1:]] == ["t2-u", "t2-a", "c-extra"]


def test_child_session_sync_skips_when_anchor_missing(router_env):
    state, store = router_env
    parent, child = "sess_child_parent2", "child_2"
    rows = _seed_parent_rows()
    store.append_batch(parent, rows)
    # Child diverged: summarized prefix no longer exists at the same boundary.
    child_rows = [
        _stored("c-only", "user", "unrelated child history", task="c0", mtype=MessageType.USER_INPUT),
    ]
    store.append_batch(child, child_rows)
    child_task = _task("childtask2", parent, TaskStatus.running, child_session_id=child)
    fields = _dispatch_fields(rows, "t1-a", 2)
    _add_compactor(state, parent, caller_fields=fields)
    state.tasks[child_task.task_id] = child_task

    state._apply_compact_result_locked(state.tasks["comp"])

    assert [m.id for m in store.load(child)] == ["c-only"]
    assert store.load(parent)[0].message_type == MessageType.SUMMARY


# ── entry branch sync ───────────────────────────────────────────────────────


def test_entry_branch_anchored_compact_preserves_branch_tail_and_cursor(router_env):
    state, store = router_env
    parent, branch = "sess_branch_parent", "branch_1"
    base = [_stored("p-u", "user", "old question", task="old", mtype=MessageType.USER_INPUT),
            _stored("p-a", "assistant", "old answer", task="old")]
    store.append_batch(parent, base)
    tail = [
        _stored("b-u1", "user", "first", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a1", "assistant", "answer", task="task"),
        _stored("b-u2", "user", "next", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a2", "assistant", "next answer", task="task"),
    ]
    store.append_batch(branch, base + tail)
    # Concurrent branch-local addition beyond the flushed tail.
    store.append(branch, _stored("b-extra", "user", "late branch ask", task="t9", mtype=MessageType.USER_INPUT))

    task = _task(
        "task", branch, TaskStatus.running,
        parent_session_id=parent, branch_session_id=branch,
        base_count=len(base), base_last_id=base[-1].id,
    )
    state.tasks = {task.task_id: task}
    state._merge_branch_locked = types.MethodType(SessionMixin._merge_branch_locked, state)

    # Engine planned on branch messages: segments [p],[b-u1,b-a1],[b-u2,b-a2];
    # keep_recent=1 -> compressible prefix + first two segments, boundary b-a1.
    combined = base + tail[:2]
    fields = _dispatch_fields(combined, "b-a1", 2)

    result = state._apply_compact_via_conv_store_locked(
        parent, "S" * 400,
        keep_recent=1, threshold_tokens=0, compress_count=2,
        has_active_branch=True, caller_branch_task=task,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    assert result["after"] < result["before"]
    parent_now = store.load(parent)
    assert parent_now[0].message_type == MessageType.SUMMARY
    assert [m.id for m in parent_now[1:]] == ["b-u2", "b-a2"]
    branch_now = store.load(branch)
    assert branch_now[0].message_type == MessageType.SUMMARY
    assert [m.id for m in branch_now[1:]] == ["b-u2", "b-a2", "b-extra"]
    assert task.input["base_count"] == 3
    assert task.input["base_last_id"] == "b-a2"

    state._merge_branch_locked(
        parent, branch, task.input["base_count"], base_last_id=task.input["base_last_id"],
    )
    assert _ids(store, parent) == [parent_now[0].id, "b-u2", "b-a2", "b-extra"]
