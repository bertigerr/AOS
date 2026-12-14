"""Git-backed proof of scope, blindness, gate isolation and receipt invalidation."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from test_forge_runner import isolated as isolated

from scripts.forge import evidence as e
from scripts.forge import runner
from scripts.forge.workspace import Workspace, git

SCOPE = frozenset({"src/main.py", "src/new.py", "old.txt", "ARCHITECTURE.md"})


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    root = tmp_path / "main"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "unseen-author")
    git(root, "config", "user.email", "fixture@example.invalid")
    for path, data in {
        ".beads/issues.jsonl": "unseen-issue-log",
        "AGENTS.md": "policy",
        "ARCHITECTURE.md": "base rules",
        "scripts/__init__.py": "", "toolbox/__init__.py": "",
        "src/main.py": "answer = 0\n",
        "old.txt": "removed\n",
        "other.txt": "unseen-context",
        "tests/test_main.py": "def test_main() -> None:\n    from main import answer\n    assert answer == 42\n",
    }.items():
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text(data)
    git(root, "add", ".")
    git(root, "commit", "-qm", "unseen-history")
    workspace = Workspace(root, "demo-1", "f" * 32, git(root, "rev-parse", "HEAD"))
    git(root, "worktree", "add", "-b", workspace.branch, str(workspace.path), workspace.base)
    (workspace.path / "src/main.py").write_text("answer = 42\n")
    (workspace.path / "old.txt").unlink()
    (workspace.path / "src/new.py").write_text("new = True\n")
    (workspace.path / "ARCHITECTURE.md").write_text("proposed rules")
    monkeypatch.setattr(Workspace, "owner", lambda _: {
        "title": "Answer", "description": "Set answer", "acceptance_criteria": "Return 42",
        "assignee": "unseen-author", "notes": "unseen-rationale", "comments": ["unseen-chat"],
    })
    return workspace


@pytest.fixture
def gates(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def check(argv: list[str], *, role: str, workspace: runner.Tree, deadline: float) -> runner.Result:
        assert role == "check" and deadline > time.monotonic()
        assert "src/new.py" in workspace and "old.txt" not in workspace
        assert ".beads/issues.jsonl" not in workspace and ".git" not in workspace
        calls.append(argv)
        return runner.Result(0, b"unseen-stdout\n=== 1 passed in 0.02s ===\n", b"unseen-stderr")

    monkeypatch.setattr(runner, "run", check)
    return calls


def freeze(work: Workspace) -> e.Packet:
    return e.freeze(work, SCOPE, deadline=time.monotonic() + 30)


def test_packet_binds_exact_files_and_trusted_base_without_author_or_logs(
    work: Workspace, gates: list[list[str]],
) -> None:
    packet = freeze(work)
    body = json.loads(packet.body)
    assert gates == [list(cmd) for cmd in e.GATES.values()]
    assert body["base"] == work.base and body["criteria"] == "Return 42"
    assert body["rules"] == {"AGENTS.md": "policy", "ARCHITECTURE.md": "base rules"}
    assert body["changes"]["old.txt"]["after"] is None
    assert body["changes"]["old.txt"]["before"]["text"] == "removed\n"
    assert body["changes"]["src/new.py"]["before"] is None
    assert body["changes"]["src/main.py"]["after"]["text"] == "answer = 42\n"
    verified = body["verification"]
    assert verified["status"] == "passed" and not verified["missing"]
    assert verified["tree"] == body["tree"] and verified["origin"] == "inner:bwrap"
    assert all(verified["checks"][name]["exit"] == 0 for name in e.GATES)
    assert verified["checks"]["pytest"]["counts"]["passed"] == 1
    assert gates[1][-4:] == ["src", "tests", "scripts", "toolbox"]
    assert b"unseen-" not in packet.body and b"approved" not in packet.body
    assert freeze(work) == packet
    (work.path / "src/new.py").chmod(0o755)
    assert freeze(work).digest != packet.digest


def test_each_change_invalidates_prior_evidence(
    work: Workspace, gates: list[list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    packet = freeze(work)
    with monkeypatch.context() as mp:
        mp.setattr(Workspace, "owner", lambda _: {"title": "Answer", "acceptance_criteria": "Return 43"})
        with pytest.raises(e.EvidenceError, match="Stale"):
            packet.verify(work, SCOPE)
    with pytest.raises(e.EvidenceError, match="Stale"):
        packet.verify(work, SCOPE | {"extra"})
    new = work.path / "src/new.py"
    new.write_text("changed")
    with pytest.raises(e.EvidenceError, match="Stale"):
        packet.verify(work, SCOPE)
    new.unlink()
    with pytest.raises(e.EvidenceError, match="Stale"):
        packet.verify(work, SCOPE)
    git(work.root, "commit", "-qm", "base moved", "--allow-empty")
    with pytest.raises(e.EvidenceError, match="Base moved"):
        packet.verify(work, SCOPE)
    assert len(gates) == 3


@pytest.mark.parametrize("name", ["other.txt", "src/new.py.bak", ".beads/new", ".beads/issues.jsonl", ".env"])
def test_any_extra_change_fails_before_checks(work: Workspace, gates: list[list[str]], name: str) -> None:
    (work.path / name).write_text("out of scope")
    with pytest.raises((e.EvidenceError, runner.RunError)):
        freeze(work)
    assert not gates


def test_developer_cannot_replace_checks_or_supply_its_own_policy(work: Workspace, gates: list[list[str]]) -> None:
    with pytest.raises(e.EvidenceError, match="configuration"):
        e.freeze(work, SCOPE | {"pyproject.toml"}, deadline=time.monotonic() + 30)
    git(work.path, "add", "src/main.py")
    with pytest.raises(e.EvidenceError, match="index"):
        freeze(work)
    assert not gates


def test_fail_fast_redacts_streams_and_an_edit_during_checks_stops_review(
    work: Workspace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def gate(argv: list[str], **kwargs: Any) -> runner.Result:
        calls.append(argv)
        (work.path / "src/new.py").write_text("changed during checks")
        return runner.Result(code, b"unseen-error\n1 passed in 0.22s", b"unseen-stderr")

    monkeypatch.setattr(runner, "run", gate)
    code = 1
    with pytest.raises(e.EvidenceError, match="ruff failed") as err:
        freeze(work)
    assert "unseen" not in str(err.value) and len(calls) == 1
    code = 0
    (work.path / "src/new.py").write_text("other")
    with pytest.raises(e.EvidenceError, match="Stale"):
        freeze(work)


def test_real_isolated_gates_refuse_a_broken_change(work: Workspace, isolated: None) -> None:
    packet = freeze(work)
    assert packet.digest
    (work.path / "src/main.py").write_text("answer = 41\n")
    with pytest.raises(e.EvidenceError, match="pytest failed"):
        freeze(work)


def test_mandatory_ci_is_distinct_from_inner_gates(work: Workspace, gates: list[list[str]]) -> None:
    workflow = work.path / ".github/workflows/ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("test")
    # Workflow policy cannot be replaced by the developer.
    with pytest.raises(e.EvidenceError, match="configuration"):
        e.freeze(work, SCOPE | {".github/workflows/ci.yml"}, deadline=time.monotonic() + 10)
    assert not gates
    before = e.original(work) | {".github/workflows/ci.yml": runner.File(b"test")}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(e, "original", lambda w: before)
        report = json.loads(freeze(work).report)
    assert report["status"] == "unconfirmed"
    assert report["missing"] == ["independent:3.12", "independent:3.13", "sdist+wheel", "verify_release", "hosted-ci"]
    assert report["checks"]["pytest"]["counts"]["passed"] == 1


@pytest.mark.parametrize(("code", "summary"), [(0, "4 passed, 2 skipped"), (1, "1 failed, 4 passed"), (0, "")])
def test_unconfirmed_checks_are_recorded_without_streams(
    work: Workspace, monkeypatch: pytest.MonkeyPatch, code: int, summary: str,
) -> None:
    def gate(argv: list[str], **kwargs: Any) -> runner.Result:
        if "pytest" in argv:
            return runner.Result(code, f"hidden-data\n=== {summary} in 0.2s ===".encode(), b"hidden-data")
        return runner.Result(0, b"", b"")

    monkeypatch.setattr(runner, "run", gate)
    if code or not summary:
        with pytest.raises(e.EvidenceError):
            freeze(work)
    else:
        assert json.loads(freeze(work).report)["status"] == "unconfirmed"
    receipt = next((work.root / ".git").glob("forge-checks-*.json")).read_text()
    report = json.loads(receipt)
    assert "hidden-data" not in receipt and report["status"] == "unconfirmed"
    assert report["missing"] == ["pytest"] and report["checks"]["pytest"]["exit"] == code
    if summary:
        counts = report["checks"]["pytest"]["counts"]
        assert counts["failed"] == code and counts["skipped"] == (0 if code else 2)


def test_cli_checks_match_actual_ci() -> None:
    ci = (Path(__file__).parents[1] / ".github/workflows/ci.yml").read_text()
    for name in ("ruff", "mypy", "pytest"):
        cmd = e.GATES[name]
        assert ".venv/bin/" + " ".join(cmd[cmd.index(name):]) + "\n" in ci
