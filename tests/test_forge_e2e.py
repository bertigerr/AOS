"""One real disposable checkout, fake CLIs, actual gates and no integration."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from test_forge_runner import isolated as isolated
from test_forge_workspace import bd

from scripts.forge import __main__ as cli
from scripts.forge.workspace import WorkspaceError, git

requires_bd = pytest.mark.skipif(not shutil.which("bd"), reason="requires Beads 1.4+")


def test_dry_run_and_no_independent_reviewer_leave_no_files(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    assert cli.demo(root, "demo-1", independent=True, dry_run=True)["status"] == "planned"
    result = cli.demo(root, "demo-1", independent=False, dry_run=False)
    assert result["status"] == "wait" and "independent" in result["reason"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("marker", ["checkout", "gitfile", "link", "beads"])
def test_nested_demo_refuses_real_or_ambiguous_boundaries(tmp_path: Path, marker: str) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / ".git").mkdir()  # An empty marker must not hide a real boundary higher up.
    if marker == "checkout":
        git(tmp_path, "init", "-q", "-b", "main")
    elif marker == "gitfile":
        (tmp_path / ".git").write_text("gitdir: ../other")
    elif marker == "link":
        (tmp_path / ".git").symlink_to(tmp_path / "missing")
    else:
        (tmp_path / ".beads").mkdir()
    with pytest.raises(WorkspaceError, match="outside any repository"):
        cli._init(nested / "demo", "demo-answer")
    assert not (nested / "demo").exists()


@requires_bd
def test_offline_command_rejects_corrects_and_stops_before_merge(
    tmp_path: Path, isolated: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "demo"
    monkeypatch.setattr(sys, "argv", ["forge", "demo", str(root), "--bead", "demo-123"])
    assert cli.main() == 0
    data = json.loads(capsys.readouterr().out)
    first, reject, fix, approve = data["attempts"]
    assert [a["status"] for a in data["attempts"]] == ["checked", "reject", "checked", "approve"]
    assert [a["tokens"] for a in data["attempts"]] == [101, 25, 101, 25]
    assert first["digest"] == reject["digest"] != fix["digest"] == approve["digest"] == data["digest"]
    assert first["family"] != approve["family"] and first["runner"] != approve["runner"]
    assert git(root, "rev-parse", "HEAD") == data["base"] and not git(root, "status", "--porcelain")
    assert (root / "src/answer.py").read_text() == "answer = 0\n"
    work = Path(data["worktree"])
    assert (work / "src/answer.py").read_text() == "answer = 42\n"
    row = json.loads(bd(root, "show", "demo-123", "--json"))[0]
    assert row["status"] == "in_progress" and row["metadata"]["forge_state"] == "reviewed"
    assert data["digest"] in row["notes"] and "fixture-dev" not in row["notes"]
    assert not (root / ".beads/issues.jsonl").exists()
    assert cli.main() == 2  # cannot replace an existing demo or replay the turn
    assert json.loads(capsys.readouterr().out)["status"] == "stop"


@requires_bd
def test_interrupted_run_only_allows_read_only_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".git").mkdir()  # Empty ancestor mount point, not a Git repository.
    root = tmp_path / "interrupted"
    calls = []

    def interrupted(work: Any, **kwargs: Any) -> None:
        calls.append(work)
        (work.path / "src/answer.py").write_text("unfinished")
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "review", interrupted)
    monkeypatch.setattr(sys, "argv", ["forge", "demo", str(root)])
    with pytest.raises(KeyboardInterrupt):
        cli.main()
    assert cli.main() == 2 and len(calls) == 1
    capsys.readouterr()
    work = calls[0]
    monkeypatch.setattr(sys, "argv", ["forge", "inspect", str(root), work.bead, work.run_id])
    assert cli.main() == 0 and json.loads(capsys.readouterr().out)["dirty"] is True
    assert (work.path / "src/answer.py").read_text() == "unfinished"
    assert work.owner()["status"] == "in_progress" and len(calls) == 1


@requires_bd
def test_recovery_fixture_rejects_non_idempotent_delivery(tmp_path: Path, isolated: None) -> None:
    result = cli.demo(tmp_path / "cold", "demo-drill", independent=True, dry_run=False, continuity=True)
    assert [a["status"] for a in result["attempts"]] == ["checked", "reject", "checked", "approve"]
    assert result["status"] == "reviewed" and result["elapsed_s"] > 0
    code = (Path(result["worktree"]) / "src/answer.py").read_text()
    assert code.count("status NOT GLOB 'HELD:*'") == code.count("target NOT GLOB 'held:*'") == 1
