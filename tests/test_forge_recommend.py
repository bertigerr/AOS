"""No automatic promotion, even for an apparently fast reviewer."""
from __future__ import annotations

from dataclasses import replace

import pytest
from test_forge_outcomes import confirm, receipt
from test_forge_outcomes import history as history
from test_forge_pairing import BUDGETS
from test_forge_reservations import AMPLE, SCARCE
from test_forge_reservations import pair as pair

from scripts.forge.outcomes import Audit, History
from scripts.forge.pairing import Observations, Pair
from scripts.forge.recommend import Comparison, compare
from scripts.forge.reservations import Ledger

NO_DEFECTS = Audit(0, 0, 0)


@pytest.fixture
def alternative(pair: Pair) -> Pair:
    return replace(pair, reviewer=replace(pair.reviewer, model="other-model", family="other"))


def batch(history: History, pair: Pair, first: int, elapsed: list[int], audit: Audit | None = NO_DEFECTS) -> None:
    for i, duration in enumerate(elapsed, first):
        job, run = receipt(pair, i)
        assert run.run
        confirm(history.root, job, run)
        history.record(job, replace(run, elapsed_ms=duration))
        if audit:
            history.audit(run.run, audit)


def recommendation(history: History, baseline: Pair, candidate: Pair, *, now: int = 102,
                   pools: Observations = AMPLE, area: str = "private-class") -> Comparison:
    return compare(history, area, baseline=baseline, candidate=candidate, pools=pools, budgets=BUDGETS,
                   ledger=Ledger(history.root / ".git/book", slots=2), now=now, max_age=5)


def test_compare_apples_to_apples_and_keep_real_budget_unchanged(
    history: History, pair: Pair, alternative: Pair,
) -> None:
    batch(history, pair, 1, [100] * 5, Audit(0, 0, 1))
    batch(history, alternative, 6, [80] * 5)
    report = recommendation(history, pair, alternative)
    assert report.suggest and report.baseline.accepted == report.candidate.accepted == 5
    assert report.delta_ms == -20 and report.delta_retries == 0 and report.delta_regressions == -1
    assert report.sensitivity_ms == (-20.0, -20.0)
    assert not recommendation(history, pair, alternative, area="other-class").suggest
    assert not recommendation(history, pair, alternative, now=190).suggest
    assert not recommendation(history, pair, alternative, pools={}).suggest
    for changed in (replace(alternative.reviewer, verified=False), replace(alternative.reviewer, effort="max"),
                    replace(alternative.reviewer, family=" ALPHA "), replace(alternative.reviewer, runner="pi")):
        assert not recommendation(history, pair, replace(alternative, reviewer=changed)).suggest
    ledger = Ledger(history.root / ".git/book", slots=2)
    assert not ledger.pending()
    assert ledger.reserve("in-use", pair, SCARCE, now=102, max_age=5)
    assert not recommendation(history, pair, alternative, pools=SCARCE).suggest
    assert ledger.pending() == {"in-use"}


def test_abstain_on_sparse_unconfirmed_or_noisy_evidence(history: History, pair: Pair, alternative: Pair) -> None:
    batch(history, pair, 1, [100] * 5)
    batch(history, alternative, 6, [50])
    assert not recommendation(history, pair, alternative).suggest
    batch(history, alternative, 7, [50] * 4, audit=None)
    assert not recommendation(history, pair, alternative).suggest
    for i in range(7, 11):
        history.audit(f"{i:032x}", Audit(100, 8, 0))
    report = recommendation(history, pair, alternative)
    assert report.delta_ms == -50 and not report.suggest
    assert report.candidate.false_positives.total == 32


def test_one_fast_outlier_or_unmerged_effort_cannot_win(history: History, pair: Pair, alternative: Pair) -> None:
    batch(history, pair, 1, [100] * 5)
    batch(history, alternative, 6, [1, 100, 100, 100, 100])
    report = recommendation(history, pair, alternative)
    assert not report.suggest and report.sensitivity_ms and report.sensitivity_ms[1] == 0
    job, abandoned = receipt(alternative, 11, success=False)
    history.record(job, replace(abandoned, elapsed_ms=200))
    assert abandoned.run
    history.audit(abandoned.run, Audit(0, 0, 0))
    report = recommendation(history, pair, alternative)
    assert report.candidate.samples == 6 and report.candidate.accepted == 5
    assert report.delta_ms is not None and report.delta_ms > 0 and not report.suggest


def test_faster_alternative_cannot_trade_away_rework_or_escaped_defects(
    history: History, pair: Pair, alternative: Pair,
) -> None:
    batch(history, pair, 1, [100] * 5)
    batch(history, alternative, 6, [50] * 5)
    last = f"{10:032x}"
    history.audit(last, Audit(0, 0, 1))
    result = recommendation(history, pair, alternative)
    assert result.delta_regressions == 0.2 and not result.suggest
    history.audit(last, NO_DEFECTS)
    job, abandoned = receipt(alternative, 11)
    assert abandoned.outcome and abandoned.run
    attempts = abandoned.outcome.attempts
    rejected = replace(abandoned.outcome, status="operator", digest=None,
                       attempts=(*attempts[:-1], replace(attempts[-1], status="dispute")))
    history.record(job, replace(abandoned, outcome=rejected, elapsed_ms=5))
    history.audit(abandoned.run, NO_DEFECTS)
    result = recommendation(history, pair, alternative)
    assert result.delta_retries and result.delta_retries > 0 and not result.suggest
