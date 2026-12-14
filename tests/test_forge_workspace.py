"""Integration with real Git and bd; all effects stay in disposable repositories."""
from __future__ import annotations

import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from scripts.forge import workspace as ws

pytestmark = pytest.mark.skipif(not shutil.which("bd"), reason="requires Beads 1.4+")


def bd(root: Path, *args: str) -> str:
    return ws._command(root, "bd", "--sandbox", "--actor", ws.ACTOR, *args)


def create(root: Path, *args: str) -> str:
    return bd(root, "create", "Synthetic work", "--description=Fixture", "--silent", *args)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "main checkout"
    root.mkdir()
    ws.git(root, "init", "-q", "-b", "main")
    ws.git(root, "config", "user.name", ws.ACTOR)
    ws.git(root, "config", "user.email", "fixture@example.invalid")
    (root / "file").write_text("committed")
    ws.git(root, "add", "file")
    ws.git(root, "commit", "-qm", "base")
    bd(root, "init", "-p", "demo", "--non-interactive", "--skip-hooks", "--skip-agents", "-q")
    return root


def test_same_actor_two_contenders_one_owner_and_independent_checkouts(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = create(repo), create(repo)
    (repo / "file").write_text("do not disturb")
    (repo / ".beads/config.yaml").write_text("export:\n  auto: true\n  interval: 1s\n")
    monkeypatch.setenv("GIT_DIR", str(repo / "wrong"))
    monkeypatch.setenv("BEADS_DIR", str(repo / "wrong"))
    original = ws.ready
    barrier = threading.Barrier(2, timeout=30)

    def preflight(root: Path, bead: str) -> dict[str, Any]:
        row = original(root, bead)
        barrier.wait()
        return row

    def claim() -> ws.Workspace | None:
        try:
            return ws.prepare(repo, first)
        except ws.WorkspaceError:
            return None

    with monkeypatch.context() as mp, ThreadPoolExecutor(max_workers=2) as pool:
        mp.setattr(ws, "ready", preflight)
        contenders = [pool.submit(claim) for _ in range(2)]
        (work,) = [w for result in contenders if (w := result.result())]
    other = ws.prepare(repo, second)
    assert work.branch != other.branch and work.path != other.path
    assert work.path.parent == other.path.parent == repo.parent
    assert work.base == other.base == ws.git(repo, "rev-parse", "HEAD")
    assert (work.path / "file").read_text() == "committed"
    assert (repo / "file").read_text() == "do not disturb"
    assert not (repo / ".beads/issues.jsonl").exists()
    assert ws.git(repo, "branch", "--show-current") == "main"
    assert ws.git(repo, "worktree", "list", "--porcelain").count("worktree ") == 3
    assert work.owner()["metadata"]["forge_run"] == work.run_id


def test_only_ready_leaves_and_no_same_actor_reclaim(repo: Path) -> None:
    parent = create(repo)
    child = create(repo, "--parent", parent)
    assigned = create(repo)
    bd(repo, "update", assigned, "--claim")
    bd(repo, "dep", "add", child, assigned)
    for bead in (parent, child, assigned, create(repo, "-t", "epic"), create(repo, "-l", "operator-only")):
        with pytest.raises(ws.WorkspaceError, match="Not a ready"):
            ws.prepare(repo, bead)
    assert ws.git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_git_failure_releases_only_this_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = create(repo, "--metadata", '{"keep":1}'), create(repo)
    git = ws.git

    def fail(root: Path, *args: str) -> str:
        if args[:2] == ("worktree", "add"):
            if replace_owner:
                bd(repo, "update", second, "--set-metadata", "forge_run=replacement")
            raise ws._Refused("disk unavailable")
        return git(root, *args)

    monkeypatch.setattr(ws, "git", fail)
    replace_owner = False
    with pytest.raises(ws.WorkspaceError, match="disk unavailable"):
        ws.prepare(repo, first)
    assert ws.ready(repo, first)["metadata"] == {"keep": 1}
    replace_owner = True
    with pytest.raises(ws.WorkspaceError, match="Claim changed"):
        ws.prepare(repo, second)
    row = json.loads(bd(repo, "show", second, "--json"))[0]
    assert row["status"] == "in_progress" and row["metadata"]["forge_run"] == "replacement"


def test_recovery_requires_matching_run_and_preserves_partial_edits(repo: Path) -> None:
    bead = create(repo)
    work = ws.prepare(repo, bead)
    (work.path / "file").unlink()
    (work.path / "draft").write_text("only copy")
    with pytest.raises(ws.WorkspaceError, match="preserving"):
        work.release_unstarted()
    with pytest.raises(ws.WorkspaceError, match="Claim changed"):
        ws.recover(repo, bead, "0" * 32)
    assert ws.recover(repo, bead, work.run_id) == work
    ws.git(work.path, "switch", "--detach")
    with pytest.raises(ws.WorkspaceError):
        ws.recover(repo, bead, work.run_id)
    assert (work.path / "draft").read_text() == "only copy"
    assert not (work.path / "file").exists()
    assert work.owner()["status"] == "in_progress"
