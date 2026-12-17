"""Userland Solo and Shared-Repo Co-working Task Manager.

Stores tasks as append-only per-(actor, node) JSONL event logs so colleagues
working concurrently on the same task never trigger Git merge conflicts.
Shared team tasks sync through a dedicated orphan Git branch (default: aos/tasks)
mounted in an isolated worktree under ~/.agentos/workspace/sync/<repo-id>/,
never touching code branches or dirty working trees.
Local private overlays (worker links, PILOT LOG links, unread markers) live only
in ~/.agentos/workspace/tasks_local.sqlite and are never committed to Git.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from entity.config import atomic_write_text
from entity.sandbox import REDACTED, SecretScrubber, ensure_within_directory
from entity_adapters import pilot_log

TASK_STATUSES = ("inbox", "todo", "in_progress", "blocked", "review", "done", "cancelled")
SUBTASK_STATUSES = ("todo", "in_progress", "blocked", "review", "done", "cancelled")
PRIORITIES = ("P0", "P1", "P2", "P3")
DEFAULT_SYNC_BRANCH = "aos/tasks"

_TASK_ID_RE = re.compile(r"^t-[0-9a-f]{8,16}$")
_SUBTASK_ID_RE = re.compile(r"^st-[0-9a-f]{6,12}$")
_REPO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
_ACTOR_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{2,64}$")
_FORBIDDEN_BRANCHES = frozenset({"main", "master", "HEAD", "develop"})

_LOCAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_overlays (
    task_id TEXT PRIMARY KEY,
    worker_pid TEXT NOT NULL DEFAULT '',
    card_id TEXT NOT NULL DEFAULT '',
    event_ids_json TEXT NOT NULL DEFAULT '[]',
    log_ids_json TEXT NOT NULL DEFAULT '[]',
    last_seen_eid TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class RepoLink:
    repo_id: str
    repo_path: str
    branch: str = DEFAULT_SYNC_BRANCH
    remote: str = "origin"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class Subtask:
    id: str
    title: str
    owner: str = ""
    status: str = "todo"
    blocked_by: list[str] = field(default_factory=list)
    claim_conflict: list[str] = field(default_factory=list)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TaskDecision:
    id: str
    ts: str
    actor: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TaskRef:
    id: str
    ts: str
    actor: str
    branch: str
    commit: str
    path: str
    lines: str
    note: str
    subtask_id: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TaskHandoff:
    id: str
    ts: str
    actor: str
    summary: str
    changed: str
    unblocked: str
    question: str
    refs: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TaskComment:
    id: str
    ts: str
    actor: str
    body: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class WorkspaceTask:
    id: str
    space: str
    title: str
    description: str
    status: str
    priority: str
    due: str
    tags: list[str]
    created_at: str
    created_by: str
    lead: str
    updated_at: str
    participants: list[str]
    subtasks: list[Subtask]
    decisions: list[TaskDecision]
    handoffs: list[TaskHandoff]
    refs: list[TaskRef]
    comments: list[TaskComment]
    event_count: int
    latest_eid: str
    unread_count: int = 0
    local_worker_pid: str = ""
    linked_card_id: str = ""
    linked_event_ids: list[int] = field(default_factory=list)
    linked_log_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "space": self.space,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "priority": self.priority,
            "due": self.due,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "created_by": self.created_by,
            "lead": self.lead,
            "updated_at": self.updated_at,
            "participants": list(self.participants),
            "subtasks": [s.to_dict() for s in self.subtasks],
            "decisions": [d.to_dict() for d in self.decisions],
            "handoffs": [h.to_dict() for h in self.handoffs],
            "refs": [r.to_dict() for r in self.refs],
            "comments": [c.to_dict() for c in self.comments],
            "event_count": self.event_count,
            "latest_eid": self.latest_eid,
            "unread_count": self.unread_count,
            "local_worker_pid": self.local_worker_pid,
            "linked_card_id": self.linked_card_id,
            "linked_event_ids": list(self.linked_event_ids),
            "linked_log_ids": list(self.linked_log_ids),
        }


@dataclass(frozen=True, slots=True)
class SyncReport:
    repo_id: str
    branch: str
    committed: bool
    pulled: bool
    pushed: bool
    offline: bool
    task_count: int
    claim_conflicts: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def workspace_dir(home: Path) -> Path:
    return home / "workspace"


def solo_tasks_root(home: Path) -> Path:
    return workspace_dir(home) / "solo" / "tasks"


def sync_dir_for(home: Path, repo_id: str) -> Path:
    clean_id = _validate_repo_id(repo_id)
    base = workspace_dir(home) / "sync"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ensure_within_directory(base / clean_id, base)


def _repos_file(home: Path) -> Path:
    return workspace_dir(home) / "repos.json"


def _local_db_path(home: Path) -> Path:
    return workspace_dir(home) / "tasks_local.sqlite"


def _utc_now(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


def get_node_id(home: Path) -> str:
    ws = workspace_dir(home)
    ws.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = ws / "node_id"
    if path.is_file():
        val = path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{8,16}", val):
            return val
    node_id = secrets.token_hex(4)
    atomic_write_text(path, node_id + "\n", mode=0o600)
    return node_id


def _sanitize_actor(raw: str | None) -> str:
    if not raw or not raw.strip():
        return "pilot"
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw.strip().lower()).strip("-._")
    slug = slug[:32]
    if not slug or not _ACTOR_RE.match(slug):
        return "pilot"
    return slug


def _validate_repo_id(repo_id: str) -> str:
    clean = repo_id.strip().lower()
    if not _REPO_ID_RE.match(clean):
        raise ValueError("Invalid repo_id (expected lowercase alphanumeric, ., _, -)")
    return clean


def _validate_branch(branch: str) -> str:
    clean = branch.strip()
    if (
        not _BRANCH_RE.match(clean)
        or clean in _FORBIDDEN_BRANCHES
        or clean.startswith("-")
        or clean.startswith("/")
        or clean.endswith("/")
        or ".." in clean
        or "//" in clean
    ):
        raise ValueError(f"Unsafe or reserved sync branch name: {branch!r}")
    return clean


def _validate_task_id(task_id: str) -> str:
    clean = task_id.strip()
    if not _TASK_ID_RE.match(clean):
        raise ValueError(f"Invalid task id: {task_id!r}")
    return clean


def _validate_due(due: str) -> str:
    clean = due.strip()
    if not clean:
        return ""
    date.fromisoformat(clean)
    return clean


def _validate_priority(priority: str) -> str:
    clean = priority.strip().upper() or "P2"
    if clean not in PRIORITIES:
        raise ValueError(f"priority must be one of: {', '.join(PRIORITIES)}")
    return clean


def _validate_tags(tags: Sequence[str] | str | None) -> list[str]:
    if tags is None:
        return []
    raw = tags.split(",") if isinstance(tags, str) else list(tags)
    out: list[str] = []
    for item in raw:
        tag = item.strip().lstrip("#")
        if not tag:
            continue
        if len(tag) > 32 or "\n" in tag or "\r" in tag:
            raise ValueError("Tags must be single-line and <= 32 characters")
        if tag not in out:
            out.append(tag)
        if len(out) > 10:
            raise ValueError("At most 10 tags per task")
    return out


def _clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") or k in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS"}
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _git_bin() -> str:
    git = shutil.which("git")
    if not git:
        raise RuntimeError("git executable not found on PATH")
    return git


def _git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_text: str | None = None,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_git_bin(), *args],
        cwd=cwd,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
        timeout=30,
        env=_clean_git_env(extra_env),
    )


def _git_author_env(repo: Path, actor: str) -> dict[str, str]:
    name = _git(repo, ["config", "--get", "user.name"], check=False).stdout.strip()
    email = _git(repo, ["config", "--get", "user.email"], check=False).stdout.strip()
    extra: dict[str, str] = {}
    if not name:
        extra["GIT_AUTHOR_NAME"] = actor
        extra["GIT_COMMITTER_NAME"] = actor
    if not email:
        extra["GIT_AUTHOR_EMAIL"] = f"{actor}@agentos.local"
        extra["GIT_COMMITTER_EMAIL"] = f"{actor}@agentos.local"
    return extra


def default_actor(home: Path, repo_path: Path | None = None) -> str:
    if repo_path and (repo_path / ".git").exists():
        res = _git(repo_path, ["config", "--get", "user.name"], check=False)
        if res.returncode == 0 and res.stdout.strip():
            return _sanitize_actor(res.stdout.strip())
    cfg_actor = workspace_dir(home) / "actor"
    if cfg_actor.is_file():
        return _sanitize_actor(cfg_actor.read_text(encoding="utf-8"))
    return "pilot"


def list_repos(home: Path) -> list[RepoLink]:
    path = _repos_file(home)
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return []
    links: list[RepoLink] = []
    for repo_id, entry in sorted(raw.items()):
        if isinstance(entry, dict) and isinstance(entry.get("repo_path"), str):
            links.append(
                RepoLink(
                    repo_id=str(repo_id),
                    repo_path=str(entry["repo_path"]),
                    branch=str(entry.get("branch") or DEFAULT_SYNC_BRANCH),
                    remote=str(entry.get("remote") or "origin"),
                )
            )
    return links


def _get_repo_link(home: Path, repo_id: str) -> RepoLink:
    clean_id = _validate_repo_id(repo_id)
    for link in list_repos(home):
        if link.repo_id == clean_id:
            return link
    raise ValueError(f"Team repo not connected: {clean_id}")


def _save_repo_link(home: Path, link: RepoLink) -> None:
    ws = workspace_dir(home)
    ws.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _repos_file(home)
    data: dict[str, Any] = {}
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data = raw
    data[link.repo_id] = {"repo_path": link.repo_path, "branch": link.branch, "remote": link.remote}
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def _remote_exists(repo: Path, remote: str) -> bool:
    res = _git(repo, ["remote", "get-url", remote], check=False)
    return res.returncode == 0 and bool(res.stdout.strip())


def _ref_exists(repo: Path, ref: str) -> bool:
    return _git(repo, ["rev-parse", "--verify", "--quiet", ref], check=False).returncode == 0


def connect_repo(
    home: Path,
    repo_id: str,
    repo_path: Path,
    *,
    branch: str = DEFAULT_SYNC_BRANCH,
    remote: str = "origin",
) -> RepoLink:
    """Attach a shared Git repository and mount its isolated aos/tasks sync worktree."""
    clean_id = _validate_repo_id(repo_id)
    clean_branch = _validate_branch(branch)
    clean_remote = remote.strip() or "origin"
    resolved = repo_path.expanduser().resolve()
    top = _git(resolved, ["rev-parse", "--show-toplevel"], check=False)
    if top.returncode != 0:
        raise ValueError(f"Not a Git repository: {resolved}")
    repo_root = Path(top.stdout.strip()).resolve()
    sync_dir = sync_dir_for(home, clean_id)

    if not (sync_dir / ".git").exists():
        if sync_dir.exists():
            shutil.rmtree(sync_dir)
        has_remote = _remote_exists(repo_root, clean_remote)
        if has_remote:
            _git(repo_root, ["fetch", clean_remote, clean_branch], check=False)
        local_ref = f"refs/heads/{clean_branch}"
        remote_ref = f"refs/remotes/{clean_remote}/{clean_branch}"
        if _ref_exists(repo_root, local_ref):
            _git(repo_root, ["worktree", "add", str(sync_dir), clean_branch])
        elif has_remote and _ref_exists(repo_root, remote_ref):
            _git(
                repo_root,
                ["worktree", "add", "--track", "-b", clean_branch, str(sync_dir), f"{clean_remote}/{clean_branch}"],
            )
        else:
            # Pure Git plumbing creates an empty orphan branch without touching HEAD or the user's index.
            empty_tree = _git(repo_root, ["mktree"], input_text="").stdout.strip()
            env = _git_author_env(repo_root, default_actor(home, repo_root))
            init_commit = _git(
                repo_root,
                ["commit-tree", empty_tree, "-m", f"Initialize {clean_branch} sync branch"],
                extra_env=env,
            ).stdout.strip()
            _git(repo_root, ["update-ref", local_ref, init_commit])
            _git(repo_root, ["worktree", "add", str(sync_dir), clean_branch])

    (sync_dir / "tasks").mkdir(parents=True, exist_ok=True)
    link = RepoLink(repo_id=clean_id, repo_path=str(repo_root), branch=clean_branch, remote=clean_remote)
    _save_repo_link(home, link)
    return link


def _open_local_db(home: Path) -> sqlite3.Connection:
    path = _local_db_path(home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_LOCAL_SCHEMA_SQL)
    return conn


def _get_overlay(home: Path, task_id: str) -> dict[str, Any]:
    conn = _open_local_db(home)
    try:
        row = conn.execute("SELECT * FROM task_overlays WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return {
                "worker_pid": "",
                "card_id": "",
                "event_ids": [],
                "log_ids": [],
                "last_seen_eid": "",
            }
        return {
            "worker_pid": str(row["worker_pid"]),
            "card_id": str(row["card_id"]),
            "event_ids": [int(x) for x in json.loads(str(row["event_ids_json"])) if isinstance(x, int)],
            "log_ids": [str(x) for x in json.loads(str(row["log_ids_json"])) if isinstance(x, str)],
            "last_seen_eid": str(row["last_seen_eid"]),
        }
    finally:
        conn.close()


def update_local_overlay(
    home: Path,
    task_id: str,
    *,
    worker_pid: str | None = None,
    card_id: str | None = None,
    add_event_id: int | None = None,
    add_log_id: str | None = None,
    last_seen_eid: str | None = None,
) -> dict[str, Any]:
    """Update private node-only links for a task (never synced to Git)."""
    clean_id = _validate_task_id(task_id)
    cur = _get_overlay(home, clean_id)
    if worker_pid is not None:
        cur["worker_pid"] = worker_pid.strip()[:64]
    if card_id is not None:
        cur["card_id"] = card_id.strip()[:80]
    if add_event_id is not None and add_event_id not in cur["event_ids"]:
        cur["event_ids"].append(add_event_id)
    if add_log_id and add_log_id not in cur["log_ids"]:
        cur["log_ids"].append(add_log_id)
    if last_seen_eid is not None:
        cur["last_seen_eid"] = last_seen_eid.strip()[:64]
    conn = _open_local_db(home)
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO task_overlays VALUES (?,?,?,?,?,?,?)",
                (
                    clean_id,
                    cur["worker_pid"],
                    cur["card_id"],
                    json.dumps(cur["event_ids"]),
                    json.dumps(cur["log_ids"]),
                    cur["last_seen_eid"],
                    _utc_now(),
                ),
            )
    finally:
        conn.close()
    return cur


def _assert_safe_for_team(
    home: Path,
    payload: Any,
    *,
    scrubber: SecretScrubber | None,
) -> None:
    home_str = str(home.resolve())

    def _walk(value: Any) -> None:
        if isinstance(value, str):
            if home_str in value:
                raise ValueError("Remove local node path before sharing to team repo")
            if scrubber is not None:
                scrubbed = scrubber.scrub(value)
                if scrubbed != value or REDACTED in scrubbed:
                    raise ValueError("Remove secrets before sharing to team repo")
        elif isinstance(value, dict):
            for k, v in value.items():
                _walk(k)
                _walk(v)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _walk(item)

    _walk(payload)


def _space_root(home: Path, space: str) -> tuple[str, Path, RepoLink | None]:
    clean = (space or "solo").strip()
    if clean == "solo":
        root = solo_tasks_root(home)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return "solo", root, None
    if clean.startswith("team:"):
        repo_id = _validate_repo_id(clean.split(":", 1)[1])
        link = _get_repo_link(home, repo_id)
        root = sync_dir_for(home, repo_id) / "tasks"
        root.mkdir(parents=True, exist_ok=True)
        return f"team:{repo_id}", root, link
    raise ValueError("space must be 'solo' or 'team:<repo_id>'")


def _locate_task_dir(home: Path, task_id: str) -> tuple[str, Path, RepoLink | None]:
    clean_id = _validate_task_id(task_id)
    solo_dir = solo_tasks_root(home) / clean_id
    if (solo_dir / "task.json").is_file():
        return "solo", solo_dir, None
    for link in list_repos(home):
        team_dir = sync_dir_for(home, link.repo_id) / "tasks" / clean_id
        if (team_dir / "task.json").is_file():
            return f"team:{link.repo_id}", team_dir, link
    raise ValueError(f"Task not found: {clean_id}")


def _append_event(
    home: Path,
    *,
    space: str,
    task_dir: Path,
    actor: str,
    op: str,
    payload: dict[str, Any],
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if space.startswith("team:"):
        _assert_safe_for_team(home, payload, scrubber=scrubber)
    clean_actor = _sanitize_actor(actor)
    node_id = get_node_id(home)
    existing = _load_events(task_dir)
    next_lamport = max((int(e.get("lamport", 0)) for e in existing), default=0) + 1
    event = {
        "eid": f"ev-{secrets.token_hex(6)}",
        "lamport": next_lamport,
        "ts": _utc_now(now),
        "actor": clean_actor,
        "node": node_id,
        "op": op,
        "payload": payload,
    }
    log_path = ensure_within_directory(task_dir / f"{clean_actor}-{node_id}.jsonl", task_dir)
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return event


def _load_events(task_dir: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for path in sorted(task_dir.glob("*.jsonl")):
        if path.is_symlink():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and isinstance(ev.get("op"), str) and isinstance(ev.get("ts"), str):
                events.append(ev)
    events.sort(
        key=lambda e: (
            int(e.get("lamport", 0)),
            str(e.get("ts", "")),
            str(e.get("actor", "")),
            str(e.get("node", "")),
            str(e.get("eid", "")),
        )
    )
    return events


def _fold_task(
    home: Path,
    *,
    space: str,
    task_dir: Path,
    viewer_actor: str = "",
) -> WorkspaceTask:
    header = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    task_id = str(header["id"])
    created_at = str(header.get("created_at") or "")
    created_by = str(header.get("created_by") or "pilot")
    events = _load_events(task_dir)

    title = ""
    description = ""
    status = "todo"
    priority = "P2"
    due = ""
    tags: list[str] = []
    lead = created_by
    updated_at = created_at
    participants: list[str] = [created_by] if created_by else []
    subtasks: dict[str, Subtask] = {}
    subtask_order: list[str] = []
    decisions: list[TaskDecision] = []
    handoffs: list[TaskHandoff] = []
    refs: list[TaskRef] = []
    comments: list[TaskComment] = []

    def _add_participant(name: str) -> None:
        if name and name not in participants:
            participants.append(name)

    for ev in events:
        op = str(ev["op"])
        ts = str(ev["ts"])
        actor = str(ev.get("actor") or "pilot")
        raw_p = ev.get("payload")
        p: dict[str, Any] = raw_p if isinstance(raw_p, dict) else {}
        updated_at = ts
        _add_participant(actor)

        if op == "task.created":
            title = str(p.get("title") or title)
            description = str(p.get("description") or "")
            status = str(p.get("status") or "todo")
            priority = str(p.get("priority") or "P2")
            due = str(p.get("due") or "")
            tags = [str(t) for t in p.get("tags", []) if isinstance(t, str)]
            lead = str(p.get("lead") or actor)
            _add_participant(lead)
        elif op == "task.updated":
            if "title" in p and isinstance(p["title"], str):
                title = p["title"]
            if "description" in p and isinstance(p["description"], str):
                description = p["description"]
            if "priority" in p and isinstance(p["priority"], str):
                priority = p["priority"]
            if "due" in p and isinstance(p["due"], str):
                due = p["due"]
            if "tags" in p and isinstance(p["tags"], list):
                tags = [str(t) for t in p["tags"] if isinstance(t, str)]
            if "lead" in p and isinstance(p["lead"], str) and p["lead"]:
                lead = p["lead"]
                _add_participant(lead)
        elif op == "task.status":
            if isinstance(p.get("status"), str):
                status = p["status"]
        elif op == "subtask.added":
            sid = str(p.get("subtask_id") or "")
            if sid and sid not in subtasks:
                owner = str(p.get("owner") or "")
                _add_participant(owner)
                blocked = [str(x) for x in p.get("blocked_by", []) if isinstance(x, str)]
                subtasks[sid] = Subtask(
                    id=sid,
                    title=str(p.get("title") or ""),
                    owner=owner,
                    status=str(p.get("status") or "todo"),
                    blocked_by=blocked,
                    updated_at=ts,
                )
                subtask_order.append(sid)
        elif op == "subtask.updated":
            sid = str(p.get("subtask_id") or "")
            if sid in subtasks:
                st = subtasks[sid]
                if isinstance(p.get("title"), str) and p["title"].strip():
                    st.title = p["title"]
                if isinstance(p.get("blocked_by"), list):
                    st.blocked_by = [str(x) for x in p["blocked_by"] if isinstance(x, str)]
                st.updated_at = ts
        elif op == "subtask.claimed":
            sid = str(p.get("subtask_id") or "")
            if sid in subtasks:
                st = subtasks[sid]
                new_owner = str(p.get("owner") or "")
                prev_expected = p.get("prev_owner")
                if (
                    isinstance(prev_expected, str)
                    and st.owner
                    and new_owner
                    and st.owner != prev_expected
                    and st.owner != new_owner
                ):
                    conflict = sorted({*st.claim_conflict, st.owner, new_owner})
                    st.claim_conflict = conflict
                else:
                    st.claim_conflict = []
                st.owner = new_owner
                _add_participant(new_owner)
                st.updated_at = ts
        elif op == "subtask.status":
            sid = str(p.get("subtask_id") or "")
            if sid in subtasks and isinstance(p.get("status"), str):
                subtasks[sid].status = p["status"]
                subtasks[sid].updated_at = ts
        elif op == "decision.added":
            decisions.append(
                TaskDecision(
                    id=str(p.get("decision_id") or ev.get("eid") or ""),
                    ts=ts,
                    actor=actor,
                    text=str(p.get("text") or ""),
                )
            )
        elif op == "handoff.posted":
            handoffs.append(
                TaskHandoff(
                    id=str(p.get("handoff_id") or ev.get("eid") or ""),
                    ts=ts,
                    actor=actor,
                    summary=str(p.get("summary") or ""),
                    changed=str(p.get("changed") or ""),
                    unblocked=str(p.get("unblocked") or ""),
                    question=str(p.get("question") or ""),
                    refs=[str(x) for x in p.get("refs", []) if isinstance(x, str)],
                )
            )
        elif op == "ref.attached":
            refs.append(
                TaskRef(
                    id=str(p.get("ref_id") or ev.get("eid") or ""),
                    ts=ts,
                    actor=actor,
                    branch=str(p.get("branch") or ""),
                    commit=str(p.get("commit") or ""),
                    path=str(p.get("path") or ""),
                    lines=str(p.get("lines") or ""),
                    note=str(p.get("note") or ""),
                    subtask_id=str(p.get("subtask_id") or ""),
                )
            )
        elif op == "comment.added":
            comments.append(
                TaskComment(
                    id=str(p.get("comment_id") or ev.get("eid") or ""),
                    ts=ts,
                    actor=actor,
                    body=str(p.get("body") or ""),
                )
            )

    overlay = _get_overlay(home, task_id)
    latest_eid = str(events[-1]["eid"]) if events else ""
    last_seen = str(overlay["last_seen_eid"])
    unread_count = 0
    if events:
        seen_idx = next((i for i, e in enumerate(events) if str(e.get("eid")) == last_seen), -1)
        tail = events[seen_idx + 1 :] if seen_idx >= 0 else events
        viewer = _sanitize_actor(viewer_actor) if viewer_actor else ""
        unread_count = sum(1 for e in tail if not viewer or str(e.get("actor")) != viewer)

    return WorkspaceTask(
        id=task_id,
        space=space,
        title=title or "(untitled)",
        description=description,
        status=status,
        priority=priority,
        due=due,
        tags=tags,
        created_at=created_at,
        created_by=created_by,
        lead=lead,
        updated_at=updated_at,
        participants=participants,
        subtasks=[subtasks[sid] for sid in subtask_order],
        decisions=decisions,
        handoffs=handoffs,
        refs=refs,
        comments=comments,
        event_count=len(events),
        latest_eid=latest_eid,
        unread_count=unread_count,
        local_worker_pid=str(overlay["worker_pid"]),
        linked_card_id=str(overlay["card_id"]),
        linked_event_ids=list(overlay["event_ids"]),
        linked_log_ids=list(overlay["log_ids"]),
    )


def create_task(
    home: Path,
    *,
    title: str,
    description: str = "",
    space: str = "solo",
    priority: str = "P2",
    status: str = "todo",
    due: str = "",
    tags: Sequence[str] | str | None = None,
    subtasks: Sequence[tuple[str, str]] = (),
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    """Create a Solo or shared Team task (optionally with initial subtask slices)."""
    clean_title = " ".join(title.strip().splitlines()).strip()
    if not clean_title or len(clean_title) > 160:
        raise ValueError("Task title must be 1..160 characters")
    clean_desc = description.strip()
    if len(clean_desc) > 8000:
        raise ValueError("Task description exceeds 8000 characters")
    clean_status = status.strip().lower()
    if clean_status not in TASK_STATUSES:
        raise ValueError(f"Unknown task status: {status}")
    clean_prio = _validate_priority(priority)
    clean_due = _validate_due(due)
    clean_tags = _validate_tags(tags)

    norm_space, root, link = _space_root(home, space)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))

    payload: dict[str, Any] = {
        "title": clean_title,
        "description": clean_desc,
        "status": clean_status,
        "priority": clean_prio,
        "due": clean_due,
        "tags": clean_tags,
        "lead": resolved_actor,
    }
    if norm_space.startswith("team:"):
        _assert_safe_for_team(home, payload, scrubber=scrubber)
        for st_title, st_owner in subtasks:
            _assert_safe_for_team(home, {"title": st_title, "owner": st_owner}, scrubber=scrubber)

    task_id = f"t-{secrets.token_hex(4)}"
    task_dir = ensure_within_directory(root / task_id, root)
    task_dir.mkdir(parents=True, exist_ok=False)
    ts = _utc_now(now)
    header = {"id": task_id, "created_at": ts, "created_by": resolved_actor, "space": norm_space}
    atomic_write_text(task_dir / "task.json", json.dumps(header, ensure_ascii=False, indent=2) + "\n")
    last_ev = _append_event(
        home,
        space=norm_space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="task.created",
        payload=payload,
        scrubber=scrubber,
        now=now,
    )
    for st_title, st_owner in subtasks:
        clean_st = " ".join(st_title.strip().splitlines()).strip()
        if not clean_st:
            continue
        last_ev = _append_event(
            home,
            space=norm_space,
            task_dir=task_dir,
            actor=resolved_actor,
            op="subtask.added",
            payload={
                "subtask_id": f"st-{secrets.token_hex(3)}",
                "title": clean_st[:160],
                "owner": _sanitize_actor(st_owner) if st_owner.strip() else "",
                "status": "todo",
                "blocked_by": [],
            },
            scrubber=scrubber,
            now=now,
        )
    update_local_overlay(home, task_id, last_seen_eid=str(last_ev["eid"]))
    return _fold_task(home, space=norm_space, task_dir=task_dir, viewer_actor=resolved_actor)


def get_task(home: Path, task_id: str, *, viewer_actor: str = "") -> WorkspaceTask:
    space, task_dir, link = _locate_task_dir(home, task_id)
    viewer = viewer_actor or default_actor(home, Path(link.repo_path) if link else None)
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=viewer)


def list_tasks(
    home: Path,
    *,
    space: str = "",
    status: str = "",
    owner: str = "",
    include_closed: bool = False,
    viewer_actor: str = "",
) -> list[WorkspaceTask]:
    roots: list[tuple[str, Path, RepoLink | None]] = []
    if space.strip():
        roots.append(_space_root(home, space.strip()))
    else:
        solo_root = solo_tasks_root(home)
        if solo_root.is_dir():
            roots.append(("solo", solo_root, None))
        for link in list_repos(home):
            t_root = sync_dir_for(home, link.repo_id) / "tasks"
            if t_root.is_dir():
                roots.append((f"team:{link.repo_id}", t_root, link))

    tasks: list[WorkspaceTask] = []
    for sp, root, repo_link in roots:
        if not root.is_dir():
            continue
        viewer = viewer_actor or default_actor(home, Path(repo_link.repo_path) if repo_link else None)
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not (child / "task.json").is_file():
                continue
            task = _fold_task(home, space=sp, task_dir=child, viewer_actor=viewer)
            if status.strip() and task.status != status.strip().lower():
                continue
            if not status.strip() and not include_closed and task.status in {"done", "cancelled"}:
                continue
            if owner.strip():
                want = _sanitize_actor(owner)
                if task.lead != want and not any(st.owner == want for st in task.subtasks):
                    continue
            tasks.append(task)
    prio_rank = {p: i for i, p in enumerate(PRIORITIES)}
    tasks.sort(key=lambda t: (prio_rank.get(t.priority, 9), t.due or "9999-99-99", t.updated_at), reverse=False)
    return tasks


def set_task_status(
    home: Path,
    task_id: str,
    status: str,
    *,
    reason: str = "",
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    clean_status = status.strip().lower()
    if clean_status not in TASK_STATUSES:
        raise ValueError(f"Unknown task status: {status}")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="task.status",
        payload={"status": clean_status, "reason": reason.strip()[:300]},
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def add_subtask(
    home: Path,
    task_id: str,
    *,
    title: str,
    owner: str = "",
    blocked_by: Sequence[str] = (),
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> tuple[WorkspaceTask, str]:
    clean_title = " ".join(title.strip().splitlines()).strip()
    if not clean_title or len(clean_title) > 160:
        raise ValueError("Subtask title must be 1..160 characters")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    subtask_id = f"st-{secrets.token_hex(3)}"
    clean_deps = [d.strip() for d in blocked_by if _SUBTASK_ID_RE.match(d.strip())]
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="subtask.added",
        payload={
            "subtask_id": subtask_id,
            "title": clean_title,
            "owner": _sanitize_actor(owner) if owner.strip() else "",
            "status": "todo",
            "blocked_by": clean_deps,
        },
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor), subtask_id


def claim_subtask(
    home: Path,
    task_id: str,
    subtask_id: str,
    *,
    owner: str | None = None,
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    """Claim, reassign, or unassign (owner='') a subtask slice with conflict detection."""
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    current = _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)
    target = next((s for s in current.subtasks if s.id == subtask_id), None)
    if target is None:
        raise ValueError(f"Subtask not found: {subtask_id}")
    next_owner = resolved_actor if owner is None else (_sanitize_actor(owner) if owner.strip() else "")
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="subtask.claimed",
        payload={"subtask_id": subtask_id, "owner": next_owner, "prev_owner": target.owner},
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def set_subtask_status(
    home: Path,
    task_id: str,
    subtask_id: str,
    status: str,
    *,
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    clean_status = status.strip().lower()
    if clean_status not in SUBTASK_STATUSES:
        raise ValueError(f"Unknown subtask status: {status}")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    current = _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)
    if not any(s.id == subtask_id for s in current.subtasks):
        raise ValueError(f"Subtask not found: {subtask_id}")
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="subtask.status",
        payload={"subtask_id": subtask_id, "status": clean_status},
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def set_subtask_dependencies(
    home: Path,
    task_id: str,
    subtask_id: str,
    blocked_by: Sequence[str],
    *,
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    current = _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)
    valid_ids = {s.id for s in current.subtasks}
    if subtask_id not in valid_ids:
        raise ValueError(f"Subtask not found: {subtask_id}")
    deps = [d for d in blocked_by if d in valid_ids and d != subtask_id]
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="subtask.updated",
        payload={"subtask_id": subtask_id, "blocked_by": deps},
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def add_decision(
    home: Path,
    task_id: str,
    text: str,
    *,
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    clean = text.strip()
    if not clean or len(clean) > 1000:
        raise ValueError("Decision text must be 1..1000 characters")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="decision.added",
        payload={"decision_id": f"dec-{secrets.token_hex(3)}", "text": clean},
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def attach_ref(
    home: Path,
    task_id: str,
    *,
    branch: str = "",
    commit: str = "",
    path: str = "",
    lines: str = "",
    note: str = "",
    subtask_id: str = "",
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    if path.strip() and (Path(path.strip()).is_absolute() or ".." in Path(path.strip()).parts):
        raise ValueError("Repo ref path must be relative")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="ref.attached",
        payload={
            "ref_id": f"ref-{secrets.token_hex(3)}",
            "branch": branch.strip()[:80],
            "commit": commit.strip()[:40],
            "path": path.strip()[:240],
            "lines": lines.strip()[:32],
            "note": note.strip()[:300],
            "subtask_id": subtask_id.strip()[:32],
        },
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def post_handoff(
    home: Path,
    task_id: str,
    *,
    summary: str,
    changed: str = "",
    unblocked: str = "",
    question: str = "",
    refs: Sequence[str] = (),
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    clean_summary = summary.strip()
    if not clean_summary or len(clean_summary) > 2000:
        raise ValueError("Handoff summary must be 1..2000 characters")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="handoff.posted",
        payload={
            "handoff_id": f"ho-{secrets.token_hex(3)}",
            "summary": clean_summary,
            "changed": changed.strip()[:1000],
            "unblocked": unblocked.strip()[:500],
            "question": question.strip()[:500],
            "refs": [r.strip()[:240] for r in refs if r.strip()][:10],
        },
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def add_comment(
    home: Path,
    task_id: str,
    body: str,
    *,
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> WorkspaceTask:
    clean = body.strip()
    if not clean or len(clean) > 2000:
        raise ValueError("Comment must be 1..2000 characters")
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    ev = _append_event(
        home,
        space=space,
        task_dir=task_dir,
        actor=resolved_actor,
        op="comment.added",
        payload={"comment_id": f"cm-{secrets.token_hex(3)}", "body": clean},
        scrubber=scrubber,
        now=now,
    )
    update_local_overlay(home, task_id, last_seen_eid=str(ev["eid"]))
    return _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)


def mark_task_seen(home: Path, task_id: str) -> WorkspaceTask:
    task = get_task(home, task_id)
    if task.latest_eid:
        update_local_overlay(home, task_id, last_seen_eid=task.latest_eid)
    return get_task(home, task_id)


def share_task_to_repo(
    home: Path,
    task_id: str,
    repo_id: str,
    *,
    scrubber: SecretScrubber | None = None,
) -> WorkspaceTask:
    """Promote a Solo task into a connected team repo's aos/tasks branch (after secret validation)."""
    space, solo_dir, _ = _locate_task_dir(home, task_id)
    if space != "solo":
        raise ValueError(f"Task {task_id} is already in {space}")
    norm_space, team_root, link = _space_root(home, f"team:{repo_id}")
    if link is None:
        raise ValueError(f"Team repo not connected: {repo_id}")
    events = _load_events(solo_dir)
    for ev in events:
        _assert_safe_for_team(home, ev, scrubber=scrubber)
    dest_dir = ensure_within_directory(team_root / task_id, team_root)
    if dest_dir.exists():
        raise ValueError(f"Task {task_id} already exists in {norm_space}")
    dest_dir.mkdir(parents=True, exist_ok=False)
    header = json.loads((solo_dir / "task.json").read_text(encoding="utf-8"))
    header["space"] = norm_space
    atomic_write_text(dest_dir / "task.json", json.dumps(header, ensure_ascii=False, indent=2) + "\n")
    for src_log in sorted(solo_dir.glob("*.jsonl")):
        if not src_log.is_symlink():
            atomic_write_text(dest_dir / src_log.name, src_log.read_text(encoding="utf-8"))
    shutil.rmtree(solo_dir)
    return _fold_task(home, space=norm_space, task_dir=dest_dir, viewer_actor=default_actor(home, Path(link.repo_path)))


def create_task_from_log(
    home: Path,
    entry_id: str,
    *,
    space: str = "solo",
    priority: str = "P2",
    actor: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> WorkspaceTask:
    """Turn a personal PILOT LOG entry into a Solo or Team task, keeping log linkage local."""
    entry = pilot_log.get_entry(home, entry_id)
    if entry is None:
        raise ValueError(f"PILOT LOG entry not found: {entry_id}")
    task = create_task(
        home,
        title=entry.title,
        description=entry.body,
        space=space,
        priority=priority,
        tags=list(entry.tags),
        actor=actor,
        scrubber=scrubber,
    )
    update_local_overlay(home, task.id, add_log_id=entry.id)
    pilot_log.update_entry(home, entry.id, task_id=task.id)
    return get_task(home, task.id)


def draft_handoff_context(home: Path, task_id: str, *, actor: str | None = None) -> dict[str, Any]:
    """Assemble local context for Entity/Pilot to draft a scrubbed Handoff before publishing."""
    space, task_dir, link = _locate_task_dir(home, task_id)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path) if link else None))
    task = _fold_task(home, space=space, task_dir=task_dir, viewer_actor=resolved_actor)
    my_slices = [s.to_dict() for s in task.subtasks if s.owner == resolved_actor]
    other_slices = [s.to_dict() for s in task.subtasks if s.owner and s.owner != resolved_actor]
    log_entries = [
        e.to_dict()
        for e in pilot_log.list_entries(home, limit=50)
        if e.task_id == task.id or e.id in task.linked_log_ids
    ][:8]
    repo_info: dict[str, Any] = {}
    if link is not None:
        repo_root = Path(link.repo_path)
        branch = _git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip()
        commits_raw = _git(repo_root, ["log", "-5", "--format=%h %s"], check=False).stdout.strip()
        repo_info = {
            "repo_id": link.repo_id,
            "code_branch": branch,
            "recent_commits": [line for line in commits_raw.splitlines() if line],
        }
    return {
        "task_id": task.id,
        "title": task.title,
        "actor": resolved_actor,
        "my_subtasks": my_slices,
        "colleague_subtasks": other_slices,
        "recent_decisions": [d.to_dict() for d in task.decisions[-5:]],
        "linked_pilot_log": log_entries,
        "repo": repo_info,
    }


def sync_repo(
    home: Path,
    repo_id: str,
    *,
    push: bool = True,
    actor: str | None = None,
) -> SyncReport:
    """Commit local task events on aos/tasks, fetch+merge colleague events, and push."""
    link = _get_repo_link(home, repo_id)
    sync_dir = sync_dir_for(home, link.repo_id)
    if not (sync_dir / ".git").exists():
        connect_repo(home, link.repo_id, Path(link.repo_path), branch=link.branch, remote=link.remote)
    resolved_actor = _sanitize_actor(actor or default_actor(home, Path(link.repo_path)))
    git_env = _git_author_env(sync_dir, resolved_actor)

    committed = False
    status = _git(sync_dir, ["status", "--porcelain", "--", "tasks"]).stdout.strip()
    if status:
        _git(sync_dir, ["add", "--", "tasks"])
        _git(sync_dir, ["commit", "-m", f"aos-tasks: sync {resolved_actor}"], extra_env=git_env)
        committed = True

    pulled = False
    pushed = False
    offline = False
    message = "local only"

    if _remote_exists(sync_dir, link.remote):
        fetch = _git(sync_dir, ["fetch", link.remote, link.branch], check=False)
        if fetch.returncode == 0:
            merge = _git(
                sync_dir,
                ["merge", "--no-edit", "--allow-unrelated-histories", "FETCH_HEAD"],
                check=False,
                extra_env=git_env,
            )
            if merge.returncode != 0:
                _git(sync_dir, ["merge", "--abort"], check=False)
                raise RuntimeError(f"Unexpected merge failure on {link.branch}: {merge.stderr.strip()}")
            pulled = "Already up to date." not in merge.stdout
            message = "synced"
        else:
            stderr = fetch.stderr.strip()
            if "couldn't find remote ref" not in stderr and "does not appear to be a git repository" not in stderr:
                offline = True
                message = f"offline ({stderr.splitlines()[0] if stderr else 'fetch failed'})"
            else:
                message = "remote branch will be created on push"

        if push and not offline:
            push_res = _git(sync_dir, ["push", "-u", link.remote, link.branch], check=False)
            if push_res.returncode != 0 and any(
                tok in push_res.stderr for tok in ("non-fast-forward", "fetch first", "[rejected]")
            ):
                retry_fetch = _git(sync_dir, ["fetch", link.remote, link.branch], check=False)
                if retry_fetch.returncode == 0:
                    retry_merge = _git(
                        sync_dir,
                        ["merge", "--no-edit", "--allow-unrelated-histories", "FETCH_HEAD"],
                        check=False,
                        extra_env=git_env,
                    )
                    if retry_merge.returncode == 0:
                        pulled = True
                        push_res = _git(sync_dir, ["push", "-u", link.remote, link.branch], check=False)
            if push_res.returncode == 0:
                pushed = True
                message = "synced"
            else:
                offline = True
                err_line = push_res.stderr.strip().splitlines()[0] if push_res.stderr.strip() else "push failed"
                message = f"saved locally; push deferred ({err_line})"

    tasks = list_tasks(home, space=f"team:{link.repo_id}", include_closed=True, viewer_actor=resolved_actor)
    conflict_count = sum(1 for t in tasks for s in t.subtasks if s.claim_conflict)
    return SyncReport(
        repo_id=link.repo_id,
        branch=link.branch,
        committed=committed,
        pulled=pulled,
        pushed=pushed,
        offline=offline,
        task_count=len(tasks),
        claim_conflicts=conflict_count,
        message=message,
    )


def repo_id_for_path(path: Path) -> str:
    """Derive a stable, clean-room repo_id from a directory name + short path digest."""
    resolved = path.expanduser().resolve()
    stem = re.sub(r"[^a-z0-9]+", "-", resolved.name.lower()).strip("-")[:24] or "repo"
    suffix = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:6]
    return f"{stem}-{suffix}"
