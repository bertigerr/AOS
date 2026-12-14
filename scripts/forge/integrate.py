"""One coordinator-only fast-forward slot. Never called by the offline demo."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from . import evidence, workspace
from .pairing import Pair, independent
from .protocol import ProtocolError, events
from .review import ROUNDS, Outcome
from .workspace import Workspace, WorkspaceError, git


def _approval(work: Workspace, pair: Pair, result: Outcome, digest: str) -> None:
    if (result.status != "reviewed" or result.run != work.run_id or result.digest != digest
            or not re.fullmatch("[0-9a-f]{64}", digest) or len(result.attempts) not in range(2, 2 * ROUNDS + 1, 2)):
        raise WorkspaceError("No matching review")
    dev, rev = pair.developer, pair.reviewer
    if not pair.charges or not independent(dev, rev):
        raise WorkspaceError("No independent pair")
    for number, (a, b) in enumerate(zip(result.attempts[::2], result.attempts[1::2], strict=True), 1):
        final = number * 2 == len(result.attempts)
        if (a.round != number or b.round != number or not a.digest or a.digest != b.digest
                or a.status != "checked" or b.status != ("approve" if final else "reject")
                or (final and b.digest != digest)):
            raise WorkspaceError("Invalid review sequence")
        for attempt, route, role in ((a, dev, "developer"), (b, rev, "reviewer")):
            if attempt.role != role or not attempt.matches(route):
                raise WorkspaceError("Changed review identity")


def binding(scope: frozenset[str], pair: Pair, result: Outcome) -> str:
    data = json.dumps([sorted(scope), asdict(pair), asdict(result)], sort_keys=True, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _preflight(work: Workspace, branch: str) -> None:
    # Porcelain can be empty in the middle of a resolved but unfinished operation.
    markers = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer")
    if (git(work.root, "symbolic-ref", "HEAD") != "refs/heads/" + branch
            or git(work.root, "rev-parse", "HEAD") != work.base
            or any((work.root / ".git" / name).exists() for name in markers)
            or git(work.root, "status", "--porcelain", "--untracked-files=normal")):
        raise WorkspaceError("Target moved, dirty or not checked out")


def _commit(work: Workspace, packet: evidence.Packet) -> str:
    """Stage only the approved delta in a private index. Compare actual Git bytes after filters."""
    body = json.loads(packet.body)
    with tempfile.TemporaryDirectory(dir=work.root / ".git") as tmp:
        index = Path(tmp) / "index"
        git(work.path, "read-tree", work.base, index=index)
        git(work.path, "--literal-pathspecs", "add", "-A", "--", *body["changes"], index=index)
        tree = git(work.path, "write-tree", index=index)
        if evidence.tree_digest(evidence.original(work, tree)) != body["tree"]:
            raise WorkspaceError("Staged tree differs from reviewed bytes")
        return git(work.root, "commit-tree", tree, "-p", work.base, "-m", f"Forge: {work.bead} ({packet.digest})")


def _finish(work: Workspace, path: Path, state: dict[str, str]) -> str:
    root, commit = work.root, state["commit"]
    if (git(root, "symbolic-ref", "HEAD") != "refs/heads/" + state["branch"]
            or git(root, "rev-parse", "HEAD") != commit or git(root, "rev-parse", "HEAD^") != work.base):
        raise WorkspaceError("Integration not confirmed; inspect without replay")
    if state["phase"] == "done":
        return commit
    row = workspace._issue(root, work.bead)
    reason = f"Forge accepted {state['digest']} at {commit}"
    if row["status"] != "closed":
        if row["revision"] != state["revision"] or state["phase"] != "prepared":
            raise WorkspaceError("Bead changed after integration")
        work.owner()
        workspace._bd(root, "close", work.bead, "--if-revision=" + state["revision"], "--reason=" + reason)
    elif row.get("close_reason") != reason:
        raise WorkspaceError("Unexpected closure")
    target = root / ".beads/issues.jsonl"
    if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1)):
        raise WorkspaceError("Unsafe export target")
    if state["phase"] == "prepared":
        state["phase"] = "exporting"
        workspace.save_private(path, state)
        workspace._command(root, "bd", "--sandbox", "--actor", workspace.ACTOR, "export", "-o", ".beads/issues.jsonl")
    # A matching prefix does not prove that the export completed. Parse every line.
    try:
        rows = [item for item in events(target.read_bytes()) if item.get("id") == work.bead]
    except (OSError, ProtocolError) as exc:
        raise WorkspaceError("Export unconfirmed; operator inspection required") from exc
    if len(rows) != 1 or rows[0].get("status") != "closed" or rows[0].get("close_reason") != reason:
        raise WorkspaceError("Export unconfirmed; operator inspection required")
    state["phase"] = "done"
    workspace.save_private(path, state)
    return commit


def integrate(work: Workspace, scope: frozenset[str], pair: Pair, result: Outcome, *, deadline: float,
              approved_digest: str | None = None, branch: str = "main") -> str | None:
    """Default to handoff. Require explicit permission for the exact revision and target."""
    if approved_digest is None:
        return None
    _approval(work, pair, result, approved_digest)
    if not re.fullmatch("[0-9a-f]{32}", work.run_id):
        raise WorkspaceError("Invalid receipt ID")
    with workspace.coordinator(work.root) as private:
        path = private / f"forge-integration-{work.run_id}.json"
        identity = {"bead": work.bead, "base": work.base, "digest": approved_digest, "branch": branch,
                    "binding": binding(scope, pair, result)}
        if path.exists():
            state = json.loads(path.read_text())
            if (state.get("phase") not in ("prepared", "exporting", "done")
                    or not all(state.get(k) == v for k, v in identity.items())):
                raise WorkspaceError("Changed integration binding")
            return _finish(work, path, state)
        _preflight(work, branch)
        packet = evidence.freeze(work, scope, deadline=deadline)
        if json.loads(packet.report)["status"] != "passed":
            raise WorkspaceError("Unconfirmed gates: hand off for independent checks")
        if packet.digest != approved_digest:
            raise WorkspaceError("Stale approval")
        commit = _commit(work, packet)
        row = work.verify()
        packet.verify(work, scope)
        _preflight(work, branch)
        if time.monotonic() >= deadline:
            raise WorkspaceError("Integration deadline exceeded")
        state = dict(identity, commit=commit, phase="prepared", revision=row["revision"])
        workspace.save_private(path, state)
        git(work.root, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", commit)
        return _finish(work, path, state)
