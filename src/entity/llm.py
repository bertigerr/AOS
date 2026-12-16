"""Public model and transport API."""
from entity.model import (
    ChatMessage,
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResponse,
    Role,
    ToolCall,
    ToolResult,
    ToolSpec,
    TransportFn,
    UsageStats,
)
from entity_adapters.http import HttpLLMClient, stdlib_http_transport

__all__ = [
    "ChatMessage", "HttpLLMClient", "LLMClient", "LLMError", "LLMRequest", "LLMResponse", "Role",
    "ToolCall", "ToolResult", "ToolSpec", "TransportFn", "UsageStats", "stdlib_http_transport",
]
