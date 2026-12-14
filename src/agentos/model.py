"""Provider-independent contract used by ROOT and workers."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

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
    cached_tokens: int
    cache_write_tokens: int
    output_tokens: int
    ctx_pct: float
    kv_hit_pct: float
    reported: bool = True

    @classmethod
    def compute(
        cls, *, input_tokens: int, cached_tokens: int, output_tokens: int, context_window_tokens: int,
        cache_write_tokens: int = 0, reported: bool = True
    ) -> UsageStats:
        safe_in = max(0, input_tokens)
        safe_cached, safe_out = max(0, min(cached_tokens, safe_in)), max(0, output_tokens)
        kv_hit = round((100.0 * safe_cached) / safe_in, 1) if safe_in > 0 else 0.0
        ctx = round((100.0 * (safe_in + safe_out)) / max(1, context_window_tokens), 1)
        return cls(safe_in, safe_cached, max(0, cache_write_tokens), safe_out, ctx, kv_hit, reported)

@dataclass(frozen=True, slots=True)
class LLMRequest:
    zone_a: str
    zone_b: str
    messages: tuple[ChatMessage, ...]
    tools: tuple[ToolSpec, ...] = ()
    force_tool_name: str | None = None

@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    tool_calls: tuple[ToolCall, ...]
    usage: UsageStats
    stop_reason: str = ""

class LLMClient(Protocol):
    def complete(self, request: LLMRequest) -> LLMResponse: ...
