"""Cost covers the entire cohort, not just its winners. Only confirmed integration counts."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_forge_reservations import pair as pair

from scripts.forge import integrate
from scripts.forge.dispatch import Job, Receipt
from scripts.forge.outcomes import Audit, History, Measure, summarize
from scripts.forge.pairing import Pair
from scripts.forge.review import Attempt, Outcome


@pytest.fixture
def history(tmp_path: Path) -> History:
    (tmp_path / ".git").mkdir()
    return History(tmp_path)


def receipt(pair: Pair, n: int, *, success: bool = True) -> tuple[Job, Receipt]:
    run, digest = f"{n:032x}", f"{n:064x}"
    job = Job(f"private-task-{n}", "private-class", frozenset({"private-file"}), pair)
    dev, rev = pair.developer, pair.reviewer
    actions = [Attempt.bound(1, "developer", dev, "a" * 64, "checked", 7),
               Attempt.bound(1, "reviewer", rev, "a" * 64, "reject", 3)]
    if success:
        actions.extend([Attempt.bound(2, "developer", dev, digest, "checked", 6),
                        Attempt.bound(2, "reviewer", rev, digest, "approve", 4)])
    result = Outcome("reviewed" if success else "operator", "private-reason", tuple(actions),
                     digest if success else None, run)
    return job, Receipt(job.bead, "settled", run, result, 100 if success else 50)


def confirm(root: Path, job: Job, item: Receipt) -> None:
    assert job.pair and item.outcome
    path = root / ".git" / f"forge-integration-{item.run}.json"
    path.write_text(json.dumps({"phase": "done", "bead": item.bead, "base": "b" * 40, "commit": "c" * 40,
                                "digest": item.outcome.digest,
                                "binding": integrate.binding(job.scope, job.pair, item.outcome)}))


def test_cost_of_one_acceptance_includes_retries_and_abandonment(
    tmp_path: Path, history: History, pair: Pair,
) -> None:
    job, item = receipt(pair, 1)
    assert item.run
    one = history.record(job, item, cost_microusd=90, operator_ms=0)
    assert one.status == "reviewed" and summarize([one]).accepted == 0
    assert summarize([one]).elapsed_ms.per_accepted is None
    confirm(tmp_path, job, item)
    assert history.record(job, item).status == "accepted"
    history.audit(item.run, Audit(1, 0, 0))
    history.audit(item.run, Audit(1, 0, 1))
    history.record(job, item, cost_microusd=90, operator_ms=0)
    other, abandoned = receipt(pair, 2, success=False)
    history.record(other, abandoned)
    assert abandoned.run
    history.audit(abandoned.run, Audit(0, 2, 0))
    results = History(tmp_path).samples(job.area, pair)
    stats = summarize(results)
    assert stats.samples == 2 and stats.accepted == 1
    assert stats.statuses == {"accepted": 1, "operator": 1}
    assert stats.tokens == Measure(30, 2, 30) and stats.retries == Measure(1, 2, 1)
    assert stats.elapsed_ms == Measure(150, 2, 150)
    assert stats.cost_microusd == Measure(90, 1, None)
    assert stats.operator_ms == Measure(0, 1, None)
    assert stats.defects.total == stats.regressions.total == 1 and stats.false_positives.total == 2
    history.record(other, abandoned, cost_microusd=30)
    assert summarize(history.samples(job.area, pair)).cost_microusd == Measure(120, 2, 120)
    assert not history.samples("different", pair)
    assert not history.samples(job.area, replace(pair, reviewer=replace(pair.reviewer, effort="max")))
    files = list((tmp_path / ".git/forge-outcomes").iterdir())
    assert len(files) == 2
    for path in files:
        assert path.stat().st_mode & 0o077 == 0
        data = path.read_text()
        assert not any(raw in data for raw in ("private-", "alpha", "beta", item.run, pair.developer.model))
    assert history.delete(item.run) and not history.delete(item.run)
    assert len(history.samples(job.area, pair)) == 1


def test_uncertain_work_is_not_free_or_approved(history: History, pair: Pair) -> None:
    job, item = receipt(pair, 5)
    unknown = replace(item, state="uncertain", outcome=None, elapsed_ms=None)
    sample = history.record(job, unknown)
    report = summarize([sample])
    assert report.statuses == {"uncertain": 1}
    assert report.elapsed_ms == report.cost_microusd == report.tokens == report.retries == Measure(None, 0, None)
    assert report.defects == Measure(None, 0, None)
    with pytest.raises(ValueError):
        history.record(job, item)


def test_ambiguous_measurements_do_not_inflate_acceptance(
    tmp_path: Path, history: History, pair: Pair,
) -> None:
    job, item = receipt(pair, 9)
    assert item.outcome
    attempts = item.outcome.attempts
    item = replace(item, outcome=replace(item.outcome, attempts=(*attempts[:-1], replace(attempts[-1], tokens=None))))
    confirm(tmp_path, job, item)
    integration = tmp_path / ".git" / f"forge-integration-{item.run}.json"
    state = json.loads(integration.read_text())
    integration.write_text(json.dumps({**state, "phase": "exporting"}))
    partial = history.record(job, item)
    assert partial.status == "reviewed" and partial.tokens is None
    with pytest.raises(ValueError):
        summarize([partial, partial])
    integration.write_text(json.dumps(state))
    assert history.record(job, item).status == "accepted"
    assert summarize(history.samples(job.area, pair)).tokens == Measure(None, 0, None)


def test_metrics_must_stay_inside_private_coordinator_directory(
    tmp_path: Path, history: History, pair: Pair,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    history.directory.symlink_to(outside)
    with pytest.raises(ValueError):
        history.record(*receipt(pair, 4))
    assert not list(outside.iterdir())


def test_refuse_drift_bad_version_and_nonterminal_or_invalid_data(
    tmp_path: Path, history: History, pair: Pair,
) -> None:
    job, item = receipt(pair, 3)
    for bad in (replace(item, run="../outside"), replace(item, run="f" * 32),
                replace(item, bead="other"), replace(item, state="paused"), replace(item, elapsed_ms=True)):
        with pytest.raises(ValueError):
            history.record(job, bad)
    with pytest.raises(ValueError):
        history.record(job, item, cost_microusd=-1)
    with pytest.raises(ValueError, match="identity"):
        changed = replace(pair, reviewer=replace(pair.reviewer, family="other"))
        history.record(replace(job, pair=changed), item)
    confirm(tmp_path, job, item)
    with pytest.raises(ValueError):
        history.record(replace(job, scope=frozenset({"other"})), item)
    assert not history.samples(job.area, pair)
    history.record(job, item, cost_microusd=0)
    with pytest.raises(ValueError, match="measurement"):
        history.record(job, item, cost_microusd=1)
    path, = (tmp_path / ".git/forge-outcomes").iterdir()
    path.write_text(json.dumps({**json.loads(path.read_text()), "version": 999}))
    with pytest.raises(ValueError, match="version"):
        history.samples(job.area, pair)
