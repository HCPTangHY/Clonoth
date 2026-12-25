"""Offline checks for the compact-input overflow budget helpers and fallback.

Covers:
  * engine/compact_budget.py — fit_turn_log, overflow detection, node predicate
    and transcript shrinking (summary protection / drop order / size limit).
  * engine/inference/llm_call.py — bounded shrink-and-retry for
    system.compactor / system.turn_summarizer, the compact_input_overflow
    error marker, and the guarantee that stored history is never mutated.

Run: python -B -m pytest -p no:cacheprovider tests/test_compact_budget.py
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from engine.compact_budget import (
    CONTEXT_OVERFLOW_MARKER,
    MIN_INSTRUCTION_CHARS,
    fit_turn_log,
    is_compact_budget_node,
    is_context_overflow_error,
    next_shrink_limit,
    shrink_instruction_text,
    shrink_task_instruction,
)
from engine.hooks.types import HookResult
from engine.inference import llm_call
from engine.inference.loop_state import _LoopState
from engine.node import Node
from providers.base import ProviderResponse

SUMMARY_HEADER_ZH = "[以下是之前对话的结构化摘要，原始上下文已被压缩]"


# ---------------------------------------------------------------------------
#  fit_turn_log
# ---------------------------------------------------------------------------

def test_fit_turn_log_under_limit_is_verbatim_blocks_without_header():
    parts = [("user", "hello there"), ("assistant", "did the thing [delivered via finish] done")]
    out = fit_turn_log(parts, limit=30000)
    assert out == (
        "<log_user>\nhello there\n</log_user>\n\n"
        "<log_assistant>\ndid the thing [delivered via finish] done\n</log_assistant>"
    )
    assert "COMPLETED TASK LOG" not in out and "END OF LOG" not in out


def test_fit_turn_log_roles_are_normalized_and_empty_input_is_empty():
    assert fit_turn_log([]) == ""
    out = fit_turn_log([("Tool Call", "x")], limit=100)
    assert out == "<log_tool_call>\nx\n</log_tool_call>"


def test_fit_turn_log_drops_oldest_tool_logs_first_and_keeps_user_deliveries():
    parts = [("user", "the real request")]
    for index in range(6):
        parts.append(("tool", f"tool-{index} " + "z" * 900))
        parts.append(("assistant", f"step {index} narration"))
    parts.append(("assistant", "FINAL DELIVERY [delivered via finish] " + "y" * 400))
    full = fit_turn_log(parts, limit=10 ** 7)
    limit = len(full) // 2
    out = fit_turn_log(parts, limit=limit)

    assert len(out) <= limit
    assert "<log_user>\nthe real request\n</log_user>" in out
    assert "FINAL DELIVERY" in out and "y" * 400 in out
    # The oldest tool log disappears before any newer tool log does.
    dropped = [i for i in range(6) if f"tool-{i}" not in out]
    kept = [i for i in range(6) if f"tool-{i}" in out]
    assert dropped and kept and max(dropped) < min(kept)
    assert len(out) < len(full)


def test_fit_turn_log_preserves_head_and_tail_of_one_oversized_block():
    text = "HEAD-MARKER " + "m" * 5000 + " TAIL-MARKER"
    out = fit_turn_log([("assistant", text)], limit=500)
    assert len(out) <= 500
    assert out.startswith("<log_assistant>\nHEAD-MARKER")
    assert out.endswith("TAIL-MARKER\n</log_assistant>")
    assert "truncated" in out


def test_fit_turn_log_zero_limit_means_unlimited():
    parts = [("user", "a" * 4000)]
    assert fit_turn_log(parts, limit=0) == fit_turn_log(parts, limit=10 ** 7)


# ---------------------------------------------------------------------------
#  Overflow detection / node predicate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("response, expected", [
    (ProviderResponse(ok=False, status_code=413, error="payload"), True),
    (ProviderResponse(ok=False, status_code=400, error="maximum context length is 128000"), True),
    (ProviderResponse(ok=False, status_code=200, error="upstream error: context_length_exceeded"), True),
    (ProviderResponse(ok=False, status_code=500, error="service unavailable"), False),
    (ProviderResponse(ok=False, status_code=429, error='token limit per minute exceeded'), False),
    (ProviderResponse(ok=False, status_code=0, error="connect error"), False),
    (ProviderResponse(ok=False, status_code=400, error="invalid api key"), False),
    (ProviderResponse(ok=True, text="fine"), False),
    (None, False),
])
def test_is_context_overflow_error(response, expected):
    assert is_context_overflow_error(response) is expected


def test_is_compact_budget_node_identifies_only_system_maintenance_nodes():
    assert is_compact_budget_node("system.compactor")
    assert is_compact_budget_node("system.turn_summarizer")
    assert not is_compact_budget_node("worker")
    assert not is_compact_budget_node("")
    cfg = {"engine": {"turn_summary": {"node_id": "system.custom_summary"}}}
    assert is_compact_budget_node("system.custom_summary", cfg)
    assert not is_compact_budget_node("system.custom_summary", {})


# ---------------------------------------------------------------------------
#  Transcript shrinking
# ---------------------------------------------------------------------------

def transcript(sections=2, tool_size=4000):
    blocks = [
        "=== TASK [compact_summary] ===",
        "[user]\n" + SUMMARY_HEADER_ZH + "\nSUMMARY-BODY " + "s" * 1200,
    ]
    for index in range(sections):
        blocks.append(f"=== TASK [t-{index}] ===")
        blocks.append(f"[user]\nUSER-REQUEST-{index} " + "u" * 300)
        blocks.append(f"[tool]\nTOOL-LOG-{index} " + "t" * tool_size)
        blocks.append(f"[assistant]\nASSISTANT-{index} narration")
    blocks.append("[assistant]\nFINAL-ANSWER [delivered via finish] " + "a" * 300)
    return "\n\n---\n\n".join(blocks)


def test_shrink_instruction_text_protects_previous_summary_and_drops_old_tool_first():
    text = transcript()
    out = shrink_instruction_text(text, 7000)
    assert len(out) <= 7000
    assert "=== TASK [compact_summary] ===" in out
    assert SUMMARY_HEADER_ZH in out and "SUMMARY-BODY" in out
    assert "TOOL-LOG-0" not in out            # oldest tool log goes first
    assert "TOOL-LOG-1" in out                # newer tool log survives
    assert "USER-REQUEST-0" in out and "USER-REQUEST-1" in out
    assert "ASSISTANT-0 narration" in out
    assert "FINAL-ANSWER [delivered via finish]" in out
    assert "omitted" in out                   # the model can see content vanished
    # A tighter budget keeps dropping the oldest history, never the summary.
    tighter = shrink_instruction_text(text, 2200)
    assert len(tighter) <= 2200
    assert "SUMMARY-BODY" in tighter and SUMMARY_HEADER_ZH in tighter
    assert "FINAL-ANSWER" in tighter
    assert "TOOL-LOG-1" not in tighter
    assert "USER-REQUEST-0" not in tighter     # oldest user request goes last


def test_shrink_instruction_text_protects_legacy_summary_header_without_section():
    legacy = (
        "[user]\n" + SUMMARY_HEADER_ZH + "\nLEGACY-SUMMARY " + "l" * 800
        + "\n\n---\n\n[tool]\nANCIENT-TOOL " + "x" * 6000
        + "\n\n---\n\n[user]\nKEEP-REQUEST"
    )
    out = shrink_instruction_text(legacy, 1200)
    assert "LEGACY-SUMMARY" in out and SUMMARY_HEADER_ZH in out
    assert "KEEP-REQUEST" in out
    assert "ANCIENT-TOOL" not in out


def test_shrink_instruction_text_never_cuts_protected_summary():
    only_summary = "=== TASK [compact_summary] ===\n\n---\n\n[user]\n" + SUMMARY_HEADER_ZH + "\n" + "B" * 9000
    out = shrink_instruction_text(only_summary, 1000)
    assert out == only_summary


def test_single_legacy_summary_with_blank_lines_is_not_cut():
    text = '[user]\n' + SUMMARY_HEADER_ZH + '\n\n' + 'section\n\n' * 1000
    assert shrink_instruction_text(text, 1000) == text


def test_next_shrink_limit_halves_with_a_floor():
    assert next_shrink_limit(100_000) == 50_000
    assert next_shrink_limit(MIN_INSTRUCTION_CHARS * 2) == MIN_INSTRUCTION_CHARS
    assert next_shrink_limit(10) == MIN_INSTRUCTION_CHARS


def test_shrink_task_instruction_only_touches_largest_user_message():
    instruction = transcript()
    messages = [
        {"role": "system", "content": "S" * 5000},
        {"role": "user", "content": "small talk"},
        {"role": "assistant", "content": "A" * 9000},
        {"role": "user", "content": instruction},
        {"role": "tool", "content": "T" * 9000},
    ]
    before, after = shrink_task_instruction(messages)
    assert before == len(instruction) and 0 < after < before
    assert len(messages[3]["content"]) == after
    assert messages[0]["content"] == "S" * 5000
    assert messages[1]["content"] == "small talk"
    assert messages[2]["content"] == "A" * 9000
    assert messages[4]["content"] == "T" * 9000


def test_real_transcript_keeps_full_delivery_and_shrinks_user_role_tool_logs():
    from engine.compact import _format_messages_for_summary

    rows = [
        {'role': 'user', 'content': 'ORIGINAL REQUEST'},
        {'role': 'user', 'message_type': 'tool_result', 'content': 'TOOL PAYLOAD ' + 'x' * 20000},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'name': 'finish', 'arguments': {'text': 'a' * 6000 + ' END DELIVERY'}},
        ]},
    ]
    text = _format_messages_for_summary(rows)
    assert 'a' * 6000 + ' END DELIVERY' in text
    dynamic = {'role': 'user', '_meta': {'message_type': 'dynamic_context'}, 'content': 'd' * 50000}
    request = [{'role': 'user', 'content': text}, dynamic]
    before, after = shrink_task_instruction(request)
    assert before == len(text) and after < before
    assert len(dynamic['content']) == 50000
    assert 'TOOL PAYLOAD' not in request[0]['content']
    assert 'ORIGINAL REQUEST' in request[0]['content'] and 'END DELIVERY' in request[0]['content']


def test_shrink_task_instruction_reports_no_progress_when_nothing_is_large():
    messages = [{"role": "user", "content": "small"}]
    assert shrink_task_instruction(messages) == (0, 0)
    assert messages == [{"role": "user", "content": "small"}]


# ---------------------------------------------------------------------------
#  llm_call integration
# ---------------------------------------------------------------------------

class FakeProvider:
    name = "fake"
    model = "fake-model"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def chat(self, *, messages, **kwargs):
        self.calls.append(messages)
        return self.responses.pop(0)

    async def chat_stream(self, *, messages, **kwargs):  # pragma: no cover
        self.calls.append(messages)
        return self.responses.pop(0)


def make_ls(node_id, messages, responses, retry_max=0):
    rctx = SimpleNamespace(
        workspace_root=None, workspace=None, task_id="task", session_id="session",
        begin_llm_request=lambda: "request",
        emit_event=AsyncMock(), check_cancelled=AsyncMock(return_value=False),
        check_preempted=AsyncMock(return_value={}),
    )
    provider = FakeProvider(responses)
    ls = _LoopState(
        rctx=rctx, node=Node(id=node_id, type="ai", tool_mode="native"),
        provider=provider, registry=SimpleNamespace(), run_id="run", context_ref="",
        runtime_cfg={}, streaming=False, system_prompt=[], is_block_mode=False,
        openai_tools=[], history=[], collected_attachments=[], tool_produced_attachments=[],
        messages=messages, formatter=None, use_stream=False, retry_max=retry_max,
    )
    return ls


def run_llm_call(ls):
    hooks = AsyncMock(return_value=HookResult())
    with patch.object(llm_call.hook_registry, "afire", new=hooks):
        response = asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    return response, hooks


def overflow_events(ls):
    return [
        call.args[1] for call in ls.rctx.emit_event.await_args_list
        if call.args[0] == "compact_input_overflow"
    ]


def test_compactor_413_shrinks_instruction_and_recovers():
    instruction = transcript()
    ls = make_ls(
        "system.compactor",
        [{"role": "user", "content": instruction}],
        [
            ProviderResponse(ok=False, status_code=413, error="payload too large"),
            ProviderResponse(ok=False, status_code=413, error="payload too large"),
            ProviderResponse(ok=True, text="summary ok"),
        ],
    )
    response, hooks = run_llm_call(ls)

    assert response.ok and response.text == "summary ok"
    assert len(ls.provider.calls) == 3
    first, second, third = (call[0]["content"] for call in ls.provider.calls)
    assert len(first) == len(instruction)             # attempt 1 is the full input
    assert len(second) < len(first) and len(third) <= len(second)
    # First shrink: the tool logs go first, both user requests survive.
    assert "compact_summary" in second and SUMMARY_HEADER_ZH in second
    assert "TOOL-LOG-0" not in second and "TOOL-LOG-1" not in second
    assert "USER-REQUEST-0" in second and "USER-REQUEST-1" in second
    assert "FINAL-ANSWER" in second
    # Second shrink: summary + final delivery still protected.
    assert "compact_summary" in third and SUMMARY_HEADER_ZH in third
    assert "FINAL-ANSWER" in third
    # Stored history is untouched: only the request copy was shrunk.
    assert ls.messages == [{"role": "user", "content": instruction}]
    assert ls.request_history[0]["content"] == third
    # No second prepare_request_history round (no hook re-fire, no store writes).
    assert hooks.await_count == 1
    events = overflow_events(ls)
    assert [event["attempt"] for event in events] == [1, 2]
    assert events[0]["before_chars"] == len(instruction)
    assert all(event["node_id"] == "system.compactor" for event in events)


def test_compactor_exhausted_overflow_keeps_history_and_marks_error():
    instruction = transcript(sections=6)
    ls = make_ls(
        "system.compactor",
        [{"role": "user", "content": instruction}],
        [ProviderResponse(ok=False, status_code=413, error="payload too large") for _ in range(6)],
    )
    response, hooks = run_llm_call(ls)

    assert not response.ok
    assert response.error.startswith(CONTEXT_OVERFLOW_MARKER)
    assert "payload too large" in response.error     # original cause is preserved
    assert response.status_code == 413
    assert len(ls.provider.calls) == llm_call._COMPACT_OVERFLOW_MAX_ATTEMPTS + 1
    # Every retry kept the protected summary; only the request copy changed.
    for call in ls.provider.calls:
        assert SUMMARY_HEADER_ZH in call[0]["content"]
    assert ls.messages == [{"role": "user", "content": instruction}]
    assert hooks.await_count == 1


def test_compactor_overflow_with_http_200_error_is_normalized_for_fallback():
    instruction = transcript()
    ls = make_ls(
        "system.turn_summarizer",
        [{"role": "user", "content": instruction}],
        [ProviderResponse(ok=False, status_code=200, error="stream error: context length exceeded")] * 5,
    )
    response, _ = run_llm_call(ls)

    assert not response.ok
    assert CONTEXT_OVERFLOW_MARKER in response.error
    # 413 keeps fallback_provider from replaying the same oversized payload.
    assert response.status_code == 413
    assert len(ls.provider.calls) > 1
    assert SUMMARY_HEADER_ZH in ls.provider.calls[-1][0]["content"]


def test_compactor_network_error_is_not_treated_as_overflow():
    instruction = transcript()
    ls = make_ls(
        "system.compactor",
        [{"role": "user", "content": instruction}],
        [ProviderResponse(ok=False, status_code=503, error="service unavailable")],
    )
    response, _ = run_llm_call(ls)

    assert not response.ok
    assert CONTEXT_OVERFLOW_MARKER not in response.error
    assert len(ls.provider.calls) == 1          # no shrink for a plain network error
    assert ls.messages == [{"role": "user", "content": instruction}]
    assert overflow_events(ls) == []


def test_non_compact_node_keeps_original_reactive_compact_behaviour():
    instruction = transcript()
    ls = make_ls(
        "worker",
        [{"role": "user", "content": instruction}],
        [ProviderResponse(ok=False, status_code=413, error="context too long")],
    )
    response, _ = run_llm_call(ls)

    assert not response.ok
    assert CONTEXT_OVERFLOW_MARKER not in response.error
    assert len(ls.provider.calls) == 1
    assert overflow_events(ls) == []
    assert ls.messages[0]["content"] == instruction


def test_hook_driven_replacement_cannot_start_a_second_shrink_round():
    instruction = transcript()
    ls = make_ls(
        "system.compactor",
        [{"role": "user", "content": instruction}],
        [ProviderResponse(ok=False, status_code=413, error="payload too large")],
    )
    candidate = FakeProvider([ProviderResponse(ok=False, status_code=413, error="payload too large")])
    hooks = AsyncMock(return_value=HookResult())
    with patch.object(llm_call.hook_registry, "afire", new=hooks):
        response = asyncio.run(llm_call.call_provider_once(ls, 0, candidate))

    assert not response.ok
    assert CONTEXT_OVERFLOW_MARKER not in response.error
    assert len(candidate.calls) == 1
    assert len(ls.provider.calls) == 0
    assert ls.messages == [{"role": "user", "content": instruction}]
