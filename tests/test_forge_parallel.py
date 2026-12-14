"""Forge 0.2: real isolated processes, disposable Git/Beads, synthetic identities only."""
from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_forge_arbitration import THIRD, WINDOW
from test_forge_dispatch import job, now
from test_forge_integrate import rules
from test_forge_reservations import AMPLE, USED
from test_forge_runner import isolated as isolated
from test_forge_workspace import repo as repo

from scripts.forge import workspace as ws
from scripts.forge.arbitration import Challenge, arbitrate
from scripts.forge.dispatch import Job, dispatch
from scripts.forge.integrate import integrate
from scripts.forge.outcomes import History, summarize
from scripts.forge.pairing import Budget, Decision, Route
from scripts.forge.protocol import Turn
from scripts.forge.reservations import Amounts, Ledger
from scripts.forge.review import Client, Outcome, review

pytestmark = pytest.mark.skipif(not shutil.which("bd"), reason="requires Beads 1.4+")


def client(route: Route, *, dispute: bool = False) -> Client:
    program = r"""
import json
import sys
from pathlib import Path

runner, decision = sys.argv[1:]
if runner in ("agy", "third"):
    assert list(Path(".").iterdir()) == [Path("forge-request.json")]

request = json.loads(Path("forge-request.json").read_bytes())
answer = "answer = 42\n"

if runner == "pi":
    scope = request["scope"]
    assert scope in (["src/left.py"], ["src/right.py"])
    Path(scope[0]).write_text(answer, encoding="utf-8")
    print("edited")
elif runner == "agy":
    packet = request["packet"]
    ((path, change),) = packet["changes"].items()
    assert change["after"]["text"] == answer
    findings = []
    if decision == "dispute":
        findings.append({"path": path, "criterion": packet["criteria"], "reproduce": "Inspect the assignment."})
    print(json.dumps({**request["binding"], "decision": decision, "findings": findings}))
elif runner == "third":
    assert request["challenge"]
    print(json.dumps({"digest": request["digest"], "decision": "dismissed", "summary": "The value is 42."}))
else:
    raise ValueError("unknown runner")
"""
    return Client(
        lambda current: ["python3", "-I", "-c", program, current.runner, "dispute" if dispute else "approve"],
        lambda raw: Turn(
            route.runner, "fresh-" + route.runner, raw.decode(), route.provider, route.model, route.effort, 1
        ),
    )


def test_parallel_gate_with_interruption_and_arbitration(
    repo: Path, isolated: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules(repo)
    left, right = "src/left.py", "src/right.py"
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    for folder in ("scripts", "toolbox"):
        (repo / folder).mkdir()
        (repo / folder / "__init__.py").touch()
    for path in (left, right):
        (repo / path).write_text("answer = 0\n")
    (repo / "tests/test_type.py").write_text(
        "import left\nimport right\n\n\ndef test_types() -> None:\n"
        "    assert type(left.answer) is type(right.answer) is int\n"
    )
    ws.git(repo, "add", "src", "tests", "scripts", "toolbox")
    ws.git(repo, "commit", "-qm", "Parallel fixture")
    base = ws.git(repo, "rev-parse", "HEAD")
    a, c, b = job(repo, left, "-p0"), job(repo, left, "-p1"), job(repo, right, "-p2")
    queue = [c, b, a]
    book = Ledger(repo / ".git/forge/ledger", slots=2)
    overlap, stop = threading.Barrier(2, timeout=60), threading.Event()
    executed: list[str] = []
    prepare = ws.prepare

    def interrupt(*args: Any, **kwargs: Any) -> ws.Workspace:
        work = prepare(*args, **kwargs)
        if work.bead == c.bead:
            stop.set()  # Persisted claim, before any possible worker effect.
        return work

    def execute(work: ws.Workspace, item: Job) -> tuple[Outcome, Amounts]:
        assert item.pair and book.state(work.run_id) == "running"
        executed.append(item.bead)
        if item != c:
            overlap.wait()
            assert len(book.pending()) == 2
        clients = {"pi": client(item.pair.developer), "agy": client(item.pair.reviewer, dispute=item == c)}
        outcome = review(work, scope=item.scope, select=lambda: Decision(item.pair, "fixture"), clients=clients,
                         deadline=time.monotonic() + 180, max_tokens=10)
        return outcome, USED

    with monkeypatch.context() as mp:
        mp.setattr(ws, "prepare", interrupt)
        first, second, paused = dispatch(repo, queue, book, AMPLE, execute, max_age=5, stop=stop, clock=now)
    assert [first.bead, second.bead, paused.bead] == [a.bead, b.bead, c.bead]
    assert first.state == second.state == "settled" and sorted(executed) == sorted([a.bead, b.bead])
    assert first.outcome and first.outcome.status == "reviewed" and first.outcome.digest
    assert second.outcome and second.outcome.status == "reviewed" and second.outcome.digest
    assert paused.state == "paused" and paused.run and book.pending() == {paused.run}

    book, stop = Ledger(book.path, slots=2), threading.Event()
    with pytest.raises(ws.WorkspaceError, match="Outstanding"):
        dispatch(repo, queue, book, AMPLE, execute, max_age=5, stop=stop, clock=now)
    (third,) = dispatch(repo, queue, book, AMPLE, execute, max_age=5, stop=stop, clock=now,
                        resume={c.bead: paused.run})
    assert third.run == paused.run and third.outcome and third.outcome.status == "operator"
    assert sorted(executed) == sorted(item.bead for item in queue)
    assert len({first.run, second.run, third.run}) == 3 and not book.pending()
    assert first.run and second.run and third.run and a.pair and b.pair and c.pair
    wa, wb, wc = (ws.Workspace(repo, task.bead, run, base)
                  for task, run in ((a, first.run), (b, second.run), (c, third.run)))
    opinion = arbitrate(wc, c.scope, third.outcome, Challenge(left, "Produce a change", "Wrong value", "Check 42"),
                        original=c.pair, arbiter=THIRD, client=client(THIRD), ledger=book, pools={"third": (WINDOW,)},
                        budgets={("third", "daily"): Budget("count", 0, 2, 1, 1)}, max_age=5, clock=now,
                        deadline=time.monotonic() + 180)
    assert opinion.status == "dismissed" and opinion.evidence == third.outcome.attempts[-1].digest
    assert book.state("arbitration:" + opinion.evidence) == "settled" and not book.pending()
    deadline = time.monotonic() + 180
    with pytest.raises(ws.WorkspaceError, match="No matching review"):
        integrate(wc, c.scope, c.pair, third.outcome, deadline=deadline, approved_digest=opinion.evidence)
    assert ws.git(repo, "rev-parse", "HEAD") == base
    history = History(repo)
    assert history.record(a, first).status == "reviewed"
    assert history.record(b, second).status == "reviewed"
    assert history.record(c, third).status == "operator"
    commit = integrate(wa, a.scope, a.pair, first.outcome, deadline=deadline, approved_digest=first.outcome.digest)
    assert commit and ws.git(repo, "diff", "--name-only", base, commit) == left
    with pytest.raises(ws.WorkspaceError, match="Target moved"):
        integrate(wb, b.scope, b.pair, second.outcome, deadline=deadline, approved_digest=second.outcome.digest)
    assert (repo / right).read_text() == "answer = 0\n" and (wb.path / right).read_text() == "answer = 42\n"
    assert wb.owner()["status"] == wc.owner()["status"] == "in_progress"
    rows = (repo / ".beads/issues.jsonl").read_text().splitlines()
    assert [row["id"] for row in map(json.loads, rows) if row["status"] == "closed"] == [a.bead]
    assert history.record(a, first).status == "accepted"
    report = summarize(history.samples(a.area, a.pair))
    assert report.samples == report.elapsed_ms.known == 3 and report.accepted == 1
    assert report.tokens.per_accepted == 6 and report.cost_microusd.per_accepted is None
