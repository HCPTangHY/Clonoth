"""Contract tests for the shared compact planner selection rules.

Covers engine/compact_flow.py + engine/compact_selection.py:
- default 300k cap removed (explicit max_summary_chars still batches)
- the replaceable range is one contiguous non-system prefix (middle summary and
  dynamic rows included), anchors + digest + _compact_prefix_count describe it
- L2 snip dispatch: mode 'snip', empty instruction, [start, end, task_id, text]
  spans, stops at the 55% target, accepts <=75%, keeps recent whole turns
- L2 insufficiency: no snip applied, summary texts only substituted in the L3
  input, normal full mode (no spans, no preserve_users)
- live step split of the running task: stage mode (turn summaries on) with the
  chosen L2 spans plus ONE empty final span, or full mode + _compact_preserve_users
  (turn summaries off); already-present stubs stay gaps
- step split keeps genuine user messages and recent complete steps and never
  splits a tool pair or an inflight call
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.compact import (  # noqa: E402
    compact_message_fingerprint,
    compact_range_digest,
    is_snipped_message,
)
from engine.compact_flow import prepare_compaction  # noqa: E402
from engine.compact_selection import (  # noqa: E402
    SNIP_STUB_PREFIX,
    build_snip_stub,
    snip_summary_text,
)
from engine.task_record import TaskRecord, write_task_record  # noqa: E402

SUMMARY_HEADER = (
    "[Below is a structured summary of the previous conversation; "
    "the original context has been compacted]"
)


# ── helpers ──────────────────────────────────────────────────────────────────


def _msg(mid: str, role: str, content: str, task: str, **extra):
    message = {"id": mid, "role": role, "content": content, "_meta": {"source_task_id": task}}
    message.update(extra)
    return message


def _turn(task: str, size: int = 20_000):
    """One whole turn: a genuine user message plus the assistant reply."""
    return [
        _msg(f"{task}-u", "user", f"question {task} " + "u" * size, task),
        _msg(f"{task}-a", "assistant", f"answer {task} " + "a" * size, task),
    ]


def _stub(task: str, text: str = "OLD-STABLE-SUMMARY"):
    return _msg(f"stub-{task}", "user", f"{SNIP_STUB_PREFIX}\n{text}", task)


def _summary_text(task: str, pad: int = 200) -> str:
    return f"SUMMARY-{task}-" + "s" * pad


def _record(root: Path, sid: str, task: str, *, action: str = "finish",
            summary: str | None = None, compressed: bool = False) -> None:
    write_task_record(Path(root), TaskRecord(
        task_id=task,
        session_id=sid,
        node_id="coder",
        action=action,
        summary=_summary_text(task) if summary is None else summary,
        compressed=compressed,
    ))


def _plan(messages, **kwargs):
    kwargs.setdefault("target_session_id", "sid-select")
    kwargs.setdefault("node_id", "node-test")
    return asyncio.run(prepare_compaction(messages, **kwargs))


def _span_task_ids(plan) -> list[str]:
    return [span[2] for span in plan.dispatch_input["_compact_spans"]]


def _running_task(steps: int = 4, *, inflight: bool = False, size: int = 400,
                  task: str = "t1"):
    """One running task: genuine user message + numbered assistant/tool steps."""
    messages = [_msg(f"{task}-u", "user", "please do the thing " + "u" * size, task)]
    for i in range(steps):
        messages.append(_msg(
            f"{task}-a{i}", "assistant", f"step {i} " + "a" * size, task,
            tool_calls=[{"id": f"call{i}", "name": "read_file", "arguments": "{}"}],
        ))
        if not (inflight and i == steps - 1):
            messages.append(_msg(
                f"{task}-t{i}", "tool", f"result {i} " + "t" * size, task,
                tool_call_id=f"call{i}",
            ))
    return messages


# ── snip stub shape ──────────────────────────────────────────────────────────


def test_snip_stub_is_recognized_by_the_segment_policy():
    stub = build_snip_stub("t7", "did the thing")
    assert stub["content"].startswith(SNIP_STUB_PREFIX)
    assert is_snipped_message(stub)
    assert snip_summary_text(stub) == "did the thing"


# ── L2 snip ──────────────────────────────────────────────────────────────────


def test_snip_dispatch_replaces_oldest_whole_turns_until_target(tmp_path: Path):
    sid = "sess-snip"
    for i in range(6):
        _record(tmp_path, sid, f"t{i}")
    messages = [m for i in range(6) for m in _turn(f"t{i}")]

    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=100_000,
        keep_recent=2, workspace_root=tmp_path, turn_enabled=True, usage_tokens=120_000,
    )

    assert plan.status == "dispatch"
    assert plan.reason == "snip:4"
    dispatch = plan.dispatch_input
    assert dispatch["_compact_mode"] == "snip"
    assert dispatch["instruction"] == ""
    assert plan.conversation_text == ""
    # t0..t3 reach the 55% target (40k of 100k); t4/t5 are left untouched.
    spans = dispatch["_compact_spans"]
    assert [span[:3] for span in spans] == [
        [0, 2, "t0"], [2, 4, "t1"], [4, 6, "t2"], [6, 8, "t3"],
    ]
    assert [span[3] for span in spans] == [_summary_text(f"t{i}") for i in range(4)]
    # Anchors/digest describe the original contiguous prefix up through the last span.
    assert dispatch["_compact_boundary_id"] == "t3-a"
    assert dispatch["_compact_boundary_fp"] == compact_message_fingerprint(messages[7])
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:8])
    assert dispatch["_compact_prefix_count"] == 8
    assert dispatch["_compact_compress_count"] == 4
    assert "_compact_preserve_users" not in dispatch


def test_snip_accepts_a_result_between_target_and_ceiling(tmp_path: Path):
    sid = "sess-snip-accept"
    for i in range(3):
        _record(tmp_path, sid, f"t{i}")
    messages = [m for i in range(3) for m in _turn(f"t{i}")]

    # After both eligible turns the projection lands ~70k of a 100k threshold:
    # above the 55% target, still under the 75% ceiling -> dispatch.
    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=100_000,
        keep_recent=1, workspace_root=tmp_path, turn_enabled=True, usage_tokens=110_000,
    )

    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_mode"] == "snip"
    assert _span_task_ids(plan) == ["t0", "t1"]
    assert plan.dispatch_input["_compact_prefix_count"] == 4


def test_snip_eats_into_the_kept_window_before_refusing(tmp_path: Path):
    sid = "sess-snip-window"
    for i in range(5):
        _record(tmp_path, sid, f"t{i}")
    # 8k-token turns keep two whole turns inside the kept window (32k budget).
    messages = [m for i in range(5) for m in _turn(f"t{i}", size=8_000)]

    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=30_000,
        keep_recent=2, workspace_root=tmp_path, turn_enabled=True, usage_tokens=50_000,
    )

    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_mode"] == "snip"
    # Outer turns first, then the older turn inside the kept window; the newest
    # whole turn is never snipped.
    assert _span_task_ids(plan) == ["t0", "t1", "t2", "t3"]
    assert plan.dispatch_input["_compact_prefix_count"] == 8


def test_manual_compact_snips_every_eligible_outer_turn(tmp_path: Path):
    sid = "sess-snip-manual"
    for i in range(4):
        _record(tmp_path, sid, f"t{i}")
    messages = [m for i in range(4) for m in _turn(f"t{i}")]

    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=0,
        keep_recent=1, workspace_root=tmp_path, turn_enabled=True,
    )

    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_mode"] == "snip"
    assert _span_task_ids(plan) == ["t0", "t1", "t2"]
    assert plan.dispatch_input["_compact_prefix_count"] == 6


def test_only_valid_completed_whole_task_summaries_are_snip_candidates(tmp_path: Path):
    sid = "sess-snip-valid"
    _record(tmp_path, sid, "t0")
    _record(tmp_path, sid, "t1", action="fail")                     # not completed
    _record(tmp_path, sid, "t2", summary="")                        # no summary
    _record(tmp_path, sid, "t3", summary="too short")               # < 50 chars
    _record(tmp_path, sid, "t4", compressed=True)                   # already snipped
    _record(tmp_path, sid, "t5")                                    # active task
    _record(tmp_path, sid, "t6")
    _record(tmp_path, sid, "t7")                                    # newest turn, kept
    messages = [m for i in range(8) for m in _turn(f"t{i}")]

    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=0, keep_recent=1,
        workspace_root=tmp_path, turn_enabled=True, active_task_id="t5",
    )

    assert plan.status == "dispatch"
    # Only the valid completed whole turns outside the active task and the newest
    # whole turn are snipped.
    assert _span_task_ids(plan) == ["t0", "t6"]


def test_snip_is_not_planned_when_turn_summaries_are_disabled(tmp_path: Path):
    sid = "sess-snip-off"
    for i in range(4):
        _record(tmp_path, sid, f"t{i}")
    messages = [m for i in range(4) for m in _turn(f"t{i}")]

    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=0,
        keep_recent=1, workspace_root=tmp_path, turn_enabled=False,
    )

    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_mode"] == "full"
    assert "_compact_spans" not in plan.dispatch_input


# ── L2 insufficiency falls back to normal full L3 ────────────────────────────


def test_insufficient_snips_do_not_apply_and_only_feed_the_l3_input(tmp_path: Path):
    sid = "sess-l3-insufficient"
    for i in range(3):
        _record(tmp_path, sid, f"t{i}")
    messages = [m for i in range(3) for m in _turn(f"t{i}")]

    # 130k with only two eligible turns left -> ~90k projection, over the ceiling,
    # and the running (last) turn does not dominate -> plain full L3.
    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=100_000,
        keep_recent=1, workspace_root=tmp_path, turn_enabled=True, usage_tokens=130_000,
    )

    assert plan.status == "dispatch"
    dispatch = plan.dispatch_input
    assert dispatch["_compact_mode"] == "full"
    assert "_compact_spans" not in dispatch
    assert "_compact_preserve_users" not in dispatch
    assert dispatch["_compact_prefix_count"] == 4
    assert dispatch["_compact_boundary_id"] == "t1-a"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:4])
    # The task summaries replaced the raw turns in the L3 input only.
    instruction = dispatch["instruction"]
    assert "[Task summary for task t0]" in instruction
    assert _summary_text("t0") in instruction
    assert _summary_text("t1") in instruction
    assert "question t0" not in instruction
    assert "question t1" not in instruction
    # Kept turn stays out of the range entirely.
    assert "question t2" not in instruction


# ── L3 full (turn summaries disabled) ────────────────────────────────────────


def test_full_mode_keeps_existing_fields_without_spans_or_preserve_flag():
    messages = [*_turn("t0"), *_turn("t1"), *_turn("t2")]

    plan = _plan(messages, threshold_tokens=0, keep_recent=1)

    assert plan.status == "dispatch"
    assert plan.reason == ""
    dispatch = plan.dispatch_input
    assert dispatch["_compact_mode"] == "full"
    assert "_compact_spans" not in dispatch
    # A normal historical prefix summary does not ask for user preservation.
    assert "_compact_preserve_users" not in dispatch
    assert dispatch["_compact_compress_count"] == 2
    assert dispatch["_compact_prefix_count"] == 4
    assert dispatch["_compact_boundary_id"] == "t1-a"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:4])
    assert "question t0" in dispatch["instruction"]
    assert "question t2" not in dispatch["instruction"]


def test_default_summary_cap_is_gone_but_an_explicit_cap_still_batches():
    huge = [m for i in range(3) for m in _turn(f"t{i}", size=80_000)]

    unlimited = _plan(huge, threshold_tokens=0, keep_recent=1)
    assert unlimited.status == "dispatch"
    assert unlimited.reason == ""
    assert unlimited.dispatch_input["_compact_compress_count"] == 2
    # The whole replaceable prefix reaches the summarizer: no 300k default cap.
    assert len(unlimited.conversation_text) > 300_000

    capped = _plan(huge, threshold_tokens=0, keep_recent=1, max_summary_chars=200_000)
    assert capped.status == "dispatch"
    assert capped.reason == "batched:1/2"
    assert len(capped.conversation_text) <= 200_000
    assert capped.dispatch_input["_compact_compress_count"] == 1
    assert capped.dispatch_input["_compact_prefix_count"] == 2


# ── contiguous non-system prefix ─────────────────────────────────────────────


def test_middle_summary_and_dynamic_rows_stay_inside_one_contiguous_prefix():
    dynamic = {
        "id": "dyn-1",
        "role": "user",
        "content": "PRIVATE DYNAMIC BODY",
        "_dynamic": True,
        "_meta": {"source_task_id": "t0"},
    }
    middle_summary = _msg(
        "mid-summary", "user", SUMMARY_HEADER + "\n\nMID-SUMMARY-BODY", "compact_summary",
        message_type="summary",
    )
    messages = [*_turn("t0"), dynamic, middle_summary, *_turn("t1"), *_turn("t2")]

    plan = _plan(messages, threshold_tokens=0, keep_recent=2)

    assert plan.status == "dispatch"
    dispatch = plan.dispatch_input
    # Prefix covers t0 + dynamic row + the middle summary, contiguously.
    assert dispatch["_compact_prefix_count"] == 4
    assert dispatch["_compact_boundary_id"] == "mid-summary"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:4])
    assert dispatch["_compact_compress_count"] == 1
    assert "MID-SUMMARY-BODY" in plan.conversation_text
    assert "PRIVATE DYNAMIC BODY" not in plan.conversation_text
    assert "question t1" not in plan.conversation_text


def test_a_kept_segment_inside_the_selected_range_is_never_swallowed():
    middle_summary = _msg(
        "mid-summary", "user", SUMMARY_HEADER + "\n\nMID-SUMMARY-BODY", "compact_summary",
        message_type="summary",
    )
    # t1 is kept, so the range must stop before it even though a middle summary
    # follows it: the replaced range stays contiguous and never swallows t1.
    messages = [*_turn("t0"), *_turn("t1"), middle_summary, *_turn("t2")]
    plan = _plan(messages, threshold_tokens=0, keep_recent=2)

    assert plan.status == "dispatch"
    dispatch = plan.dispatch_input
    assert dispatch["_compact_prefix_count"] == 2
    assert dispatch["_compact_boundary_id"] == "t0-a"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:2])
    assert dispatch["_compact_compress_count"] == 1
    # The kept turn and the unreachable middle summary are left untouched.
    assert "MID-SUMMARY-BODY" not in plan.conversation_text
    assert "question t1" not in plan.conversation_text
    assert messages[2]["content"].startswith("question t1 ")


# ── live step split of the running task ──────────────────────────────────────


def test_over_threshold_running_task_splits_early_complete_steps():
    messages = _running_task(steps=4, size=2_000)

    plan = _plan(
        messages, threshold_tokens=1_000, keep_recent=2, turn_enabled=True,
        usage_tokens=30_000, active_task_id="t1",
    )

    assert plan.status == "dispatch"
    assert plan.reason == "stage:split:1"
    dispatch = plan.dispatch_input
    assert dispatch["_compact_mode"] == "stage"
    assert dispatch["_compact_spans"] == [[1, 5, "t1", ""]]
    # The original user message (index 0) and the two recent steps stay untouched.
    assert dispatch["_compact_prefix_count"] == 5
    assert dispatch["_compact_boundary_id"] == "t1-t1"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:5])
    assert "please do the thing" not in dispatch["instruction"]
    assert "step 0" in dispatch["instruction"] and "step 1" in dispatch["instruction"]
    assert "step 2" not in dispatch["instruction"]


def test_full_mode_step_split_asks_the_write_back_to_preserve_user_inputs():
    messages = _running_task(steps=4, size=2_000)

    plan = _plan(
        messages, threshold_tokens=1_000, keep_recent=2, turn_enabled=False,
        usage_tokens=30_000, active_task_id="t1",
    )

    assert plan.status == "dispatch"
    assert plan.reason == "full:split"
    dispatch = plan.dispatch_input
    assert dispatch["_compact_mode"] == "full"
    assert dispatch["_compact_preserve_users"] is True
    assert "_compact_spans" not in dispatch
    assert dispatch["_compact_prefix_count"] == 5
    assert dispatch["_compact_boundary_id"] == "t1-t1"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:5])
    # Full mode summarizes the whole prefix, so the genuine user input is in the
    # prompt and the write-back is told to keep it.
    assert "please do the thing" in dispatch["instruction"]
    assert "step 2" not in dispatch["instruction"]


def test_stage_combines_chosen_snips_with_one_early_step_span(tmp_path: Path):
    sid = "sess-stage-combined"
    _record(tmp_path, sid, "t1")
    _record(tmp_path, sid, "t2")
    messages = [
        _stub("t0"),
        *_turn("t1", size=2_000),
        *_turn("t2", size=2_000),
        *_running_task(steps=4, size=6_000, task="t3"),
    ]

    plan = _plan(
        messages, target_session_id=sid, threshold_tokens=100_000, keep_recent=1,
        workspace_root=tmp_path, turn_enabled=True, usage_tokens=300_000,
        active_task_id="t3",
    )

    assert plan.status == "dispatch"
    assert plan.reason == "stage:split:3"
    dispatch = plan.dispatch_input
    assert dispatch["_compact_mode"] == "stage"
    spans = dispatch["_compact_spans"]
    # Chosen L2 ranges keep their texts; the already-present stub stays a gap and
    # the running task's early steps are the single empty final span.
    assert spans[0] == [1, 3, "t1", _summary_text("t1")]
    assert spans[1] == [3, 5, "t2", _summary_text("t2")]
    assert spans[2][:3] == [6, 12, "t3"] and spans[2][3] == ""
    assert all(span[0] != 0 for span in spans)
    assert dispatch["_compact_prefix_count"] == 12
    assert dispatch["_compact_compress_count"] == 2
    assert dispatch["_compact_boundary_id"] == "t3-t2"
    assert dispatch["_compact_range_digest"] == compact_range_digest(messages[:12])
    instruction = dispatch["instruction"]
    assert instruction.startswith("=== COMPLETED TASK LOG (read-only, do NOT continue) ===")
    assert "step 0" in instruction and "step 2" in instruction
    assert "step 3" not in instruction
    assert "OLD-STABLE-SUMMARY" not in instruction
    assert "question t1" not in instruction


def test_inflight_step_is_never_split_or_included():
    messages = _running_task(steps=4, inflight=True, size=2_000)
    inflight_assistant_index = next(i for i, m in enumerate(messages) if m["id"] == "t1-a3")

    plan = _plan(
        messages, threshold_tokens=1_000, keep_recent=1, turn_enabled=True,
        usage_tokens=30_000, active_task_id="t1",
    )

    assert plan.status == "dispatch"
    span = plan.dispatch_input["_compact_spans"][-1]
    assert span[0] == 1 and span[1] <= inflight_assistant_index
    # A tool_call without its result stayed out of the span.
    assert "result 2" not in plan.dispatch_input["instruction"]


def test_running_task_below_threshold_is_not_step_split():
    messages = _running_task(steps=4, size=400)

    plan = _plan(
        messages, threshold_tokens=1_000, keep_recent=1, turn_enabled=True,
        usage_tokens=500, active_task_id="t1",
    )

    assert plan.status == "skip"
    assert plan.dispatch_input == {}


def test_manual_long_running_task_needs_enough_complete_steps():
    enough = _running_task(steps=4, size=400)
    plan = _plan(enough, threshold_tokens=0, keep_recent=1, turn_enabled=True)
    assert plan.status == "dispatch"
    assert plan.reason == "stage:split:1"
    span = plan.dispatch_input["_compact_spans"][-1]
    # 3 of 4 steps are early, the newest complete step stays.
    assert span[:3] == [1, 7, "t1"] and span[3] == ""

    short = _running_task(steps=2, size=400)
    plan_short = _plan(short, threshold_tokens=0, keep_recent=1, turn_enabled=True)
    assert plan_short.status == "skip"
    assert plan_short.dispatch_input == {}


def test_step_split_stops_at_a_genuine_user_message():
    messages = _running_task(steps=4, size=2_000)
    # A second genuine user turn inside the same task run must stay unmodified.
    messages.insert(4, _msg("t1-followup", "user", "also please explain", "t1"))

    plan = _plan(
        messages, threshold_tokens=1_000, keep_recent=2, turn_enabled=True,
        usage_tokens=30_000, active_task_id="t1",
    )

    assert plan.status == "dispatch"
    span = plan.dispatch_input["_compact_spans"][-1]
    assert span[0] == 1 and span[1] <= 4
    assert "also please explain" not in plan.dispatch_input["instruction"]
