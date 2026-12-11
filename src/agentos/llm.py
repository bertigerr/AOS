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
    thought_signature: str = ""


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
        cls, *, input_tokens: int, cached_tokens: int, output_tokens: int, context_window_tokens: int,
        cache_write_tokens: int = 0
    ) -> UsageStats:
        safe_in = max(0, input_tokens)
        safe_cached, safe_out = max(0, min(cached_tokens, safe_in)), max(0, output_tokens)
        kv_hit = round((100.0 * safe_cached) / safe_in, 1) if safe_in > 0 else 0.0
        ctx = round((100.0 * (safe_in + safe_out)) / max(1, context_window_tokens), 1)
        return cls(safe_in, safe_cached, max(0, cache_write_tokens), safe_out, ctx, kv_hit)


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
    method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_sec: float = 120.0
) -> tuple[int, bytes]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise LLMError(f"Unsupported or invalid LLM endpoint URL: {url!r}")
    path = f"{parsed.path or '/'}?{parsed.query}" if parsed.query else (parsed.path or "/")
    conn: http.client.HTTPConnection
    if parsed.scheme == "https":
        ctx = ssl.create_default_context()
        conn = http.client.HTTPSConnection(parsed.hostname, port=parsed.port or 443, timeout=timeout_sec, context=ctx)
    else:
        conn = http.client.HTTPConnection(parsed.hostname, port=parsed.port or 80, timeout=timeout_sec)
    try:
        conn.request(method, path, body=body, headers=dict(headers))
        resp = conn.getresponse()
        return resp.status, resp.read()
    except OSError as exc:
        raise LLMError(f"LLM transport error contacting {parsed.hostname}: {exc}") from exc
    finally:
        conn.close()


class HttpLLMClient:
    """Stateless HTTP client for ROOT session calls across anthropic, openai_compat, and gemini."""

    def __init__(
        self, config: RootConfig, *, api_key: str | None = None, transport: TransportFn = stdlib_http_transport,
        timeout_sec: float = 120.0
    ) -> None:
        self.config, self._explicit_api_key = config, api_key
        self._transport, self._timeout_sec = transport, timeout_sec

    def complete(self, request: LLMRequest) -> LLMResponse:
        key = (
            self._explicit_api_key
            if self._explicit_api_key is not None
            else resolve_secret_ref(self.config.api_key_ref)
        )
        if self.config.provider == "anthropic":
            return self._parse_anthropic(self._post_json(*self._build_anthropic(request, key)))
        if self.config.provider == "openai_compat":
            return self._parse_openai_compat(self._post_json(*self._build_openai_compat(request, key)))
        if self.config.provider == "gemini":
            return self._parse_gemini(self._post_json(*self._build_gemini(request, key)))
        raise LLMError(f"Unsupported provider: {self.config.provider!r}")

    def _post_json(self, url: str, headers: Mapping[str, str], payload: Mapping[str, Any]) -> Mapping[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, raw = self._transport("POST", url, headers, body, self._timeout_sec)
        text = raw.decode("utf-8", errors="replace")
        if not (200 <= status < 300):
            raise LLMError(f"LLM HTTP {status} from {self.config.provider}: {text[:400]}")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Invalid JSON from {self.config.provider}: {text[:200]}") from exc
        if not isinstance(parsed, Mapping):
            raise LLMError(f"Expected JSON object from {self.config.provider}")
        return parsed

    def _build_anthropic(self, req: LLMRequest, api_key: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = (self.config.base_url or "https://api.anthropic.com").rstrip("/")
        url = (
            base
            if base.endswith("/v1/messages")
            else (f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages")
        )
        headers = {"content-type": "application/json", "x-api-key": api_key, "anthropic-version": "2023-06-01"}
        sys_blocks = [
            {"type": "text", "text": z, "cache_control": {"type": "ephemeral"}} for z in (req.zone_a, req.zone_b) if z
        ]
        wire_msgs: list[dict[str, Any]] = []
        for msg in req.messages:
            if msg.role == "user":
                blk = {"type": "text", "text": msg.content}
                if wire_msgs and wire_msgs[-1]["role"] == "user":
                    wire_msgs[-1]["content"].append(blk)
                else:
                    wire_msgs.append({"role": "user", "content": [blk]})
            elif msg.role == "assistant":
                blks: list[dict[str, Any]] = [{"type": "text", "text": msg.content}] if msg.content else []
                blks.extend(
                    {"type": "tool_use", "id": tc.call_id, "name": tc.name, "input": tc.arguments}
                    for tc in msg.tool_calls
                )
                wire_msgs.append({"role": "assistant", "content": blks or [{"type": "text", "text": "(empty)"}]})
            elif msg.role == "tool":
                trs = [
                    {"type": "tool_result", "tool_use_id": tr.call_id, "content": tr.output, "is_error": tr.is_error}
                    for tr in msg.tool_results
                ]
                if wire_msgs and wire_msgs[-1]["role"] == "user":
                    wire_msgs[-1]["content"].extend(trs)
                else:
                    wire_msgs.append({"role": "user", "content": trs})
        payload: dict[str, Any] = {
            "model": self.config.model, "max_tokens": self.config.max_output_tokens, "system": sys_blocks,
            "messages": wire_msgs
        }
        if req.tools:
            payload["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": dict(t.input_schema)} for t in req.tools
            ]
            if req.force_tool_name:
                payload["tool_choice"] = {"type": "tool", "name": req.force_tool_name}
        return url, headers, payload

    def _parse_anthropic(self, data: Mapping[str, Any]) -> LLMResponse:
        texts, calls = [], []
        for blk in _as_list(data.get("content")):
            if not isinstance(blk, Mapping):
                continue
            if blk.get("type") == "text":
                texts.append(str(blk.get("text", "")))
            elif blk.get("type") == "tool_use":
                calls.append(
                    ToolCall(str(blk.get("id", "")), str(blk.get("name", "")), dict(_as_map(blk.get("input"))))
                )
        u = _as_map(data.get("usage"))
        uncached, c_write, c_read = (
            int(u.get("input_tokens", 0) or 0), int(u.get("cache_creation_input_tokens", 0) or 0),
            int(u.get("cache_read_input_tokens", 0) or 0)
        )
        usage = UsageStats.compute(
            input_tokens=uncached + c_write + c_read, cached_tokens=c_read, cache_write_tokens=c_write,
            output_tokens=int(u.get("output_tokens", 0) or 0),
            context_window_tokens=self.config.context_window_tokens
        )
        return LLMResponse("\n".join(p for p in texts if p), tuple(calls), usage, str(data.get("stop_reason", "")))

    def _build_openai_compat(self, req: LLMRequest, api_key: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        url = (
            base
            if base.endswith("/chat/completions")
            else (f"{base}/v1/chat/completions" if not urlsplit(base).path.strip("/") else f"{base}/chat/completions")
        )
        headers = {"content-type": "application/json", "authorization": f"Bearer {api_key}"}
        sys_prefix = "\n\n".join(p for p in (req.zone_a, req.zone_b) if p)
        wire_msgs: list[dict[str, Any]] = [{"role": "system", "content": sys_prefix}] if sys_prefix else []
        for msg in req.messages:
            if msg.role == "user":
                wire_msgs.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                entry: dict[str, Any] = {
                    "role": "assistant", "content": (msg.content or None) if msg.tool_calls else msg.content
                }
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
                        }
                        for tc in msg.tool_calls
                    ]
                wire_msgs.append(entry)
            elif msg.role == "tool":
                wire_msgs.extend(
                    {"role": "tool", "tool_call_id": tr.call_id, "content": tr.output} for tr in msg.tool_results
                )
        payload: dict[str, Any] = {
            "model": self.config.model, "max_tokens": self.config.max_output_tokens, "messages": wire_msgs
        }
        if req.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": dict(t.input_schema)},
                }
                for t in req.tools
            ]
            if req.force_tool_name:
                payload["tool_choice"] = {"type": "function", "function": {"name": req.force_tool_name}}
        return url, headers, payload

    def _parse_openai_compat(self, data: Mapping[str, Any]) -> LLMResponse:
        choices = _as_list(data.get("choices"))
        first = _as_map(choices[0]) if choices else {}
        msg = _as_map(first.get("message"))
        text = str(msg["content"]) if msg.get("content") is not None else ""
        calls: list[ToolCall] = []
        for idx, item in enumerate(_as_list(msg.get("tool_calls"))):
            if not isinstance(item, Mapping):
                continue
            fn = _as_map(item.get("function"))
            raw_args = fn.get("arguments", "{}")
            args: dict[str, Any] = {}
            if isinstance(raw_args, str) and raw_args.strip():
                try:
                    args = dict(_as_map(json.loads(raw_args)))
                except json.JSONDecodeError:
                    args = {}
            elif isinstance(raw_args, Mapping):
                args = dict(raw_args)
            calls.append(ToolCall(str(item.get("id") or f"call_{idx}"), str(fn.get("name", "")), args))
        u = _as_map(data.get("usage"))
        cached = int(
            _as_map(u.get("prompt_tokens_details")).get("cached_tokens", u.get("prompt_cache_hit_tokens", 0)) or 0
        )
        prompt_tok = int(u.get("prompt_tokens", 0) or (cached + int(u.get("prompt_cache_miss_tokens", 0) or 0)))
        usage = UsageStats.compute(
            input_tokens=prompt_tok, cached_tokens=cached, output_tokens=int(u.get("completion_tokens", 0) or 0),
            context_window_tokens=self.config.context_window_tokens
        )
        return LLMResponse(text, tuple(calls), usage, str(first.get("finish_reason", "")))

    def _build_gemini(self, req: LLMRequest, api_key: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = (self.config.base_url or "https://generativelanguage.googleapis.com").rstrip("/")
        mid = self.config.model.removeprefix("models/")
        url = (
            base
            if base.endswith(":generateContent")
            else (
                f"{base}/models/{mid}:generateContent"
                if base.endswith(("/v1beta", "/v1"))
                else f"{base}/v1beta/models/{mid}:generateContent"
            )
        )
        headers = {"content-type": "application/json", "x-goog-api-key": api_key}
        contents: list[dict[str, Any]] = []
        for msg in req.messages:
            if msg.role == "user":
                _append_gemini_user_parts(contents, [{"text": msg.content}])
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = [{"text": msg.content}] if msg.content else []
                for tc in msg.tool_calls:
                    fc_part: dict[str, Any] = {"functionCall": {"name": tc.name, "args": tc.arguments}}
                    if tc.thought_signature:
                        fc_part["thoughtSignature"] = tc.thought_signature
                    parts.append(fc_part)
                contents.append({"role": "model", "parts": parts or [{"text": "(empty)"}]})
            elif msg.role == "tool":
                fr = [
                    {"functionResponse": {"name": tr.name, "response": {"output": tr.output, "is_error": tr.is_error}}}
                    for tr in msg.tool_results
                ]
                _append_gemini_user_parts(contents, fr)
        payload: dict[str, Any] = {
            "contents": contents, "generationConfig": {"maxOutputTokens": self.config.max_output_tokens}
        }
        sys_parts = [{"text": p} for p in (req.zone_a, req.zone_b) if p]
        if sys_parts:
            payload["systemInstruction"] = {"parts": sys_parts}
        if req.tools:
            decls = [
                {"name": t.name, "description": t.description, "parameters": dict(t.input_schema)} for t in req.tools
            ]
            payload["tools"] = [{"functionDeclarations": decls}]
            if req.force_tool_name:
                payload["toolConfig"] = {
                    "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [req.force_tool_name]}
                }
        return url, headers, payload

    def _parse_gemini(self, data: Mapping[str, Any]) -> LLMResponse:
        cands = _as_list(data.get("candidates"))
        first = _as_map(cands[0]) if cands else {}
        texts, calls = [], []
        for idx, part in enumerate(_as_list(_as_map(first.get("content")).get("parts"))):
            if not isinstance(part, Mapping):
                continue
            if "text" in part and not part.get("thought"):
                texts.append(str(part["text"]))
            fc = part.get("functionCall")
            if isinstance(fc, Mapping):
                calls.append(
                    ToolCall(
                        f"gemini_call_{idx}", str(fc.get("name", "")), dict(_as_map(fc.get("args"))),
                        str(part.get("thoughtSignature", ""))
                    )
                )
        meta = _as_map(data.get("usageMetadata"))
        usage = UsageStats.compute(
            input_tokens=int(meta.get("promptTokenCount", 0) or 0),
            cached_tokens=int(meta.get("cachedContentTokenCount", 0) or 0),
            output_tokens=int(meta.get("candidatesTokenCount", 0) or 0),
            context_window_tokens=self.config.context_window_tokens,
        )
        return LLMResponse("\n".join(p for p in texts if p), tuple(calls), usage, str(first.get("finishReason", "")))


def _append_gemini_user_parts(contents: list[dict[str, Any]], parts: list[dict[str, Any]]) -> None:
    if contents and contents[-1]["role"] == "user":
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": "user", "parts": parts})


def _as_map(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _as_list(val: Any) -> list[Any]:
    return val if isinstance(val, list) else []
