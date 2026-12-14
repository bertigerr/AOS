"""Reproducible, blind review evidence. A successful gate is not an approval."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field

from . import runner
from .runner import File, Tree
from .workspace import Workspace, git, git_bytes

GATES = {
    "ruff": ("ruff", "check", "."),
    "mypy": ("python3", "-P", "-m", "mypy", "--strict", "src", "tests"),
    "pytest": ("python3", "-P", "-m", "pytest", "-v"),
}
RULES = ("AGENTS.md", "ARCHITECTURE.md")
CONTROL = {"AGENTS.md", "pyproject.toml", "pytest.ini", "mypy.ini", ".mypy.ini", "ruff.toml", ".ruff.toml",
           "setup.cfg", "tox.ini", "conftest.py", ".gitattributes", ".gitmodules"}


class EvidenceError(RuntimeError):
    """No review can be requested or accepted with this evidence."""


def _canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_digest(files: Tree) -> str:
    return _hash(_canonical({name: [f.executable, _hash(f.data)] for name, f in files.items()}))


def changed(before: Tree, after: Tree, scope: frozenset[str]) -> list[str]:
    """Exact relative file names, not prefixes, patterns or Git pathspecs."""
    for name in scope:
        runner.check_path(name)
        if name.split("/")[-1] in CONTROL:
            raise EvidenceError("Check configuration and policy are not editable")
    paths = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    if not paths or not scope.issuperset(paths):
        raise EvidenceError("Empty or out-of-scope change")
    return paths


def original(work: Workspace, tree: str | None = None) -> dict[str, File]:
    files = {}
    for entry in git(work.root, "ls-tree", "-rz", tree or work.base).split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        if name.startswith(".beads/"):
            continue
        runner.check_path(name)
        mode, kind, oid = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise EvidenceError("Only ordinary files are supported")
        files[name] = File(git_bytes(work.root, "cat-file", "blob", oid), mode == "100755")
    return files


def candidate(work: Workspace) -> dict[str, File]:
    if git(work.root, "rev-parse", "HEAD") != work.base:
        raise EvidenceError("Base moved; rebuild on the new base")
    # Staged content could differ from what the reviewer sees. The coordinator
    # never stages or exports from a worktree, and .beads is not worker input.
    if (git(work.path, "diff", "--cached", "--name-only", "-z", work.base)
            or git(work.path, "diff", "--name-only", "-z", work.base, "--", ".beads")
            or git(work.path, "ls-files", "-z", "--others", "--", ".beads")):
        raise EvidenceError("Unexpected index or Beads change")
    return runner.read_tree(work.path, skip=frozenset({".git", ".beads"}))


def _text(file: File | None) -> dict[str, str | bool] | None:
    if file is None:
        return None
    if b"\0" in file.data:
        raise EvidenceError("Binary changes need operator review")
    return {"text": file.data.decode(), "executable": file.executable}


@dataclass(frozen=True)
class Packet:
    """The only input for a fresh reviewer. Never serialize the entire workspace or bd row."""
    body: bytes = field(repr=False)

    @property
    def digest(self) -> str:
        return _hash(self.body)

    def verify(self, work: Workspace, scope: frozenset[str]) -> None:
        current, _ = _capture(work, scope)
        if self != current:
            raise EvidenceError("Stale review packet")


def _capture(work: Workspace, scope: frozenset[str]) -> tuple[Packet, Tree]:
    row = work.verify()
    criteria = row.get("acceptance_criteria", "")
    if not criteria.strip():
        raise EvidenceError("Explicit acceptance criteria required")
    before, after = original(work), candidate(work)
    if not before.keys() >= set(RULES):
        raise EvidenceError("Missing trusted rules")
    changes = {name: {"before": _text(before.get(name)), "after": _text(after.get(name))}
               for name in changed(before, after, scope)}
    body = _canonical({
        "bead": work.bead, "title": row["title"], "task": row.get("description", ""), "criteria": criteria,
        "scope": sorted(scope), "base": work.base, "tree": tree_digest(after),
        "rules": {p: before[p].data.decode() for p in RULES}, "changes": changes,
        "checks": [{"argv": cmd, "exit": 0} for cmd in GATES.values()],
    })
    return Packet(body), after


def freeze(work: Workspace, scope: frozenset[str], *, deadline: float) -> Packet:
    """Check independent read-only copies of the exact same bytes, then guard against drift."""
    packet, files = _capture(work, scope)
    for name, cmd in GATES.items():
        result = runner.run(list(cmd), role="check", workspace=files, deadline=deadline)
        if result.code:
            # Even a failing test can print arbitrary data. Never forward either stream.
            raise EvidenceError(f"Gate {name} failed (exit {result.code})")
    packet.verify(work, scope)
    if time.monotonic() >= deadline:
        raise EvidenceError("Review deadline exceeded")
    return packet
