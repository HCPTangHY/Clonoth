"""Unified compact planner — single entry point for all compact triggers.

Dispatch modes (``dispatch_input['_compact_mode']``)
----------------------------------------------------
``snip``   L2. Replaces the oldest eligible completed whole-task ranges with their
           stored task summaries. ``instruction`` is empty (no LLM call),
           ``_compact_spans`` is a list of ``[start, end, task_id, text]`` with
           half-open indices into the filtered non-system history. Gaps between
           spans — including summaries and snip stubs that are already in history
           — are never part of any span.
``stage``  Live early step split of the running task with turn summaries enabled.
           ``_compact_spans`` holds the chosen L2 ranges (with their texts, when
           L2 alone was not enough) plus ONE final span with empty text that the
           summary returned by ``system.turn_summarizer`` fills.
``full``   L3 prefix summary (the default). Existing dispatch fields, no spans.
           ``_compact_preserve_users`` is set only for the live step split without
           turn summaries, so the write-back keeps genuine user inputs inside the
           replaced prefix.

Every dispatch carries the ordinary exact anchors (``_compact_boundary_id``,
``_compact_boundary_fp``, ``_compact_range_digest``) computed over the original
contiguous non-system prefix up through the final replaced position, plus
``_compact_prefix_count`` = len(that prefix) for branch write-back.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from engine.compact import (
    _format_messages_for_summary,
    _source_task_id_from_message_like,
    compact_message_fingerprint,
    compact_range_digest,
    compute_effective_keep_recent,
    estimate_message_tokens,
    is_snipped_message,
    split_task_segments,
)
from engine.compact_selection import (
    build_snip_stub,
    contiguous_prefix_end,
    estimate_messages_tokens,
    format_stage_log,
    load_completed_task_summaries,
    message_id_of,
    role_of,
    split_snip_candidates,
    split_steps,
    substitute_task_summaries,
    whole_task_ranges,
)

# Why: L2 aims at ~55% of the threshold (one pass is enough), but a plan that ends
# at <=75% is still worth dispatching. How: walk the oldest eligible ranges until the
# target is reached, accept the result under the ceiling. Purpose: stop re-snipping
# on consecutive turns (prefix KV cache) without refusing useful work.
SNIP_TARGET_RATIO = 0.55
SNIP_ACCEPT_RATIO = 0.75

# Manual step split of a running task needs a task that is actually long.
MANUAL_STEP_SPLIT_MIN_STEPS = 2


@dataclass
class CompactPlan:
    status: Literal["dispatch", "skip", "failed"]
    reason: str = ""
    dispatch_input: dict[str, Any] = field(default_factory=dict)
    conversation_text: str = ""
    # 调用者自行使用以下字段
    target_session_id: str = ""
    keep_recent: int = 6


def _skip(reason: str, target_sid: str, keep_recent: int, conversation_text: str = "") -> CompactPlan:
    return CompactPlan(
        status="skip",
        reason=reason,
        conversation_text=conversation_text,
        target_session_id=target_sid,
        keep_recent=keep_recent,
    )


def _anchors(body: list[Any], prefix_end: int) -> tuple[str, str, str]:
    """Return (boundary id, boundary fingerprint, range digest) for one prefix."""
    if prefix_end <= 0 or not body:
        return "", "", ""
    boundary = body[prefix_end - 1]
    return (
        message_id_of(boundary),
        compact_message_fingerprint(boundary),
        compact_range_digest(body[:prefix_end]),
    )


def _span_task_id(body: list[Any], start: int, end: int, preferred: str = "") -> str:
    """Return a task anchor that really occurs inside the span.

    Why: the write-back rejects a span whose task_id is not among its rows. How:
    use the single task id of the range, else the active task when it is present,
    else "". Purpose: never ship an anchor that cannot be validated.
    """
    tids = {_source_task_id_from_message_like(m) for m in body[start:end]}
    tids.discard("")
    tids.discard("compact_summary")
    if len(tids) == 1:
        return next(iter(tids))
    if preferred and preferred in tids:
        return preferred
    return ""


def _dispatch_input(
    *,
    target_sid: str,
    mode: str,
    instruction: str,
    keep_recent: int,
    compress_count: int,
    prefix_count: int,
    threshold_tokens: int,
    boundary_id: str,
    boundary_fp: str,
    range_digest: str,
    spans: list[list[Any]] | None = None,
    preserve_users: bool = False,
) -> dict[str, Any]:
    # [2026-06-06] Why: downstream task routing should not care which compact
    # trigger produced the request. How: build the exact compactor input once
    # here and let each caller only add transport-specific metadata. Purpose:
    # pseudo tools, automatic compact, and API compact share one dispatch shape.
    dispatch_input: dict[str, Any] = {
        "instruction": instruction,
        "_compact_dispatch": True,
        "context_mode": "fresh",
        "_compact_mode": mode,
        "_compact_keep_recent": keep_recent,
        # Why: the entry branch may hold segments that are not merged into the
        # parent yet, so the supervisor cannot re-derive how many leading
        # segments were summarized. How: carry the exact count. Purpose: the
        # applied compaction replaces exactly what the compactor summarized.
        "_compact_compress_count": compress_count,
        "_compact_boundary_id": boundary_id,
        "_compact_boundary_fp": boundary_fp,
        "_compact_range_digest": range_digest,
        "_compact_threshold_tokens": threshold_tokens,
        # Why: branch write-back cannot re-derive how long the replaced prefix was.
        "_compact_prefix_count": max(int(prefix_count), 0),
        "target_session_id": target_sid,
        "_system_task": True,
        "use_context": False,
    }
    if spans is not None:
        dispatch_input["_compact_spans"] = spans
    if preserve_users:
        dispatch_input["_compact_preserve_users"] = True
    return dispatch_input


def _kept_window_start(seg_ranges: list[list[int]], keep: int, total: int) -> int:
    """Return the body index where the kept recent whole turns start."""
    if not seg_ranges or keep <= 0:
        return total
    return seg_ranges[-min(int(keep), len(seg_ranges))][0]


def _select_snip_ranges(
    body: list[Any],
    outer: list[tuple[int, int, str, str]],
    recent: list[tuple[int, int, str, str]],
    *,
    usage: int,
    threshold: int,
) -> tuple[list[tuple[int, int, str, str]], bool]:
    """Pick the oldest eligible ranges to snip; report whether that was enough.

    Manual compaction (threshold 0) snips every eligible range outside the kept
    recent turns. Automatic compaction walks the outer ranges first, then older
    turns inside the kept window, stopping at the target ratio; the result is
    accepted while it is at or below the ceiling.
    """
    if threshold <= 0:
        return list(outer), True

    target = int(threshold * SNIP_TARGET_RATIO)
    ceiling = int(threshold * SNIP_ACCEPT_RATIO)
    projected = usage
    chosen: list[tuple[int, int, str, str]] = []
    for cand in [*outer, *recent]:
        start, end, tid, text = cand
        saved = estimate_messages_tokens(body[start:end])
        added = estimate_message_tokens(build_snip_stub(tid, text))
        if saved <= added:
            # Snipping a range that does not shrink the context only churns the prefix.
            continue
        chosen.append(cand)
        projected += added - saved
        if projected <= target:
            break
    return chosen, bool(chosen) and projected <= ceiling


def _step_split_run(
    body: list[Any],
    seg_indices: list[int],
    *,
    usage: int,
    threshold: int,
    keep_recent: int,
    max_chars: int,
    render_fn: Any,
) -> tuple[int, int] | None:
    """Pick one contiguous run of early complete steps of the running task.

    Why: a running task that dominates the context has no whole completed turn to
    summarize, but its early steps are finished work. How: group the segment into
    steps, keep the recent complete steps, take the longest contiguous early run
    (never crossing a genuine user message, never splitting a tool_call/result
    pair, stopping at an inflight step). Purpose: several passes shrink the task
    while already-written summaries stay untouched.
    """
    complete = split_steps(body, seg_indices)
    if len(complete) < 2:
        return None  # Always keep the most recent completed step.
    if threshold > 0 and usage <= threshold:
        # Under no pressure: only a manual compact of a long task may split steps.
        return None
    keep_steps = min(max(int(keep_recent), 1), len(complete) - 1)
    splittable = complete[:-keep_steps]
    if not splittable or splittable[0]['interrupted']:
        return None
    if threshold <= 0 and len(splittable) < MANUAL_STEP_SPLIT_MIN_STEPS:
        return None

    target = int(threshold * SNIP_TARGET_RATIO) if threshold > 0 else 0
    stub_tokens = estimate_message_tokens(build_snip_stub("", ""))
    run_start = splittable[0]["start"]
    run_end = splittable[0]["end"]
    released = estimate_messages_tokens(body[run_start:run_end])
    for step in splittable[1:]:
        if step['interrupted'] or step['start'] != run_end:
            # A genuine user message or another gap sits between the steps.
            break
        if max_chars > 0 and len(render_fn(run_start, step["end"])) > max_chars:
            break
        released += estimate_messages_tokens(body[run_end:step['end']])
        run_end = step['end']
        if threshold > 0 and usage - released + stub_tokens <= target:
            break
    if max_chars > 0 and len(render_fn(run_start, run_end)) > max_chars:
        return None
    return run_start, run_end


async def prepare_compaction(
    messages: list[dict[str, Any]],
    target_session_id: str,
    node_id: str,
    keep_recent: int = 6,
    threshold_tokens: int = 0,
    max_summary_chars: int = 0,
    workspace_root: Any = None,
    turn_enabled: bool = False,
    usage_tokens: int = 0,
    active_task_id: str = "",
) -> CompactPlan:
    """从消息列表准备 compact 计划。不依赖 LoopState。

    返回 CompactPlan：
    - status='dispatch': 需要 dispatch（L2 snip / step split stage / L3 full）
    - status='skip': 无需压缩（无可压缩内容）
    - status='failed': 出错
    """
    try:
        safe_keep_recent = max(int(keep_recent), 1)
    except (TypeError, ValueError):
        safe_keep_recent = 6
    try:
        safe_threshold_tokens = max(int(threshold_tokens), 0)
    except (TypeError, ValueError):
        safe_threshold_tokens = 0
    try:
        # Only an explicit positive cap requests whole-segment batching.
        safe_max_summary_chars = max(int(max_summary_chars), 0)
    except (TypeError, ValueError):
        safe_max_summary_chars = 0
    try:
        safe_usage_tokens = max(int(usage_tokens), 0)
    except (TypeError, ValueError):
        safe_usage_tokens = 0

    turn_mode = bool(turn_enabled)
    active_tid = str(active_task_id or "").strip()
    target_sid = str(target_session_id or "").strip()

    try:
        # [2026-06-14] Why: the compactor was receiving the ENTIRE conversation
        # including keep_recent segments that will be kept verbatim, wasting tokens
        # and producing redundant summaries. How: split conversation into task
        # segments first, only send segments[:-keep_recent] to the compactor.
        # Purpose: compactor only summarizes what will actually be replaced.
        # Every span index is into this non-system view.
        body = [m for m in messages if role_of(m) != "system"]

        # Split into prefix_msgs (old compact_summary + snipped stubs) and real task segments
        prefix_msgs, segments = split_task_segments(body)
        snipped_in_prefix = sum(1 for m in prefix_msgs if is_snipped_message(m))
        index_of = {id(m): i for i, m in enumerate(body)}
        seg_ranges = [[index_of[id(m)] for m in seg] for seg in segments]
        if not active_tid and body and node_id != 'api':
            active_tid = _source_task_id_from_message_like(body[-1])
        usage = safe_usage_tokens or sum(estimate_message_tokens(m) for m in messages)

        effective_keep_recent = compute_effective_keep_recent(
            segments,
            keep_recent=safe_keep_recent,
            threshold_tokens=safe_threshold_tokens,
            prefix_msgs=prefix_msgs,
        )
        compressible = segments[:-effective_keep_recent] if len(segments) > effective_keep_recent else []

        # ------------------------------------------------------------------
        #  L2 — snip completed whole turns with their stored task summaries
        # ------------------------------------------------------------------
        snip_candidates: list[tuple[int, int, str, str]] = []
        chosen_snips: list[tuple[int, int, str, str]] = []
        if turn_mode:
            summaries = load_completed_task_summaries(workspace_root, target_sid)
            if summaries:
                outer, recent = split_snip_candidates(
                    whole_task_ranges(body),
                    summaries,
                    active_task_id=active_tid,
                    kept_start=_kept_window_start(seg_ranges, effective_keep_recent, len(body)),
                    last_turn_start=_kept_window_start(seg_ranges, 1, len(body)),
                )
                snip_candidates = outer + recent
                chosen_snips, sufficient = _select_snip_ranges(
                    body, outer, recent, usage=usage, threshold=safe_threshold_tokens,
                )
                if chosen_snips and sufficient:
                    spans = [[start, end, tid, text] for (start, end, tid, text) in chosen_snips]
                    prefix_end = max(end for (_, end, _, _) in chosen_snips)
                    boundary_id, boundary_fp, range_digest = _anchors(body, prefix_end)
                    dispatch = _dispatch_input(
                        target_sid=target_sid,
                        mode="snip",
                        instruction="",
                        keep_recent=effective_keep_recent,
                        compress_count=sum(1 for r in seg_ranges if r and max(r) < prefix_end),
                        prefix_count=prefix_end,
                        threshold_tokens=safe_threshold_tokens,
                        boundary_id=boundary_id,
                        boundary_fp=boundary_fp,
                        range_digest=range_digest,
                        spans=spans,
                    )
                    return CompactPlan(
                        status="dispatch",
                        reason=f"snip:{len(spans)}",
                        dispatch_input=dispatch,
                        conversation_text="",
                        target_session_id=target_sid,
                        keep_recent=effective_keep_recent,
                    )

        def _l3_messages(start: int, end: int) -> list[Any]:
            # Why: when L2 cannot be applied its summary texts are still the cheapest
            # accurate description of those turns. How: swap those ranges for their
            # summary text in the L3 input only. Purpose: shrink the prompt without
            # touching durable history.
            if snip_candidates:
                return substitute_task_summaries(body, start, end, snip_candidates)
            return body[start:end]

        # ------------------------------------------------------------------
        #  Live step split — the running task dominates the context
        # ------------------------------------------------------------------
        if seg_ranges and active_tid and active_tid == _source_task_id_from_message_like(body[seg_ranges[-1][-1]]):
            active_tokens = estimate_messages_tokens(
                body[seg_ranges[-1][0]:seg_ranges[-1][-1] + 1]
            )
            total_tokens = sum(estimate_message_tokens(m) for m in body)
            dominant = active_tokens * 2 >= total_tokens
            step_run = None
            if dominant:
                step_run = _step_split_run(
                    body,
                    seg_ranges[-1],
                    usage=usage,
                    threshold=safe_threshold_tokens,
                    keep_recent=safe_keep_recent,
                    max_chars=safe_max_summary_chars,
                    render_fn=(
                        (lambda s, e: format_stage_log(body[s:e])) if turn_mode
                        else (lambda s, e: _format_messages_for_summary(body[s:e], max_message_chars=0))
                    ),
                )
            if step_run is not None:
                run_start, run_end = step_run
                boundary_id, boundary_fp, range_digest = _anchors(body, run_end)
                compress_count = sum(1 for r in seg_ranges if r and max(r) < run_end)
                if turn_mode:
                    # Chosen L2 ranges keep their texts; already-present stubs stay gaps.
                    spans = [[start, end, tid, text] for (start, end, tid, text) in chosen_snips]
                    spans.append([
                        run_start, run_end, _span_task_id(body, run_start, run_end, active_tid), "",
                    ])
                    instruction = format_stage_log(_l3_messages(run_start, run_end))
                    mode, reason, preserve_users = "stage", f"stage:split:{len(spans)}", False
                else:
                    spans = None
                    instruction = _format_messages_for_summary(
                        _l3_messages(0, run_end), max_message_chars=0
                    )
                    mode, reason, preserve_users = "full", "full:split", True
                if instruction.strip():
                    dispatch = _dispatch_input(
                        target_sid=target_sid,
                        mode=mode,
                        instruction=instruction,
                        keep_recent=effective_keep_recent,
                        compress_count=compress_count,
                        prefix_count=run_end,
                        threshold_tokens=safe_threshold_tokens,
                        boundary_id=boundary_id,
                        boundary_fp=boundary_fp,
                        range_digest=range_digest,
                        spans=spans,
                        preserve_users=preserve_users,
                    )
                    return CompactPlan(
                        status="dispatch",
                        reason=reason,
                        dispatch_input=dispatch,
                        conversation_text=instruction,
                        target_session_id=target_sid,
                        keep_recent=effective_keep_recent,
                    )

        if len(segments) <= 1 and snipped_in_prefix == 0:
            return _skip(
                f"only {len(segments)} real segments, nothing to compress",
                target_sid, safe_keep_recent,
            )
        if len(segments) <= effective_keep_recent and snipped_in_prefix == 0:
            return _skip(
                f"only {len(segments)} segments, effective_keep_recent={effective_keep_recent}",
                target_sid, effective_keep_recent,
            )

        # ------------------------------------------------------------------
        #  L3 — one contiguous replaceable prefix
        # ------------------------------------------------------------------
        # [2026-12-21] Why: the old implementation tail-sliced the formatted
        # transcript when it exceeded max_summary_chars, which dropped the opening
        # old summary and the oldest unsummarized messages while write-back still
        # deleted every compressible segment. How: always keep the complete
        # replaceable prefix and add whole leading segments until the formatted
        # input would exceed max_summary_chars; never truncate a message body.
        # Purpose: the summarized range is exactly what the model saw, and
        # anything that did not fit stays untouched.
        _max_chars = safe_max_summary_chars
        _separator = "\n\n---\n\n"
        prefix_text = (
            _format_messages_for_summary(prefix_msgs, max_message_chars=0)
            if _max_chars and prefix_msgs else ""
        )
        if _max_chars > 0 and len(prefix_text) > _max_chars:
            return _skip(
                f"too_large:prefix:{len(prefix_text)}/{_max_chars}",
                target_sid, effective_keep_recent,
            )

        batch_segments: list[list[dict[str, Any]]] = []
        _used_chars = len(prefix_text)
        _has_text = bool(prefix_text)
        for seg in compressible:
            # Without an explicit cap, render the selected prefix only once below.
            seg_text = _format_messages_for_summary(seg) if _max_chars else ''
            if seg_text:
                _needed = len(seg_text) + (len(_separator) if _has_text else 0)
                if _used_chars + _needed > _max_chars:
                    # Whole replaceable segments only: stop at the first segment
                    # that does not fit so the replaced range stays contiguous.
                    break
                _used_chars += _needed
                _has_text = True
            batch_segments.append(seg)

        if compressible and not batch_segments:
            first_len = len(
                _format_messages_for_summary(compressible[0], max_message_chars=0)
            )
            return _skip(
                f"too_large:segment:{first_len}/{_max_chars}",
                target_sid, effective_keep_recent,
            )

        def _rebuild(segs: list[list[Any]]) -> tuple[int, list[list[Any]], str]:
            # [2026-12-22] Why: a middle summary/stub used to make the replaced range
            # non-contiguous (prefix_msgs + leading segments), which broke the
            # write-back digest. How: bound the range to the longest contiguous
            # non-system prefix. Purpose: anchors describe exactly the prefix the
            # write-back replaces.
            selected = {id(m) for m in prefix_msgs}
            for seg in segs:
                selected.update(id(m) for m in seg)
            end = contiguous_prefix_end(body, selected)
            if end <= 0:
                return 0, [], ""
            kept = [seg for seg in segs if all(index_of[id(m)] < end for m in seg)]
            return end, kept, _format_messages_for_summary(_l3_messages(0, end), max_message_chars=0)

        prefix_end, batch_segments, conversation_text = _rebuild(batch_segments)
        # Defensive: if combined formatting exceeds the budget for any reason,
        # drop complete trailing segments instead of slicing the text.
        while _max_chars > 0 and len(conversation_text) > _max_chars and batch_segments:
            batch_segments = batch_segments[:-1]
            prefix_end, batch_segments, conversation_text = _rebuild(batch_segments)
        if _max_chars > 0 and len(conversation_text) > _max_chars:
            return _skip(
                f"too_large:prefix:{len(conversation_text)}/{_max_chars}",
                target_sid, effective_keep_recent,
            )

        reason = ""
        if compressible and len(batch_segments) < len(compressible):
            reason = f"batched:{len(batch_segments)}/{len(compressible)}"

        if prefix_end <= 0 or not conversation_text.strip():
            return _skip("no compressible content", target_sid, safe_keep_recent, conversation_text)

        boundary_id, boundary_fp, range_digest = _anchors(body, prefix_end)
        dispatch = _dispatch_input(
            target_sid=target_sid,
            mode="full",
            instruction=conversation_text,
            keep_recent=effective_keep_recent,
            compress_count=sum(1 for r in seg_ranges if r and max(r) < prefix_end),
            prefix_count=prefix_end,
            threshold_tokens=safe_threshold_tokens,
            boundary_id=boundary_id,
            boundary_fp=boundary_fp,
            range_digest=range_digest,
        )
        return CompactPlan(
            status="dispatch",
            reason=reason,
            dispatch_input=dispatch,
            conversation_text=conversation_text,
            target_session_id=target_sid,
            keep_recent=effective_keep_recent,
        )
    except Exception as exc:
        return CompactPlan(
            status="failed",
            reason=str(exc),
            target_session_id=target_sid,
            keep_recent=safe_keep_recent,
        )
