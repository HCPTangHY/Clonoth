"""OpenAI Responses API provider (/v1/responses).

Converts engine's chat/completions-style messages into the Responses API
'input' array format, sends requests, and parses both streaming and
non-streaming responses back into the unified ProviderResponse.

Key differences from chat/completions:
  - system messages become a top-level 'instructions' string
  - message items carry explicit 'type' fields (message / function_call / function_call_output)
  - content blocks use input_text/output_text/input_image instead of text/image_url
  - SSE events carry type in the JSON body, not in an 'event:' line
  - tool arguments arrive as strings and must be json.loads'd

Created 2026-05-01 to support the Responses API alongside the existing
chat/completions provider in openai.py.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Awaitable, Callable

import httpx

from providers.base import BaseProvider, ProviderResponse, ToolCall, merge_extra_body, transport_error_kind
# Reuse the base-URL normalizer from the sibling openai provider
from providers.openai import _normalize_base_url

log = logging.getLogger(__name__)

MAX_CACHE_KEY_LEN = 64

# [2026-05-01] NativeToolFormatter stores tool results as user text, and older
# fake-native history stores tool calls as textual records.  The Responses
# provider recognizes both shapes so it can rebuild native input items without
# changing other providers or the global formatter contract.
_TOOL_RESULT_RE = re.compile(r'^Tool result for "(?P<name>[^"]+)":\r?\n(?P<output>.*)\Z', re.DOTALL)
# [2026-05-04] Engine pseudo-result markers may now contain dynamic names such
# as dispatch:target.id. Why: per-target dispatch stores the target in the tool
# name. How: allow colon, dot, and hyphen after the initial function-name
# character while preserving the older simple-name markers. Purpose: Responses
# can pair dynamic dispatch results with the exact preceding function_call.
_ENGINE_TOOL_RESULT_RE = re.compile(
    r'^\[(?P<name>[A-Za-z_][A-Za-z0-9_:\.-]*) result: (?P<output>.*)\]\Z',
    re.DOTALL,
)
_LEGACY_TOOL_RECORD_RE = re.compile(
    r'^\[Tool call history record: (?P<name>.+?) was executed with args: (?P<arguments>\{.*\})\]$'
)


def _strip_encrypted_content(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip server-bound item IDs, status fields, and encrypted reasoning blobs."""
    cleaned: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            cleaned.append(item)
            continue
        if item.get("type") == "reasoning":
            # [2026-05-06 / item_conflict fix] Drop encrypted_content and server
            # record id/status. If neither visible summary nor reasoning content
            # remains, omit the empty reasoning shell so stateless /v1/responses
            # never rejects a bare item.
            new_item = {
                k: v for k, v in item.items()
                if k not in {"encrypted_content", "id", "status"}
            }
            has_summary = bool(new_item.get("summary"))
            has_content = bool(new_item.get("content"))
            if not has_summary and not has_content:
                continue
            if "summary" not in new_item:
                new_item["summary"] = []
            cleaned.append(new_item)
        else:
            # Strip server primary-key 'id' (msg_xxx / fc_xxx) and 'status' while
            # keeping 'call_id' intact so function_call <-> function_call_output pairs stay valid.
            cleaned.append({
                k: v for k, v in item.items()
                if k not in {"id", "status"}
            })
    return cleaned


def _is_encrypted_content_error(error_msg: str, *, error_code: str = "") -> bool:
    """Return True for OpenAI encrypted reasoning or cross-upstream item_conflict errors."""
    code_lower = str(error_code or "").strip().lower()
    if code_lower in {"item_conflict", "invalid_encrypted_content"}:
        return True
    lower = str(error_msg or "").lower()
    if "item_conflict" in lower or "conflicts with an existing record" in lower:
        return True
    # [2026-05-06] Require an encrypted-content marker plus the known
    # OpenAI verification/decryption phrases for text-only error matching.
    has_encrypted_marker = "encrypted content" in lower or "encrypted_content" in lower
    has_verification_failure = "could not be verified" in lower or "could not be decrypted" in lower
    return has_encrypted_marker and has_verification_failure


def _normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
    """Convert Responses API usage to the standard usage dict.

    [AutoC 2026-08-24] 缓存命中统一为 Clonoth 内部字段 cached_prompt_tokens。
    Responses API 的 input_tokens_details.cached_tokens 归一化到该字段。
    """
    inp = usage.get("input_tokens", 0)
    out = usage.get("output_tokens", 0)
    result: dict[str, int] = {
        "prompt_tokens": inp,
        "completion_tokens": out,
        "total_tokens": inp + out,
    }
    details = usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = details.get("cached_tokens")
        if isinstance(cached, int) and cached > 0:
            result["cached_prompt_tokens"] = cached
    return result


def _extract_error_details(body_data: Any, fallback_text: str = "") -> tuple[str, str]:
    """Extract (error_code, error_message) from a parsed JSON body or SSE event."""
    if isinstance(body_data, dict):
        err_obj = body_data.get("error")
        if isinstance(err_obj, dict):
            code = str(err_obj.get("code") or "").strip()
            msg = str(err_obj.get("message") or fallback_text or err_obj)
            return code, msg
        code = str(body_data.get("code") or "").strip()
        if "message" in body_data and body_data.get("message") is not None:
            return code, str(body_data.get("message"))
    return "", fallback_text


def _response_error_details(resp: httpx.Response) -> tuple[str, str]:
    """Extract (error_code, error_message) from an HTTP error response."""
    fallback = resp.text[:500] if resp.text else f"HTTP {resp.status_code}"
    try:
        return _extract_error_details(resp.json(), fallback)
    except Exception:
        return "", fallback


def _response_error_message(resp: httpx.Response) -> str:
    """Extract an API error message from an HTTP response."""
    return _response_error_details(resp)[1]


class OpenAIResponsesProvider(BaseProvider):
    """Provider targeting the OpenAI Responses API (`POST /v1/responses`)."""

    # [provider-registry 2026-05-03] 这是自动发现注册使用的 key。
    # 原因：engine 不再硬编码 OpenAIResponsesProvider 分支；做法：类声明 provider_name；
    # 目的：registry 能把配置里的 "openai-responses" 映射回这个类。
    provider_name = "openai-responses"
    default_max_tokens: int | None = None
    default_reasoning_effort: str | None = None
    default_thought_summary: bool = False

    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        api_key: str,
        base_url: str | None,
        model: str,
        provider_options: dict[str, Any] | None = None,
    ):
        # [provider-registry 2026-05-03] 实例 name 复用 provider_name。
        # 原因：下游仍通过 provider.name 判断 provider 特性；做法：从类属性传入；
        # 目的：注册 key、实例名和配置 provider 字段保持一致。
        super().__init__(model=model, name=self.provider_name)
        self._http = http
        self._api_key = api_key
        # Preserve the configured base path; append /responses in _endpoint.
        self._base_url = _normalize_base_url(base_url)
        self._options = provider_options or {}

    # ------------------------------------------------------------------
    # URL helpers
    # ------------------------------------------------------------------

    def _endpoint(self) -> str:
        """Return the full POST URL for /v1/responses."""
        return self._base_url.rstrip("/") + "/responses"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    # ------------------------------------------------------------------
    # Message conversion (chat/completions → Responses API input)
    # ------------------------------------------------------------------

    @staticmethod
    def _convert_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        """Convert engine messages to Responses API format.

        Returns (instructions, input_items):
          - instructions: concatenated system message text (may be empty)
          - input_items: list of Responses-API items

        [2026-05-01] This converter accepts both chat/completions-style tool
        messages and Clonoth's storage format.  Clonoth stores tool calls as
        simplified assistant.tool_calls and stores tool results as user text;
        converting those pairs here lets OpenAI Responses receive native
        function_call/function_call_output items.
        """
        instructions_parts: list[str] = []
        items: list[dict[str, Any]] = []
        pending_calls: list[dict[str, str]] = []
        synthetic_call_index = 0
        reserved_ids: set[str] = set()
        for message in messages:
            if message.get("tool_call_id"):
                reserved_ids.add(str(message["tool_call_id"]))
            reserved_ids.update(str(call.get("id")) for call in message.get("tool_calls") or [] if isinstance(call, dict) and call.get("id"))
            meta = message.get("_meta")
            metadata = meta.get("metadata") if isinstance(meta, dict) else None
            saved = metadata.get("openai-responses") if isinstance(metadata, dict) else None
            raw = saved.get("raw_output") if isinstance(saved, dict) else None
            if isinstance(raw, list):
                reserved_ids.update(str(item["call_id"]) for item in raw if isinstance(item, dict) and item.get("call_id"))

        def _next_call_id() -> str:
            nonlocal synthetic_call_index
            while True:
                synthetic_call_index += 1
                call_id = f"call_{synthetic_call_index}"
                if call_id not in reserved_ids:
                    reserved_ids.add(call_id)
                    return call_id

        def _append_function_call(call: dict[str, str]) -> None:
            call_id = call.get("call_id") or _next_call_id()
            item = {
                "type": "function_call",
                "name": call.get("name", ""),
                "call_id": call_id,
                "arguments": call.get("arguments") or "{}",
            }
            items.append(item)
            pending_calls.append({"call_id": call_id, "name": item["name"]})

        for msg in messages:
            role = msg.get("role", "")

            if role in {"system", "developer"}:
                text = _extract_text(msg)
                if text:
                    _flush_unpaired_function_calls(pending_calls, items)
                    items.append({
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": text}],
                    })
                continue

            if role == "user":
                text = _extract_text(msg)

                # Clonoth native tool results are stored as user text.  Pair the
                # result with the nearest pending tool call so Responses receives
                # the required function_call_output item instead of plain text.
                tool_result = _parse_native_tool_result(text) or _parse_engine_tool_result(text)
                if tool_result:
                    pending = _pop_pending_call(pending_calls, tool_result["name"])
                    if pending:
                        items.append({
                            "type": "function_call_output",
                            "call_id": pending["call_id"],
                            "output": tool_result["output"],
                        })
                        continue

                # Older fake-native history may already contain textual tool-call
                # records.  Rehydrate those records into native function_call
                # items while preserving any non-record text as a user message.
                remaining_text, legacy_calls = _split_legacy_tool_records(text)
                if legacy_calls:
                    if remaining_text.strip():
                        _flush_unpaired_function_calls(pending_calls, items)
                        items.append({
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": remaining_text}],
                        })
                    for legacy_call in legacy_calls:
                        _append_function_call(legacy_call)
                    continue

                # A missing result is kept as a text record, not invented as a
                # function_call_output when the next user message arrives.
                _flush_unpaired_function_calls(pending_calls, items)
                items.append({
                    "type": "message",
                    "role": "user",
                    "content": _build_user_content(msg),
                })
                continue

            if role == "assistant":
                _flush_unpaired_function_calls(pending_calls, items)
                # [2026-05-01] Prefer saved raw Responses output items so encrypted
                # reasoning content round-trips exactly.  Function-call items in
                # that raw output also seed pending_calls for the following tool result.
                _meta = msg.get("_meta")
                _raw_output = None
                if isinstance(_meta, dict):
                    metadata = _meta.get("metadata")
                    saved = metadata.get("openai-responses") if isinstance(metadata, dict) else None
                    _raw_output = saved.get("raw_output") if isinstance(saved, dict) else None

                if _raw_output and isinstance(_raw_output, list):
                    for _raw_item in _raw_output:
                        if not isinstance(_raw_item, dict):
                            continue
                        # Copy before adding a missing summary so stored history is not mutated.
                        _item = dict(_raw_item)
                        if _item.get("type") == "reasoning" and "summary" not in _item:
                            _item["summary"] = []
                        items.append(_item)
                        if _item.get("type") == "function_call" and _item.get("call_id"):
                            pending_calls.append({
                                "call_id": str(_item.get("call_id") or ""),
                                "name": str(_item.get("name") or ""),
                            })
                    continue

                # No raw output: rebuild from content plus either chat/completions
                # tool_calls or Clonoth's simplified storage tool_calls.
                text = _extract_text(msg)
                if text:
                    items.append({
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    })
                for tc in msg.get("tool_calls", []):
                    normalized = _normalize_tool_call(tc)
                    if normalized:
                        _append_function_call(normalized)
                continue

            if role == "tool":
                # Chat/completions-style tool result.  Keep explicit tool_call_id
                # when present; otherwise fall back to the pending-call queue.
                call_id = str(msg.get("tool_call_id") or "")
                if call_id:
                    if not any(p.get("call_id") == call_id for p in pending_calls):
                        continue
                    pending_calls[:] = [p for p in pending_calls if p.get("call_id") != call_id]
                else:
                    pending = _pop_pending_call(pending_calls, "")
                    if pending is None:
                        continue
                    call_id = pending["call_id"]
                items.append({
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": _extract_text(msg),
                })

        _flush_unpaired_function_calls(pending_calls, items)
        return "\n\n".join(instructions_parts), items

    def prepare_history(
        self, messages: list[dict[str, Any]], *, tool_mode: str = "native",
    ) -> list[dict[str, Any]]:
        from .tool_format import (
            FakeNativeToolFormatter, build_llm_messages,
            create_tool_formatter, prepare_raw_history,
        )

        formatter = create_tool_formatter(tool_mode)
        if formatter.mode == "json":
            return build_llm_messages(messages, formatter)

        history = prepare_raw_history(messages)
        text_formatter = FakeNativeToolFormatter()
        text_result_ids: set[str] = set()
        for index, message in enumerate(history):
            if message.get("role") == "tool":
                if message.get("tool_call_id") in text_result_ids:
                    history[index] = text_formatter.message_to_llm(message)
                continue
            text_result_ids.clear()
            if message.get("role") != "assistant":
                continue
            calls = message.get("tool_calls") or []
            meta = message.get("_meta")
            metadata = meta.get("metadata") if isinstance(meta, dict) else None
            saved = metadata.get(self.provider_name) if isinstance(metadata, dict) else None
            has_cache = isinstance(saved, dict) and "raw_output" in saved
            raw_output = saved.get("raw_output") if has_cache else None
            try:
                normalized = [_normalize_tool_call(call) for call in calls]
                signature = [_call_signature(call) for call in normalized]
                ids = [call[0] for call in signature]
                valid = len(ids) == len(set(ids))
                if has_cache:
                    valid = valid and isinstance(raw_output, list) and all(isinstance(item, dict) for item in raw_output)
                    if valid:
                        raw_signature = [_call_signature(item) for item in raw_output if item.get("type") == "function_call"]
                        original_ids = meta.get("tool_call_ids", ids)
                        valid = original_ids == ids and signature == raw_signature
            except (TypeError, ValueError):
                valid = False
            if valid:
                continue

            # ponytail: a damaged native turn is replayed as text. Recovering
            # a partial signed/encrypted turn needs an explicit protocol rule.
            text_result_ids.update(str(call.get("id") or "") for call in calls if isinstance(call, dict))
            rendered = text_formatter.message_to_llm({
                "role": "assistant", "content": _extract_text(message), "tool_calls": calls,
            })
            # Keep assistant role so the legacy user-text parser cannot turn
            # these descriptions back into live function_call items.
            rendered["role"] = "assistant"
            history[index] = rendered
        return history

    def build_payload(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
        *, tool_mode: str = "native", stream: bool = False,
    ) -> dict[str, Any]:
        prepared = self.prepare_history(messages, tool_mode=tool_mode)
        instructions, input_items = self._convert_messages(prepared)
        return self._build_payload(
            input_items=input_items, instructions=instructions, tools=tools, stream=stream,
        )

    # ------------------------------------------------------------------
    # Non-streaming chat
    # ------------------------------------------------------------------

    async def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_mode: str = "native",
    ) -> ProviderResponse:
        payload = self.build_payload(messages, tools, tool_mode=tool_mode)

        try:
            resp = await self._http.post(
                self._endpoint(),
                headers=self._headers(),
                json=payload,
                timeout=600,
            )
        except Exception as exc:
            return ProviderResponse(ok=False, error=str(exc), error_kind=transport_error_kind(exc))

        if resp.status_code >= 400:
            err_code, err_msg = _response_error_details(resp)
            if resp.status_code == 400 and _is_encrypted_content_error(err_msg, error_code=err_code):
                # [2026-05-06] Why: stale encrypted reasoning or foreign item IDs
                # from saved Responses output can make OpenAI reject the request.
                # How: strip server IDs and encrypted_content from input items and
                # resend once. Purpose: recover the conversation cleanly.
                log.warning(
                    "Responses input conflict/encrypted verification failed (code=%s), retrying without stateful IDs/encrypted reasoning",
                    err_code or "unknown",
                )
                payload["input"] = _strip_encrypted_content(payload["input"])
                try:
                    resp = await self._http.post(
                        self._endpoint(),
                        headers=self._headers(),
                        json=payload,
                        timeout=600,
                    )
                except Exception as exc:
                    return ProviderResponse(ok=False, error=str(exc), error_kind=transport_error_kind(exc))
                if resp.status_code >= 400:
                    err_msg = _response_error_message(resp)
                    return ProviderResponse(ok=False, error=err_msg, status_code=resp.status_code)
            else:
                return ProviderResponse(ok=False, error=err_msg, status_code=resp.status_code)

        try:
            body = resp.json()
        except ValueError as exc:
            return ProviderResponse(ok=False, error=f"Invalid Responses JSON: {exc}", status_code=resp.status_code)
        result = self._parse_response(body)
        # [2026-05-01] 存储原始 output items（含 reasoning encrypted_content）到 provider_meta
        raw_output = body.get("output") if isinstance(body, dict) else None
        if raw_output and isinstance(raw_output, list):
            result.provider_meta["raw_output"] = raw_output
        return result

    # ------------------------------------------------------------------
    # Streaming chat
    # ------------------------------------------------------------------

    async def chat_stream(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_mode: str = "native",
        on_text: Callable[[str], Awaitable[None]] | None = None,
        on_thinking: Callable[[str], Awaitable[None]] | None = None,
        on_tool_delta: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> ProviderResponse:
        payload = self.build_payload(messages, tools, tool_mode=tool_mode, stream=True)

        # [2026-05-06] Why: stream retries must reopen the whole SSE request
        # because a failed connection cannot be resumed. How: run at most two
        # attempts and rebuild accumulators per attempt. Purpose: keep fallback
        # bounded while avoiding polluted state from a failed first stream.
        for attempt in range(2):
            # -- Accumulators for the full response ----------------------
            text_parts: list[str] = []
            thinking_parts: list[str] = []
            reasoning_deltas: dict[str, list[str]] = {"reasoning_text": [], "summary_text": []}
            emitted = False
            completed = False
            finished_items: dict[int, dict[str, Any]] = {}
            # tool_calls keyed by output index so we can accumulate arguments
            pending_calls: dict[int, dict[str, str]] = {}  # idx → {name, call_id, arguments}
            # [tool-stream 2026-05-19] 记录已发送 done 的 output index。
            # 原因：Responses API 可能同时给 arguments.done 与 output_item.done。
            # 做法：每次尝试内用集合去重生命周期结束事件。
            # 目的：前端只收到一次 tool_call_done，同时 final ProviderResponse 仍按 pending_calls 构建。
            done_indices: set[int] = set()
            usage: dict[str, int] = {}
            raw_output_items: list[dict[str, Any]] = []  # captured from response.completed
            retry_without_encrypted = False
            # ------------------------------------------------------------

            response_started = False
            try:
                async with self._http.stream(
                    "POST",
                    self._endpoint(),
                    headers=self._headers(),
                    json=payload,
                    timeout=600,
                ) as stream:
                    response_started = True
                    if stream.status_code >= 400:
                        body = await stream.aread()
                        fallback_err = body.decode("utf-8", errors="replace")[:500]
                        try:
                            err_code, err_msg = _extract_error_details(json.loads(body), fallback_err)
                        except Exception:
                            err_code, err_msg = "", fallback_err
                        if (
                            attempt == 0
                            and stream.status_code == 400
                            and _is_encrypted_content_error(err_msg, error_code=err_code)
                        ):
                            log.warning(
                                "Responses input conflict/encrypted verification failed (code=%s), retrying stream without stateful IDs/encrypted reasoning",
                                err_code or "unknown",
                            )
                            payload["input"] = _strip_encrypted_content(payload["input"])
                            continue
                        return ProviderResponse(ok=False, error=err_msg, status_code=stream.status_code)
                    async for line in stream.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        raw = line[6:]
                        if raw.strip() == "[DONE]":
                            completed = True
                            break
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue

                        etype = event.get("type", "")

                        # --- text deltas ---
                        if etype == "response.output_text.delta":
                            delta = event.get("delta", "")
                            if isinstance(delta, str) and delta:
                                text_parts.append(delta)
                                if on_text:
                                    emitted = True
                                    await on_text(delta)

                        # --- reasoning / thinking deltas ---
                        elif etype in (
                            "response.reasoning_text.delta",
                            "response.reasoning_summary_text.delta",
                        ):
                            delta = event.get("delta", "")
                            if isinstance(delta, str) and delta:
                                thinking_parts.append(delta)
                                kind = "summary_text" if etype == "response.reasoning_summary_text.delta" else "reasoning_text"
                                reasoning_deltas[kind].append(delta)
                                if on_thinking:
                                    emitted = True
                                    await on_thinking(delta)

                        # --- new function_call item added ---
                        elif etype == "response.output_item.added":
                            item = event.get("item", {})
                            idx = int(event.get("output_index", 0) or 0)
                            if item.get("type") == "function_call":
                                pending_calls[idx] = {
                                    "name": item.get("name", ""),
                                    "call_id": item.get("call_id", ""),
                                    "arguments": "",
                                }
                                # [tool-stream 2026-05-19] Responses 的 output_item.added 是 function_call 起点。
                                # 原因：之前只创建 pending_calls，实时链路无法知道工具调用已开始。
                                # 做法：登记 pending_calls 后发送统一 tool_call_start。
                                # 目的：Responses provider 与 Chat Completions provider 暴露相同事件格式。
                                if on_tool_delta:
                                    emitted = True
                                    await on_tool_delta({
                                        "event": "tool_call_start",
                                        "index": idx,
                                        "id": pending_calls[idx]["call_id"],
                                        "name": pending_calls[idx]["name"],
                                    })

                        # --- function_call arguments delta ---
                        elif etype == "response.function_call_arguments.delta":
                            idx = int(event.get("output_index", 0) or 0)
                            delta = event.get("delta", "")
                            if idx in pending_calls:
                                pending_calls[idx]["arguments"] += delta
                                # [tool-stream 2026-05-19] 转发 Responses 参数增量。
                                # 原因：response.function_call_arguments.delta 已是最小参数片段。
                                # 做法：保留原有字符串累积，同时把 delta 透传给 on_tool_delta。
                                # 目的：不改变最终 JSON 解析，又支持工具参数实时显示。
                                if delta and on_tool_delta:
                                    emitted = True
                                    await on_tool_delta({
                                        "event": "tool_call_args_delta",
                                        "index": idx,
                                        "delta": delta,
                                    })

                        # --- function_call arguments done ---
                        elif etype == "response.function_call_arguments.done":
                            idx = int(event.get("output_index", 0) or 0)
                            arguments = event.get("arguments")
                            if isinstance(arguments, str) and idx in pending_calls and not pending_calls[idx]["arguments"]:
                                pending_calls[idx]["arguments"] = arguments
                            # [tool-stream 2026-05-19] Responses 有显式 arguments.done 时发送 done。
                            # 原因：OpenAI Responses 相比 Chat Completions 多了参数完成事件。
                            # 做法：按 output_index 去重后发送 tool_call_done。
                            # 目的：让支持结束信号的 provider 暴露完整工具调用生命周期。
                            if idx in pending_calls and idx not in done_indices:
                                done_indices.add(idx)
                                if on_tool_delta:
                                    emitted = True
                                    await on_tool_delta({"event": "tool_call_done", "index": idx})

                        # --- function_call output item done ---
                        elif etype == "response.output_item.done":
                            item = event.get("item", {})
                            idx = int(event.get("output_index", 0) or 0)
                            if isinstance(item, dict):
                                finished_items[idx] = item
                            if item.get("type") == "function_call":
                                pending_calls.setdefault(idx, {"name": "", "call_id": "", "arguments": ""})
                                if item.get("name"):
                                    pending_calls[idx]["name"] = item.get("name", "")
                                if item.get("call_id"):
                                    pending_calls[idx]["call_id"] = item.get("call_id", "")
                                if isinstance(item.get("arguments"), str) and not pending_calls[idx]["arguments"]:
                                    pending_calls[idx]["arguments"] = item.get("arguments", "")
                                # [tool-stream 2026-05-19] output_item.done 作为兜底结束信号。
                                # 原因：不同 Responses 版本可能只发送 output_item.done。
                                # 做法：复用 done_indices 去重，避免与 arguments.done 重复。
                                # 目的：在事件形态变化时仍能通知前端工具调用结束。
                                if idx not in done_indices:
                                    done_indices.add(idx)
                                    if on_tool_delta:
                                        emitted = True
                                        await on_tool_delta({"event": "tool_call_done", "index": idx})

                        # --- response completed: extract usage + raw output ---
                        elif etype in ("response.completed", "response.done"):
                            resp_obj = event.get("response")
                            if not isinstance(resp_obj, dict):
                                return ProviderResponse(ok=False, error="Invalid Responses completion")
                            status = resp_obj.get("status", "completed")
                            if status != "completed" or resp_obj.get("error"):
                                return ProviderResponse(ok=False, error=f"Responses completion failed: {resp_obj.get('error') or status}")
                            completed = True
                            u = resp_obj.get("usage", {})
                            if u:
                                usage = u
                            # [2026-05-01] 流式完成时捕获原始 output（含 reasoning encrypted_content）
                            _raw_out = resp_obj.get("output")
                            if _raw_out and isinstance(_raw_out, list):
                                raw_output_items = _raw_out
                            # The response is final. Some gateways never send a trailing [DONE].
                            break

                        # --- error / failure ---
                        elif etype == "response.failed":
                            resp_obj = event.get("response", {})
                            err_code, err_msg = _extract_error_details(
                                resp_obj if isinstance(resp_obj, dict) else {},
                                str(resp_obj.get("error", resp_obj) if isinstance(resp_obj, dict) else event),
                            )
                            if attempt == 0 and not emitted and _is_encrypted_content_error(err_msg, error_code=err_code):
                                log.warning(
                                    "Responses input conflict/encrypted verification failed (code=%s), retrying stream without stateful IDs/encrypted reasoning",
                                    err_code or "unknown",
                                )
                                payload["input"] = _strip_encrypted_content(payload["input"])
                                retry_without_encrypted = True
                                break
                            return ProviderResponse(
                                ok=False, error=f"API failed: {err_msg}",
                                text="".join(text_parts) or None, reasoning="".join(thinking_parts) or None,
                            )
                        elif etype == "response.incomplete":
                            details = event.get("response", {}).get("incomplete_details", {})
                            return ProviderResponse(
                                ok=False, error=f"Incomplete response: {details}",
                                text="".join(text_parts) or None, reasoning="".join(thinking_parts) or None,
                            )
                        elif etype == "error":
                            err_code, err_msg = _extract_error_details(event, str(event))
                            if attempt == 0 and not emitted and _is_encrypted_content_error(err_msg, error_code=err_code):
                                log.warning(
                                    "Responses stream error conflict/encrypted verification failed (code=%s), retrying stream without stateful IDs/encrypted reasoning",
                                    err_code or "unknown",
                                )
                                payload["input"] = _strip_encrypted_content(payload["input"])
                                retry_without_encrypted = True
                                break
                            return ProviderResponse(
                                ok=False, error=f"Stream error: {err_msg}",
                                text="".join(text_parts) or None, reasoning="".join(thinking_parts) or None,
                            )

            except Exception as exc:
                return ProviderResponse(
                    ok=False, error=str(exc) or type(exc).__name__,
                    error_kind=transport_error_kind(exc, response_started=response_started),
                    text="".join(text_parts) or None, reasoning="".join(thinking_parts) or None,
                )

            if retry_without_encrypted:
                continue

            if not completed:
                return ProviderResponse(
                    ok=False, error="Responses stream ended before completion", error_kind="stream_interrupted",
                    text="".join(text_parts) or None, reasoning="".join(thinking_parts) or None,
                )
            if not raw_output_items and finished_items:
                raw_output_items = [item for _, item in sorted(finished_items.items())]
            final = self._parse_response({"output": raw_output_items, "usage": usage})
            # Some gateways provide only the completion object. Keep observed
            # delta order; append only missing tails, never regroup emitted text.
            if not thinking_parts:
                missing_reasoning = final.reasoning or ""
            else:
                full_reasoning: dict[str, list[str]] = {"reasoning_text": [], "summary_text": []}
                for item in raw_output_items:
                    if not isinstance(item, dict) or item.get("type") != "reasoning":
                        continue
                    for field, kind in (("content", "reasoning_text"), ("summary", "summary_text")):
                        for block in item.get(field) or []:
                            if isinstance(block, dict) and block.get("type") == kind and isinstance(block.get("text"), str):
                                full_reasoning[kind].append(block["text"])
                missing_reasoning = "".join(
                    full[len(seen):] for kind, parts in full_reasoning.items()
                    for full, seen in [("".join(parts), "".join(reasoning_deltas[kind]))]
                    if full.startswith(seen)
                )
            if missing_reasoning:
                thinking_parts.append(missing_reasoning)
                if on_thinking:
                    await on_thinking(missing_reasoning)
            seen_text = "".join(text_parts)
            full_text = final.text or ""
            missing_text = full_text[len(seen_text):] if full_text.startswith(seen_text) else ""
            if missing_text:
                text_parts.append(missing_text)
                if on_text:
                    await on_text(missing_text)

            # -- Build final ProviderResponse ----------------------------
            provider_meta: dict[str, Any] = {}
            if raw_output_items:
                provider_meta["raw_output"] = raw_output_items

            tool_calls: list[ToolCall] = []
            for _idx, pc in sorted(pending_calls.items()):
                tool_calls.append(ToolCall(
                    id=pc["call_id"],
                    name=pc["name"],
                    arguments=_safe_json_loads(pc["arguments"]),
                ))

            if raw_output_items:
                tool_calls = final.tool_calls
            return ProviderResponse(
                ok=True,
                text="".join(text_parts) or None,
                tool_calls=tool_calls,
                reasoning="".join(thinking_parts) or None,
                usage=_normalize_usage(usage),
                provider_meta=provider_meta,
            )

        return ProviderResponse(ok=False, error="Encrypted content retry failed before receiving a response")

    # ------------------------------------------------------------------
    # Payload builder (shared between chat and chat_stream)
    # ------------------------------------------------------------------

    def _cache_key(self) -> str:
        """Reuse the engine's stable routing identity for prompt-cache grouping."""
        raw = str(self._options.get("_sticky_session_id") or "").strip()
        if not raw:
            return ""
        if len(raw) <= MAX_CACHE_KEY_LEN:
            return raw
        # Keep long session identities deterministic and bounded; do not truncate the ID itself.
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _build_payload(
        self,
        *,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None,
        stream: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": input_items,
            "stream": stream,
            "store": bool(self._options.get("store", False)),
            # Request encrypted reasoning tokens for multi-turn round-trip
            "include": ["reasoning.encrypted_content"],
        }
        cache_key = self._cache_key()
        if cache_key:
            payload["prompt_cache_key"] = cache_key
        if instructions:
            payload["instructions"] = instructions
        if tools:
            # Responses API tools format: flatten the {type, function: {name, ...}} wrapper
            # chat/completions: [{type: "function", function: {name, description, parameters}}]
            # Responses API: [{type: "function", name, description, parameters}]
            resp_tools = []
            for t in tools:
                fn = t.get("function", {})
                if fn:
                    resp_tools.append({
                        "type": "function",
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters", {}),
                    })
                else:
                    resp_tools.append(t)
            payload["tools"] = resp_tools
        # Match production option aliases without modifying the caller's dict.
        max_tokens = self._options.get("max_tokens")
        if max_tokens is None:
            max_tokens = self._options.get("max_completion_tokens")
        if max_tokens is None:
            max_tokens = self.default_max_tokens
        try:
            if max_tokens is not None and int(max_tokens) > 0:
                payload["max_output_tokens"] = int(max_tokens)
        except (TypeError, ValueError, OverflowError):
            pass

        configured = self._options.get("reasoning")
        reasoning = dict(configured) if isinstance(configured, dict) else {}
        effort = self._options.get("reasoning_effort", self.default_reasoning_effort)
        if effort is not None and str(effort).strip():
            reasoning["effort"] = str(effort).strip().lower()
        summary = self._options.get("thought_summary", self.default_thought_summary)
        if summary is True or (isinstance(summary, str) and summary.strip().lower() in {"true", "1", "yes", "auto"}):
            reasoning["summary"] = "auto"
        elif isinstance(summary, str) and summary.strip().lower() in {"concise", "detailed"}:
            reasoning["summary"] = summary.strip().lower()
        elif "thought_summary" in self._options:
            reasoning.pop("summary", None)
        if str(reasoning.get("effort", "")).lower() == "none":
            reasoning.pop("summary", None)
        if reasoning:
            payload["reasoning"] = reasoning
        return merge_extra_body(payload, self._options)

    # ------------------------------------------------------------------
    # Non-streaming response parser
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_response(body: dict[str, Any]) -> ProviderResponse:
        """Parse a non-streaming Responses API JSON body into ProviderResponse."""
        if not isinstance(body, dict):
            return ProviderResponse(ok=False, error="Invalid Responses object")
        if body.get("status") in {"failed", "incomplete"} or body.get("error"):
            error = body.get("error") or body.get("incomplete_details") or body.get("status")
            return ProviderResponse(ok=False, error=f"Responses API failed: {error}")
        output = body.get("output") or []
        if not isinstance(output, list):
            return ProviderResponse(ok=False, error="Invalid Responses output")
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for item in output:
            if not isinstance(item, dict):
                continue
            itype = item.get("type", "")

            if itype == "message":
                for block in item.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "output_text" and isinstance(block.get("text"), str):
                        text_parts.append(block["text"])

            elif itype == "reasoning":
                # Both forms contribute to the same display field. The intact
                # output item is independently retained in provider_meta.
                for blocks, block_type in (
                    (item.get("content") or [], "reasoning_text"),
                    (item.get("summary") or [], "summary_text"),
                ):
                    for block in blocks:
                        if isinstance(block, dict) and block.get("type") == block_type:
                            text = block.get("text")
                            if isinstance(text, str):
                                thinking_parts.append(text)

            elif itype == "function_call":
                tool_calls.append(ToolCall(
                    id=item.get("call_id", ""),
                    name=item.get("name", ""),
                    arguments=_safe_json_loads(item.get("arguments", "{}")),
                ))

        usage = body.get("usage")

        return ProviderResponse(
            ok=True,
            text="".join(text_parts) or None,
            tool_calls=tool_calls,
            reasoning="".join(thinking_parts) or None,
            usage=_normalize_usage(usage if isinstance(usage, dict) else {}),
        )


# ======================================================================
# Module-level helpers
# ======================================================================

def _extract_text(msg: dict[str, Any]) -> str:
    """Extract plain text from a chat/completions message.

    Handles both string content and the list-of-blocks format.
    """
    content = msg.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # list-of-blocks: concatenate all text blocks
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "".join(parts)


def _build_user_content(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert a user message's content into Responses API content blocks.

    Handles:
      - Plain string → [{type: input_text, text: ...}]
      - List with text blocks → input_text
      - List with image_url blocks → input_image
    """
    content = msg.get("content", "")
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]

    result: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, str):
            result.append({"type": "input_text", "text": block})
        elif isinstance(block, dict):
            btype = block.get("type", "")
            if btype == "text":
                result.append({"type": "input_text", "text": block.get("text", "")})
            elif btype == "image_url":
                # image_url block: {type: image_url, image_url: {url: "data:..."}}
                url = block.get("image_url", {}).get("url", "")
                result.append({"type": "input_image", "image_url": url})
    return result or [{"type": "input_text", "text": ""}]


def _arguments_to_json_string(raw: Any) -> str:
    """Return a JSON object string for a function_call.arguments field.

    [2026-05-01] Clonoth stores simplified tool arguments as dicts, while
    chat/completions stores function.arguments as a JSON string.  Responses
    input items require the string form, so this helper normalizes both shapes.
    """
    if isinstance(raw, str):
        return raw if raw.strip() else "{}"
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    if raw is None:
        return "{}"
    return json.dumps(raw, ensure_ascii=False)


def _normalize_tool_call(tc: Any) -> dict[str, str] | None:
    """Normalize one tool call into Responses function_call fields.

    Supports the nested chat/completions shape and Clonoth's storage shape:
    ``{"id", "function": {"name", "arguments"}}`` and
    ``{"id", "name", "arguments"}`` respectively.
    """
    if not isinstance(tc, dict):
        return None

    call_id = str(tc.get("id") or "")
    fn = tc.get("function")
    if isinstance(fn, dict):
        name = str(fn.get("name") or "").strip()
        raw_args = fn.get("arguments", "{}")
    else:
        name = str(tc.get("name") or "").strip()
        raw_args = tc.get("arguments", {})

    if not name:
        return None
    return {"call_id": call_id, "name": name, "arguments": _arguments_to_json_string(raw_args)}


def _call_signature(call: Any) -> tuple[str, str, str]:
    """Compare call_id, name and JSON values, never the output item's own id."""
    if not isinstance(call, dict):
        raise ValueError("invalid function call")
    call_id, name = call.get("call_id"), call.get("name")
    if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
        raise ValueError("missing function call identity")
    arguments = call.get("arguments", "{}")
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise ValueError("function arguments must be an object")
    # Canonical JSON distinguishes False from 0 and True from 1.
    return call_id, name, json.dumps(arguments, sort_keys=True, allow_nan=False)


def _parse_native_tool_result(text: str) -> dict[str, str] | None:
    """Parse NativeToolFormatter's textual tool-result storage shape.

    The engine currently stores native tool results as user messages like
    ``Tool result for "name":\n...``.  Recognizing that exact format lets this
    provider rebuild a Responses ``function_call_output`` item.
    """
    match = _TOOL_RESULT_RE.match(text or "")
    if not match:
        return None
    return {"name": match.group("name"), "output": match.group("output")}


def _parse_engine_tool_result(text: str) -> dict[str, str] | None:
    """Parse engine-generated pseudo-tool result text.

    [2026-05-01] Some pseudo tools currently append bracketed result text such
    as ``[dispatch:target result: ...]`` instead of using format_tool_result().
    [2026-05-04] Dynamic dispatch tools may have names like dispatch:target, and
    the stored result marker now keeps that exact name. The Responses provider
    still has to pair that text with the preceding function_call, otherwise the
    next API request contains an unpaired tool call.
    """
    raw = text or ""
    match = _ENGINE_TOOL_RESULT_RE.match(raw)
    if match:
        return {"name": match.group("name"), "output": match.group("output")}
    if raw.startswith("[Context compression "):
        return {"name": "compact_context", "output": raw}
    return None


def _split_legacy_tool_records(text: str) -> tuple[str, list[dict[str, str]]]:
    """Split old fake-native tool-call records from ordinary user text.

    NativeToolFormatter used to expose tool calls as lines such as
    ``[Tool call history record: name was executed with args: {...}]``.  The
    provider rehydrates those lines into native function_call items and leaves
    all other lines as user text.
    """
    remaining: list[str] = []
    calls: list[dict[str, str]] = []
    for line in (text or "").splitlines():
        match = _LEGACY_TOOL_RECORD_RE.match(line.strip())
        if not match:
            remaining.append(line)
            continue
        calls.append({
            "call_id": "",
            "name": match.group("name"),
            "arguments": match.group("arguments") or "{}",
        })
    return "\n".join(remaining), calls


def _pop_pending_call(pending_calls: list[dict[str, str]], name: str) -> dict[str, str] | None:
    """Pop the best matching pending function call for a tool result.

    Prefer matching by function name because Clonoth's textual tool-result
    storage does not carry a call ID.  Fall back to FIFO so older histories still
    make progress when names are unavailable or mismatched.
    """
    if name:
        for idx, pending in enumerate(pending_calls):
            if pending.get("name") == name:
                return pending_calls.pop(idx)
    if pending_calls:
        return pending_calls.pop(0)
    return None


def _flush_unpaired_function_calls(
    pending_calls: list[dict[str, str]],
    items: list[dict[str, Any]],
) -> None:
    """Keep unmatched legacy calls as text instead of fabricating results."""
    unmatched = {call["call_id"] for call in pending_calls}
    # Only the latest pending occurrence belongs to this turn. Earlier complete
    # turns may legitimately have reused the same API call ID.
    for index in range(len(items) - 1, -1, -1):
        if not unmatched:
            break
        item = items[index]
        if item.get("type") == "function_call" and item.get("call_id") in unmatched:
            unmatched.remove(item["call_id"])
            text = f"[Tool call: {item.get('name', '')}, arguments: {item.get('arguments', '{}')}]"
            items[index] = {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }
    pending_calls.clear()


def _safe_json_loads(s: str | dict) -> dict:
    """Parse a JSON string into a dict, returning {} on failure.

    If the input is already a dict (shouldn't happen from the API but
    defensive), return it directly.
    """
    if isinstance(s, dict):
        return s
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}
