"""Solo and shared-repo co-working Task Manager (aos/tasks orphan branch sync)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from entity.sandbox import SecretScrubber
from entity_adapters import cli, pilot_log, workspace_bridge, workspace_tasks


def _git(cwd: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    res = subprocess.run([git, *args], cwd=cwd, text=True, capture_output=True, check=True, env=env)
    return res.stdout.strip()


def _setup_shared_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")

    alice_repo = tmp_path / "alice-repo"
    alice_repo.mkdir()
    _git(alice_repo, "init", "-q", "-b", "main")
    _git(alice_repo, "config", "user.name", "alice")
    _git(alice_repo, "config", "user.email", "alice@example.com")
    (alice_repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(alice_repo, "add", "app.py")
    _git(alice_repo, "commit", "-q", "-m", "initial code")
    _git(alice_repo, "remote", "add", "origin", str(bare))
    _git(alice_repo, "push", "-q", "-u", "origin", "main")

    bob_repo = tmp_path / "bob-repo"
    _git(tmp_path, "clone", "-q", str(bare), str(bob_repo))
    _git(bob_repo, "config", "user.name", "bob")
    _git(bob_repo, "config", "user.email", "bob@example.com")
    return bare, alice_repo, bob_repo


def test_coworking_split_handoff_dirty_branches_and_zero_conflicts(tmp_path: Path) -> None:
    _, alice_repo, bob_repo = _setup_shared_repo(tmp_path)
    alice_home = tmp_path / "alice-home"
    bob_home = tmp_path / "bob-home"
    scrubber = SecretScrubber(["ghp_topsecret123"])

    # Put BOTH colleagues on different dirty code branches before connecting tasks!
    _git(alice_repo, "checkout", "-q", "-b", "feature/backend")
    (alice_repo / "app.py").write_text("print('dirty backend wip')\n", encoding="utf-8")
    (alice_repo / "untracked.txt").write_text("scratch\n", encoding="utf-8")

    _git(bob_repo, "checkout", "-q", "-b", "feature/ui")
    (bob_repo / "app.py").write_text("print('dirty ui wip')\n", encoding="utf-8")

    workspace_tasks.connect_repo(alice_home, "team-app", alice_repo)
    workspace_tasks.connect_repo(bob_home, "team-app", bob_repo)

    # Code branches and dirty files must be completely untouched
    assert _git(alice_repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature/backend"
    assert (alice_repo / "app.py").read_text(encoding="utf-8") == "print('dirty backend wip')\n"
    assert _git(bob_repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature/ui"
    assert (bob_repo / "app.py").read_text(encoding="utf-8") == "print('dirty ui wip')\n"

    # Alice creates a shared task and splits it into slices (hers, Bob's, and one unclaimed)
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    task = workspace_tasks.create_task(
        alice_home,
        title="Сделать десктопный менеджер задач",
        description="Работаем вдвоём: я делаю бэкенд, коллега делает UI.",
        space="team:team-app",
        priority="P1",
        subtasks=[
            ("Userland store + sync", "alice"),
            ("React вкладка TASKS", "bob"),
            ("Финальный smoke на чистой WSL", ""),
        ],
        actor="alice",
        scrubber=scrubber,
        now=t0,
    )
    st_alice, st_bob, st_open = [s.id for s in task.subtasks]
    workspace_tasks.set_subtask_dependencies(
        alice_home, task.id, st_bob, [st_alice], actor="alice", now=t0 + timedelta(seconds=1)
    )
    rep_a1 = workspace_tasks.sync_repo(alice_home, "team-app", actor="alice")
    assert rep_a1.committed and rep_a1.pushed and not rep_a1.offline

    # Bob pulls and sees the task with unread events from Alice
    rep_b1 = workspace_tasks.sync_repo(bob_home, "team-app", actor="bob")
    assert rep_b1.pulled and not rep_b1.offline
    bob_view = workspace_tasks.get_task(bob_home, task.id, viewer_actor="bob")
    assert bob_view.unread_count > 0
    assert [s.owner for s in bob_view.subtasks] == ["alice", "bob", ""]
    assert bob_view.subtasks[1].blocked_by == [st_alice]

    # CONCURRENT OFFLINE EDITS TO THE SAME TASK + CONCURRENT CLAIM ON UNCLAIMED SLICE #3
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=6)
    workspace_tasks.set_subtask_status(alice_home, task.id, st_alice, "done", actor="alice", now=t1)
    workspace_tasks.add_decision(alice_home, task.id, "Храним задачи в ветке aos/tasks", actor="alice", now=t1)
    workspace_tasks.attach_ref(
        alice_home,
        task.id,
        branch="feature/backend",
        path="app.py",
        lines="1-10",
        note="IPC ready",
        subtask_id=st_alice,
        actor="alice",
        now=t1,
    )
    workspace_tasks.post_handoff(
        alice_home,
        task.id,
        summary="Бэкенд-стор и синк готовы.",
        changed="Добавила workspace_tasks.py и bridge",
        unblocked="Можно подключать UI вкладку TASKS",
        question="Нужен ли фильтр по тегам сразу?",
        refs=["feature/backend:app.py"],
        actor="alice",
        scrubber=scrubber,
        now=t1,
    )
    workspace_tasks.claim_subtask(alice_home, task.id, st_open, owner="alice", actor="alice", now=t1)

    # Bob edits offline at the same time before pulling Alice's changes
    workspace_tasks.set_subtask_status(bob_home, task.id, st_bob, "in_progress", actor="bob", now=t2)
    _, st_new = workspace_tasks.add_subtask(
        bob_home, task.id, title="Добавить горячие клавиши", owner="bob", actor="bob", now=t2
    )
    workspace_tasks.add_comment(bob_home, task.id, "Начал карточку задачи в UI", actor="bob", now=t2)
    workspace_tasks.claim_subtask(bob_home, task.id, st_open, owner="bob", actor="bob", now=t2)

    # Alice pushes first; Bob syncs (auto-merges per-author JSONL with ZERO Git conflicts!)
    assert workspace_tasks.sync_repo(alice_home, "team-app", actor="alice").pushed
    rep_b2 = workspace_tasks.sync_repo(bob_home, "team-app", actor="bob")
    assert rep_b2.pulled and rep_b2.pushed and rep_b2.claim_conflicts == 1
    assert workspace_tasks.sync_repo(alice_home, "team-app", actor="alice").pulled

    merged_a = workspace_tasks.get_task(alice_home, task.id, viewer_actor="alice")
    merged_b = workspace_tasks.get_task(bob_home, task.id, viewer_actor="bob")
    assert len(merged_a.subtasks) == 4 and len(merged_b.subtasks) == 4
    assert {s.id for s in merged_a.subtasks} == {st_alice, st_bob, st_open, st_new}
    assert merged_b.handoffs[0].summary == "Бэкенд-стор и синк готовы."
    assert merged_a.comments[0].body == "Начал карточку задачи в UI"
    assert merged_b.decisions[0].text == "Храним задачи в ветке aos/tasks"
    assert merged_b.refs[0].branch == "feature/backend"

    # Concurrent claim conflict is surfaced identically on both nodes
    open_slice_a = next(s for s in merged_a.subtasks if s.id == st_open)
    open_slice_b = next(s for s in merged_b.subtasks if s.id == st_open)
    assert open_slice_a.claim_conflict == ["alice", "bob"]
    assert open_slice_b.claim_conflict == ["alice", "bob"]

    # Explicit reassignment clears the conflict
    resolved = workspace_tasks.claim_subtask(
        bob_home, task.id, st_open, owner="bob", actor="bob", now=t2 + timedelta(minutes=1)
    )
    assert next(s for s in resolved.subtasks if s.id == st_open).claim_conflict == []

    # Code branches stayed untouched and have ZERO task commits
    assert _git(alice_repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature/backend"
    assert "aos-tasks" not in _git(alice_repo, "log", "-5", "--oneline")


def test_privacy_boundaries_log_conversion_handoff_draft_and_bridge(tmp_path: Path) -> None:
    _, alice_repo, _ = _setup_shared_repo(tmp_path)
    home = tmp_path / "home"
    scrubber = SecretScrubber(["ghp_secret_value"])
    workspace_tasks.connect_repo(home, "aos", alice_repo)

    # Create a PILOT LOG entry and turn it into a Solo task
    entry = pilot_log.append_entry(
        home,
        kind="idea",
        title="Умный Handoff из PILOT LOG",
        body="Собирать сводку по локальным записям перед публикацией.",
        scope="AOS",
        tags=["handoff"],
        by="entity",
    )
    solo = workspace_tasks.create_task_from_log(home, entry.id, space="solo", priority="P1", actor="alice")
    assert solo.space == "solo"
    assert solo.linked_log_ids == [entry.id]
    assert pilot_log.get_entry(home, entry.id).task_id == solo.id  # type: ignore[union-attr]

    # Secrets and local home path must be blocked when sharing or posting to team repo
    bad_solo = workspace_tasks.create_task(
        home,
        title="With secret",
        description="leak ghp_secret_value",
        space="solo",
        actor="alice",
    )
    with pytest.raises(ValueError, match="secrets"):
        workspace_tasks.share_task_to_repo(home, bad_solo.id, "aos", scrubber=scrubber)

    with pytest.raises(ValueError, match="node path"):
        workspace_tasks.create_task(
            home,
            title="Path leak",
            description=f"stored at {home.resolve()}/pilot-log",
            space="team:aos",
            actor="alice",
            scrubber=scrubber,
        )

    # Clean Solo task promotes cleanly to team:aos; local overlay stays private outside Git
    shared = workspace_tasks.share_task_to_repo(home, solo.id, "aos", scrubber=scrubber)
    assert shared.space == "team:aos"
    assert shared.linked_log_ids == [entry.id]
    workspace_tasks.sync_repo(home, "aos", actor="alice")
    sync_dir = workspace_tasks.sync_dir_for(home, "aos")
    tree_files = _git(sync_dir, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert all("pilot-log" not in f and "sqlite" not in f for f in tree_files)

    # Handoff draft gathers local PILOT LOG + repo context without publishing anything
    draft = workspace_tasks.draft_handoff_context(home, shared.id, actor="alice")
    assert draft["task_id"] == shared.id
    assert [e["id"] for e in draft["linked_pilot_log"]] == [entry.id]
    assert draft["repo"]["code_branch"] == "main"

    # Non-blocking workspace_bridge JSON-lines round trip
    req_stream = io.StringIO(
        json.dumps({"op": "tasks_list", "space": "team:aos"}) + "\n"
        + json.dumps({"op": "log_search", "query": "Handoff"}) + "\n"
        + json.dumps({"op": "unknown_op"}) + "\n"
    )
    resp_stream = io.StringIO()
    assert workspace_bridge.serve(home, stdin=req_stream, stdout=resp_stream) == 0
    lines = [json.loads(line) for line in resp_stream.getvalue().splitlines()]
    assert len(lines[0]["tasks"]) == 1 and lines[0]["tasks"][0]["id"] == shared.id
    assert len(lines[1]["entries"]) == 1 and lines[1]["entries"][0]["id"] == entry.id
    assert "Unknown workspace op" in lines[2]["error"]


def test_workspace_tasks_cli_and_unsafe_branch_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, alice_repo, _ = _setup_shared_repo(tmp_path)
    home = tmp_path / "home"

    with pytest.raises(ValueError, match="Unsafe or reserved"):
        workspace_tasks.connect_repo(home, "aos", alice_repo, branch="main")

    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert cli.main(["tasks", "--home", str(home), "create", "--title", "Личная задача", "--priority", "P1"]) == 0
    tid = json.loads(out.getvalue())["task"]["id"]

    out.seek(0)
    out.truncate(0)
    assert cli.main(["tasks", "--home", str(home), "split", tid, "--title", "Первый кусок"]) == 0
    sid = json.loads(out.getvalue())["subtask_id"]

    out.seek(0)
    out.truncate(0)
    assert cli.main(["tasks", "--home", str(home), "subtask-status", tid, sid, "done"]) == 0
    task = json.loads(out.getvalue())["task"]
    assert task["subtasks"][0]["status"] == "done"
