"""Read-only comparison against an operator-selected historical routing baseline."""
from __future__ import annotations

import tempfile
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from .outcomes import History, Measure, Sample, Summary, cohort, summarize
from .pairing import Budgets, Observations, Pair, independent, plan, verified_routes
from .reservations import Ledger

# A screening policy, not a statistical confidence guarantee.
MIN_ACCEPTED = 5


@dataclass(frozen=True)
class Comparison:
    baseline: Summary
    candidate: Summary
    reason: str
    suggest: bool = False
    delta_ms: float | None = None
    delta_retries: float | None = None
    delta_regressions: float | None = None
    sensitivity_ms: tuple[float, float] | None = None


def _range(rows: list[Sample]) -> tuple[float, float] | None:
    """Leave one entire incident out at a time, including any abandoned runs."""
    spent: Counter[str] = Counter()
    wins: set[str] = set()
    for row in rows:
        if (row.elapsed_ms is None or row.audit is None or row.retries is None
                or row.status not in ("accepted", "operator")):
            return None
        spent[row.incident] += row.elapsed_ms
        if row.status == "accepted":
            if row.incident in wins:
                return None
            wins.add(row.incident)
    if len(wins) < MIN_ACCEPTED:
        return None
    total = spent.total()
    ratios = [(total - ms) / (len(wins) - int(key in wins)) for key, ms in spent.items()]
    return min(ratios), max(ratios)


def _delta(new: Measure, old: Measure) -> float:
    if new.per_accepted is None or old.per_accepted is None:
        raise ValueError("Incomplete measurement")
    return new.per_accepted - old.per_accepted


def compare(history: History, area: str, *, baseline: Pair, candidate: Pair, pools: Observations,
            budgets: Budgets, ledger: Ledger, now: int, max_age: int) -> Comparison:
    """Only suggest a faster alternative with no measured quality or rework regression."""
    routes = (baseline.developer, baseline.reviewer, candidate.developer, candidate.reviewer)
    if (not all(r.verified for r in verified_routes(routes)) or not independent(*routes[:2])
            or not independent(*routes[2:]) or candidate.developer.session is not None):
        return Comparison(summarize([]), summarize([]), "unverified or non-independent routes")
    old, new = history.samples(area, baseline), history.samples(area, candidate)
    before, after = summarize(old), summarize(new)
    if (cohort(area, baseline) == cohort(area, candidate)
            or (routes[0].effort, routes[1].effort) != (routes[2].effort, routes[3].effort)
            or {s.incident for s in old}.intersection(s.incident for s in new)):
        return Comparison(before, after, "insufficient evidence: mismatched effort or overlapping cohorts")
    a, b = _range(old), _range(new)
    if not a or not b:
        return Comparison(before, after, "insufficient evidence: sparse, pending or unaudited outcomes")
    bounds = (b[0] - a[1], b[1] - a[0])
    report = Comparison(before, after, "no robust improvement", delta_ms=_delta(after.elapsed_ms, before.elapsed_ms),
                        delta_retries=_delta(after.retries, before.retries),
                        delta_regressions=_delta(after.regressions, before.regressions), sensitivity_ms=bounds)
    if (bounds[1] >= 0 or _delta(after.retries, before.retries) > 0
            or _delta(after.regressions, before.regressions) > 0
            or _delta(after.false_positives, before.false_positives) > 0):
        return report
    decision = plan([candidate.developer], [candidate.reviewer], pools, budgets, now=now, max_age=max_age)
    if not decision.pair:
        return replace(report, reason=decision.reason)
    with tempfile.TemporaryDirectory() as tmp:
        preview = ledger.preview(Path(tmp) / "preview")
        if not preview.reserve("comparison", decision.pair, pools, now=now, max_age=max_age):
            return replace(report, reason="insufficient unreserved capacity")
    return replace(report, suggest=True, reason="faster across sensitivity range; requires operator approval")
