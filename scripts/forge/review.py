"""One bounded build/review loop. No integration, Beads writes or automatic retries."""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from . import evidence, runner
from .pairing import Decision, Route, independent
from .protocol import ProtocolError, Turn, parse, record
from .workspace import Workspace, WorkspaceError

REQUEST = "forge-request.json"
ROUNDS = 3


@dataclass(frozen=True)
class Client:
    """Trusted adapter functions only. Tools read the request in the isolated copy."""
    argv: Callable[[Route], list[str]]
    decode: Callable[[bytes], Turn]


@dataclass(frozen=True)
class Attempt:
    round: int
    role: str
    runner: str
    family: str | None
    model: str
    digest: str | None
    status: str
    pool: str
    provider: str | None
    effort: str | None
    tokens: int | None = None

    @classmethod
    def bound(cls, number: int, role: str, route: Route, digest: str | None, status: str,
              tokens: int | None = None) -> Attempt:
        return cls(number, role, route.runner, route.family, route.model, digest, status,
                   route.pool, route.provider, route.effort, tokens)

    def matches(self, route: Route) -> bool:
        return route.verified and self == Attempt.bound(
            self.round, self.role, route, self.digest, self.status, self.tokens)


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str
    attempts: tuple[Attempt, ...]
    digest: str | None = None
    run: str | None = None


class Stop(RuntimeError):
    """Fixed coordinator-owned reason, never raw process output."""


def _request(obj: object) -> runner.File:
    return runner.File(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode())


def _apply(work: Workspace, before: runner.Tree, after: runner.Tree, scope: frozenset[str]) -> None:
    paths = evidence.changed(before, after, scope)
    if evidence.candidate(work) != before:
        raise Stop("checkout changed during development")
    # Only an isolated, validated, stopped copy can contribute regular files.
    for name in paths:
        path = work.path / name
        if name not in after:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            file = after[name]
            path.write_bytes(file.data)
            path.chmod(0o755 if file.executable else 0o644)


def _verdict(text: str, binding: dict[str, Any], scope: frozenset[str]) -> tuple[str, list[dict[str, str]]]:
    obj = parse(text.encode())
    if (obj.keys() != binding.keys() | {"decision", "findings"}
            or any(type(obj[k]) is not type(v) or obj[k] != v for k, v in binding.items())):
        raise Stop("unbound review verdict")
    decision, findings = obj["decision"], obj["findings"]
    if decision not in ("approve", "reject", "dispute") or not isinstance(findings, list):
        raise Stop("invalid verdict")
    if (decision == "approve") == bool(findings) or len(findings) > 20:
        raise Stop("inconsistent findings")
    for item in findings:
        row = record(item)
        if (row.keys() != {"path", "criterion", "reproduce"}
                or not all(isinstance(s, str) and s.strip() and len(s) <= 2000 for s in row.values())
                or row["path"] not in scope):
            raise Stop("unscoped or incomplete finding")
    return decision, findings


def review(work: Workspace, *, scope: frozenset[str], select: Callable[[], Decision],
           clients: Mapping[str, Client], deadline: float, max_tokens: int) -> Outcome:
    """Plan before any action, check capacity before each turn and stop on all uncertainty."""
    pair = select().pair
    if pair is None or not pair.charges or not independent(pair.developer, pair.reviewer):
        return Outcome("wait", "no independent funded pair", ())
    developer, reviewer = pair.developer, pair.reviewer
    attempts: list[Attempt] = []
    review_sessions: set[str] = set()
    remaining = max_tokens
    packet: evidence.Packet | None = None
    feedback: list[dict[str, str]] = []

    def invoke(route: Route, role: runner.Role, files: runner.Tree, number: int) -> tuple[Turn, runner.Tree]:
        nonlocal remaining
        if time.monotonic() >= deadline or remaining <= 0 or select().pair != pair:
            raise Stop("deadline, quota or route changed")
        if route.runner not in clients or not route.verified:
            raise Stop("unavailable client")
        client = clients[route.runner]
        attempt = Attempt.bound(number, role, route,
                          packet.digest if packet else None, "interrupted")
        attempts.append(attempt)
        result = runner.run(client.argv(route), role=role, workspace=files, deadline=deadline)
        if result.code:
            raise Stop("client failed")
        turn = client.decode(result.stdout)
        forbidden = set(review_sessions)
        if role == "reviewer" and developer.session:
            forbidden.add(developer.session)
        route.verify(turn, forbidden=frozenset(forbidden))
        attempts[-1] = replace(attempt, tokens=turn.tokens, status="received")
        if type(turn.tokens) is not int or not 0 <= turn.tokens <= remaining:
            raise Stop("unknown or exceeded token budget")
        remaining -= turn.tokens
        return turn, result.files

    try:
        row = work.verify()
        brief = {"bead": work.bead, "title": row["title"], "task": row.get("description", ""),
                 "criteria": row.get("acceptance_criteria", ""), "scope": sorted(scope)}
        if not brief["criteria"].strip() or not scope or REQUEST in scope:
            raise Stop("explicit scope and criteria required")
        for number in range(1, ROUNDS + 1):
            before = evidence.candidate(work)
            if REQUEST in before or (not packet and before != evidence.original(work)):
                raise Stop("unexpected existing edits; inspect before recovery")
            if packet:
                packet.verify(work, scope)
            request = _request({**brief, "findings": feedback})
            turn, files = invoke(developer, "developer", {**before, REQUEST: request}, number)
            if files.get(REQUEST) != request:
                raise Stop("modified coordinator request")
            developer = replace(developer, session=turn.session)
            current = work.verify()
            if (current.get("acceptance_criteria") != brief["criteria"] or current["title"] != brief["title"]
                    or current.get("description", "") != brief["task"]):
                raise Stop("task changed")
            after = {p: f for p, f in files.items() if p != REQUEST}
            _apply(work, before, after, scope)
            packet = evidence.freeze(work, scope, deadline=deadline)
            payload = parse(packet.body)
            if payload["tree"] != evidence.tree_digest(after) or any(payload[k] != v for k, v in brief.items()):
                raise Stop("checked inputs differ from the requested revision")
            attempts[-1] = replace(attempts[-1], digest=packet.digest, status="checked")
            binding = {"digest": packet.digest, "round": number, "runner": reviewer.runner, "family": reviewer.family}
            request = _request({"binding": binding, "packet": payload})
            verdict, _ = invoke(reviewer, "reviewer", {REQUEST: request}, number)
            review_sessions.add(verdict.session)
            decision, feedback = _verdict(verdict.text, binding, scope)
            packet.verify(work, scope)
            if time.monotonic() >= deadline:
                raise Stop("deadline")
            attempts[-1] = replace(attempts[-1], status=decision)
            if decision == "approve":
                return Outcome("reviewed", "independent approval; handoff only", tuple(attempts),
                               packet.digest, work.run_id)
            if decision == "dispute":
                raise Stop("disputed")
        raise Stop("three rejected revisions")
    except Stop as exc:
        reason = str(exc)
    except (ProtocolError, runner.RunError, evidence.EvidenceError, WorkspaceError, OSError, UnicodeError) as exc:
        reason = type(exc).__name__
    return Outcome("operator", reason, tuple(attempts), run=work.run_id)
