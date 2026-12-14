"""Pi print JSON adapter. Usage belongs to assistant responses, never an account quota."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .protocol import ProtocolError, Turn, count, events, identifier, record, session_id

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def argv(prompt: str, *, provider: str, model: str, effort: str | None = None,
         resume: bool = False, session: str | None = None) -> list[str]:
    # Pi treats @file as an attachment even after the -- separator.
    if (not prompt.strip() or prompt.startswith("@") or "\0" in prompt or resume != (session is not None)
            or (":" in model and model.rsplit(":", 1)[-1] in LEVELS)):
        raise ProtocolError("Invalid prompt or resume binding")
    args = ["pi", "--print", "--mode", "json", "--provider", identifier(provider), "--model", identifier(model),
            "--no-tools", "--no-extensions", "--no-mcp", "--no-context-files", "--no-skills", "--no-prompt-templates"]
    if effort is not None:
        if effort not in LEVELS:
            raise ProtocolError("Unsupported Pi thinking level")
        args.extend(["--thinking", effort])
    if resume:
        args.extend(["--session", session_id(session)])
    return [*args, "--", prompt]


@dataclass(frozen=True)
class Model:
    provider: str
    model: str
    thinking: bool


def models(table: str) -> tuple[Model, ...]:
    """Parse saved --list-models plain text, not login state, capacity or verified families."""
    rows = [line.split() for line in table.splitlines() if line.strip()]
    if not rows or rows[0] != ["provider", "model", "context", "max-out", "thinking", "images"]:
        raise ProtocolError("Unrecognized Pi model table")
    result = []
    for row in rows[1:]:
        if len(row) != 6 or row[4] not in ("yes", "no") or row[5] not in ("yes", "no"):
            raise ProtocolError("Malformed Pi model row")
        result.append(Model(identifier(row[0]), identifier(row[1]), row[4] == "yes"))
    return tuple(result)


def _usage(value: object, previous: int | None) -> int | None:
    if value is None:
        return previous
    usage = record(value)
    if "totalTokens" in usage:
        total = count(usage["totalTokens"])
    elif "input" in usage and "output" in usage:
        total = sum(count(usage.get(key, 0)) for key in ("input", "output", "cacheRead", "cacheWrite"))
    else:
        return previous
    return max(previous or 0, total)


def _text(message: dict[str, Any]) -> str:
    blocks = message.get("content")
    if not isinstance(blocks, list):
        raise ProtocolError("Missing assistant content")
    parts = []
    for block in blocks:
        if record(block).get("type") == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise ProtocolError("Invalid assistant text")
            parts.append(text)
    return "".join(parts)


def decode(raw: bytes, *, expected_session: str | None = None) -> Turn:
    header, *stream = events(raw)
    if header.get("type") != "session":
        raise ProtocolError("No Pi session header")
    session = session_id(header.get("id"))
    if expected_session is not None and session != expected_session:
        raise ProtocolError("Wrong Pi session")
    if not stream or stream[-1].get("type") != "agent_settled" or stream[-1].get("aborted") is not False:
        raise ProtocolError("Pi did not settle successfully")

    total: int | None = 0
    current: int | None = None
    identity = None
    text, reason = "", ""
    ended = pending = False
    for event in stream[:-1]:
        kind = identifier(event.get("type"))
        if (kind in ("session", "agent_settled", "error", "abort", "auto_retry_start")
                or event.get("aborted") or event.get("willRetry")):
            raise ProtocolError("Unexpected Pi session state")
        if ended and kind in ("agent_start", "message_start", "message_end", "message_update", "agent_end"):
            raise ProtocolError("Unexpected event after Pi run")
        if kind == "message_start" and record(event.get("message")).get("role") == "assistant":
            if pending:
                raise ProtocolError("Unfinished Pi message")
            pending = True
        elif kind == "message_update":
            pending = True
            if record(event.get("assistantMessageEvent", {})).get("type") == "error":
                raise ProtocolError("Pi stream error")
            current = _usage(event.get("usage"), current)
        elif kind == "message_end":
            message = record(event.get("message"))
            if message.get("role") != "assistant":
                continue
            pending = False
            reason = identifier(message.get("stopReason"))
            if reason not in ("stop", "toolUse"):
                raise ProtocolError("Failed or truncated Pi message")
            observed = (identifier(message.get("provider")),
                        identifier(message.get("responseModel", message.get("model"))), message.get("thinkingLevel"))
            if identity is not None and observed != identity:
                raise ProtocolError("Pi changed model or effort")
            identity = observed
            text = _text(message)
            current = _usage(message.get("usage"), current)
            total = None if total is None or current is None else total + current
            current = None
        elif kind == "agent_end":
            ended = True
        # turn_end and agent_end repeat the message; neither adds usage.
    if not ended or pending or identity is None or reason != "stop" or not text.strip():
        raise ProtocolError("Pi has no complete final answer")
    provider, model, effort = identity
    return Turn("pi", session, text, provider, model, identifier(effort) if effort is not None else None, total)
