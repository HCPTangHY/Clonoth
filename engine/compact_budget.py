"""Bounded context-overflow helpers for compact / turn-summary inputs.

Why: ``system.compactor`` and ``system.turn_summarizer`` receive the largest
inbound task instruction in the whole system — the formatted transcript they
are asked to summarize. When that single instruction alone exceeds the model
context window the provider answers 413 / context_length_exceeded, the task
dies, and the session can never be compacted again. How: this module owns the
pure text-budget rules (protect the previous compact summary, drop the oldest
tool logs first, then the oldest history, keep real user requests and
delivered/final assistant text) so ``engine/inference/llm_call.py`` can shrink
only that instruction text and retry a bounded number of times. Purpose: one
place defines the drop order for both the overflow fallback and the
post-completion turn log the supervisor builds.

Nothing here touches conversation stores, message ids or compact anchors: every
function works on plain strings / request-copy dicts.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
#  Public contract
# ---------------------------------------------------------------------------

#: Marker the engine appends to the provider error when every overflow retry
#: failed, so the supervisor can tell a compact-input overflow from an ordinary
#: model failure.
CONTEXT_OVERFLOW_MARKER = "compact_input_overflow"

#: Node ids whose inbound instruction is a compressed transcript and therefore
#: eligible for the shrink-and-retry fallback.
COMPACT_BUDGET_NODE_IDS = frozenset({"system.compactor", "system.turn_summarizer"})

DEFAULT_TURN_LOG_LIMIT = 30000

#: Floor for instruction shrinking. Below this the whole request obviously does
#: not fit because of the instruction, so the fallback stops instead of looping.
MIN_INSTRUCTION_CHARS = 2000

# ---------------------------------------------------------------------------
#  Transcript structure
# ---------------------------------------------------------------------------

_TRANSCRIPT_SEPARATOR = "\n\n---\n\n"
_TASK_HEADER_RE = re.compile(r"^=== TASK \[(?P<tid>[^\]]*)\] ===$")
_ROLE_CHUNK_RE = re.compile(r"^\[(?P<role>[A-Za-z][\w .:-]*)\]\s*\n(?P<body>[\s\S]*)$")
_LOG_BLOCK_RE = re.compile(r"<log_(?P<role>\w+)>[\s\S]*?</log_(?P=role)>")
_LOG_CHUNK_RE = re.compile(
    r"^<log_(?P<role>\w+)>\n?(?P<body>[\s\S]*?)\n?</log_(?P=role)>\s*$"
)

_TOOL_ROLES = frozenset({"tool", "tool_result", "function", "tool_call", "observation"})
_DELIVERY_MARKER = "[delivered via"

_PRIORITY_TOOL = 0        # oldest tool logs go first
_PRIORITY_HISTORY = 1     # then the oldest plain history
_PRIORITY_KEEP = 2        # real user requests + delivered / final assistant text
_PRIORITY_PROTECTED = 3   # previous compact summary
_PRIORITY_STRUCTURE = 4   # task headers / log framing

_MIN_TURN_BLOCK_CHARS = 64


def _head_tail(text: str, limit: int) -> str:
    """Cut *text* to *limit* chars, keeping both the head and the tail."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    marker = f"\n...[truncated {len(text) - limit} chars]...\n"
    if limit <= len(marker) + 2:
        return text[:limit]
    budget = limit - len(marker)
    head = budget * 3 // 5
    tail = budget - head
    return text[:head] + marker + (text[-tail:] if tail else "")


# ---------------------------------------------------------------------------
#  Context overflow detection / node predicate
# ---------------------------------------------------------------------------

_OVERFLOW_ERROR_MARKERS = (
    "context_length",
    "context length",
    "context window",
    "context limit",
    "context_overflow",
    "maximum context",
    "max context",
    "prompt is too long",
    "input is too long",
    "instruction is too long",
    "request is too long",
    "request too long",
    "request too large",
    "too many tokens",
    "token limit",
    "reduce the length",
    "exceeds the maximum context",
    "payload too large",
    "request entity too large",
    "input token count exceeds",
)


def is_context_overflow_error(response: Any) -> bool:
    """Return whether a provider failure is a real context overflow / 413.

    Only explicit signals count: HTTP 413, or an error text that names a
    context/size limit. Ordinary transport failures deliberately do not match,
    so the caller never shrinks input for a network problem.
    """
    if response is None or getattr(response, "ok", True):
        return False
    status = getattr(response, 'status_code', None)
    if status == 413:
        return True
    if status == 429:
        return False  # Token rate limits are not context overflows.
    error = str(getattr(response, "error", "") or "").lower()
    return any(marker in error for marker in _OVERFLOW_ERROR_MARKERS)


def is_compact_budget_node(node_id: Any, runtime_cfg: Any = None) -> bool:
    """Return whether *node_id* is the compactor / turn-summarizer node."""
    name = str(node_id or "").strip()
    if not name:
        return False
    if name in COMPACT_BUDGET_NODE_IDS:
        return True
    cfg = runtime_cfg if isinstance(runtime_cfg, dict) else {}
    engine_cfg = cfg.get("engine") if isinstance(cfg.get("engine"), dict) else {}
    summary_cfg = engine_cfg.get("turn_summary") if isinstance(engine_cfg.get("turn_summary"), dict) else {}
    configured = str(summary_cfg.get("node_id") or "").strip()
    return bool(configured) and name == configured


# ---------------------------------------------------------------------------
#  Instruction shrinking
# ---------------------------------------------------------------------------

@dataclass
class _Chunk:
    text: str
    role: str = ""
    kind: str = "plain"
    priority: int = _PRIORITY_STRUCTURE
    protected: bool = False


def _split_transcript(text: str) -> tuple[str, list[str]]:
    """Split a transcript into chunks plus the separator that rejoins them.

    Whole-chunk dropping keeps every surviving chunk byte-identical to what the
    caller produced, so the compactor sees its original formatting.
    """
    if text.startswith('=== COMPLETED TASK LOG') and '\n\n<log_' in text.partition(_TRANSCRIPT_SEPARATOR)[0]:
        matches = list(_LOG_BLOCK_RE.finditer(text))
        if matches:
            chunks: list[str] = []
            prefix = text[: matches[0].start()]
            suffix = text[matches[-1].end():]
            if prefix.strip():
                chunks.append(prefix)
            chunks.extend(match.group(0) for match in matches)
            if suffix.strip():
                chunks.append(suffix)
            return "\n\n", chunks
    if _TRANSCRIPT_SEPARATOR in text:
        return _TRANSCRIPT_SEPARATOR, re.split(re.escape(_TRANSCRIPT_SEPARATOR) + r'(?==== TASK \[|\[\w+\]\n)', text)
    # A single message may contain arbitrary blank lines, including in a summary.
    return _TRANSCRIPT_SEPARATOR, [text]


def _classify(text: str) -> tuple[str, list[_Chunk]]:
    """Tag every transcript chunk with its role and drop priority."""
    from .compact import _SUMMARY_HEADERS

    separator, raws = _split_transcript(text)
    parsed: list[tuple[str, str, str, bool, str]] = []
    in_summary_section = False
    for raw in raws:
        header = _TASK_HEADER_RE.match(raw.strip())
        if header:
            # A compact_summary section is the previous summary: never dropped.
            in_summary_section = header.group("tid").strip() == "compact_summary"
            parsed.append((raw, "", "task_header", False, ""))
            continue
        match = _LOG_CHUNK_RE.match(raw) or _ROLE_CHUNK_RE.match(raw)
        role = match.group("role").strip().lower() if match else ""
        body = match.group("body") if match else raw
        if not role:
            # A plain, unframed instruction is one user block, not log framing.
            if len(raws) == 1:
                role = 'user'
            else:
                parsed.append((raw, '', 'plain', False, raw))
                continue
        protected = in_summary_section or body.lstrip().startswith(_SUMMARY_HEADERS)
        parsed.append((raw, role, "message", protected, body))

    last_assistant = -1
    for index, item in enumerate(parsed):
        if item[1] == "assistant":
            last_assistant = index

    chunks: list[_Chunk] = []
    for index, (raw, role, kind, protected, body) in enumerate(parsed):
        if protected:
            priority = _PRIORITY_PROTECTED
        elif kind != "message":
            priority = _PRIORITY_STRUCTURE
        elif role in _TOOL_ROLES:
            priority = _PRIORITY_TOOL
        elif role == "user":
            priority = _PRIORITY_KEEP
        elif role == "assistant":
            priority = _PRIORITY_KEEP if (
                _DELIVERY_MARKER in body or index == last_assistant
            ) else _PRIORITY_HISTORY
        else:
            priority = _PRIORITY_HISTORY
        chunks.append(_Chunk(raw, role, kind, priority, protected))
    return separator, chunks


def _joined_len(chunks: list[_Chunk], separator: str) -> int:
    if not chunks:
        return 0
    return sum(len(chunk.text) for chunk in chunks) + len(separator) * (len(chunks) - 1)


def shrink_instruction_text(text: str, limit: int) -> str:
    """Aim for *limit* characters, but never truncate a previous full summary.

    Drop old tools, then ordinary history, then older requests and deliveries.
    If the protected summary alone exceeds the target, the retry can stop early.
    """
    text = "" if text is None else str(text)
    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        return text
    if safe_limit <= 0:
        return ""
    if len(text) <= safe_limit:
        return text

    separator, chunks = _classify(text)
    sum_len = sum(len(chunk.text) for chunk in chunks)
    count = len(chunks)

    def total() -> int:
        return sum_len + len(separator) * max(count - 1, 0)

    dropped: set[int] = set()
    order = sorted(
        (index for index, chunk in enumerate(chunks) if chunk.priority <= _PRIORITY_KEEP),
        key=lambda index: (chunks[index].priority, index),
    )
    # Keep the latest request and final answer even if one alone exceeds the
    # budget. Trim their middle rather than deleting both blocks.
    latest = {chunk.role: i for i, chunk in enumerate(chunks) if chunk.priority == _PRIORITY_KEEP}
    for index in order:
        if total() <= safe_limit:
            break
        if index in latest.values():
            continue
        dropped.add(index)
        sum_len -= len(chunks[index].text)
        count -= 1

    surviving = [index for index in range(len(chunks)) if index not in dropped]
    kept = [chunks[index] for index in surviving]
    if dropped:
        note = _Chunk(
            text=f"[... {len(dropped)} earlier transcript block(s) omitted "
                 f"to fit the model context ...]",
        )
        first_dropped = min(dropped)
        insert_at = len(kept)
        for position, original in enumerate(surviving):
            if original > first_dropped:
                insert_at = position
                break
        kept.insert(insert_at, note)

    # A task header whose messages were all dropped carries no information.
    pruned: list[_Chunk] = []
    for position, chunk in enumerate(kept):
        if chunk.kind == "task_header" and (
            position + 1 >= len(kept) or kept[position + 1].kind == "task_header"
        ):
            continue
        pruned.append(chunk)
    kept = pruned or kept

    while kept and _joined_len(kept, separator) > safe_limit:
        candidates = [i for i, chunk in enumerate(kept) if chunk.priority < _PRIORITY_PROTECTED and len(chunk.text) > 100]
        if not candidates:
            # Never truncate the previous summary. If it alone is too large,
            # the caller stops retrying without overwriting durable history.
            break
        index = max(candidates, key=lambda position: len(kept[position].text))
        target = kept[index]
        excess = _joined_len(kept, separator) - safe_limit
        new_len = max(100, len(target.text) - excess)
        trimmed = _head_tail(target.text, new_len)
        if len(trimmed) >= len(target.text):
            break
        target.text = trimmed
    return separator.join(chunk.text for chunk in kept)


def next_shrink_limit(chars: int) -> int:
    """Return the instruction char budget for the next overflow retry."""
    try:
        chars = int(chars)
    except (TypeError, ValueError):
        return MIN_INSTRUCTION_CHARS
    return max(MIN_INSTRUCTION_CHARS, chars // 2)


def shrink_task_instruction(messages: list[dict[str, Any]]) -> tuple[int, int]:
    """Shrink the largest inbound task instruction of a prepared request copy.

    Only ``role == "user"`` string content is touched — system prompts, tool
    results and the stored history stay as they are. Returns
    ``(before_chars, after_chars)``; ``(0, 0)`` means there was nothing large
    enough to shrink and the caller must stop retrying.
    """
    from .conversation_store import is_dynamic_context

    target_index = -1
    target_len = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get('role') != 'user' or is_dynamic_context(message):
            continue
        content = message.get("content")
        if isinstance(content, str) and len(content) > target_len:
            target_index, target_len = index, len(content)
    if target_index < 0:
        return (0, 0)
    limit = next_shrink_limit(target_len)
    if limit >= target_len:
        return (0, 0)
    shrunk = shrink_instruction_text(messages[target_index]["content"], limit)
    if len(shrunk) >= target_len:
        return (0, 0)
    messages[target_index]["content"] = shrunk
    return (target_len, len(shrunk))


# ---------------------------------------------------------------------------
#  Post-completion turn log
# ---------------------------------------------------------------------------

@dataclass
class _TurnBlock:
    role: str
    text: str
    priority: int
    index: int

    def render(self) -> str:
        return f"<log_{self.role}>\n{self.text}\n</log_{self.role}>"

    def cap(self, limit: int) -> None:
        """Keep one oversized block from blowing the whole limit by itself."""
        overhead = len(self.role) * 2 + len("<log_>\n\n</log_>")
        content_limit = limit - overhead
        if len(self.text) > content_limit:
            self.text = _head_tail(self.text, max(content_limit, 0))


def _turn_log_role(role: Any) -> str:
    name = re.sub(r"[^0-9a-z_]+", "_", str(role or "").strip().lower()).strip("_")
    return name or "unknown"


def _turn_priority(role: str, text: str, *, final_assistant: bool) -> int:
    if role in _TOOL_ROLES:
        return _PRIORITY_TOOL
    if role == "user":
        return _PRIORITY_KEEP
    if role == "assistant":
        return _PRIORITY_KEEP if (final_assistant or _DELIVERY_MARKER in text) else _PRIORITY_HISTORY
    return _PRIORITY_HISTORY


def _packed_len(blocks: list[_TurnBlock], separator: str = "\n\n") -> int:
    if not blocks:
        return 0
    return sum(len(block.render()) for block in blocks) + len(separator) * (len(blocks) - 1)


def fit_turn_log(parts: list[tuple[str, str]], limit: int = DEFAULT_TURN_LOG_LIMIT) -> str:
    """Fit a completed-task turn log into *limit* characters.

    Returns the ``<log_role>...</log_role>`` blocks joined by a blank line —
    without the outer "COMPLETED TASK LOG" header, which the supervisor adds.
    Under the limit nothing is shortened. Over it, the oldest tool logs are
    dropped first, then the oldest history, while real user requests and
    delivered / final assistant text are kept to the end and trimmed head+tail
    only when nothing else is left. ``limit <= 0`` means unlimited.
    """
    entries: list[tuple[str, str]] = []
    for part in parts or []:
        if isinstance(part, (tuple, list)) and len(part) == 2:
            role, text = part
        else:
            continue  # a malformed part must not break the supervisor path
        entries.append((_turn_log_role(role), "" if text is None else str(text)))
    if not entries:
        return ""
    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = DEFAULT_TURN_LOG_LIMIT

    last_assistant = max(
        (index for index, (role, _) in enumerate(entries) if role == "assistant"),
        default=-1,
    )
    blocks = [
        _TurnBlock(
            role=role,
            text=text,
            priority=_turn_priority(role, text, final_assistant=index == last_assistant),
            index=index,
        )
        for index, (role, text) in enumerate(entries)
    ]
    separator = "\n\n"
    if safe_limit <= 0:
        return separator.join(block.render() for block in blocks)
    for block in blocks:
        block.cap(safe_limit)
    if _packed_len(blocks, separator) <= safe_limit:
        return separator.join(block.render() for block in blocks)

    order = sorted(
        (block for block in blocks if block.priority <= _PRIORITY_KEEP),
        key=lambda block: (block.priority, block.index),
    )
    size = _packed_len(blocks, separator)
    dropped = set()
    for block in order:
        if size <= safe_limit or block.priority == _PRIORITY_KEEP:
            break
        size -= len(block.render()) + len(separator)
        dropped.add(block.index)
    blocks = [b for b in blocks if b.index not in dropped]

    while blocks and _packed_len(blocks, separator) > safe_limit:
        biggest = max(blocks, key=lambda block: len(block.text))
        excess = _packed_len(blocks, separator) - safe_limit
        new_len = max(_MIN_TURN_BLOCK_CHARS, len(biggest.text) - excess)
        if new_len >= len(biggest.text):
            blocks.pop(0)
            continue
        trimmed = _head_tail(biggest.text, new_len)
        if len(trimmed) >= len(biggest.text):
            break
        biggest.text = trimmed
    return separator.join(block.render() for block in blocks)
