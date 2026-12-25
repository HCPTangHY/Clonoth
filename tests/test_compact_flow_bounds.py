"""Boundary regressions for the shared compact planner (engine/compact_flow.py).

Focus: oversized transcripts must never lose the opening old summary or the
oldest unsummarized history through a tail slice, and the dispatch anchors must
describe exactly the range that was sent to the summarizer.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.compact import compact_message_fingerprint, compact_range_digest
from engine.compact_flow import prepare_compaction

SUMMARY_HEADER = (
    "[Below is a structured summary of the previous conversation; "
    "the original context has been compacted]"
)


def _msg(mid: str, role: str, content: str, task: str, **extra):
    message = {
        "role": role,
        "content": content,
        "_meta": {"source_task_id": task},
    }
    if mid:
        message["id"] = mid
    message.update(extra)
    return message


def _segment(task: str, size: int = 200, marker: str = "") -> list[dict]:
    return [
        _msg(f"{task}-u", "user", f"{marker}user {task} " + "u" * size, task,
             message_type="user_input"),
        _msg(f"{task}-a", "assistant", f"{marker}answer {task} " + "a" * size, task),
    ]


def _old_summary(body_chars: int = 21000, sentinel: str = "OLD-SUMMARY-TAIL-SENTINEL"):
    return _msg(
        "old-summary",
        "user",
        SUMMARY_HEADER + "\n\n" + "S" * body_chars + sentinel,
        "compact_summary",
        message_type="summary",
    )


def _plan(messages, **kwargs):
    return asyncio.run(
        prepare_compaction(messages, "sid-test", "node-test", **kwargs)
    )


def test_long_old_summary_tail_survives_default_budget():
    """Total < 300k: the 21k old summary (past the old 20k per-message cap)
    must reach the summarizer intact, including its tail sentinel."""
    old = _old_summary()
    segs = [_segment("t1"), _segment("t2"), _segment("t3")]
    messages = [old, *segs[0], *segs[1], *segs[2]]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0)

    assert plan.status == "dispatch"
    assert plan.reason == ""
    assert "OLD-SUMMARY-TAIL-SENTINEL" in plan.conversation_text
    assert "OLD-SUMMARY-TAIL-SENTINEL" in plan.dispatch_input["instruction"]
    # t3 is kept verbatim; t1 and t2 are part of the summarized range.
    assert "user t1" in plan.conversation_text
    assert "user t2" in plan.conversation_text
    assert "user t3" not in plan.conversation_text
    assert plan.dispatch_input["_compact_compress_count"] == 2

    expected_range = [old, *segs[0], *segs[1]]
    assert plan.dispatch_input["_compact_boundary_id"] == "t2-a"
    assert plan.dispatch_input["_compact_range_digest"] == compact_range_digest(expected_range)


def test_oversized_input_batches_whole_leading_segments_without_tail_slice():
    old = _old_summary(body_chars=25000)
    segs = [_segment(f"t{i}", size=60000, marker=f"SEG{i} ") for i in range(1, 5)]
    messages = [old]
    for seg in segs:
        messages.extend(seg)

    # prefix (~25k) + t1 (~120k) + separators fits in 150k; t2 does not.
    plan = _plan(
        messages,
        keep_recent=1,
        threshold_tokens=0,
        max_summary_chars=150_000,
    )

    assert plan.status == "dispatch"
    assert plan.reason == "batched:1/3"
    assert len(plan.conversation_text) <= 150_000
    # Opening old summary is never cut from the front.
    assert plan.conversation_text.lstrip().startswith("=== TASK [compact_summary] ===")
    assert "OLD-SUMMARY-TAIL-SENTINEL" in plan.conversation_text
    assert "SEG1 " in plan.conversation_text
    # Later segments were not sent, so they must not be part of the anchors.
    assert "SEG2 " not in plan.conversation_text
    assert "SEG3 " not in plan.conversation_text
    assert plan.dispatch_input["_compact_compress_count"] == 1
    assert plan.dispatch_input["_compact_boundary_id"] == "t1-a"
    expected_range = [old, *segs[0]]
    assert plan.dispatch_input["_compact_boundary_fp"] == compact_message_fingerprint(segs[0][-1])
    assert plan.dispatch_input["_compact_range_digest"] == compact_range_digest(expected_range)


def test_first_compressible_segment_alone_too_large_is_safe_skip():
    old = _old_summary(body_chars=500)
    huge = _segment("t1", size=100_000, marker="HUGE ")
    tail = _segment("t2", size=100)
    messages = [old, *huge, *tail]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0, max_summary_chars=60_000)

    assert plan.status == "skip"
    assert plan.reason.startswith("too_large:segment:")
    assert plan.dispatch_input == {}
    assert plan.conversation_text == ""


def test_old_summary_larger_than_budget_is_safe_skip():
    old = _old_summary(body_chars=150_000)
    segs = [_segment("t1"), _segment("t2")]
    messages = [old, *segs[0], *segs[1]]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0, max_summary_chars=100_000)

    assert plan.status == "skip"
    assert plan.reason.startswith("too_large:prefix:")
    assert plan.dispatch_input == {}


def test_compact_batch_still_dispatches_when_everything_fits():
    segs = [_segment("t1"), _segment("t2"), _segment("t3")]
    messages = [*segs[0], *segs[1], *segs[2]]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0)

    assert plan.status == "dispatch"
    assert plan.reason == ""
    assert plan.dispatch_input["_compact_compress_count"] == 2
    assert plan.dispatch_input["_compact_boundary_id"] == "t2-a"
    assert plan.dispatch_input["_compact_range_digest"] == compact_range_digest(segs[0] + segs[1])
    assert "user t1" in plan.conversation_text
    assert "user t2" in plan.conversation_text
    assert "user t3" not in plan.conversation_text


def test_zero_max_summary_chars_keeps_legacy_unlimited_batching():
    segs = [_segment(f"t{i}", size=40_000, marker=f"S{i} ") for i in range(1, 4)]
    messages = [*segs[0], *segs[1], *segs[2]]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0, max_summary_chars=0)

    assert plan.status == "dispatch"
    assert plan.reason == ""
    assert plan.dispatch_input["_compact_compress_count"] == 2
    assert "S1 " in plan.conversation_text and "S2 " in plan.conversation_text


def test_prefix_only_range_anchors_on_prefix_and_keeps_real_segments():
    old = _old_summary(body_chars=500)
    snipped = _msg(
        "old-snip",
        "user",
        "[Task summary — original messages snipped] earlier task",
        "oldtask",
    )
    seg = _segment("t1")
    messages = [old, snipped, *seg]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0)

    assert plan.status == "dispatch"
    assert plan.reason == ""
    assert plan.dispatch_input["_compact_compress_count"] == 0
    assert plan.dispatch_input["_compact_boundary_id"] == "old-snip"
    expected_range = [old, snipped]
    assert plan.dispatch_input["_compact_range_digest"] == compact_range_digest(expected_range)
    # Real segment stays out of the summarized range / summary input.
    assert "user t1" not in plan.conversation_text
    assert "oldtask" in plan.conversation_text


def test_missing_message_ids_still_emit_fingerprint_anchor():
    segs = [_segment("t1"), _segment("t2"), _segment("t3")]
    for seg in segs[:2]:
        for message in seg:
            message.pop("id", None)
    messages = [*segs[0], *segs[1], *segs[2]]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0)

    assert plan.status == "dispatch"
    assert plan.dispatch_input["_compact_boundary_id"] == ""
    assert plan.dispatch_input["_compact_boundary_fp"] == compact_message_fingerprint(segs[1][-1])
    assert plan.dispatch_input["_compact_range_digest"] == compact_range_digest(segs[0] + segs[1])


def test_dynamic_rows_are_kept_in_range_but_omitted_from_summary_text():
    dynamic = {
        "id": "dyn-1",
        "role": "user",
        "content": "PRIVATE DYNAMIC BODY MUST NOT BE SUMMARIZED",
        "_dynamic": True,
        "_meta": {"source_task_id": "t1"},
    }
    seg1 = [dynamic, *_segment("t1")]
    seg2 = _segment("t2")
    messages = [*seg1, *seg2]

    plan = _plan(messages, keep_recent=1, threshold_tokens=0)

    assert plan.status == "dispatch"
    assert "PRIVATE DYNAMIC BODY MUST NOT BE SUMMARIZED" not in plan.conversation_text
    # The dynamic row is still inside the exact replaced range.
    assert plan.dispatch_input["_compact_compress_count"] == 1
    assert plan.dispatch_input["_compact_boundary_id"] == "t1-a"
    assert plan.dispatch_input["_compact_range_digest"] == compact_range_digest(seg1)
