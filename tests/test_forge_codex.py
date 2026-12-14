"""Codex protocol fixtures. No client, account, reset, session log or model calls."""
from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.forge import codex
from scripts.forge.protocol import ProtocolError, Turn

ONE = "01990000-0000-7000-8000-000000000001"
TWO = "01990000-0000-7000-8000-000000000002"


def catalog() -> bytes:
    return json.dumps({"result": {"data": [
        {"id": "test", "model": "test-v1", "hidden": False,
         "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "special"}]},
        {"id": "hidden", "model": "not-available", "hidden": True},
    ], "nextCursor": None}}).encode()


def bucket(key: str = "normal", used: int = 91) -> dict[str, Any]:
    return {"limitId": key, "credits": {"balance": "private"}, "spendControlReached": False,
            "primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": 200},
            "secondary": {"usedPercent": 5, "windowDurationMins": 10080, "resetsAt": 300}}


def reading(**overrides: Any) -> bytes:
    return json.dumps({"result": {"accountId": "private", "ordinaryUsageAllowed": True,
                                  "rateLimits": bucket(), "rateLimitResetCredits": {"remaining": 1},
                                  "rateLimitsByLimitId": {"normal": bucket(), "special": bucket("special", 35)},
                                  **overrides}}).encode()


def arguments(**options: Any) -> list[str]:
    params: dict[str, Any] = {"model": codex.models(catalog())[0], "effort": "special", "sandbox": "read-only",
                              "limit": codex.limits(reading(), observed=100)[0], "now": 105, "max_age": 10}
    return codex.argv("--literal prompt", **(params | options))


def test_catalog_efforts_and_exact_sandbox_before_resume() -> None:
    assert codex.models(catalog()) == (codex.Model("test", "test-v1", ("low", "special")),)
    args = arguments(sandbox="workspace-write")
    assert args[:4] == ["codex", "exec", "--sandbox", "workspace-write"]
    assert args[-6:] == ["--model", "test-v1", "-c", 'model_reasoning_effort="special"', "--", "--literal prompt"]
    assert "--json" in args and "--full-auto" not in args and "resume" not in args
    for session in (ONE, TWO):
        args = arguments(resume=True, session=session)
        assert args[:5] == ["codex", "exec", "--sandbox", "read-only", "resume"]
        assert args[-3:] == ["--", session, "--literal prompt"]
        assert "--json" in args and "--last" not in args and "--full-auto" not in args


@pytest.mark.parametrize("bad", [
    {"resume": True}, {"session": ONE}, {"resume": True, "session": "name"},
    {"resume": True, "session": "--last"}, {"effort": "not-listed"}, {"sandbox": "danger-full-access"},
])
def test_bad_invocations_cannot_start_a_new_session(bad: dict[str, Any]) -> None:
    with pytest.raises(ProtocolError):
        arguments(**bad)


def test_multiple_limit_ids_and_legacy_mirror_no_account_metadata() -> None:
    normal, special = codex.limits(reading(), observed=100)
    assert (normal.id, special.id) == ("normal", "special")
    assert [(w.window, w.remaining, w.reset) for w in normal.windows] == [("300m", 9, 200), ("10080m", 95, 300)]
    assert special.windows[0].remaining == 65
    assert "private" not in repr(normal) and "credit" not in repr(normal)
    assert normal.available(100, 10)
    assert codex.limits(reading(rateLimitsByLimitId=None), observed=100) == (normal,)
    assert codex.limits(reading(rateLimitsByLimitId={}), observed=100) == ()
    with pytest.raises(ProtocolError):
        codex.limits(reading(rateLimitsByLimitId={"other": bucket()}), observed=100)
    for payload in (b'{"error":{"text":"private"}}', b'{"data":[],"nextCursor":"incomplete"}'):
        with pytest.raises(ProtocolError):
            codex.models(payload)


@pytest.mark.parametrize("resume", [True, False])
def test_floor_and_staleness_apply_before_every_attempt(resume: bool) -> None:
    identity = {"resume": resume, "session": ONE if resume else None}
    for overrides in ({"ordinaryUsageAllowed": None}, {"ordinaryUsageAllowed": False},
                      {"rateLimitsByLimitId": {"normal": bucket(used=97)}},
                      {"rateLimitsByLimitId": {"normal": bucket() | {"secondary": None}}},
                      {"rateLimitsByLimitId": {"normal": bucket() | {"spendControlReached": True}}},
                      {"rateLimitsByLimitId": {"normal": bucket() | {"primary": {"usedPercent": 0}}}}):
        limit, *_ = codex.limits(reading(**overrides), observed=100)
        with pytest.raises(ProtocolError, match="Wait"):
            arguments(**identity, limit=limit)
    for now in (99, 111, 200):
        with pytest.raises(ProtocolError, match="Wait"):
            arguments(**identity, now=now)


def stream(thread: str, text: str) -> list[dict[str, Any]]:
    return [
        {"type": "thread.started", "thread_id": thread}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "interim", "phase": "commentary"}},
        {"type": "item.completed", "item": {"type": "command_execution", "text": "private"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 90,
                                             "output_tokens": 12, "reasoning_output_tokens": 9}},
    ]


def wire(rows: list[dict[str, Any]]) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def test_interleaved_threads_no_shared_state_or_double_counted_usage() -> None:
    channels = [bytearray(), bytearray()]
    for a, b in zip(stream(ONE, "one"), stream(TWO, "two"), strict=True):
        channels[0].extend(wire([a]))
        channels[1].extend(wire([b]))
    for raw, thread, answer in zip(channels, (ONE, TWO), ("one", "two"), strict=True):
        assert codex.decode(bytes(raw), expected_session=thread) == Turn("codex", thread, answer, None, None, None, 112)
    with pytest.raises(ProtocolError):
        codex.decode(bytes(channels[0]), expected_session=TWO)


def test_failed_incomplete_and_mixed_turns_have_no_answer() -> None:
    rows = stream(ONE, "answer")
    for bad in (rows[1:], rows[:-1], [*rows[:-1], {"type": "turn.failed"}], rows + rows,
                [*rows[:2], {"type": "error"}, *rows[2:]], stream(ONE, ""), stream("", "text")):
        with pytest.raises(ProtocolError):
            codex.decode(wire(bad))
    rows[-1]["thread_id"] = TWO
    with pytest.raises(ProtocolError):
        codex.decode(wire(rows))
