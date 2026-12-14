"""No inference from runner names, model spellings, token counts or a passing test."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from scripts.forge.dispatch import Job, _eligible
from scripts.forge.integrate import integrate
from scripts.forge.pairing import Budget, Charge, Decision, Pair, Route, plan
from scripts.forge.protocol import ProtocolError, Turn, Window
from scripts.forge.review import Attempt, Outcome, review
from scripts.forge.workspace import Workspace, WorkspaceError

DEV = Route("pi", "alpha-small", "alpha", "shared", True, provider="local", effort="low")
REV = Route("agy", "beta-v2", "beta", "shared", True)
HOUR = Window("hour", "hour", "fixture", 100, 200, 19, "percent")
WEEK = Window("week", "weekly", "fixture", 100, 600, 5, "count")
BUDGETS = {("shared", "hour"): Budget("percent", 10, 4, 2, 3), ("shared", "week"): Budget("count", 2, 1, 1, 1)}


def decide(*reviewers: Route, hour: Window = HOUR, week: Window = WEEK) -> Decision:
    return plan([DEV], reviewers, {"shared": (hour, week)}, BUDGETS, now=110, max_age=10)


def test_one_shared_pool_funds_both_roles_in_every_window() -> None:
    result = decide(REV)
    assert result.pair == Pair(DEV, REV, (Charge("shared", "hour", "percent", 10, 6, 3),
                                         Charge("shared", "week", "count", 2, 2, 1)))
    assert result.reason.startswith("ready")
    assert decide(REV, hour=replace(HOUR, remaining=18.99)).pair is None
    assert decide(REV, week=replace(WEEK, remaining=4)).pair is None


def test_ordered_selection_with_different_pools_and_preserved_operator_floor() -> None:
    reviewer = replace(REV, pool="separate")
    other = replace(WEEK, key="other", remaining=3)
    budgets = {**BUDGETS, ("separate", "other"): Budget("count", 10, 1, 1, 1)}
    pools = {"shared": (replace(HOUR, remaining=13), replace(WEEK, remaining=3)), "separate": (other,)}
    choice = plan([DEV], [REV, reviewer], pools, budgets, now=100, max_age=30)
    assert choice.pair is None  # conflicting pool labels for the same model
    choice = plan([DEV], [REV, replace(reviewer, model="beta-v3")], pools, budgets, now=100, max_age=30)
    assert choice.pair is not None and choice.pair.reviewer.pool == "separate"
    assert choice.pair.charges[0] == Charge("separate", "other", "count", 0, 2, 1)
    assert choice.pair.charges[1].work == 10 and choice.pair.charges[1].review == 0


@pytest.mark.parametrize("reviewer", [
    replace(REV, family="alpha", model="alpha-large"), replace(REV, family="ALPHA "),
    replace(REV, runner=" Pi "),
    replace(REV, runner="pi"), replace(REV, verified=False), replace(REV, family=None), replace(REV, family="unknown"),
    replace(REV, session="old"), replace(REV, session="some-developer-context"),
])
def test_no_self_review_via_variants_or_existing_sessions(reviewer: Route) -> None:
    result = decide(reviewer)
    assert result.pair is None and "independent" in result.reason
    assert decide().pair is None
    assert decide(REV, replace(REV, family="third")).pair is None


@pytest.mark.parametrize("route", [replace(REV, family=" ALPHA "), replace(REV, runner=" Pi "),
                                    replace(REV, family="unknown"), replace(REV, session="old")])
def test_direct_callers_cannot_bypass_the_planner(tmp_path: Path, route: Route) -> None:
    good = decide(REV).pair
    assert good
    pair = replace(good, reviewer=route)
    work = Workspace(tmp_path, "demo-1", "f" * 32, "e" * 40)
    scope, digest = frozenset({"file"}), "d" * 64
    job = Job(work.bead, "code", scope, pair)
    assert not _eligible(job, {"labels": ["area:code"], "acceptance_criteria": "Return 42"})
    assert review(work, scope=scope, select=lambda: Decision(pair, "bad pair"), clients={},
                  deadline=0, max_tokens=10).status == "wait"
    approval = Outcome("reviewed", "untrusted", (
        Attempt.bound(1, "developer", DEV, digest, "checked"),
        Attempt.bound(1, "reviewer", route, digest, "approve"),
    ), digest, work.run_id)
    with pytest.raises(WorkspaceError, match="independent"):
        integrate(work, scope, pair, approval, deadline=0, approved_digest=digest)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("unknown", [
    replace(HOUR, remaining=None), replace(HOUR, remaining=float("nan")), replace(HOUR, remaining=101),
    replace(HOUR, remaining=True), replace(HOUR, unit="tokens"), replace(HOUR, observed=111),
    replace(HOUR, observed=99), replace(HOUR, reset=None), replace(HOUR, reset=110), replace(HOUR, source=""),
])
def test_never_authorize_from_unknown_stale_or_malformed_observations(unknown: Window) -> None:
    result = decide(REV, hour=unknown)
    assert result.pair is None and "capacity" in result.reason


def test_no_partial_configuration_or_unknown_extra_window() -> None:
    for windows in ((), (HOUR,), (HOUR, HOUR), (HOUR, WEEK, replace(WEEK, key="extra"))):
        assert plan([DEV], [REV], {"shared": windows}, BUDGETS, now=101, max_age=5).pair is None
    for budget in (Budget("count", 2, 0, 1, 1), Budget("count", -2, 2, 0, 1), Budget("count", 2, 1, 0, 0.1)):
        budgets = {**BUDGETS, ("shared", "week"): budget}
        assert plan([DEV], [REV], {"shared": (HOUR, WEEK)}, budgets, now=101, max_age=5).pair is None


def test_actual_model_effort_session_and_provider_must_match() -> None:
    observed = Turn("pi", "s1", "answer", "local", "alpha-small", "low", 1)
    DEV.verify(observed)
    for wrong in (replace(observed, runner="agy"), replace(observed, model="alpha-v2"), replace(observed, model=None),
                  replace(observed, provider="other"), replace(observed, effort=None), replace(observed, session="")):
        with pytest.raises(ProtocolError):
            DEV.verify(wrong)
    with pytest.raises(ProtocolError):
        replace(DEV, session="s2").verify(observed)
    with pytest.raises(ProtocolError):
        DEV.verify(observed, forbidden=frozenset({"s1"}))
