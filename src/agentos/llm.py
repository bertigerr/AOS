"""Stateless ROOT LLM HTTP client supporting anthropic, openai_compat, and gemini (stdlib only)."""

from __future__ import annotations

import http.client
import json
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from agentos.config import RootConfig, resolve_secret_ref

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


@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    name: str
    output: str
    is_error: bool = False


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

    @classmethod
    def compute(
        cls,
        *,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        context_window_tokens: int,
        cache_write_tokens: int = 0,
    ) -> UsageStats:
        safe_in = max(0, input_tokens)
        safe_cached = max(0, min(cached_tokens, safe_in))
        safe_out = max(0, output_tokens)
        window = max(1, context_window_tokens)
        kv_hit = round((100.0 * safe_cached) / safe_in, 1) if safe_in > 0 else 0.0
        ctx = round((100.0 * (safe_in + safe_out)) / window, 1)
        return cls(
            input_tokens=safe_in,
            cached_tokens=safe_cached,
            cache_write_tokens=max(0, cache_write_tokens),
            output_tokens=safe_out,
            ctx_pct=ctx,
            kv_hit_pct=kv_hit,
        )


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


def stdlib_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout_sec: float = 120.0,
) -> tuple[int, bytes]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise LLMError(f"Unsupported or invalid LLM endpoint URL: {url!r}")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn: http.client.HTTPConnection
    if parsed.scheme == "https":
        port = parsed.port or 443
        conn = http.client.HTTPSConnection(
            parsed.hostname,
            port=port,
            timeout=timeout_sec,
            context=ssl.create_default_context(),
        )
    else:
        port = parsed.port or 80
        conn = http.client.HTTPConnection(parsed.hostname, port=port, timeout=timeout_sec)

    try:
        conn.request(method, path, body=body, headers=dict(headers))
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, raw
    except OSError as exc:
        raise LLMError(f"LLM transport error contacting {parsed.hostname}: {exc}") from exc
    finally:
        conn.close()


class HttpLLMClient:
    """Stateless HTTP client for ROOT session calls across anthropic, openai_compat, and gemini."""

    def __init__(
        self,
        config: RootConfig,
        *,
        api_key: str | None = None,
        transport: TransportFn = stdlib_http_transport,
        timeout_sec: float = 120.0,
    ) -> None:
        self.config = config
        self._explicit_api_key = api_key
        self._transport = transport
        self._timeout_sec = timeout_sec

    def _resolve_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key
        return resolve_secret_ref(self.config.api_key_ref, required=True)

    def complete(self, request: LLMRequest) -> LLMResponse:
        provider = self.config.provider
        api_key = self._resolve_key()
        if provider == "anthropic":
            url, headers, payload = self._build_anthropic(request, api_key)
            data = self._post_json(url, headers, payload)
            return self._parse_anthropic(data)
        if provider == "openai_compat":
            url, headers, payload = self._build_openai_compat(request, api_key)
            data = self._post_json(url, headers, payload)
            return self._parse_openai_compat(data)
        if provider == "gemini":
            url, headers, payload = self._build_gemini(request, api_key)
            data = self._post_json(url, headers, payload)
            return self._parse_gemini(data)
        raise LLMError(f"Unsupported provider: {provider!r}")

    def _post_json(self, url: str, headers: Mapping[str, str], payload: Mapping[str, Any]) -> Mapping[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, raw = self._transport("POST", url, headers, body, self._timeout_sec)
        text = raw.decode("utf-8", errors="replace")
        if status < 200 or status >= 300:
            preview = text[:400]
            raise LLMError(f"LLM HTTP {status} from {self.config.provider}: {preview}")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Invalid JSON from {self.config.provider}: {text[:200]}") from exc
        if not isinstance(parsed, Mapping):
            raise LLMError(f"Expected JSON object from {self.config.provider}")
        return parsed

    def _build_anthropic(
        self,
        req: LLMRequest,
        api_key: str,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = (self.config.base_url or "https://api.anthropic.com").rstrip("/")
        if base.endswith("/v1/messages"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/messages"
        else:
            url = f"{base}/v1/messages"

        headers = {
            "content-type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        system_blocks: list[dict[str, Any]] = []
        if req.zone_a:
            system_blocks.append(
                {"type": "text", "text": req.zone_a, "cache_control": {"type": "ephemeral"}}
            )
        if req.zone_b:
            system_blocks.append(
                {"type": "text", "text": req.zone_b, "cache_control": {"type": "ephemeral"}}
            )

        wire_msgs: list[dict[str, Any]] = []
        for msg in req.messages:
            if msg.role == "user":
                block = {"type": "text", "text": msg.content}
                if wire_msgs and wire_msgs[-1]["role"] == "user":
                    wire_msgs[-1]["content"].append(block)
                else:
                    wire_msgs.append({"role": "user", "content": [block]})
            elif msg.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for tc in msg.tool_calls:
                    blocks.append(
                        {"type": "tool_use", "id": tc.call_id, "name": tc.name, "input": tc.arguments}
                    )
                wire_msgs.append({"role": "assistant", "content": blocks})
            elif msg.role == "tool":
                tr_blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": tr.call_id,
                        "content": tr.output,
                        "is_error": tr.is_error,
                    }
                    for tr in msg.tool_results
                ]
                if wire_msgs and wire_msgs[-1]["role"] == "user":
                    wire_msgs[-1]["content"].extend(tr_blocks)
                else:
                    wire_msgs.append({"role": "user", "content": tr_blocks})

        payload: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_output_tokens,
            "system": system_blocks,
            "messages": wire_msgs,
        }
        if req.tools:
            payload["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": dict(t.input_schema),
                }
                for t in req.tools
            ]
            if req.force_tool_name:
                payload["tool_choice"] = {"type": "tool", "name": req.force_tool_name}
        return url, headers, payload

    def _parse_anthropic(self, data: Mapping[str, Any]) -> LLMResponse:
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        content = data.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                b_type = block.get("type")
                if b_type == "text":
                    text_parts.append(str(block.get("text", "")))
                elif b_type == "tool_use":
                    raw_in = block.get("input")
                    args = dict(raw_in) if isinstance(raw_in, Mapping) else {}
                    calls.append(
                        ToolCall(
                            call_id=str(block.get("id", "")),
                            name=str(block.get("name", "")),
                            arguments=args,
                        )
                    )
        usage_raw = data.get("usage")
        u_map = usage_raw if isinstance(usage_raw, Mapping) else {}
        uncached_in = int(u_map.get("input_tokens", 0) or 0)
        cache_write = int(u_map.get("cache_creation_input_tokens", 0) or 0)
        cache_read = int(u_map.get("cache_read_input_tokens", 0) or 0)
        out_tok = int(u_map.get("output_tokens", 0) or 0)
        total_in = uncached_in + cache_write + cache_read
        usage = UsageStats.compute(
            input_tokens=total_in,
            cached_tokens=cache_read,
            cache_write_tokens=cache_write,
            output_tokens=out_tok,
            context_window_tokens=self.config.context_window_tokens,
        )
        return LLMResponse(
            text="\n".join(p for p in text_parts if p),
            tool_calls=tuple(calls),
            usage=usage,
            stop_reason=str(data.get("stop_reason", "")),
        )

    def _build_openai_compat(
        self,
        req: LLMRequest,
        api_key: str,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        if base.endswith("/chat/completions"):
            url = base
        elif not urlsplit(base).path.strip("/"):
            url = f"{base}/v1/chat/completions"
        else:
            url = f"{base}/chat/completions"

        headers = {
            "content-type": "application/json",
            "authorization": f"Bearer {api_key}",
        }
        sys_prefix = "\n\n".join(part for part in (req.zone_a, req.zone_b) if part)
        wire_msgs: list[dict[str, Any]] = []
        if sys_prefix:
            wire_msgs.append({"role": "system", "content": sys_prefix})

        for msg in req.messages:
            if msg.role == "user":
                wire_msgs.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": msg.content or None}
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                wire_msgs.append(entry)
            elif msg.role == "tool":
                for tr in msg.tool_results:
                    wire_msgs.append(
                        {"role": "tool", "tool_call_id": tr.call_id, "content": tr.output}
                    )

        payload: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_output_tokens,
            "messages": wire_msgs,
        }
        if req.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": dict(t.input_schema),
                    },
                }
                for t in req.tools
            ]
            if req.force_tool_name:
                payload["tool_choice"] = {
                    "type": "function",
                    "function": {"name": req.force_tool_name},
                }
        return url, headers, payload

    def _parse_openai_compat(self, data: Mapping[str, Any]) -> LLMResponse:
        choices = data.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else {}
        first_map = first if isinstance(first, Mapping) else {}
        msg_raw = first_map.get("message")
        msg = msg_raw if isinstance(msg_raw, Mapping) else {}

        raw_content = msg.get("content")
        text = str(raw_content) if raw_content is not None else ""
        calls: list[ToolCall] = []
        raw_tcs = msg.get("tool_calls")
        if isinstance(raw_tcs, list):
            for idx, item in enumerate(raw_tcs):
                if not isinstance(item, Mapping):
                    continue
                fn_raw = item.get("function")
                fn = fn_raw if isinstance(fn_raw, Mapping) else {}
                raw_args = fn.get("arguments", "{}")
                parsed_args: dict[str, Any] = {}
                if isinstance(raw_args, str) and raw_args.strip():
                    try:
                        loaded = json.loads(raw_args)
                        if isinstance(loaded, Mapping):
                            parsed_args = dict(loaded)
                    except json.JSONDecodeError:
                        parsed_args = {}
                elif isinstance(raw_args, Mapping):
                    parsed_args = dict(raw_args)
                calls.append(
                    ToolCall(
                        call_id=str(item.get("id") or f"call_{idx}"),
                        name=str(fn.get("name", "")),
                        arguments=parsed_args,
                    )
                )

        u_raw = data.get("usage")
        u_map = u_raw if isinstance(u_raw, Mapping) else {}
        details_raw = u_map.get("prompt_tokens_details")
        details = details_raw if isinstance(details_raw, Mapping) else {}
        cached = int(
            details.get("cached_tokens", u_map.get("prompt_cache_hit_tokens", 0)) or 0
        )
        miss = int(u_map.get("prompt_cache_miss_tokens", 0) or 0)
        prompt_tok = int(u_map.get("prompt_tokens", 0) or (cached + miss))
        out_tok = int(u_map.get("completion_tokens", 0) or 0)
        usage = UsageStats.compute(
            input_tokens=prompt_tok,
            cached_tokens=cached,
            output_tokens=out_tok,
            context_window_tokens=self.config.context_window_tokens,
        )
        return LLMResponse(
            text=text,
            tool_calls=tuple(calls),
            usage=usage,
            stop_reason=str(first_map.get("finish_reason", "")),
        )

    def _build_gemini(
        self,
        req: LLMRequest,
        api_key: str,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = (self.config.base_url or "https://generativelanguage.googleapis.com").rstrip("/")
        model_id = self.config.model.removeprefix("models/")
        if base.endswith(":generateContent"):
            url = base
        elif base.endswith(("/v1beta", "/v1")):
            url = f"{base}/models/{model_id}:generateContent"
        else:
            url = f"{base}/v1beta/models/{model_id}:generateContent"

        headers = {
            "content-type": "application/json",
            "x-goog-api-key": api_key,
        }
        sys_parts = [{"text": part} for part in (req.zone_a, req.zone_b) if part]
        contents: list[dict[str, Any]] = []
        for msg in req.messages:
            if msg.role == "user":
                contents.append({"role": "user", "parts": [{"text": msg.content}]})
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
                contents.append({"role": "model", "parts": parts})
            elif msg.role == "tool":
                fr_parts = [
                    {
                        "functionResponse": {
                            "name": tr.name,
                            "response": {"output": tr.output, "is_error": tr.is_error},
                        }
                    }
                    for tr in msg.tool_results
                ]
                contents.append({"role": "user", "parts": fr_parts})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"maxOutputTokens": self.config.max_output_tokens},
        }
        if sys_parts:
            payload["systemInstruction"] = {"parts": sys_parts}
        if req.tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": dict(t.input_schema),
                        }
                        for t in req.tools
                    ]
                }
            ]
            if req.force_tool_name:
                payload["toolConfig"] = {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": [req.force_tool_name],
                    }
                }
        return url, headers, payload

    def _parse_gemini(self, data: Mapping[str, Any]) -> LLMResponse:
        candidates = data.get("candidates")
        first = candidates[0] if isinstance(candidates, list) and candidates else {}
        first_map = first if isinstance(first, Mapping) else {}
        content_raw = first_map.get("content")
        content = content_raw if isinstance(content_raw, Mapping) else {}
        parts = content.get("parts")

        text_parts: list[str] = []
        calls: list[ToolCall] = []
        if isinstance(parts, list):
            for idx, part in enumerate(parts):
                if not isinstance(part, Mapping):
                    continue
                if "text" in part:
                    text_parts.append(str(part["text"]))
                if "functionCall" in part and isinstance(part["functionCall"], Mapping):
                    fc = part["functionCall"]
                    raw_args = fc.get("args")
                    args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                    calls.append(
                        ToolCall(
                            call_id=f"gemini_call_{idx}",
                            name=str(fc.get("name", "")),
                            arguments=args,
                        )
                    )

        meta_raw = data.get("usageMetadata")
        meta = meta_raw if isinstance(meta_raw, Mapping) else {}
        prompt_tok = int(meta.get("promptTokenCount", 0) or 0)
        cached_tok = int(meta.get("cachedContentTokenCount", 0) or 0)
        out_tok = int(meta.get("candidatesTokenCount", 0) or 0)
        usage = UsageStats.compute(
            input_tokens=prompt_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
            context_window_tokens=self.config.context_window_tokens,
        )
        return LLMResponse(
            text="\n".join(p for p in text_parts if p),
            tool_calls=tuple(calls),
            usage=usage,
            stop_reason=str(first_map.get("finishReason", "")),
        )
