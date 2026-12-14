"""Simulate bounded turns against real worktrees and the evidence collector."""
from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

import pytest
from test_forge_evidence import work as work
from test_forge_pairing import REV, decide

from scripts.forge import integrate, outcomes, review, runner
from scripts.forge.dispatch import Job, Receipt
from scripts.forge.pairing import Decision, Route
from scripts.forge.protocol import Turn
from scripts.forge.workspace import Workspace, WorkspaceError, git

FINDING = {"path": "src/main.py", "criterion": "Return 42", "reproduce": "Check the answer"}


class Simulation:
    def __init__(self, tree: Workspace) -> None:
        self.work = tree
        self.calls: list[str] = []
        self.feedback: list[Any] = []
        self.decisions = ["reject", "approve"]
        self.fault = ""
        self.round = 0
        self.deadline = time.monotonic() + 30

    def choose(self) -> Decision:
        if self.fault == "no-pair" or (self.fault == "quota" and self.calls):
            return decide()
        return decide(REV)

    def call(self, argv: list[str], *, workspace: runner.Tree, role: str, deadline: float) -> runner.Result:
        assert deadline == self.deadline
        self.calls.append(role)
        if role == "check":
            return runner.Result(int(self.fault == "gate"), b"private logs\n1 passed in 0.02s", b"private stderr")
        request = json.loads(workspace[review.REQUEST].data)
        if role == "developer":
            self.round += 1
            self.feedback.append(request["findings"])
            assert argv == ["pi", "original" if self.round > 1 else "new"]
            if self.fault == "timeout":
                raise runner.RunError("sensitive diagnostics")
            files = dict(workspace)
            files["src/main.py"] = runner.File(f"answer = {40 + self.round}\n".encode())
            if self.fault == "scope":
                files["private"] = runner.File(b"no")
            return runner.Result(0, b"private developer rationale", b"", files)
        assert role == "reviewer" and argv == ["agy", "new"]
        assert set(workspace) == {review.REQUEST} and set(request) == {"binding", "packet"}
        assert "private" not in repr(request) and "original" not in repr(request)
        decision = self.decisions[self.round - 1]
        answer = {**request["binding"], "decision": decision, "findings": [] if decision == "approve" else [FINDING]}
        if self.fault in ("digest", "runner", "family", "round"):
            answer[self.fault] = "incorrect"
        if self.fault == "bad-finding":
            answer["findings"] = [{"path": "../task"}]
        if self.fault == "malformed":
            answer["unexpected"] = True
        if self.fault == "edited":
            (self.work.path / "src/main.py").write_text("different")
        return runner.Result(0, json.dumps(answer).encode(), b"")

    def developer(self, raw: bytes) -> Turn:
        cost = None if self.fault == "usage" else 10
        return Turn("pi", "original", raw.decode(), "local", "alpha-small", "low", cost)

    def reviewer(self, raw: bytes) -> Turn:
        session = {"reuse": "first", "missing": "", "developer": "original"}.get(self.fault, f"review-{self.round}")
        model = "other" if self.fault == "fallback" else REV.model
        return Turn("agy", session, raw.decode(), None, model, None, 5)

    def run(self, tokens: int = 100) -> review.Outcome:
        def command(route: Route) -> list[str]:
            return [route.runner, route.session or "new"]

        return review.review(self.work, scope=frozenset({"src/main.py"}), select=self.choose,
                             clients={"pi": review.Client(command, self.developer),
                                      "agy": review.Client(command, self.reviewer)},
                             deadline=self.deadline, max_tokens=tokens)


@pytest.fixture
def sim(work: Workspace, monkeypatch: pytest.MonkeyPatch) -> Simulation:
    git(work.path, "restore", "--worktree", ".")
    (work.path / "src/new.py").unlink()
    result = Simulation(work)
    monkeypatch.setattr(runner, "run", result.call)
    return result


def test_reject_fix_approve_on_a_different_revision(sim: Simulation) -> None:
    result = sim.run(30)
    assert sim.calls == ["developer", "check", "check", "check", "reviewer"] * 2
    assert sim.feedback == [[], [FINDING]]
    assert result.status == "reviewed" and result.digest
    first, reject, fix, approve = result.attempts
    assert first.digest == reject.digest != fix.digest == approve.digest == result.digest
    assert [a.status for a in result.attempts] == ["checked", "reject", "checked", "approve"]
    assert sum(a.tokens or 0 for a in result.attempts) == 30
    assert "private" not in repr(result) and "original" not in repr(result)
    assert (sim.work.path / "src/main.py").read_text() == "answer = 42\n"
    assert (sim.work.root / "src/main.py").read_text() == "answer = 0\n"


def test_three_rejections_and_dispute_are_operator_stops(sim: Simulation) -> None:
    sim.decisions = ["reject"] * 3
    result = sim.run()
    assert result.status == "operator" and len(result.attempts) == 6 and not result.digest
    assert sim.round == 3 and sim.calls.count("reviewer") == 3


@pytest.mark.parametrize("fault", ["digest", "runner", "family", "round", "bad-finding", "malformed",
                                   "missing", "developer", "fallback", "edited", "dispute"])
def test_any_unbound_verdict_stops_without_a_retry(sim: Simulation, fault: str) -> None:
    sim.fault = fault
    if fault == "dispute":
        sim.decisions = ["dispute"]
    result = sim.run()
    assert result.status == "operator" and not result.digest
    assert sim.round == 1 and sim.calls.count("reviewer") == 1


def test_reviewer_session_must_be_fresh_each_round(sim: Simulation) -> None:
    sim.fault = "reuse"
    result = sim.run()
    assert result.status == "operator" and not result.digest and sim.calls.count("reviewer") == 2


@pytest.mark.parametrize("fault", ["timeout", "quota", "usage", "scope", "gate", "exhausted"])
def test_failed_gate_timeout_capacity_and_scope_prevent_review(sim: Simulation, fault: str) -> None:
    sim.fault = fault
    result = sim.run(10 if fault == "exhausted" else 100)
    assert result.status == "operator" and not result.digest and "reviewer" not in sim.calls
    assert sim.calls.count("developer") == 1 and "sensitive" not in result.reason
    if fault == "gate":
        assert sim.calls.count("check") == 1


def test_stale_pair_and_dirty_recovery_never_repeat_work(sim: Simulation) -> None:
    sim.fault = "no-pair"
    assert sim.run().status == "wait" and not sim.calls
    sim.fault = ""
    (sim.work.path / "src/main.py").write_text("uncertain")
    assert sim.run().status == "operator" and not sim.calls
    assert (sim.work.path / "src/main.py").read_text() == "uncertain"


def test_retry_receipts_bind_both_routes_before_integration_or_metrics(sim: Simulation) -> None:
    result = sim.run()
    pair = sim.choose().pair
    assert pair and result.digest and len(result.attempts) == 4
    integrate._approval(sim.work, pair, result, result.digest)
    item = Receipt("test", "settled", result.run, result)
    history = outcomes.History(sim.work.root)
    for role, route in (("developer", pair.developer), ("reviewer", pair.reviewer)):
        for other in (replace(route, provider="other"), replace(route, effort="high"), replace(route, pool="other")):
            changed = replace(pair, developer=other) if role == "developer" else replace(pair, reviewer=other)
            with pytest.raises(WorkspaceError, match="identity"):
                integrate._approval(sim.work, changed, result, result.digest)
            with pytest.raises(ValueError, match="identity"):
                history.record(Job("test", "test", frozenset({"src/main.py"}), changed), item)
