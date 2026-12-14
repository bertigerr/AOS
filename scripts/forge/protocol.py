"""Small wire primitives shared by the pure Forge adapters; no provider credentials."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


class ProtocolError(ValueError):
    """Invalid or incomplete result. Never include the raw event in diagnostics."""


@dataclass(frozen=True)
class Turn:
    runner: str
    session: str = field(repr=False)
    text: str = field(repr=False)
    provider: str | None
    model: str | None
    effort: str | None
    tokens: int | None


def identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,255}", value):
        raise ProtocolError("Invalid protocol identifier")
    return value


def session_id(value: object) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,126}[a-zA-Z0-9])?", value)
            or value.endswith(".jsonl")):
        raise ProtocolError("Missing or invalid session ID")
    return value


def record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError("Object required")
    return value


def count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ProtocolError("Expected a non-negative counter")
    return value


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ProtocolError("Duplicate JSON field")
    return obj


def _invalid(_: str) -> None:
    raise ProtocolError("Non-finite JSON number")


def parse(raw: bytes) -> dict[str, Any]:
    try:
        return record(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid))
    except (ValueError, RecursionError):
        raise ProtocolError("Malformed JSON record") from None


def events(raw: bytes) -> list[dict[str, Any]]:
    # Do not use str.splitlines(): embedded Unicode line separators are legal JSON.
    if not raw.endswith(b"\n"):
        raise ProtocolError("Incomplete JSONL stream")
    return [parse(line) for line in raw[:-1].split(b"\n")]


@dataclass(frozen=True)
class Window:
    """One observed bucket, not a balance per CLI or per model. Unix timestamps in seconds."""
    key: str
    window: str
    source: str
    observed: int
    reset: int | None
    remaining: float | None
    unit: str | None
    floor: float = 0
