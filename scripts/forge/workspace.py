"""Host coordinator only. Workers never receive the Git checkout or access to bd."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ACTOR = "bertigerr"


class WorkspaceError(RuntimeError):
    """Stop, do not blindly retry an uncertain claim or checkout."""


class _Refused(WorkspaceError):
    """The coordinator command returned a definite nonzero exit."""


@contextmanager
def coordinator(root: Path) -> Iterator[Path]:
    """Serialize host-side admission, integration and outcome updates."""
    private = root / ".git"
    if private.is_symlink() or not private.is_dir():
        raise WorkspaceError("Start in the primary Git checkout")
    with (private / "forge-dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield private


def save_private(path: Path, state: object) -> None:
    """Atomically publish a local receipt before the next external effect."""
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "receipt"
        with staged.open("x") as file:
            staged.chmod(0o600)
            json.dump(state, file, sort_keys=True, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(staged, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _output(root: Path, tool: str, *args: str, index: Path | None = None) -> bytes:
    binary = shutil.which(tool)
    if not binary:
        raise WorkspaceError(f"{tool} unavailable")
    # Ignore ambient GIT_DIR, BEADS_DIR, etc. Never follow a caller's repo override.
    env = {"HOME": os.environ["HOME"], "PATH": os.defpath, "LC_ALL": "C.UTF-8",
           "DO_NOT_TRACK": "1", "BD_NO_UPDATE": "1", "BD_EXPORT_AUTO": "false", "GIT_TERMINAL_PROMPT": "0"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run([binary, *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f"Uncertain {tool} operation; inspect before recovery") from exc
    if result.returncode:
        raise _Refused(f"{tool} refused operation (exit {result.returncode})")
    return result.stdout


def _command(root: Path, tool: str, *args: str) -> str:
    return _output(root, tool, *args).decode().removesuffix("\n")


def git_bytes(root: Path, *args: str, index: Path | None = None) -> bytes:
    return _output(root, "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args, index=index)


def git(root: Path, *args: str, index: Path | None = None) -> str:
    return git_bytes(root, *args, index=index).decode().removesuffix("\n")


def _bd(root: Path, *args: str) -> list[dict[str, Any]]:
    db = root / ".beads"
    if not db.is_dir() or db.is_symlink() or (db / "redirect").exists():
        raise WorkspaceError("Require the original Beads repository")
    rows = json.loads(_command(root, "bd", "--sandbox", "--actor", ACTOR, "--json", *args))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise WorkspaceError("Unexpected Beads response")
    return rows


def _issue(root: Path, bead: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", bead):
        raise WorkspaceError("Invalid bead ID")
    rows = _bd(root, "show", bead, "--include-dependents", "--brief-deps")
    if len(rows) != 1 or rows[0]["id"] != bead:
        raise WorkspaceError("Require an exact bead ID")
    return rows[0]


def leaf(row: dict[str, Any]) -> bool:
    return (row["status"] == "open" and not row.get("assignee") and row["issue_type"] != "epic"
            and "operator-only" not in row.get("labels", []) and "forge_run" not in row.get("metadata", {})
            and not any(d["dependency_type"] == "parent-child" for d in row.get("dependents", [])))


def ready(root: Path, bead: str) -> dict[str, Any]:
    """Preflight an operator-selected leaf without claiming it."""
    row = _issue(root, bead)
    if not leaf(row) or not any(item["id"] == bead for item in _bd(root, "ready", "-u", "--brief", "--limit=0")):
        raise WorkspaceError("Not a ready, unassigned, non-operator leaf")
    return row


@dataclass(frozen=True)
class Workspace:
    root: Path
    bead: str
    run_id: str
    base: str

    @property
    def branch(self) -> str:
        return f"forge/{self.run_id}"

    @property
    def path(self) -> Path:
        return self.root.with_name(f"{self.root.name}-forge-{self.run_id}")

    def owner(self) -> dict[str, Any]:
        row = _issue(self.root, self.bead)
        meta = row.get("metadata", {})
        if (row["status"] != "in_progress" or row.get("assignee") != ACTOR
                or meta.get("forge_run") != self.run_id or meta.get("forge_base") != self.base):
            raise WorkspaceError("Claim changed; leave the checkout untouched")
        return row

    def verify(self) -> dict[str, Any]:
        row = self.owner()
        if (self.path.is_symlink() or not (self.path / ".git").is_file()
                or git(self.path, "rev-parse", "--path-format=absolute", "--git-common-dir") != str(self.root / ".git")
                or git(self.path, "symbolic-ref", "HEAD") != f"refs/heads/{self.branch}"
                or git(self.path, "rev-parse", "HEAD") != self.base):
            raise WorkspaceError("Checkout missing or changed; inspect manually")
        return row

    def release_unstarted(self) -> None:
        """CAS rollback only before a checkout exists. Never delete or reset files."""
        row = self.owner()
        if (os.path.lexists(self.path)
                or git(self.root, "branch", "--list", self.branch)):
            raise WorkspaceError("Checkout or branch exists; preserving for recovery")
        _bd(self.root, "update", self.bead, "--if-assignee=" + ACTOR, "--if-status=in_progress",
            "--if-revision=" + row["revision"], "--status=open", "--assignee=",
            "--unset-metadata=forge_run", "--unset-metadata=forge_base", "--unset-metadata=forge_binding")


def recover(root: Path, bead: str, run_id: str) -> Workspace:
    """Explicit, read-only reattachment, including any interrupted edits."""
    root = root.resolve()
    row = _issue(root, bead)
    base = row.get("metadata", {}).get("forge_base", "")
    if not re.fullmatch("[0-9a-f]{32}", run_id) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", base):
        raise WorkspaceError("Invalid recovery binding")
    work = Workspace(root, bead, run_id, base)
    work.verify()
    return work


def prepare(root: Path, bead: str, *, run_id: str | None = None, revision: str | None = None,
            binding: str | None = None) -> Workspace:
    root = root.resolve()
    if not (root / ".git").is_dir():
        raise WorkspaceError("Start in the primary Git checkout")
    row = ready(root, bead)
    if revision is not None and revision != row["revision"]:
        raise WorkspaceError("Task changed after preflight")
    if run_id is not None and not re.fullmatch("[0-9a-f]{32}", run_id):
        raise WorkspaceError("Invalid run ID")
    work = Workspace(root, bead, run_id or uuid.uuid4().hex, git(root, "rev-parse", "--verify", "HEAD^{commit}"))
    metadata = ["--set-metadata=forge_binding=" + binding] if binding else []
    # bd --claim is idempotent for the same actor. Atomically bind *this run*
    # with the status transition instead; --claim cannot take revision guards.
    _bd(root, "update", bead, "--if-revision=" + row["revision"], "--if-status=open", "--if-assignee=",
        "--status=in_progress", "--assignee=" + ACTOR, "--set-metadata=forge_run=" + work.run_id,
        "--set-metadata=forge_base=" + work.base, *metadata)
    try:
        git(root, "worktree", "add", "-b", work.branch, "--", str(work.path), work.base)
    except _Refused:
        work.release_unstarted()
        raise
    work.verify()
    return work
