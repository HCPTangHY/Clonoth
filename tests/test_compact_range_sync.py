"""Contract tests for the exact compact write-back (supervisor/task_router.py).

The write-back is the only place that mutates durable history, so these tests
pin its contract:

1. host ``role="system"`` rows (persisted task notices, errors, cancellations)
   are not part of compression: they stay verbatim in their raw position, they
   are filtered out of anchor/digest validation, and ``base_count`` keeps
   counting raw rows.
2. the default mode ("full" / no ``_compact_mode``) replaces exactly the
   anchored prefix with the structured summary; with
   ``_compact_preserve_users`` it also keeps the genuine user inputs that live
   inside the replaced prefix.
3. ``_compact_mode`` in ("snip", "stage") rewrites ``_compact_spans``
   ``[start, end, task_id, text]`` (half-open indices into the non-system view,
   ordered, non-overlapping): unselected gaps stay, each span collapses into one
   user summary row ``"[Task summary — original messages snipped]\\n" + text``
   with ``message_type="summary"`` and ``source_task_id`` = original task id.
   Stage fills its one trailing empty span with the passed summary argument and
   keeps the genuine user inputs of that active span; snip passes ``""``.
4. every invalid/immutable-range mismatch fails safe: nothing is written and an
   ``error`` code is returned.
5. the identical rewrite is propagated to entry branches and child sessions
   without losing their own notices or tails, and the branch cursor
   (``base_count`` / ``base_last_id``) stays exact — including the precise
   pre-flush for a partially summarized running task.

Run: python -m pytest tests/test_compact_range_sync.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.compact import compact_message_fingerprint, compact_range_digest  # noqa: E402
from engine.compact_selection import SNIP_STUB_PREFIX  # noqa: E402
from engine.conversation_store import ConversationStore, MessageType  # noqa: E402
from supervisor.session import SessionMixin  # noqa: E402
from supervisor.task_router import (  # noqa: E402
    _COMPACT_SNIP_HEADER,
    _COMPACT_SUMMARY_HEADER,
    TaskRouterMixin,
)
from supervisor.types import TaskStatus  # noqa: E402
from test_engine_history_migration import _make_state, _stored, _task  # noqa: E402

SNIP_HEADER = "[Task summary — original messages snipped]"


@pytest.fixture()
def env(tmp_path: Path):
    state = _make_state(tmp_path)
    store = ConversationStore(tmp_path / "data" / "conversations")
    return state, store


def _ids(store: ConversationStore, sid: str) -> list[str]:
    return [m.id for m in store.load(sid)]


def _notice(mid: str, *, task: str = "t0", mtype: str = "cancelled"):
    """A host-only terminal notice row as supervisor persists it."""
    return _stored(mid, "system", "任务已取消", task=task, mtype=mtype)


def _task_rows(tid: str, *, start: int = 0) -> list:
    return [
        _stored(f"{tid}-u", "user", f"question {tid}", task=tid, mtype=MessageType.USER_INPUT),
        _stored(f"{tid}-a", "assistant", f"answer {tid}", task=tid),
    ]


def _fields(rows, boundary_id: str) -> dict:
    """Planner anchors computed over the non-system view (as compact_flow does)."""
    body = [m for m in rows if m.role != "system"]
    index = next(i for i, m in enumerate(body) if m.id == boundary_id)
    prefix = body[: index + 1]
    return {
        "_compact_boundary_id": boundary_id,
        "_compact_boundary_fp": compact_message_fingerprint(body[index]),
        "_compact_range_digest": compact_range_digest(prefix),
        "_compact_prefix_count": len(prefix),
    }


def _apply(store, state, sid: str, summary: str, *, caller_branch_task=None,
           compact_input=None, **kwargs):
    return state._apply_compact_via_conv_store_locked(
        sid, summary, keep_recent=kwargs.pop("keep_recent", 1), compact_input=compact_input,
        caller_branch_task=caller_branch_task, **kwargs,
    )


# ── 0. contract constants match the planner ─────────────────────────────────


def test_snip_header_matches_planner_stub_prefix():
    assert _COMPACT_SNIP_HEADER == SNIP_STUB_PREFIX == SNIP_HEADER
    assert _COMPACT_SUMMARY_HEADER.startswith("[Below is a structured summary")


# ── 1. host system rows are preserved, filtered, raw-counted ───────────────


def test_host_system_notice_is_preserved_and_filtered_from_validation(env):
    state, store = env
    sid = "sess_notice"
    rows = _task_rows("t0") + [_notice("n-cancelled")] + _task_rows("t1") + _task_rows("t2")
    store.append_batch(sid, rows)
    fields = _fields(rows, "t1-a")

    result = _apply(
        store, state, sid, "S" * 200,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    assert result["after"] < result["before"]
    persisted = store.load(sid)
    # the notice row survives verbatim in its original raw position
    assert "n-cancelled" in _ids(store, sid)
    notice = next(m for m in persisted if m.id == "n-cancelled")
    assert notice.role == "system" and notice.message_type == "cancelled"
    assert notice.content == "任务已取消"
    # summary + the surviving sentinel rows, notice kept, rest replaced
    assert [m.id for m in persisted] == [
        persisted[0].id, "n-cancelled", "t2-u", "t2-a",
    ]
    assert persisted[0].message_type == MessageType.SUMMARY
    assert persisted[0].content.endswith("S" * 200)


def test_raw_digest_including_the_notice_is_refused(env):
    """A digest over the raw rows (notice included) is not the planner's view."""
    state, store = env
    sid = "sess_notice_raw"
    rows = _task_rows("t0") + [_notice("n-cancelled")] + _task_rows("t1") + _task_rows("t2")
    store.append_batch(sid, rows)
    before = _ids(store, sid)
    fields = _fields(rows, "t1-a")
    raw_prefix = rows[: next(i for i, m in enumerate(rows) if m.id == "t1-a") + 1]

    result = _apply(
        store, state, sid, "S" * 200,
        boundary_id=fields["_compact_boundary_id"],
        range_digest=compact_range_digest(raw_prefix),
    )

    assert result["error"] == "anchor_missing_or_range_changed"
    assert result["after"] == result["before"]
    assert _ids(store, sid) == before


def test_notice_appended_after_dispatch_does_not_break_the_anchor(env):
    state, store = env
    sid = "sess_notice_late"
    rows = _task_rows("t0") + _task_rows("t1") + _task_rows("t2")
    store.append_batch(sid, rows)
    store.append(sid, _notice("n-late", task="t2", mtype="error"))
    fields = _fields(rows, "t1-a")

    result = _apply(
        store, state, sid, "S" * 200,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    assert result["after"] < result["before"]
    persisted = store.load(sid)
    assert [m.id for m in persisted][1:] == ["t2-u", "t2-a", "n-late"]
    assert persisted[-1].role == "system"


# ── 2. default mode + preserve_users ────────────────────────────────────────


def test_preserve_users_keeps_only_genuine_user_inputs(env):
    state, store = env
    sid = "sess_preserve"
    rows = [
        _stored("old-s", "user", _COMPACT_SUMMARY_HEADER + "\n\nOLD", task="compact_summary",
                mtype=MessageType.SUMMARY, meta={"compressed_task_ids": ["t-old"]}),
        _stored("t0-u", "user", "first real question", task="t0", mtype=MessageType.USER_INPUT),
        _stored("t0-a", "assistant", "answer", task="t0"),
        _stored("t0-tool", "tool", "tool output", task="t0", mtype=MessageType.TOOL_RESULT),
        _notice('n-followup', task='t1'),
        _stored('t1-u', 'user', 'preempt instruction', task='t1', mtype=MessageType.USER_INPUT,
                meta={'preempt': True}),
        _stored('t1-callback', 'user', 'agent delivery', task='t1', mtype='agent_message',
                meta={'preempt': True}),
        _stored("t1-a", "assistant", "second answer", task="t1"),
    ] + _task_rows("t2")
    store.append_batch(sid, rows)
    fields = _fields(rows, "t1-a")

    result = _apply(
        store, state, sid, "S" * 200,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
        compact_input={
            "_compact_mode": "full",
            "_compact_preserve_users": True,
            "_compact_prefix_count": fields["_compact_prefix_count"],
        },
    )

    assert result["after"] < result["before"]
    persisted = store.load(sid)
    assert persisted[0].message_type == MessageType.SUMMARY
    # genuine user inputs of the replaced prefix survive (original rows, same ids);
    # Human follow-ups keep their order relative to notifications, agent messages do not survive.
    assert [m.id for m in persisted[1:]] == ['t0-u', 'n-followup', 't1-u', 't2-u', 't2-a']
    assert set(persisted[0].meta["compressed_task_ids"]) == {"t-old", "t0", "t1"}


def test_without_preserve_users_the_prefix_is_fully_replaced(env):
    state, store = env
    sid = "sess_plain"
    rows = _task_rows("t0") + _task_rows("t1") + _task_rows("t2")
    store.append_batch(sid, rows)
    fields = _fields(rows, "t1-a")

    result = _apply(
        store, state, sid, "S" * 200,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
        compact_input={"_compact_mode": "full"},
    )

    assert result["after"] < result["before"]
    assert [m.id for m in store.load(sid)][1:] == ["t2-u", "t2-a"]


# ── 3. L2 snip spans ────────────────────────────────────────────────────────


def _span_rows():
    return (
        _task_rows("t0") + _task_rows("t1") + _task_rows("t2")
        + _task_rows("t3") + _task_rows("t4")
    )


def test_snip_spans_replace_selected_ranges_and_keep_gaps(env):
    state, store = env
    sid = "sess_snip"
    rows = _span_rows()
    store.append_batch(sid, rows)
    body = [m for m in rows if m.role != "system"]
    spans = [[0, 2, "t0", "SUMMARY OF T0"], [4, 6, "t2", "SUMMARY OF T2"]]
    prefix_end = 6
    digest = compact_range_digest(body[:prefix_end])
    boundary = body[prefix_end - 1]

    result = _apply(
        store, state, sid, "",
        boundary_id=boundary.id,
        boundary_fp=compact_message_fingerprint(boundary),
        range_digest=digest,
        compact_input={
            "_compact_mode": "snip",
            "_compact_spans": spans,
            "_compact_prefix_count": prefix_end,
        },
    )

    assert result["after"] < result["before"]
    persisted = store.load(sid)
    # gap rows (t1) untouched, unselected tail (t3, t4) untouched
    assert [m.id for m in persisted][1:] == [
        "t1-u", "t1-a", persisted[3].id, "t3-u", "t3-a", "t4-u", "t4-a",
    ]
    stub0, stub2 = persisted[0], persisted[3]
    assert stub0.content == SNIP_HEADER + "\n" + "SUMMARY OF T0"
    assert stub0.message_type == MessageType.SUMMARY
    assert stub0.role == "user"
    assert stub0.source_task_id == "t0"
    assert stub2.content == SNIP_HEADER + "\n" + "SUMMARY OF T2"
    assert stub2.source_task_id == "t2"
    assert set(stub0.meta["compressed_task_ids"]) == {"t0"}
    assert set(stub2.meta["compressed_task_ids"]) == {"t2"}


def test_stage_fills_trailing_empty_span_and_keeps_active_user_inputs(env):
    state, store = env
    sid = "sess_stage"
    rows = [
        # an existing L2 stub stays a stable span of its own
        _stored("stub0", "user", SNIP_HEADER + "\nOLD STUB TEXT", task="t0",
                mtype=MessageType.SUMMARY),
        _stored("t1-u", "user", "the active request", task="t1", mtype=MessageType.USER_INPUT),
        _stored("t1-a", "assistant", "work done", task="t1"),
        _stored("t1-tool", "tool", "tool output", task="t1", mtype=MessageType.TOOL_RESULT),
        _stored("t1-a2", "assistant", "more work", task="t1"),
    ] + _task_rows("t2")
    store.append_batch(sid, rows)
    body = list(rows)
    spans = [[0, 1, "t0", "OLD STUB TEXT"], [1, 5, "t1", ""]]
    prefix_end = 5
    boundary = body[prefix_end - 1]

    result = _apply(
        store, state, sid, "STAGE SUMMARY BODY",
        boundary_id=boundary.id,
        boundary_fp=compact_message_fingerprint(boundary),
        range_digest=compact_range_digest(body[:prefix_end]),
        compact_input={
            "_compact_mode": "stage",
            "_compact_spans": spans,
            "_compact_prefix_count": prefix_end,
        },
    )

    assert result["after"] < result["before"]
    persisted = store.load(sid)
    # stub0 rewritten as its own span, the active span becomes the stage summary,
    # and the active span's genuine user input is preserved after it.
    assert [m.id for m in persisted][2:] == ["t1-u", "t2-u", "t2-a"]
    assert persisted[0].content == SNIP_HEADER + "\n" + "OLD STUB TEXT"
    assert persisted[0].source_task_id == "t0"
    stage = persisted[1]
    assert stage.content == SNIP_HEADER + "\n" + "STAGE SUMMARY BODY"
    assert stage.message_type == MessageType.SUMMARY
    assert stage.source_task_id == "t1"
    # no tool/assistant rows survive from the replaced span
    assert not any(m.message_type == MessageType.TOOL_RESULT for m in persisted)


def test_snip_and_stage_never_touch_host_notices(env):
    state, store = env
    sid = "sess_snip_notice"
    rows = _task_rows("t0") + [_notice("n-1", task="t0")] + _task_rows("t1") + _task_rows("t2")
    store.append_batch(sid, rows)
    body = [m for m in rows if m.role != "system"]
    spans = [[0, 2, "t0", "SNIPPED T0"]]
    prefix_end = 2
    boundary = body[prefix_end - 1]

    result = _apply(
        store, state, sid, "",
        boundary_id=boundary.id,
        boundary_fp=compact_message_fingerprint(boundary),
        range_digest=compact_range_digest(body[:prefix_end]),
        compact_input={"_compact_mode": "snip", "_compact_spans": spans},
    )

    assert result["after"] < result["before"]
    assert "n-1" in _ids(store, sid)
    notice = next(m for m in store.load(sid) if m.id == "n-1")
    assert notice.role == "system"
    assert [m.id for m in store.load(sid)][1:] == [
        "n-1", "t1-u", "t1-a", "t2-u", "t2-a",
    ]


# ── 4. fail safe validation ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "case, spans, digest_mode",
    [
        ("spans_missing", None, "ok"),
        ("span_malformed", [[0, 2, "t0"]], "ok"),
        ("span_malformed", [[0, 2, "t0", "T", "extra"]], "ok"),
        ("span_malformed", [["a", "b", "t0", "T"]], "ok"),
        ("span_out_of_range", [[0, 99, "t0", "T"]], "ok"),
        ("span_out_of_range", [[2, 2, "t0", "T"]], "ok"),
        ("span_out_of_range", [[0, 2, "t0", "T"], [1, 3, "t0", "T"]], "ok"),
        ("span_text_missing", [[0, 2, "t0", ""]], "ok"),
        ("span_task_anchor_missing", [[0, 2, "t9", "T"]], "ok"),
        ("range_changed", [[0, 2, "t0", "T"]], "tampered"),
        ("anchor_missing_or_range_changed", [[0, 2, "t0", "T"]], "other-boundary"),
    ],
)
def test_snip_invalid_spans_fail_safe(env, case, spans, digest_mode):
    state, store = env
    sid = f"sess_bad_{case}_{digest_mode}".replace("-", "_")
    rows = _task_rows("t0") + _task_rows("t1") + _task_rows("t2")
    body = list(rows)
    boundary = body[1]
    if digest_mode == "tampered":
        rows[1] = _stored("t0-a", "assistant", "TAMPERED ANSWER", task="t0")
    store.append_batch(sid, rows)
    before = _ids(store, sid)

    result = _apply(
        store, state, sid, "",
        boundary_id="t1-a" if digest_mode == "other-boundary" else boundary.id,
        boundary_fp=compact_message_fingerprint(boundary),
        range_digest=compact_range_digest(body[:2]),
        compact_input={"_compact_mode": "snip", "_compact_spans": spans},
    )

    assert result["error"] == case, result
    assert result["after"] == result["before"]
    assert _ids(store, sid) == before


def test_stage_requires_the_summary_for_its_empty_span(env):
    state, store = env
    sid = "sess_stage_empty"
    rows = _task_rows("t0") + _task_rows("t1")
    store.append_batch(sid, rows)
    before = _ids(store, sid)
    body = list(rows)

    result = _apply(
        store, state, sid, "   ",
        boundary_id=body[3].id,
        boundary_fp=compact_message_fingerprint(body[3]),
        range_digest=compact_range_digest(body[:4]),
        compact_input={"_compact_mode": "stage", "_compact_spans": [[0, 4, "t1", ""]]},
    )

    assert result["error"] == "stage_summary_missing"
    assert _ids(store, sid) == before


def test_anchor_mismatch_refuses_plain_summary_mode(env):
    state, store = env
    sid = "sess_anchor_gone"
    rows = _task_rows("t0") + _task_rows("t1") + _task_rows("t2")
    store.append_batch(sid, rows)
    before = _ids(store, sid)

    result = _apply(store, state, sid, "S" * 200, boundary_id="t1-a-gone")

    assert result["error"] == "anchor_missing_or_range_changed"
    assert _ids(store, sid) == before


# ── 5. entry-branch pre-flush for a partially summarized running task ───────


def _seed_branch(store, *, parent: str, branch: str, base: list, tail: list, base_count: int):
    store.append_batch(parent, base)
    store.append_batch(branch, base + tail)
    task = _task(
        "task", branch, TaskStatus.running,
        parent_session_id=parent, branch_session_id=branch,
        base_count=base_count, base_last_id=base[-1].id,
    )
    return task


def test_entry_branch_preflush_reaches_a_partial_running_task(env):
    state, store = env
    parent, branch = "p_partial", "b_partial"
    base = _task_rows("old")
    tail = [
        _stored("b-u", "user", "current request", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a1", "assistant", "step one", task="task"),
        _stored("b-a2", "assistant", "step two", task="task"),
        _stored("b-a3", "assistant", "step three", task="task"),
    ]
    task = _seed_branch(store, parent=parent, branch=branch, base=base, tail=tail,
                        base_count=len(base))
    state.tasks = {task.task_id: task}
    state._merge_branch_locked = __import__(
        "types").MethodType(SessionMixin._merge_branch_locked, state)

    # The engine planned on branch history: prefix = base + b-u + b-a1 (4 rows).
    combined = base + tail[:2]
    fields = _fields(combined, "b-a1")
    assert fields["_compact_prefix_count"] == 4

    result = _apply(
        store, state, parent, "S" * 200,
        keep_recent=1, threshold_tokens=0, compress_count=1,
        has_active_branch=True, caller_branch_task=task,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
        compact_input={
            "_compact_mode": "full",
            "_compact_prefix_count": fields["_compact_prefix_count"],
        },
    )

    assert result["after"] < result["before"]
    parent_now = store.load(parent)
    assert parent_now[0].message_type == MessageType.SUMMARY
    # the whole single running task segment was flushed precisely through b-a1,
    # so the parent row list is exactly the summarized prefix
    assert len(parent_now) == 1
    branch_now = store.load(branch)
    assert branch_now[0].message_type == MessageType.SUMMARY
    assert branch_now[0].id != parent_now[0].id
    # the branch base now holds only the rewrite; the un-flushed rest is its tail
    assert [m.id for m in branch_now][1:] == ["b-a2", "b-a3"]
    assert task.input["base_count"] == 1
    assert task.input["base_last_id"] == branch_now[0].id

    state._merge_branch_locked(
        parent, branch, task.input["base_count"], base_last_id=task.input["base_last_id"],
    )
    assert _ids(store, parent) == [parent_now[0].id, "b-a2", "b-a3"]


def test_repeated_stage_preserves_branch_base_and_merges_tail_once(env):
    state, store = env
    parent, branch = 'parent-stages', 'branch-stages'
    base = _task_rows('old')
    tail = [_stored('req', 'user', 'continue', task='task', mtype=MessageType.USER_INPUT)]
    tail += [_stored(f'a{i}', 'assistant', f'step {i}', task='task') for i in range(5)]
    task = _seed_branch(store, parent=parent, branch=branch, base=base, tail=tail, base_count=len(base))
    state.tasks = {task.task_id: task}
    store.append(parent, _notice('parent-only'))
    for turn in range(2):
        rows = store.load(branch)
        end_id = f'a{2 * turn + 1}'
        fields = _fields(rows, end_id)
        end = fields['_compact_prefix_count']
        result = _apply(store, state, parent, f'stage {turn}', has_active_branch=True,
                        caller_branch_task=task, compact_input={
                            **fields, '_compact_mode': 'stage',
                            '_compact_spans': [[end - 2, end, 'task', '']],
                        })
        assert result['after'] < result['before']
        assert task.input['base_count'] == 4 + turn
        assert task.input['base_last_id'] == store.load(branch)[3 + turn].id
        if turn == 0:
            stable = store.load(branch)[3].id
    assert store.load(branch)[3].id == stable
    SessionMixin._merge_branch_locked(state, parent, branch, task.input['base_count'],
                                      base_last_id=task.input['base_last_id'])
    merged = store.load(parent)
    assert sum(m.message_type == MessageType.SUMMARY for m in merged) == 2
    assert [m.id for m in merged if m.message_type != MessageType.SUMMARY] == [
        'old-u', 'old-a', 'parent-only', 'req', 'a4',
    ]


def test_entry_branch_preflush_skips_when_branch_base_diverged(env):
    state, store = env
    parent, branch = "p_diverged", "b_diverged"
    base = _task_rows("old")
    tail = [
        _stored("b-u", "user", "current request", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a1", "assistant", "step one", task="task"),
        _stored("b-a2", "assistant", "step two", task="task"),
    ]
    task = _seed_branch(store, parent=parent, branch=branch, base=base, tail=tail,
                        base_count=len(base))
    state.tasks = {task.task_id: task}
    # concurrent rewrite of the branch base: the tail no longer continues the parent
    store.replace_all(branch, base + [
        _stored("b-u", "user", "CHANGED REQUEST", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a1", "assistant", "step one", task="task"),
        _stored("b-a2", "assistant", "step two", task="task"),
    ])
    branch_before = _ids(store, branch)
    parent_before = _ids(store, parent)
    fields = _fields(base + tail[:2], "b-a1")

    result = _apply(
        store, state, parent, "S" * 200,
        keep_recent=1, threshold_tokens=0, compress_count=1,
        has_active_branch=True, caller_branch_task=task,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
        compact_input={"_compact_mode": "full", "_compact_prefix_count": 4},
    )

    assert result["error"] == "anchor_missing_or_range_changed"
    assert _ids(store, parent) == parent_before
    assert _ids(store, branch) == branch_before
    assert task.input["base_count"] == len(base)


def test_entry_branch_sync_preserves_its_own_notice_and_tail(env):
    state, store = env
    parent, branch = "p_notice", "b_notice"
    base = _task_rows("old")
    tail = [
        _stored("b-u", "user", "next", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a1", "assistant", "answer", task="task"),
        _notice("b-notice", task="task", mtype="error"),
        _stored("b-u2", "user", "late ask", task="t9", mtype=MessageType.USER_INPUT),
        _stored("b-a2", "assistant", "late answer", task="t9"),
    ]
    task = _seed_branch(store, parent=parent, branch=branch, base=base, tail=tail,
                        base_count=len(base))
    state.tasks = {task.task_id: task}
    combined = base + tail[:2]
    fields = _fields(combined, "b-a1")

    result = _apply(
        store, state, parent, "S" * 200,
        keep_recent=1, threshold_tokens=0, compress_count=1,
        has_active_branch=True, caller_branch_task=task,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    assert result["after"] < result["before"]
    branch_now = store.load(branch)
    assert branch_now[0].message_type == MessageType.SUMMARY
    # the branch keeps its own notice row and its unmerged tail
    assert "b-notice" in [m.id for m in branch_now]
    assert [m.id for m in branch_now][1:] == [
        "b-notice", "b-u2", "b-a2",
    ]
    notice = next(m for m in branch_now if m.id == "b-notice")
    assert notice.role == "system"


def test_branch_sync_skips_when_branch_range_changed(env):
    state, store = env
    parent, branch = "p_skip", "b_skip"
    base = _task_rows("old")
    tail = [
        _stored("b-u", "user", "next", task="task", mtype=MessageType.USER_INPUT),
        _stored("b-a1", "assistant", "answer", task="task"),
        _stored("b-u2", "user", "late", task="t9", mtype=MessageType.USER_INPUT),
    ]
    task = _seed_branch(store, parent=parent, branch=branch, base=base, tail=tail,
                        base_count=len(base))
    state.tasks = {task.task_id: task}
    fields = _fields(base + tail[:2], "b-a1")
    # break the branch copy of the summarized rows after the plan was made
    store.replace_all(branch, [
        _stored("old-u", "user", "question old", task="old", mtype=MessageType.USER_INPUT),
        _stored("old-a", "assistant", "CHANGED ANSWER", task="old"),
    ] + tail)

    _apply(
        store, state, parent, "S" * 200,
        keep_recent=1, threshold_tokens=0, compress_count=1,
        has_active_branch=True, caller_branch_task=task,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    branch_now = store.load(branch)
    assert branch_now[0].message_type != MessageType.SUMMARY
    assert "CHANGED ANSWER" in [m.content for m in branch_now]


# ── 6. child sessions ───────────────────────────────────────────────────────


def test_child_session_sync_keeps_its_notice_and_tail(env):
    state, store = env
    parent, child = "p_child", "c_child"
    rows = _task_rows("t0") + _task_rows("t1") + _task_rows("t2")
    store.append_batch(parent, rows)
    store.append_batch(child, rows + [_notice("c-notice", task="t2", mtype="error")]
                       + _task_rows("t9"))
    state.tasks["childtask"] = _task("childtask", parent, TaskStatus.running,
                                     child_session_id=child)
    fields = _fields(rows, "t1-a")

    result = _apply(
        store, state, parent, "S" * 200,
        boundary_id=fields["_compact_boundary_id"],
        boundary_fp=fields["_compact_boundary_fp"],
        range_digest=fields["_compact_range_digest"],
    )

    assert result["after"] < result["before"]
    parent_now = store.load(parent)
    child_now = store.load(child)
    assert parent_now[0].message_type == MessageType.SUMMARY
    assert child_now[0].message_type == MessageType.SUMMARY
    assert child_now[0].id != parent_now[0].id
    assert [m.id for m in child_now][1:] == [
        "t2-u", "t2-a", "c-notice", "t9-u", "t9-a",
    ]
    notice = next(m for m in child_now if m.id == "c-notice")
    assert notice.role == "system" and notice.message_type == "error"
