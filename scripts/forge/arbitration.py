"""One independent opinion on disputed evidence. An opinion never grants approval."""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass

from . import evidence, runner
from .pairing import Budgets, Observations, Pair, Route, independent
from .protocol import ProtocolError, parse
from .reservations import Ledger
from .review import REQUEST, Client, Outcome, _request
from .workspace import Workspace, WorkspaceError


@dataclass(frozen=True)
class Challenge:
    path: str
    criterion: str
    finding: str
    counterclaim: str


@dataclass(frozen=True)
class Opinion:
    status: str
    criterion: str
    summary: str
    evidence: str


def arbitrate(work: Workspace, scope: frozenset[str], outcome: Outcome, challenge: Challenge, *,
              original: Pair, arbiter: Route | None, client: Client, ledger: Ledger, pools: Observations,
              budgets: Budgets, deadline: float, max_age: int, clock: Callable[[], float] = time.time) -> Opinion:
    """Only coordinator-confirmed claims enter this function. Do not retry an uncertain call."""
    stop = Opinion("operator", "", "Unresolved; no approval", "")
    if (outcome.status != "operator" or outcome.run != work.run_id or len(outcome.attempts) < 2
            or arbiter is None or not independent(original.developer, original.reviewer)):
        return stop
    dev, rev = outcome.attempts[-2:]
    if (dev.status != "checked" or rev.status not in ("reject", "dispute")
            or not rev.digest or dev.digest != rev.digest or dev.round != rev.round
            or dev.role != "developer" or rev.role != "reviewer"):
        return stop
    for attempt, route in ((dev, original.developer), (rev, original.reviewer)):
        if (not attempt.matches(route)
                or not independent(route, arbiter) or arbiter.pool == route.pool):
            return stop
    if (challenge.path not in scope or not all(s.strip() and len(s) <= 2000 for s in asdict(challenge).values())
            or time.monotonic() >= deadline):
        return stop

    key = "arbitration:" + rev.digest
    if ledger.state(key) is not None:
        return stop
    try:
        packet = evidence.freeze(work, scope, deadline=deadline)
        body = parse(packet.body)
        if (packet.digest != rev.digest or challenge.path not in body["changes"]
                or challenge.criterion not in body["criteria"]):
            return stop
        if not ledger.reserve_review(key, arbiter.pool, pools, budgets, now=int(clock()), max_age=max_age):
            return stop
        if not ledger.start(key, now=int(clock()), max_age=max_age):
            ledger.cancel(key)
            return stop
        request = _request({"digest": packet.digest, "packet": body, "challenge": asdict(challenge)})
        try:
            result = runner.run(client.argv(arbiter), role="reviewer", workspace={REQUEST: request}, deadline=deadline)
        finally:
            # Unknown provider spend: debit conservatively until the next observation.
            ledger.settle(key, None, now=int(clock()))
        if result.code:
            return stop
        turn = client.decode(result.stdout)
        arbiter.verify(turn)
        answer = parse(turn.text.encode())
        packet.verify(work, scope)
        if (time.monotonic() >= deadline or answer.keys() != {"digest", "decision", "summary"}
                or answer["digest"] != packet.digest or answer["decision"] not in ("upheld", "dismissed")
                or not isinstance(answer["summary"], str) or not answer["summary"].strip()
                or len(answer["summary"]) > 400 or not answer["summary"].isprintable()):
            return stop
        return Opinion(answer["decision"], challenge.criterion, answer["summary"], packet.digest)
    except (ProtocolError, runner.RunError, evidence.EvidenceError, WorkspaceError, OSError, UnicodeError):
        return stop
