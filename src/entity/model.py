"""Provider-independent contract used by ROOT and workers."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

Role = Literal["user", "assistant", "tool"]
TransportFn = Callable[[str, str, Mapping[str, str], bytes, float], tuple[int, bytes]]

class LLMError(RuntimeError):
    """Raised when an LLM HTTP call fails or returns a malformed payload."""

@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]

@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str = ""

@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    name: str
    output: str
    is_error: bool = False
    error_kind: str = ""

@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_results: tuple[ToolResult, ...] = ()

@dataclass(frozen=True, slots=True)
class UsageStats:
    input_tokens: int
    cached_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int
    ctx_pct: float
    kv_hit_pct: float | None
    reported: bool = True  # Token totals, independent of optional provider counters.
    reasoning_tokens: int | None = None

    @classmethod
    def compute(
        cls, *, input_tokens: int, cached_tokens: int | None, output_tokens: int, context_window_tokens: int,
        cache_write_tokens: int | None = None, reported: bool = True, reasoning_tokens: int | None = None
    ) -> UsageStats:
        safe_in, safe_out = max(0, input_tokens), max(0, output_tokens)
        safe_cached = None if cached_tokens is None or not safe_in else max(0, min(cached_tokens, safe_in))
        kv_hit = None
        if safe_cached is not None:
            pct = 100.0 * safe_cached / safe_in
            kv_hit = round(pct, 1) or pct  # A small positive hit is not a measured zero.
        ctx = round((100.0 * (safe_in + safe_out)) / max(1, context_window_tokens), 1)
        written = None if cache_write_tokens is None else max(0, cache_write_tokens)
        return cls(safe_in, safe_cached, written, safe_out, ctx, kv_hit, reported, reasoning_tokens)

@dataclass(frozen=True, slots=True)
class LLMRequest:
    zone_a: str
    zone_b: str
    messages: tuple[ChatMessage, ...]
    tools: tuple[ToolSpec, ...] = ()
    force_tool_name: str | None = None
    prefix_version: int = 3  # Wire layout, fixed for the lifetime of a ROOT epoch.
    cache_session_id: str | None = None  # Opaque routing ID, not an authentication credential.

@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: UsageStats
    stop_reason: str = ""

class LLMClient(Protocol):
    def complete(self, request: LLMRequest) -> LLMResponse: ...


@runtime_checkable
class ConfiguredLLMClient(Protocol):
    config: Any

    def check_configured(self) -> None: ...
    def with_timeout(self, seconds: float) -> LLMClient: ...
    def complete(self, request: LLMRequest) -> LLMResponse: ...
