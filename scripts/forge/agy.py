"""Pure Antigravity CLI adapter: one print turn and read-only catalog/quota fixtures."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from .protocol import ProtocolError, Turn, Window, count, events, identifier, parse, record, session_id

EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


def argv(prompt: str, *, model: str, effort: str | None = None,
         resume: bool = False, session: str | None = None) -> list[str]:
    if not prompt.strip() or "\0" in prompt or resume != (session is not None):
        raise ProtocolError("Invalid prompt or resume binding")
    args = ["agy", "--model", identifier(model), "--output-format", "stream-json", "--disable-slash-commands"]
    if effort is not None:
        if effort not in EFFORTS:
            raise ProtocolError("Unsupported Agy effort")
        args.extend(["--effort", effort])
    if resume:
        args.extend(["--conversation", session_id(session)])
    return [*args, "--print", prompt]


def decode(raw: bytes, *, expected_session: str | None = None) -> Turn:
    stream = events(raw)
    if stream[0].get("event") != "init" or stream[-1].get("event") != "result":
        raise ProtocolError("Incomplete Agy conversation")
    session = session_id(stream[0].get("conversation_id"))
    if expected_session is not None and session != expected_session:
        raise ProtocolError("Unexpected conversation")
    init = record(stream[0].get("init"))
    result = record(stream[-1].get("result"))
    if result.get("status") != "SUCCESS" or result.get("error"):
        raise ProtocolError("Agy did not succeed")
    text = result.get("response")
    if result.get("conversation_id") != session or not isinstance(text, str) or not text.strip():
        raise ProtocolError("Missing or mismatched Agy response")
    for event in stream[1:-1]:
        if event.get("event") != "step_update":
            raise ProtocolError("Unexpected Agy event")
        step = record(event.get("step_update"))
        if step.get("conversation_id") != session or step.get("state") not in ("ACTIVE", "DONE"):
            raise ProtocolError("Invalid Agy step")
    # Do not backfill missing observations from requested flags or infer
    # reasoning effort from a model suffix. Intermediate usage is cumulative.
    model = result.get("model", init.get("model"))
    effort = result.get("effort", init.get("effort"))
    if effort is not None and effort not in EFFORTS:
        raise ProtocolError("Unknown reported effort")
    usage = record(result.get("usage", {}))
    tokens = count(usage["total_tokens"]) if "total_tokens" in usage else None
    return Turn("agy", session, text, None, identifier(model) if model is not None else None, effort, tokens)


def models(table: str) -> tuple[str, ...]:
    """Take the ID column only; a display name is not a family or a capability."""
    ids = []
    for line in table.splitlines():
        if not line.strip() or line.strip() == "Fetching available models...":
            continue
        model = re.split(r"\t| {2,}", line.strip(), maxsplit=1)[0]
        if model.endswith(":") or model in ids:
            raise ProtocolError("Unrecognized Agy catalog")
        ids.append(identifier(model))
    if not ids:
        raise ProtocolError("Empty Agy catalog")
    return tuple(ids)


def _reset(value: object) -> int | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None and stamp.timestamp() > 0:
                return int(stamp.timestamp())
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _window(bucket: dict[str, Any], observed: int) -> Window:
    fraction = bucket.get("remaining_fraction")
    amount = bucket.get("remaining_amount")
    remaining: float | None = None
    unit = None
    if isinstance(fraction, (float, int)) and not isinstance(fraction, bool) and 0 <= fraction <= 1:
        remaining, unit = fraction * 100, "percent"
    elif fraction is None and type(amount) is int and amount >= 0:
        remaining, unit = amount, "count"
    return Window(identifier(bucket.get("id")), identifier(bucket.get("window")), "agy usage --json",
                  observed, _reset(bucket.get("reset_time")), remaining, unit)


def usage(raw: bytes, *, observed: int) -> tuple[tuple[Window, ...], ...]:
    """Keep groups intact. Map an authorized model to a group by stable bucket ID in local policy."""
    payload = parse(raw)
    if payload.get("status") != "SUCCESS" or payload.get("error"):
        return ()
    command = record(payload.get("command", {}))
    if command.get("name") != "usage":
        return ()
    groups = record(command.get("data")).get("groups")
    if not isinstance(groups, list):
        raise ProtocolError("Malformed quota groups")
    result = []
    seen: set[str] = set()
    for group in groups:
        buckets = record(group).get("buckets")
        if not isinstance(buckets, list) or not buckets:
            raise ProtocolError("Missing quota buckets")
        windows = tuple(_window(record(bucket), count(observed)) for bucket in buckets)
        for window in windows:
            if window.key in seen:
                raise ProtocolError("Ambiguous quota bucket")
            seen.add(window.key)
        result.append(windows)
    return tuple(result)
