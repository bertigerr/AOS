"""Pure Codex exec JSONL and read-only app-server response adapters."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from .pairing import fresh
from .protocol import ProtocolError, Turn, Window, count, events, identifier, parse, record, session_id

SOURCE = "account/rateLimits/read"
HEADROOM = 3


@dataclass(frozen=True)
class Model:
    id: str
    model: str
    efforts: tuple[str, ...]


@dataclass(frozen=True)
class Limit:
    id: str
    windows: tuple[Window, ...]
    allowed: bool
    normal_model: str | None

    def available(self, now: int, max_age: int) -> bool:
        return bool(self.allowed and max_age > 0 and self.windows and all(
            fresh(w, now, max_age) and w.remaining is not None and w.remaining > HEADROOM for w in self.windows))


def _response(raw: bytes) -> dict[str, Any]:
    obj = parse(raw)
    if "error" in obj:
        raise ProtocolError("App-server read failed")
    return record(obj.get("result", obj))


def models(raw: bytes) -> tuple[Model, ...]:
    response = _response(raw)
    data = response.get("data")
    if not isinstance(data, list) or response.get("nextCursor") is not None:
        raise ProtocolError("Require a complete model catalog")
    result: dict[str, Model] = {}
    for entry in data:
        row = record(entry)
        if row.get("hidden") is not False:
            continue
        options = row.get("supportedReasoningEfforts")
        key = identifier(row.get("id"))
        if not isinstance(options, list) or key in result:
            raise ProtocolError("Invalid or ambiguous model")
        efforts = tuple(identifier(record(o).get("reasoningEffort")) for o in options)
        result[key] = Model(key, identifier(row.get("model")), efforts)
    return tuple(result.values())


def _window(key: str, data: object, observed: int) -> Window:
    row = {} if data is None else record(data)
    used, minutes, reset = row.get("usedPercent"), row.get("windowDurationMins"), row.get("resetsAt")
    known = type(minutes) is int and minutes > 0
    return Window(key, f"{minutes}m" if known else "unknown", SOURCE, observed,
                  reset if type(reset) is int and reset > 0 else None,
                  100 - used if known and type(used) is int and 0 <= used <= 100 else None, "percent", HEADROOM)


def limits(raw: bytes, *, observed: int) -> tuple[Limit, ...]:
    response = _response(raw)
    buckets = response.get("rateLimitsByLimitId")
    if buckets is None:
        single = record(response.get("rateLimits"))
        buckets = {identifier(single.get("limitId")): single}
    result = []
    # The legacy field mirrors a bucket. Never add it to the multi-bucket view.
    for key, snapshot in record(buckets).items():
        row = record(snapshot)
        key = identifier(key)
        if row.get("limitId") not in (None, key):
            raise ProtocolError("Inconsistent limit ID")
        windows = tuple(_window(f"{key}:{name}", row.get(name), count(observed)) for name in ("primary", "secondary"))
        # No inference from reset credits, balance or plan type. Null backend
        # permission is not evidence that included usage has recovered.
        allowed = (response.get("ordinaryUsageAllowed") is True and row.get("rateLimitReachedType") is None
                   and row.get("spendControlReached") in (False, None))
        normal = row.get("normalModelSlug")
        result.append(Limit(key, windows, allowed, identifier(normal) if normal is not None else None))
    return tuple(result)


def _thread(value: object) -> str:
    thread = session_id(value)
    try:
        if str(UUID(thread)) == thread:
            return thread
    except ValueError:
        raise ProtocolError("Expected a thread UUID, not a name") from None
    raise ProtocolError("Noncanonical thread UUID")


def argv(prompt: str, *, model: Model, effort: str, sandbox: str, limit: Limit, now: int, max_age: int,
         resume: bool = False, session: str | None = None) -> list[str]:
    if not prompt.strip() or prompt == "-" or "\0" in prompt or resume != (session is not None):
        raise ProtocolError("Invalid prompt or resume binding")
    if effort not in model.efforts or sandbox not in ("read-only", "workspace-write"):
        raise ProtocolError("Unsupported reasoning effort or sandbox")
    if not limit.available(now, max_age):
        raise ProtocolError("Wait for verified included capacity")
    args = ["codex", "exec", "--sandbox", sandbox]
    if resume:
        args.append("resume")
    args.extend(["--json", "--ignore-user-config", "--model", identifier(model.model),
                 "-c", "model_reasoning_effort=" + json.dumps(identifier(effort)), "--"])
    if resume:
        args.append(_thread(session))
    return [*args, prompt]


def decode(raw: bytes, *, expected_session: str | None = None) -> Turn:
    stream = events(raw)
    if (len(stream) < 4 or stream[0].get("type") != "thread.started"
            or stream[1].get("type") != "turn.started" or stream[-1].get("type") != "turn.completed"):
        raise ProtocolError("Incomplete or failed Codex turn")
    thread = _thread(stream[0].get("thread_id"))
    if expected_session is not None and thread != expected_session:
        raise ProtocolError("Unexpected Codex thread")
    text = ""
    for event in stream:
        if event.get("thread_id", thread) != thread:
            raise ProtocolError("Mixed Codex threads")
    for event in stream[2:-1]:
        if event.get("type") not in ("item.started", "item.updated", "item.completed"):
            raise ProtocolError("Unexpected or failed Codex event")
        item = record(event.get("item"))
        if (event["type"] == "item.completed" and item.get("type") == "agent_message"
                and item.get("phase") != "commentary"):
            text = item.get("text", "")
    if not isinstance(text, str) or not text.strip():
        raise ProtocolError("Missing final Codex answer")
    usage = stream[-1].get("usage")
    tokens = None
    if usage is not None:
        # Cached input and reasoning output are subsets of the totals.
        tokens = count(record(usage).get("input_tokens")) + count(record(usage).get("output_tokens"))
    # Standard exec events may not report the effective identity. Never
    # substitute the selected model or effort for missing observations.
    model = stream[-1].get("model")
    effort = stream[-1].get("reasoning_effort")
    return Turn("codex", thread, text, None, identifier(model) if model is not None else None,
                identifier(effort) if effort is not None else None, tokens)
