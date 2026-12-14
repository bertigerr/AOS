"""Anonymous Pi JSONL reproductions; no CLI, login or provider use."""
from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.forge import pi
from scripts.forge.protocol import ProtocolError, Turn


def wire(events: list[dict[str, Any]]) -> bytes:
    return b"".join(json.dumps(ev, ensure_ascii=False).encode() + b"\r\n" for ev in events)


def response(total: int, text: str, reason: str = "stop") -> list[dict[str, Any]]:
    message = {"role": "assistant", "provider": "fixture", "model": "alias", "responseModel": "actual-v1",
               "thinkingLevel": "low", "stopReason": reason, "usage": {"totalTokens": total},
               "content": [{"type": "thinking", "thinking": "private"},
                           {"type": "text", "text": text[:2]}, {"type": "text", "text": text[2:]}]}
    return [
        {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_update", "usage": {"totalTokens": 0}},
        {"type": "message_update", "usage": {"totalTokens": total},
         "assistantMessageEvent": {"type": "text_delta", "delta": text}},
        {"type": "message_update", "usage": {"totalTokens": total}},
        {"type": "message_end", "message": message},
        {"type": "turn_end", "message": message},
    ]


def sample() -> list[dict[str, Any]]:
    messages = response(101, "hello\u2028world")
    return [
        {"type": "session", "id": "session-one", "cwd": "private"},
        {"type": "agent_start"},
        {"type": "message_end", "message": {"role": "user", "content": "untrusted echo"}},
        *messages,
        {"type": "agent_end", "messages": [messages[-1]["message"]], "willRetry": False},
        {"type": "agent_settled", "aborted": False},
    ]


def test_exact_session_model_text_and_usage_once_without_user_echo() -> None:
    result = pi.decode(wire(sample()))
    assert result == Turn("pi", "session-one", "hello\u2028world", "fixture", "actual-v1", "low", 101)
    assert "session-one" not in repr(result)
    rows = sample()
    del rows[-3]["message"]["usage"]
    assert pi.decode(wire(rows)).tokens == 101


def test_count_per_response_and_return_only_final_text() -> None:
    rows = sample()
    rows[3:3] = response(101, "planning", "toolUse")
    assert pi.decode(wire(rows)).tokens == 202
    rows[3:9] = response(36, "intermediate", "toolUse")
    assert pi.decode(wire(rows)).tokens == 137
    assert pi.decode(wire(rows)).text == "hello\u2028world"


def test_unknown_usage_not_quota_or_zero() -> None:
    rows = sample()
    del rows[4:7]
    del rows[-3]["message"]["usage"]
    assert pi.decode(wire(rows)).tokens is None
    rows[-3]["message"]["usage"] = {"input": 40, "cacheRead": 60, "output": 1}
    assert pi.decode(wire(rows)).tokens == 101


def test_print_resume_is_pinned_and_argv_preserves_a_single_argument() -> None:
    prompt = "--continue '$(anything)'"
    args = pi.argv(prompt, provider="fixture", model="actual-v1", effort="low", resume=True, session="session-one")
    assert args[:8] == ["pi", "--print", "--mode", "json", "--provider", "fixture", "--model", "actual-v1"]
    assert args[-6:] == ["--thinking", "low", "--session", "session-one", "--", prompt]
    assert "--continue" not in args and "--session-id" not in args
    assert "--session" not in pi.argv(prompt, provider="fixture", model="actual-v1")
    with pytest.raises(ProtocolError):
        pi.argv("@private", provider="fixture", model="actual-v1")
    with pytest.raises(ProtocolError):
        pi.decode(wire(sample()), expected_session="different")
    for session in (None, "", "../other", "x.jsonl", "--continue"):
        with pytest.raises(ProtocolError):
            pi.argv(prompt, provider="fixture", model="actual-v1", resume=True, session=session)


@pytest.mark.parametrize("reason", ["aborted", "error", "length", "pending", "deferred", "toolUse"])
def test_failed_or_nonterminal_turn_is_not_an_answer(reason: str) -> None:
    rows = sample()
    rows[-3]["message"]["stopReason"] = reason
    with pytest.raises(ProtocolError):
        pi.decode(wire(rows))


def test_corrupt_mixed_and_truncated_streams_stop() -> None:
    rows = sample()
    for raw in (wire(rows)[:-1], wire(rows[:-1]), wire(rows[1:]), wire(rows + rows), b"not-json\n",
                wire(rows[:-1]) + b'{"type":"agent_settled","aborted":true,"aborted":false}\n'):
        with pytest.raises(ProtocolError):
            pi.decode(raw)
    rows[-1]["aborted"] = True
    with pytest.raises(ProtocolError):
        pi.decode(wire(rows))
    rows = sample()
    rows[3:3] = response(8, "pre", "toolUse")
    rows[7]["message"]["responseModel"] = "fallback"
    with pytest.raises(ProtocolError):
        pi.decode(wire(rows))
    rows = sample()
    rows[-3]["message"]["usage"] = {"totalTokens": True}
    with pytest.raises(ProtocolError):
        pi.decode(wire(rows))


def test_offline_models_keep_provider_separate() -> None:
    result = pi.models("provider  model context max-out thinking images\nlocal a 128K 8K yes no\nother a 2K 2K no yes")
    assert result == (pi.Model("local", "a", True), pi.Model("other", "a", False))
    with pytest.raises(ProtocolError):
        pi.models("authenticated")
