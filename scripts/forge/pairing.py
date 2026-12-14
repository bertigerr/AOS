"""Pure, ordered pair selection. All costs are policy in provider units, never token conversions."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from .protocol import ProtocolError, Turn, Window, session_id


@dataclass(frozen=True)
class Route:
    runner: str
    model: str
    family: str | None
    pool: str
    verified: bool
    provider: str | None = None
    effort: str | None = None
    session: str | None = field(default=None, repr=False)

    def verify(self, turn: Turn, *, forbidden: frozenset[str] = frozenset()) -> None:
        """Check the observation, not the command that requested it."""
        if (not self.verified or not self.family or turn.runner != self.runner or turn.model != self.model
                or (self.provider is not None and turn.provider != self.provider)
                or (self.effort is not None and turn.effort != self.effort)
                or (self.session is not None and turn.session != self.session)
                or session_id(turn.session) in forbidden):
            raise ProtocolError("Unexpected runner, model, effort or session")


def verified_routes(routes: Sequence[Route]) -> tuple[Route, ...]:
    """A model identity cannot name different families or resource pools."""
    identities: dict[tuple[str, str | None, str], set[tuple[str, str]]] = {}
    for r in routes:
        key = r.runner, r.provider, r.model
        identities.setdefault(key, set()).add(((r.family or "").strip().casefold(), r.pool))
    result = []
    for r in routes:
        valid = bool(r.verified and r.runner.strip() and r.model.strip() and r.pool.strip()
                     and (r.family or "").strip().casefold() not in ("", "auto", "unknown", "unverified")
                     and len(identities[r.runner, r.provider, r.model]) == 1)
        result.append(r if valid else replace(r, verified=False))
    return tuple(result)


def independent(developer: Route, reviewer: Route) -> bool:
    """Untrusted pair inputs must satisfy the planner's rule even on a direct call."""
    dev, rev = verified_routes((developer, reviewer))
    return (dev.verified and rev.verified and rev.session is None
            and dev.runner.strip().casefold() != rev.runner.strip().casefold()
            and (dev.family or "").strip().casefold() != (rev.family or "").strip().casefold())


@dataclass(frozen=True)
class Budget:
    unit: str
    development: float
    review: float
    review_headroom: float
    operator_reserve: float


type Observations = Mapping[str, tuple[Window, ...]]
type Budgets = Mapping[tuple[str, str], Budget]


@dataclass(frozen=True)
class Charge:
    pool: str
    key: str
    unit: str
    work: float
    review: float
    reserve: float


@dataclass(frozen=True)
class Pair:
    developer: Route
    reviewer: Route
    charges: tuple[Charge, ...]


@dataclass(frozen=True)
class Decision:
    pair: Pair | None
    reason: str


def _amount(value: object, unit: str) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if unit == "count":
        return 0 <= value <= 2**53 and int(value) == value
    return unit == "percent" and 0 <= value <= 100


def fresh(window: Window, now: int, max_age: int) -> bool:
    return bool(window.source and window.key and window.window and window.unit
                and _amount(window.remaining, window.unit) and _amount(window.floor, window.unit)
                and type(window.observed) is int and type(window.reset) is int
                and 0 <= window.observed <= now < window.reset and now - window.observed <= max_age)


def _costs(dev: Route, rev: Route, pools: Observations, budgets: Budgets, now: int, max_age: int) -> tuple[Charge, ...]:
    charges = []
    for pool in sorted({dev.pool, rev.pool}):
        windows = pools.get(pool, ())
        keys = {w.key for w in windows}
        if not windows or len(keys) != len(windows) or keys != {key for name, key in budgets if name == pool}:
            return ()
        for window in windows:
            budget = budgets[pool, window.key]
            if (not fresh(window, now, max_age) or window.remaining is None or budget.unit != window.unit
                    or not all(_amount(v, budget.unit) for v in (
                        budget.development, budget.review, budget.review_headroom, budget.operator_reserve))):
                return ()
            work = budget.development if dev.pool == pool else 0
            review = budget.review + budget.review_headroom if rev.pool == pool else 0
            floor = max(budget.operator_reserve, window.floor)
            if ((dev.pool == pool and work <= 0) or (rev.pool == pool and budget.review <= 0)
                    or math.fsum((work, review, floor)) > window.remaining):
                return ()
            charges.append(Charge(pool, window.key, budget.unit, work, review, floor))
    return tuple(charges)


def plan(developers: Sequence[Route], reviewers: Sequence[Route], pools: Observations,
         budgets: Budgets, *, now: int, max_age: int) -> Decision:
    """Return the first independent, fully funded pair in operator order, or wait."""
    if type(now) is not int or type(max_age) is not int or max_age <= 0:
        return Decision(None, "wait: invalid freshness policy")
    routes = verified_routes((*developers, *reviewers))
    reason = "wait: no independent verified reviewer"
    for dev in routes[:len(developers)]:
        for rev in routes[len(developers):]:
            if not independent(dev, rev):
                continue
            costs = _costs(dev, rev, pools, budgets, now, max_age)
            if costs:
                return Decision(Pair(dev, rev, costs), "ready: fresh independent reviewer and reserved capacity")
            reason = "wait: missing, stale or insufficient capacity for both roles and reserves"
    return Decision(None, reason)
