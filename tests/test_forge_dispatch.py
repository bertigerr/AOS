"""One coordinator, independent worker threads, disposable Git and Beads."""
from __future__ import annotations

import shutil
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_forge_pairing import REV, decide
from test_forge_reservations import AMPLE
from test_forge_workspace import bd, create
from test_forge_workspace import repo as repo

from scripts.forge import workspace as ws
from scripts.forge.dispatch import Job, dispatch
from scripts.forge.reservations import Amounts, Ledger
from scripts.forge.review import Outcome

pytestmark = pytest.mark.skipif(not shutil.which("bd"), reason="requires Beads 1.4+")


def job(repo: Path, path: str, *args: str) -> Job:
    bead = create(repo, "--acceptance=Produce a change", "-l", "area:code", *args)
    return Job(bead, "code", frozenset({path}), decide(REV).pair)


def done() -> tuple[Outcome, Amounts]:
    return Outcome("operator", "test handoff", ()), {("shared", "hour"): 1, ("shared", "week"): 1}


def now() -> int:
    return 102


def test_parallel_disjoint_work_and_serialized_overlap(repo: Path) -> None:
    book = Ledger(repo / ".git/forge/ledger", slots=2)
    a, b, c = job(repo, "one", "-p0"), job(repo, "one/sub", "-p1"), job(repo, "two", "-p2")
    operator = job(repo, "sensitive", "-l", "operator-only")
    blocked = job(repo, "blocked")
    bd(repo, "dep", "add", blocked.bead, operator.bead)
    queue = [operator, blocked, b, c, a]
    gate = threading.Barrier(2, timeout=30)
    finished: set[str] = set()

    def fake(work: ws.Workspace, current: Job) -> tuple[Outcome, Amounts]:
        assert work.bead == current.bead and work.root == repo
        if current == b:
            assert finished == {a.bead, c.bead}
        else:
            assert current in (a, c)
            gate.wait()
            finished.add(current.bead)
        (work.path / "file").write_text(current.bead)
        return done()

    stop = threading.Event()
    dry = dispatch(repo, queue, book, AMPLE, fake, max_age=5, stop=stop, clock=now, dry_run=True)
    assert [r.bead for r in dry] == [a.bead, c.bead] and not book.pending()
    assert not finished and ws.ready(repo, a.bead)
    assert not dispatch(repo, [replace(a, pair=None)], book, AMPLE, fake, max_age=5, stop=stop, clock=now)
    assert not dispatch(repo, [a], book, {}, fake, max_age=5, stop=stop, clock=now)
    results = dispatch(repo, queue, book, AMPLE, fake, max_age=5, stop=stop, clock=now)
    assert [r.bead for r in results] == [a.bead, c.bead, b.bead]
    assert len({r.run for r in results}) == 3 and not book.pending()
    assert not dispatch(repo, queue, book, AMPLE, fake, max_age=5, stop=stop, clock=now)
    assert (repo / "file").read_text() == "committed"
    assert ws.git(repo, "worktree", "list", "--porcelain").count("worktree ") == 4


def test_explicit_resume_only_before_a_possible_effect(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    book = Ledger(repo / ".git/ledger", slots=1)
    item, stop = job(repo, "file"), threading.Event()
    prepare = ws.prepare
    calls: list[str] = []

    def interrupted(*args: Any, **kwargs: Any) -> ws.Workspace:
        work = prepare(*args, **kwargs)
        stop.set()
        return work

    def fake(work: ws.Workspace, current: Job) -> tuple[Outcome, Amounts]:
        calls.append(work.run_id)
        (work.path / "file").write_text("only copy")
        raise RuntimeError("interruption after a possible effect")

    monkeypatch.setattr(ws, "prepare", interrupted)
    (paused,) = dispatch(repo, [item], book, AMPLE, fake, max_age=5, stop=stop, clock=now)
    assert paused.state == "paused" and paused.run and not calls
    assert book.state(paused.run) == "reserved"
    stop.clear()
    with pytest.raises(ws.WorkspaceError, match="Outstanding"):
        dispatch(repo, [item], book, AMPLE, fake, max_age=5, stop=stop, clock=now)
    resume = {item.bead: paused.run}
    with pytest.raises(ws.WorkspaceError, match="binding"):
        dispatch(repo, [replace(item, scope=frozenset({"other"}))], book, AMPLE, fake,
                 max_age=5, stop=stop, clock=now, resume=resume)
    (result,) = dispatch(repo, [item], book, AMPLE, fake, max_age=5, stop=stop, clock=now, resume=resume)
    assert result.state == "uncertain" and book.state(paused.run) == "uncertain"
    with pytest.raises(ws.WorkspaceError, match="Outstanding"):
        dispatch(repo, [item], book, AMPLE, fake, max_age=5, stop=stop, clock=now, resume=resume)
    assert calls == [paused.run]
    assert (ws.recover(repo, item.bead, paused.run).path / "file").read_text() == "only copy"
