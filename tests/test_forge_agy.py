"""Public protocol shapes, fictional model groups and no authenticated client."""
from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.forge import agy
from scripts.forge.protocol import ProtocolError, Turn


def stream(session: str) -> list[dict[str, Any]]:
    return [
        {"event": "init", "conversation_id": session, "init": {"model": "demo-high"}},
        {"event": "step_update", "step_update": {"conversation_id": session, "state": "DONE", "step_type": "user_input",
                                                "text_delta": "echo"}},
        {"event": "step_update", "step_update": {"conversation_id": session, "state": "DONE", "usage": {
            "total_tokens": 19}, "text_delta": "partial"}},
        {"event": "result", "result": {"conversation_id": session, "status": "SUCCESS", "response": "complete",
                                      "usage": {"total_tokens": 24, "input_tokens": 16, "output_tokens": 8}}},
    ]


def wire(rows: list[dict[str, Any]]) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def test_separate_conversations_no_last_or_fresh_fallback() -> None:
    for session in ("first", "second"):
        turn = agy.decode(wire(stream(session)))
        assert turn == Turn("agy", session, "complete", None, "demo-high", None, 24)
        args = agy.argv("continue me", model="demo-high", effort="high", resume=True, session=turn.session)
        assert args == ["agy", "--model", "demo-high", "--output-format", "stream-json", "--disable-slash-commands",
                        "--effort", "high", "--conversation", session, "--print", "continue me"]
        assert agy.decode(wire(stream(session)), expected_session=session) == turn
    with pytest.raises(ProtocolError):
        agy.decode(wire(stream("second")), expected_session="first")
    for bad in (None, "", "--continue", "wrong id"):
        with pytest.raises(ProtocolError):
            agy.argv("again", model="demo", resume=True, session=bad)
    with pytest.raises(ProtocolError):
        agy.argv("again", model="demo", session="first")
    with pytest.raises(ProtocolError):
        agy.argv("start", model="demo", effort="unsupported")
    assert "--conversation" not in agy.argv("start", model="demo")


def test_unknown_actual_model_and_effort_never_copied_from_request() -> None:
    rows = stream("first")
    rows[0]["init"] = {}
    del rows[-1]["result"]["usage"]
    turn = agy.decode(wire(rows))
    assert turn.model is None and turn.effort is None and turn.tokens is None
    rows[-1]["result"].update(model="other", effort="low")
    assert agy.decode(wire(rows)).model == "other"
    assert agy.decode(wire(rows)).effort == "low"


@pytest.mark.parametrize("bad", [
    {"status": "ERROR", "error": "private text"}, {"status": "CANCELLED"}, {"status": "UNKNOWN"},
    {"response": ""}, {"usage": {"total_tokens": -1}}, {"conversation_id": "different"},
])
def test_failure_is_sanitized_and_not_a_result(bad: dict[str, Any]) -> None:
    rows = stream("first")
    rows[-1]["result"].update(bad)
    with pytest.raises(ProtocolError) as error:
        agy.decode(wire(rows))
    assert "private" not in str(error.value)


def test_mixed_or_malformed_events_never_complete() -> None:
    rows = stream("first")
    for raw in (wire(rows[1:]), wire(rows[:-1]), wire(rows * 2), wire(rows)[:-2], b"bad\n", b"[]\n"):
        with pytest.raises(ProtocolError):
            agy.decode(raw)
    rows[1] = stream("second")[1]
    with pytest.raises(ProtocolError):
        agy.decode(wire(rows))


def test_catalog_is_not_a_quota_or_family_mapping() -> None:
    assert agy.models("Fetching available models...\nalpha-low   A (Low)\nalpha-high  A (High)\nbeta") == (
        "alpha-low", "alpha-high", "beta")
    with pytest.raises(ProtocolError):
        agy.models("Error: Please sign in")


def usage(*groups: list[dict[str, Any]]) -> bytes:
    return json.dumps({"status": "SUCCESS", "account": "private", "command": {"name": "usage", "data": {
        "groups": [{"name": "display", "description": "shared across variants", "buckets": b} for b in groups],
        "credits": 99,
    }}}).encode()


def test_windows_are_grouped_not_repeated_for_every_model() -> None:
    raw = usage([{"id": "shared-5h", "window": "5h", "remaining_fraction": 0.21, "reset_time": "2030-01-01T00:00:00Z"},
                 {"id": "shared-week", "window": "weekly", "remaining_fraction": 0, "reset_time": "2030-01-06T00:00Z"}],
                [{"id": "other", "window": "daily", "remaining_amount": 3, "reset_time": "2030-01-02T03:00:00+03:00"}])
    shared, other = agy.usage(raw, observed=1234)
    assert [(w.key, w.remaining, w.unit) for w in shared] == [
        ("shared-5h", 21, "percent"), ("shared-week", 0, "percent")]
    assert other[0].remaining == 3 and other[0].unit == "count"
    assert [w.reset for w in (*shared, *other)] == [1893456000, 1893888000, 1893542400]
    assert all(w.source == "agy usage --json" and w.observed == 1234 for w in (*shared, *other))
    assert "private" not in repr(shared)


@pytest.mark.parametrize("missing", [{}, {"remaining_fraction": True}, {"remaining_fraction": 1.2},
                                     {"remaining_amount": -1}, {"remaining_amount": "3"}])
def test_missing_quota_stays_unknown(missing: dict[str, Any]) -> None:
    bucket = {"id": "demo", "window": "weekly", "reset_time": "1970-01-01T00:00:00Z", **missing}
    ((window,),) = agy.usage(usage([bucket]), observed=2)
    assert window.remaining is None and window.unit is None and window.reset is None
    with pytest.raises(ProtocolError):
        agy.usage(usage([bucket], [bucket]), observed=2)


def test_unsupported_usage_auth_error_and_credits_never_grant_capacity() -> None:
    for raw in (b'{"status":"ERROR","error":"unsupported"}', b'{"status":"SUCCESS","credits":45}', b"{}"):
        assert agy.usage(raw, observed=1234) == ()
