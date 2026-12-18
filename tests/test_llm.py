"""Stage 1.2 tests: stateless ROOT HTTP LLM client (anthropic, openai_compat, gemini + base_url)."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from entity.config import RootConfig
from entity.model import ChatMessage, LLMError, LLMRequest, ToolCall, ToolResult, ToolSpec
from entity_adapters.http import HttpLLMClient

SAMPLE_TOOL = ToolSpec(
    name="session_rotate",
    description="Rotate epoch and persist global state",
    input_schema={
        "type": "object",
        "properties": {"new_global_state_md": {"type": "string"}},
        "required": ["new_global_state_md"],
    },
)


def test_optional_direct_api_counters_do_not_change_token_totals() -> None:
    client = HttpLLMClient(RootConfig())
    anthropic = client._parse_anthropic({"usage": {"input_tokens": 42, "cache_creation_input_tokens": 8,
                                                   "output_tokens": 7}}).usage
    compat = client._parse_openai_compat({"usage": {"prompt_tokens": 50, "completion_tokens": 7,
                                                   "prompt_tokens_details": {"cached_tokens": None},
                                                   "completion_tokens_details": {"reasoning_tokens": 4}}}).usage
    gemini = client._parse_gemini({"usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 7,
                                                    "thoughtsTokenCount": 3}}).usage
    for usage in (anthropic, compat, gemini):
        assert usage.reported and (usage.input_tokens, usage.output_tokens) == (50, 7)
        assert usage.cached_tokens is None and usage.kv_hit_pct is None
    assert anthropic.cache_write_tokens == 8 and anthropic.reasoning_tokens is None
    assert compat.reasoning_tokens == 4 and gemini.reasoning_tokens == 3
    assert compat.cache_write_tokens is gemini.cache_write_tokens is None
    split = client._parse_openai_compat({"usage": {"prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 24,
                                                  "completion_tokens": 7}}).usage
    assert (split.input_tokens, split.cached_tokens, split.kv_hit_pct) == (32, 8, 25.0)


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
def test_root_history_grows_after_stable_cache_prefix(provider: str) -> None:
    sent: list[dict[str, Any]] = []

    def send(method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        sent.append(json.loads(body))
        return 200, b'{}'

    client = HttpLLMClient(RootConfig(provider=provider), api_key="local", transport=send)
    zone_b = "snapshot\n\n<recent_ui_log_tail>\nold logs\n</recent_ui_log_tail>"
    first = (ChatMessage("user", "question"),)
    next_step = (*first, ChatMessage("assistant", tool_calls=(ToolCall("a", "fs_list", {}),)),
                 ChatMessage("tool", tool_results=(ToolResult("a", "fs_list", "result"),)))
    for messages in (first, next_step):
        client.complete(LLMRequest("frozen", zone_b, messages, (SAMPLE_TOOL,)))
    before, after = sent
    assert before["tools"] == after["tools"]
    if provider == "anthropic":
        assert before["system"] == after["system"] and before["messages"] == after["messages"][:1]
        assert before["cache_control"] == after["cache_control"] == {"type": "ephemeral"}
        assert after["messages"][-1]["content"][0]["type"] == "tool_result"
        client.complete(LLMRequest("frozen", zone_b, first, prefix_version=1))
        assert "cache_control" not in sent[-1]
        client.complete(LLMRequest("brief", "", first))
        assert "cache_control" not in sent[-1]
    else:
        assert before["systemInstruction"] == after["systemInstruction"]
        assert before["contents"] == after["contents"][:1]
        assert "cache_control" not in after and "cachedContent" not in after


def test_anthropic_cache_breakpoints_custom_base_url_and_kv_hit() -> None:
    captured: dict[str, Any] = {}

    def fake_transport(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout: float,
    ) -> tuple[int, bytes]:
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = dict(headers)
        captured["payload"] = json.loads(body.decode("utf-8"))
        captured["timeout"] = timeout
        resp = {
            "content": [
                {"type": "text", "text": "Rotating session now."},
                {
                    "type": "tool_use",
                    "id": "toolu_01",
                    "name": "session_rotate",
                    "input": {"new_global_state_md": "# Global\nClean."},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {
                "input_tokens": 400,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 9600,
                "output_tokens": 200,
            },
        }
        return 200, json.dumps(resp).encode("utf-8")

    cfg = RootConfig(
        provider="anthropic",
        base_url="https://llm-gateway.acme.internal/anthropic",
        model="claude-sonnet-4-5",
        context_window_tokens=100_000,
    )
    client = HttpLLMClient(cfg, api_key="test-anthropic-key", transport=fake_transport)
    req = LLMRequest(
        zone_a="ZONE_A_IMMUTABLE",
        zone_b="ZONE_B_IMMUTABLE",
        messages=(
            ChatMessage(role="user", content="check status"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=(ToolCall(call_id="c0", name="bash", arguments={"cmd": "pwd"}),),
            ),
            ChatMessage(
                role="tool",
                tool_results=(ToolResult(call_id="c0", name="bash", output="/workspace"),),
            ),
        ),
        tools=(SAMPLE_TOOL,),
        force_tool_name="session_rotate",
    )
    res = client.complete(req)

    assert captured["url"] == "https://llm-gateway.acme.internal/anthropic/v1/messages"
    assert captured["headers"]["x-api-key"] == "test-anthropic-key"
    assert "cache_control" not in captured["payload"]
    sys_blocks = captured["payload"]["system"]
    assert len(sys_blocks) == 2
    assert sys_blocks[0] == {
        "type": "text",
        "text": "ZONE_A_IMMUTABLE",
        "cache_control": {"type": "ephemeral"},
    }
    assert sys_blocks[1] == {
        "type": "text",
        "text": "ZONE_B_IMMUTABLE",
        "cache_control": {"type": "ephemeral"},
    }
    assert captured["payload"]["tool_choice"] == {"type": "tool", "name": "session_rotate"}

    # Total input = 400 + 0 + 9600 = 10 000 -> kv_hit = 96.0%; total ctx = 10 200 / 100 000 = 10.2%
    assert res.usage.input_tokens == 10_000
    assert res.usage.cached_tokens == 9_600
    assert res.usage.kv_hit_pct == 96.0
    assert res.usage.ctx_pct == 10.2
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].name == "session_rotate"
    assert res.tool_calls[0].arguments == {"new_global_state_md": "# Global\nClean."}


def test_openai_compat_custom_gateway_tool_calls_and_cached_tokens() -> None:
    captured: dict[str, Any] = {}

    def fake_transport(
        _method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        _timeout: float,
    ) -> tuple[int, bytes]:
        captured["url"] = url
        captured["headers"] = dict(headers)
        captured["payload"] = json.loads(body.decode("utf-8"))
        resp = {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_99",
                                "type": "function",
                                "function": {
                                    "name": "session_rotate",
                                    "arguments": '{"new_global_state_md": "# Updated"}',
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 20_000,
                "completion_tokens": 5_000,
                "prompt_tokens_details": {"cached_tokens": 18_000},
            },
        }
        return 200, json.dumps(resp).encode("utf-8")

    cfg = RootConfig(
        provider="openai_compat",
        base_url="https://llm-gateway.acme.internal/v1",
        model="deepseek-v3-corp",
        context_window_tokens=100_000,
    )
    client = HttpLLMClient(cfg, api_key="corp-gateway-key", transport=fake_transport)
    res = client.complete(
        LLMRequest(
            zone_a="ZA",
            zone_b="ZB",
            messages=(ChatMessage(role="user", content="rotate"),),
            tools=(SAMPLE_TOOL,),
            force_tool_name="session_rotate",
        )
    )

    assert captured["url"] == "https://llm-gateway.acme.internal/v1/chat/completions"
    assert captured["headers"]["authorization"] == "Bearer corp-gateway-key"
    assert captured["payload"]["messages"][0] == {"role": "system", "content": "ZA\n\nZB"}
    assert captured["payload"]["tool_choice"] == {
        "type": "function",
        "function": {"name": "session_rotate"},
    }
    assert res.usage.kv_hit_pct == 90.0
    assert res.usage.ctx_pct == 25.0
    assert res.tool_calls[0].call_id == "call_99"
    assert res.tool_calls[0].arguments["new_global_state_md"] == "# Updated"


def test_gemini_rest_header_auth_function_call_and_telemetry() -> None:
    captured: dict[str, Any] = {}

    def fake_transport(
        _method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        _timeout: float,
    ) -> tuple[int, bytes]:
        captured["url"] = url
        captured["headers"] = dict(headers)
        captured["payload"] = json.loads(body.decode("utf-8"))
        resp = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "Done."},
                            {
                                "functionCall": {
                                    "name": "session_rotate",
                                    "args": {"new_global_state_md": "# Gemini State"},
                                }
                            },
                        ],
                    },
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 50_000,
                "cachedContentTokenCount": 45_000,
                "candidatesTokenCount": 1_000,
            },
        }
        return 200, json.dumps(resp).encode("utf-8")

    cfg = RootConfig(
        provider="gemini",
        base_url="",
        model="gemini-2.5-pro",
        context_window_tokens=100_000,
    )
    client = HttpLLMClient(cfg, api_key="gemini-header-only-key", transport=fake_transport)
    res = client.complete(
        LLMRequest(
            zone_a="ZA",
            zone_b="ZB",
            messages=(ChatMessage(role="user", content="hello"),),
            tools=(SAMPLE_TOOL,),
            force_tool_name="session_rotate",
        )
    )

    assert captured["url"] == ("https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent")
    # Credentials must travel in header, never in URL query parameters
    assert "key=" not in captured["url"]
    assert captured["headers"]["x-goog-api-key"] == "gemini-header-only-key"
    assert captured["payload"]["systemInstruction"] == {"parts": [{"text": "ZA"}, {"text": "ZB"}]}
    assert captured["payload"]["toolConfig"] == {
        "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["session_rotate"]}
    }
    assert res.text == "Done."
    assert res.tool_calls[0].name == "session_rotate"
    assert res.usage.kv_hit_pct == 90.0
    assert res.usage.ctx_pct == 51.0


def test_real_stdlib_http_transport_over_loopback_and_error_handling() -> None:
    class _StubHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if "/fail" in self.path:
                self.send_response(502)
                self.end_headers()
                self.wfile.write(b'{"error":"upstream gateway error"}')
                return
            body = json.dumps(
                {
                    "choices": [{"finish_reason": "stop", "message": {"content": "loopback-ok"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _StubHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ok_client = HttpLLMClient(
            RootConfig(
                provider="openai_compat",
                base_url=f"http://127.0.0.1:{port}/v1",
                model="local-vllm",
                context_window_tokens=10_000,
            ),
            api_key="ephemeral-test-credential",
        )
        res = ok_client.complete(
            LLMRequest(zone_a="A", zone_b="B", messages=(ChatMessage(role="user", content="ping"),))
        )
        assert res.text == "loopback-ok"

        err_client = HttpLLMClient(
            RootConfig(
                provider="openai_compat",
                base_url=f"http://127.0.0.1:{port}/fail/chat/completions",
                model="local-vllm",
            ),
            api_key="ephemeral-test-credential",
        )
        with pytest.raises(LLMError, match="HTTP 502") as exc_info:
            err_client.complete(
                LLMRequest(zone_a="A", zone_b="B", messages=(ChatMessage(role="user", content="ping"),))
            )
        assert "ephemeral-test-credential" not in str(exc_info.value)
    finally:
        server.shutdown()
        server.server_close()


def test_http_client_retries_transient_errors_for_complete_and_stream() -> None:
    attempts = 0
    sleeps: list[float] = []

    def flaky_transport(
        method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_sec: float
    ) -> tuple[int, bytes]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return 429, b'{"error":"rate limit"}'
        if attempts == 2:
            raise LLMError("LLM transport error contacting gateway: TimeoutError")
        return 200, json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"content": "recovered"}}], "usage": {"prompt_tokens": 5}}
        ).encode("utf-8")

    client = HttpLLMClient(
        RootConfig(provider="openai_compat", base_url="https://litellm.example.invalid/v1", model="claude-sonnet-4"),
        api_key="test-key",
        transport=flaky_transport,
        sleep_fn=sleeps.append,
    )
    res = client.complete(LLMRequest(zone_a="A", zone_b="B", messages=(ChatMessage(role="user", content="hi"),)))
    assert res.text == "recovered"
    assert attempts == 3
    assert len(sleeps) == 2

    stream_attempts = 0

    def flaky_stream(
        method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_sec: float
    ) -> tuple[int, bytes]:
        nonlocal stream_attempts
        stream_attempts += 1
        if stream_attempts == 1:
            return 503, b'{"error":"overloaded"}'
        return 200, (
            b'data: {"choices":[{"delta":{"content":"hi stream"},"finish_reason":null}]}\n\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
            b"data: [DONE]\n\n"
        )

    stream_client = HttpLLMClient(
        RootConfig(provider="openai_compat", base_url="https://litellm.example.invalid/v1", model="claude-sonnet-4"),
        api_key="test-key",
        transport=flaky_stream,
        sleep_fn=sleeps.append,
    )
    deltas: list[str] = []
    sres = stream_client.complete_stream(
        LLMRequest(zone_a="A", zone_b="B", messages=(ChatMessage(role="user", content="hi"),)),
        on_text=deltas.append,
    )
    assert sres.text == "hi stream" and deltas == ["hi stream"] and stream_attempts == 2

    bad_attempts = 0

    def bad_request_transport(
        method: str, url: str, headers: Mapping[str, str], body: bytes, timeout_sec: float
    ) -> tuple[int, bytes]:
        nonlocal bad_attempts
        bad_attempts += 1
        return 401, b'{"error":"unauthorized"}'

    bad_client = HttpLLMClient(
        RootConfig(provider="openai_compat", model="m"),
        api_key="bad",
        transport=bad_request_transport,
        sleep_fn=sleeps.append,
    )
    with pytest.raises(LLMError, match="HTTP 401"):
        bad_client.complete(LLMRequest(zone_a="A", zone_b="B", messages=(ChatMessage(role="user", content="hi"),)))
    assert bad_attempts == 1


def test_http_proxy_tunnel_and_stream_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    from urllib.parse import urlsplit

    from entity_adapters import http as http_mod

    # 1. HTTPS_PROXY configures HTTP CONNECT tunnel with Basic auth and respects NO_PROXY
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:s3cr3t@proxy.example:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    conn, target, extra = http_mod._open_http_connection(
        urlsplit("https://litellm.example/v1/chat/completions"),
        "https://litellm.example/v1/chat/completions",
        30.0,
    )
    try:
        assert isinstance(conn, http.client.HTTPSConnection)
        assert conn.host == "proxy.example" and conn.port == 8080
        assert getattr(conn, "_tunnel_host", None) == "litellm.example"
        assert getattr(conn, "_tunnel_port", None) == 443
        tunnel_headers: dict[str, str] = getattr(conn, "_tunnel_headers", {})
        assert tunnel_headers.get("Proxy-Authorization", "").startswith("Basic ")
        assert target == "/v1/chat/completions" and extra == {}
    finally:
        conn.close()

    http_conn, http_target, http_extra = http_mod._open_http_connection(
        urlsplit("http://litellm.example:4000/v1/models"),
        "http://litellm.example:4000/v1/models",
        20.0,
    )
    try:
        assert http_conn.host == "proxy.example" and http_conn.port == 8080
        assert http_target == "http://litellm.example:4000/v1/models"
        assert http_extra == {}
    finally:
        http_conn.close()

    monkeypatch.setenv("NO_PROXY", "litellm.example")
    direct_conn, direct_target, _ = http_mod._open_http_connection(
        urlsplit("https://litellm.example/v1/models"),
        "https://litellm.example/v1/models",
        20.0,
    )
    try:
        assert direct_conn.host == "litellm.example" and getattr(direct_conn, "_tunnel_host", None) is None
        assert direct_target == "/v1/models"
    finally:
        direct_conn.close()

    # 2. stdlib_http_stream separates connect timeout (>1s) from post-connect cancel-poll slice (<=1s)
    recorded: dict[str, object] = {}

    class _FakeSock:
        def settimeout(self, val: float) -> None:
            recorded["sock_timeout"] = val

    class _FakeResp:
        status = 200

        def getheader(self, name: str, default: str = "") -> str:
            return "text/event-stream" if name.lower() == "content-type" else default

        def readline(self, _limit: int = -1) -> bytes:
            if recorded.get("done"):
                return b""
            recorded["done"] = True
            return b"data: [DONE]\n\n"

    class _FakeConn:
        sock = _FakeSock()

        def request(self, _m: str, _p: str, body: bytes = b"", headers: Mapping[str, str] | None = None) -> None:
            recorded["requested"] = True

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

        def close(self) -> None:
            recorded["closed"] = True

    def fake_open(_parsed: object, _url: str, timeout_sec: float) -> tuple[object, str, dict[str, str]]:
        recorded["connect_timeout"] = timeout_sec
        return _FakeConn(), "/v1/chat/completions", {}

    monkeypatch.setattr(http_mod, "_open_http_connection", fake_open)
    status, ctype, raw = http_mod.stdlib_http_stream(
        "POST", "https://litellm.example/v1/chat/completions", {}, b"{}", timeout_sec=60.0
    )
    assert status == 200 and ctype == "text/event-stream" and raw == b"data: [DONE]\n\n"
    assert recorded["connect_timeout"] == 30.0
    assert recorded["sock_timeout"] == 1.0
    assert recorded["closed"] is True
