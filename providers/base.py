from __future__ import annotations

import copy
import errno
import json
import re
import socket
import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx


def _deep_merge_dict(target: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    for key, value in source.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            target[key] = _deep_merge_dict(dict(existing), value)
        else:
            target[key] = copy.deepcopy(value)
    return target


def merge_extra_body(
    payload: dict[str, Any],
    options: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deep-merge options['extra_body'] into the outgoing upstream request payload."""
    if not isinstance(options, dict):
        return payload
    extra = options.get("extra_body")
    if isinstance(extra, dict) and extra:
        _deep_merge_dict(payload, extra)
    return payload

# [AutoC 2026-07-28] Anthropic 要求 tool_call id 匹配 ^[a-zA-Z0-9_-]+$。
# 某些上游 OpenAI 兼容端点返回 "grep:9"、"shell:0" 等含冒号的 id。
_TOOL_ID_CLEAN_RE = re.compile(r'[^a-zA-Z0-9_-]')
_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_ESCAPED_SURROGATE_RE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")


def sanitize_tool_call_id(raw_id: str) -> str:
    """将 tool_call id 中不合规的字符替换为下划线。"""
    if not raw_id:
        return raw_id
    return _TOOL_ID_CLEAN_RE.sub('_', raw_id)


def replace_lone_surrogates(value: Any) -> Any:
    """Replace lone UTF-16 surrogate code points with U+FFFD recursively."""
    if isinstance(value, str):
        return _LONE_SURROGATE_RE.sub("\ufffd", value) if _LONE_SURROGATE_RE.search(value) else value
    if isinstance(value, dict):
        changed = False
        out: dict[Any, Any] = {}
        for k, v in value.items():
            nk = replace_lone_surrogates(k)
            nv = replace_lone_surrogates(v)
            if nk is not k or nv is not v:
                changed = True
            out[nk] = nv
        return out if changed else value
    if isinstance(value, list):
        changed = False
        out_list = []
        for v in value:
            nv = replace_lone_surrogates(v)
            if nv is not v:
                changed = True
            out_list.append(nv)
        return out_list if changed else value
    if isinstance(value, tuple):
        items = tuple(replace_lone_surrogates(v) for v in value)
        return items if any(a is not b for a, b in zip(items, value)) else value
    return value


def sanitize_json_surrogates(text: str) -> str:
    """Replace lone surrogates directly or inside JSON-escaped text with U+FFFD."""
    if not isinstance(text, str) or not text:
        return text
    cleaned = replace_lone_surrogates(text)
    if not _ESCAPED_SURROGATE_RE.search(cleaned):
        return cleaned
    try:
        parsed = json.loads(cleaned)
    except (ValueError, TypeError):
        return cleaned
    sanitized = replace_lone_surrogates(parsed)
    if sanitized is parsed:
        return cleaned
    return json.dumps(sanitized, ensure_ascii=False)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def __post_init__(self):
        # 入口防御：阻止脏 id 进入系统
        if self.id:
            self.id = sanitize_tool_call_id(self.id)


@dataclass
class ProviderResponse:
    """A rust-like provider result.

    - ok=True  -> text/tool_calls are valid
    - ok=False -> error contains a human-readable error message

    Worker loops should NOT rely on exceptions for normal provider failures
    (timeout, 4xx/5xx, invalid payload...).
    """

    ok: bool
    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    # Unified display text: API reasoning or a summary. Replay data belongs to
    # provider_meta; the engine must not turn this text into request fields.
    reasoning: str | None = None
    error: str | None = None
    status_code: int | None = None
    raw: dict[str, Any] | None = None
    usage: dict[str, int] | None = None  # {"prompt_tokens": N, "completion_tokens": N, "total_tokens": N}
    # [refactor 2026-04-18] 新增：provider 解析出的内联附件（图片等）
    inline_data: list[dict] = field(default_factory=list)
    # [refactor 2026-04-18] 新增：provider 私有元数据，engine 只搬运不解读
    provider_meta: dict[str, Any] = field(default_factory=dict)
    error_kind: str | None = None

    def __post_init__(self) -> None:
        if self.ok or self.error_kind is not None:
            return
        if self.status_code in (401, 407):
            self.error_kind = "authentication_error"
        elif self.status_code == 403:
            self.error_kind = "permission_denied"
        elif self.status_code == 429:
            self.error_kind = "rate_limit"
        elif self.status_code in (400, 404, 405, 413, 415, 422):
            self.error_kind = "invalid_request"


def transport_error_kind(exc: Exception, *, response_started: bool = False) -> str | None:
    """Only a failed connection setup is eligible for deferred network recovery."""
    if isinstance(exc, httpx.ReadTimeout):
        return "read_timeout"
    if isinstance(exc, (httpx.ReadError, httpx.RemoteProtocolError)):
        return "stream_interrupted"
    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
        return "invalid_request"
    if isinstance(exc, httpx.ProxyError):
        return "proxy_error"
    if isinstance(exc, ssl.SSLError):
        return "certificate_error"
    if not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, socket.gaierror)):
        return None
    # A stream callback can itself raise a connection error after the model
    # accepted the request. Never treat that as failure to reach the model.
    if response_started:
        return "stream_interrupted"

    # HTTPX wraps both DNS and TLS failures in ConnectError. AnyIO can group
    # failures for multiple addresses. A permanent cause rules out recovery.
    kind = "connect_timeout" if isinstance(exc, httpx.ConnectTimeout) else "connect_error"
    pending = [exc]
    seen: set[int] = set()
    while pending:
        cause = pending.pop()
        if id(cause) in seen:
            continue
        seen.add(id(cause))
        if isinstance(cause, ssl.SSLError):
            return "certificate_error"
        if isinstance(cause, socket.gaierror):
            if cause.errno != socket.EAI_AGAIN:
                return "dns_error"
            kind = "network_unreachable"
        elif isinstance(cause, (ValueError, PermissionError, httpx.InvalidURL, httpx.UnsupportedProtocol,
                                httpx.LocalProtocolError)):
            return "invalid_request"
        elif isinstance(cause, httpx.ProxyError):
            return "proxy_error"
        elif isinstance(cause, OSError):
            if cause.errno in (errno.EINVAL, errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                return "invalid_request"
            if cause.errno in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH):
                kind = "network_unreachable"
        if isinstance(cause, ExceptionGroup):
            pending.extend(cause.exceptions)
        parent = cause.__cause__ or cause.__context__
        if parent is not None:
            pending.append(parent)

    # Some transports retain only the original diagnostic, without a cause.
    message = str(exc).lower()
    if any(marker in message for marker in ("certificate", "ssl", "tls")):
        return "certificate_error"
    if any(marker in message for marker in ("name or service not known", "nodename nor servname", "[errno 11001]")):
        return "dns_error"
    if "proxy authentication" in message:
        return "proxy_error"
    if "network is unreachable" in message or "no route to host" in message:
        return "network_unreachable"
    return kind


class BaseProvider(ABC):
    # [provider-registry 2026-05-03] provider_name 是自动注册使用的稳定 key。
    # 原因：engine 不应再用 if-elif 认识每个 provider；做法：每个子类声明自己的 key；
    # 目的：新增 provider 文件后可以被 registry 发现，而不用修改 engine 路由代码。
    provider_name: str = ""

    # [fix 2026-04-18] 新增 name 参数：让 engine 能动态获取 provider 名称。
    # [provider-registry 2026-05-03] name 默认回落到 provider_name，避免实例名和注册 key 分叉。
    def __init__(self, *, model: str, name: str = ""):
        self.model = model
        self.name = name or self.provider_name

    def prepare_history(
        self, messages: list[dict[str, Any]], *, tool_mode: str = "native",
    ) -> list[dict[str, Any]]:
        """Choose a request-local history representation inside the provider.

        Inputs are internal messages, including provider metadata. Implementations
        may override this method; the engine never selects a provider's history
        representation. The default uses the configured text/native tool protocol.
        """
        from .tool_format import build_llm_messages, create_tool_formatter

        return build_llm_messages(messages, create_tool_formatter(tool_mode))

    def build_payload(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
        *, tool_mode: str = "native", stream: bool = False,
    ) -> dict[str, Any]:
        """Build an API payload from internal history, also usable by diagnostics."""
        raise NotImplementedError

    @abstractmethod
    async def chat(
        self, *, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
        tool_mode: str = "native",
    ) -> ProviderResponse:
        raise NotImplementedError

    @abstractmethod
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
        # [provider-registry 2026-05-03] 所有内置 provider 已实现流式接口。
        # 在 ABC 中显式声明它，目的：插件作者能看到完整合约，抽象类也能阻止漏实现。
        # [tool-stream 2026-05-19] 新增 on_tool_delta。
        # 原因：tool_call 参数过去只在 provider 内部攒完后返回，前端无法实时预览。
        # 做法：把工具调用增量作为可选 callback 加入统一流式合约。
        # 目的：text、thinking、tool_call 共享同一条实时事件管道，同时不破坏 ProviderResponse。
        raise NotImplementedError
