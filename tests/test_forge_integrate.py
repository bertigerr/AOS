"""Forge may only fast-forward the verified revision in a disposable repository."""
from __future__ import annotations

import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from test_forge_evidence import SCOPE, freeze
from test_forge_evidence import gates as gates
from test_forge_evidence import work as work
from test_forge_reservations import pair as pair
from test_forge_workspace import create
from test_forge_workspace import repo as repo

from scripts.forge import evidence, runner
from scripts.forge import integrate as slot
from scripts.forge import workspace as ws
from scripts.forge.pairing import Pair
from scripts.forge.review import Attempt, Outcome
from scripts.forge.workspace import Workspace, WorkspaceError, git

requires_bd = pytest.mark.skipif(not shutil.which("bd"), reason="requires Beads 1.4+")


@dataclass(frozen=True)
class Approved:
    work: Workspace
    scope: frozenset[str]
    pair: Pair
    result: Outcome
    digest: str

    def accept(self) -> str | None:
        return slot.integrate(self.work, self.scope, self.pair, self.result,
                              deadline=time.monotonic() + 90, approved_digest=self.digest)


def reviewed(work: Workspace, scope: frozenset[str], pair: Pair) -> Approved:
    digest = evidence.freeze(work, scope, deadline=time.monotonic() + 90).digest
    dev, rev = pair.developer, pair.reviewer
    result = Outcome("reviewed", "synthetic", (
        Attempt.bound(1, "developer", dev, digest, "checked", 10),
        Attempt.bound(1, "reviewer", rev, digest, "approve", 5),
    ), digest, work.run_id)
    return Approved(work, scope, pair, result, digest)


def rules(repo: Path) -> None:
    for name in evidence.RULES:
        (repo / name).write_text("Fixture policy")
    git(repo, "add", *evidence.RULES)
    git(repo, "commit", "-qm", "Rules")


@pytest.fixture
def approved(repo: Path, pair: Pair, monkeypatch: pytest.MonkeyPatch) -> Approved:
    rules(repo)
    work = ws.prepare(repo, create(repo, "--acceptance=Produce a change"))
    (work.path / "file").write_text("reviewed text")
    monkeypatch.setattr(runner, "run", lambda *a, **k: runner.Result(0, b"1 passed in 0.02s", b""))
    return reviewed(work, frozenset({"file"}), pair)


def test_private_index_matches_reviewed_bytes_or_stops(work: Workspace, gates: list[list[str]]) -> None:
    packet = freeze(work)
    commit = slot._commit(work, packet)
    assert git(work.root, "rev-parse", commit + "^") == work.base
    assert set(git(work.root, "diff", "--name-only", work.base, commit).splitlines()) == SCOPE
    assert not git(work.path, "diff", "--cached", "--name-only")
    assert not git(work.root, "status", "--porcelain")
    git(work.path, "config", "core.autocrlf", "input")
    (work.path / "src/new.py").write_bytes(b"new = True\r\n")
    with pytest.raises(WorkspaceError, match="Staged tree"):
        slot._commit(work, freeze(work))
    assert git(work.root, "rev-parse", "HEAD") == work.base


def test_unfinished_git_operation_is_not_a_clean_target(work: Workspace) -> None:
    marker = work.root / ".git/CHERRY_PICK_HEAD"
    marker.write_text(work.base + "\n")
    assert not git(work.root, "status", "--porcelain")
    with pytest.raises(WorkspaceError):
        slot._preflight(work, "main")
    assert marker.read_text().strip() == work.base


def test_handoff_and_rejected_or_unbound_reviews_never_integrate(
    work: Workspace, gates: list[list[str]], pair: Pair,
) -> None:
    request = reviewed(work, SCOPE, pair)
    receipts = {p: p.read_bytes() for p in (work.root / ".git").glob("forge-checks-*")}
    outcome = request.result
    dev, rev = outcome.attempts
    assert slot.integrate(work, SCOPE, pair, outcome, deadline=0) is None
    for bad in (replace(outcome, status="operator"), replace(outcome, run="other"),
                replace(outcome, attempts=(dev, replace(rev, status="reject"))),
                replace(outcome, attempts=(dev, replace(rev, model="unexpected"))),
                replace(outcome, attempts=(dev, replace(rev, digest="f" * 64)))):
        with pytest.raises(WorkspaceError):
            replace(request, result=bad).accept()
    assert receipts and {p: p.read_bytes() for p in (work.root / ".git").glob("forge-*")} == receipts
    assert git(work.root, "rev-parse", "HEAD") == work.base and len(gates) == 3


def test_changed_base_scope_conflict_resolution_and_failed_regate_stop_before_merge(
    work: Workspace, gates: list[list[str]], pair: Pair, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = reviewed(work, SCOPE, pair)
    with monkeypatch.context() as mp:
        mp.setattr(runner, "run", lambda *a, **k: runner.Result(1, b"", b""))
        with pytest.raises(evidence.EvidenceError, match="ruff failed"):
            request.accept()
    with pytest.raises(WorkspaceError, match="Stale approval"):
        replace(request, scope=SCOPE | {"another.txt"}).accept()
    (work.path / "src/new.py").write_text("manual resolution")
    with pytest.raises(WorkspaceError, match="Stale approval"):
        request.accept()
    assert git(work.root, "rev-parse", "HEAD") == work.base
    git(work.root, "commit", "--allow-empty", "-qm", "concurrent commit")
    with pytest.raises(WorkspaceError, match="Target moved"):
        request.accept()
    assert len(gates) == 9
    assert not list((work.root / ".git").glob("forge-integration-*"))


@requires_bd
def test_accept_recovers_lost_ack(approved: Approved, monkeypatch: pytest.MonkeyPatch) -> None:
    root, bead = approved.work.root, approved.work.bead
    original = ws._output
    expected = ["merge", "close", "export"]
    effects: list[str] = []
    bd = ("--sandbox", "--actor", ws.ACTOR)

    def output(root: Path, tool: str, *args: str, index: Path | None = None) -> bytes:
        result = original(root, tool, *args, index=index)
        if tool == "git" and "merge" in args and "--ff-only" in args:
            effect = "merge"
        elif tool == "bd" and args[:5] == (*bd, "--json", "close"):
            effect = "close"
        elif tool == "bd" and args[:4] == (*bd, "export"):
            effect = "export"
        else:
            return result
        effects.append(effect)
        raise WorkspaceError(f"lost acknowledgement: {effect}")

    monkeypatch.setattr(ws, "_output", output)
    # Lose each acknowledgement in succession. A replay would lose it again.
    for index, lost in enumerate(expected, 1):
        with pytest.raises(WorkspaceError, match=f"lost acknowledgement: {lost}"):
            approved.accept()
        assert effects == expected[:index]
        if lost == "merge":
            assert approved.work.owner()["status"] == "in_progress"
            with pytest.raises(WorkspaceError, match="binding"):
                replace(approved, scope=frozenset({"other"})).accept()
        else:
            assert ws._issue(root, bead)["status"] == "closed"
    commit = git(root, "rev-parse", "HEAD")
    assert commit != approved.work.base and (root / "file").read_text() == "reviewed text"
    reason = f"Forge accepted {approved.digest} at {commit}"
    for _ in range(2):
        assert approved.accept() == commit
        assert effects == expected
        assert git(root, "rev-parse", "HEAD") == commit
    lines = (root / ".beads/issues.jsonl").read_text().splitlines()
    exported, = (row for row in map(json.loads, lines) if row["id"] == bead)
    for record in (ws._issue(root, bead), exported):
        assert record["status"] == "closed" and record["close_reason"] == reason


@requires_bd
def test_single_slot_then_stale_base_for_second_candidate(
    approved: Approved, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = approved.work.root
    second = ws.prepare(root, create(root, "--acceptance=Different change"))
    (second.path / "file").write_text("different change")
    other = reviewed(second, approved.scope, approved.pair)
    entered, release = threading.Event(), threading.Event()
    commit = slot._commit

    def hold(work: Workspace, packet: evidence.Packet) -> str:
        entered.set()
        assert release.wait(30)
        return commit(work, packet)

    monkeypatch.setattr(slot, "_commit", hold)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(approved.accept)
        try:
            assert entered.wait(90)
            with pytest.raises(BlockingIOError):
                other.accept()
        finally:
            release.set()
        assert first.result() == git(root, "rev-parse", "HEAD")
    with pytest.raises(WorkspaceError, match="Target moved"):
        other.accept()
    assert second.owner()["status"] == "in_progress"
    assert (root / "file").read_text() == "reviewed text"
    assert (second.path / "file").read_text() == "different change"


def test_never_replay_unconfirmed_merge_or_accept_partial_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = Workspace(tmp_path, "demo-1", "f" * 32, "b" * 40)
    receipt = tmp_path / "receipt"
    commit, digest = "c" * 40, "a" * 64
    state = {"phase": "prepared", "commit": commit, "branch": "main", "digest": digest}
    ws.save_private(receipt, state)
    head = work.base

    def query(root: Path, command: str, ref: str) -> str:
        return {("symbolic-ref", "HEAD"): "refs/heads/main", ("rev-parse", "HEAD"): head,
                ("rev-parse", "HEAD^"): work.base}[command, ref]

    monkeypatch.setattr(slot, "git", query)
    with pytest.raises(WorkspaceError, match="not confirmed"):
        slot._finish(work, receipt, state)
    head = commit
    state["phase"] = "exporting"
    ws.save_private(receipt, state)
    row = {"id": work.bead, "status": "closed", "close_reason": f"Forge accepted {digest} at {commit}"}
    monkeypatch.setattr(ws, "_issue", lambda *_: row)
    log = tmp_path / ".beads/issues.jsonl"
    log.parent.mkdir()
    line = json.dumps(row) + "\n"
    for data in ("", line + '{"truncated"', line + line):
        log.write_text(data)
        with pytest.raises(WorkspaceError, match="Export unconfirmed"):
            slot._finish(work, receipt, state)
        assert json.loads(receipt.read_text())["phase"] == "exporting"
