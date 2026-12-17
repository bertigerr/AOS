"""Non-blocking Userland JSON-lines bridge for PILOT LOG and Workspace Tasks.

Intended to run as a dedicated Tauri child pipe independent of KernelRuntime so
writing tasks, syncing aos/tasks, or editing PILOT LOG never blocks on LLM turns.
No network listener.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from entity.config import KernelConfig, resolve_agentos_home
from entity.sandbox import SecretScrubber
from entity_adapters import pilot_log, workspace_tasks
from entity_adapters.operator import node_scrubber


def _scrubber_for(home: Path) -> SecretScrubber:
    cfg_path = home / "kernel.toml"
    if cfg_path.is_file():
        try:
            return node_scrubber(KernelConfig.load(home))
        except (OSError, ValueError):
            pass
    return SecretScrubber([])


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def dispatch(home: Path, req: dict[str, Any]) -> dict[str, Any]:
    op = str(req.get("op") or "").strip()
    scrubber = _scrubber_for(home)

    if op == "log_list":
        items = pilot_log.list_entries(
            home,
            kind=str(req.get("kind") or ""),
            scope=str(req.get("scope") or ""),
            day=str(req.get("day") or ""),
            date_from=str(req.get("from") or ""),
            date_to=str(req.get("to") or ""),
            limit=int(req.get("limit") or 50),
        )
        return {"entries": [e.to_dict() for e in items]}

    if op == "log_search":
        items = pilot_log.search_entries(
            home,
            str(req.get("query") or ""),
            kind=str(req.get("kind") or ""),
            scope=str(req.get("scope") or ""),
            date_from=str(req.get("from") or ""),
            date_to=str(req.get("to") or ""),
            limit=int(req.get("limit") or 20),
        )
        return {"entries": [e.to_dict() for e in items]}

    if op == "log_append":
        ev_raw = req.get("event_id")
        ev_id = ev_raw if isinstance(ev_raw, int) and not isinstance(ev_raw, bool) else None
        entry = pilot_log.append_entry(
            home,
            kind=str(req.get("kind") or "note"),
            title=str(req.get("title") or ""),
            body=str(req.get("body") or ""),
            scope=str(req.get("scope") or "personal"),
            tags=_str_list(req.get("tags")),
            by="pilot",
            event_id=ev_id,
            task_id=str(req.get("task_id") or ""),
            scrubber=scrubber,
        )
        return {"entry": entry.to_dict()}

    if op == "log_update":
        entry = pilot_log.update_entry(
            home,
            str(req.get("id") or ""),
            title=str(req["title"]) if "title" in req else None,
            body=str(req["body"]) if "body" in req else None,
            kind=str(req["kind"]) if "kind" in req else None,
            scope=str(req["scope"]) if "scope" in req else None,
            tags=_str_list(req["tags"]) if "tags" in req else None,
            task_id=str(req["task_id"]) if "task_id" in req else None,
            scrubber=scrubber,
        )
        return {"entry": entry.to_dict()}

    if op == "log_delete":
        deleted = pilot_log.delete_entry(home, str(req.get("id") or ""))
        return {"deleted": deleted}

    if op == "repos_list":
        return {"repos": [r.to_dict() for r in workspace_tasks.list_repos(home)]}

    if op == "repo_connect":
        raw_path = str(req.get("repo_path") or "").strip()
        if not raw_path:
            raise ValueError("repo_path is required")
        path = Path(raw_path)
        repo_id = str(req.get("repo_id") or "").strip() or workspace_tasks.repo_id_for_path(path)
        link = workspace_tasks.connect_repo(
            home,
            repo_id,
            path,
            branch=str(req.get("branch") or workspace_tasks.DEFAULT_SYNC_BRANCH),
            remote=str(req.get("remote") or "origin"),
        )
        return {"repo": link.to_dict()}

    if op == "tasks_list":
        tasks = workspace_tasks.list_tasks(
            home,
            space=str(req.get("space") or ""),
            status=str(req.get("status") or ""),
            owner=str(req.get("owner") or ""),
            include_closed=bool(req.get("include_closed", False)),
            viewer_actor=str(req.get("actor") or ""),
        )
        return {"tasks": [t.to_dict() for t in tasks], "repos": [r.to_dict() for r in workspace_tasks.list_repos(home)]}

    if op == "tasks_get":
        task = workspace_tasks.get_task(home, str(req.get("id") or ""), viewer_actor=str(req.get("actor") or ""))
        return {"task": task.to_dict()}

    if op == "tasks_create":
        raw_sub = req.get("subtasks")
        subtasks: list[tuple[str, str]] = []
        if isinstance(raw_sub, list):
            for item in raw_sub:
                if isinstance(item, dict):
                    subtasks.append((str(item.get("title") or ""), str(item.get("owner") or "")))
                elif isinstance(item, str):
                    subtasks.append((item, ""))
        task = workspace_tasks.create_task(
            home,
            title=str(req.get("title") or ""),
            description=str(req.get("description") or ""),
            space=str(req.get("space") or "solo"),
            priority=str(req.get("priority") or "P2"),
            status=str(req.get("status") or "todo"),
            due=str(req.get("due") or ""),
            tags=_str_list(req.get("tags")),
            subtasks=subtasks,
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "tasks_status":
        task = workspace_tasks.set_task_status(
            home,
            str(req.get("id") or ""),
            str(req.get("status") or ""),
            reason=str(req.get("reason") or ""),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "subtask_add":
        task, sid = workspace_tasks.add_subtask(
            home,
            str(req.get("id") or ""),
            title=str(req.get("title") or ""),
            owner=str(req.get("owner") or ""),
            blocked_by=_str_list(req.get("blocked_by")),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict(), "subtask_id": sid}

    if op == "subtask_claim":
        owner_val = str(req["owner"]) if "owner" in req and req["owner"] is not None else None
        task = workspace_tasks.claim_subtask(
            home,
            str(req.get("id") or ""),
            str(req.get("subtask_id") or ""),
            owner=owner_val,
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "subtask_status":
        task = workspace_tasks.set_subtask_status(
            home,
            str(req.get("id") or ""),
            str(req.get("subtask_id") or ""),
            str(req.get("status") or ""),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "subtask_deps":
        task = workspace_tasks.set_subtask_dependencies(
            home,
            str(req.get("id") or ""),
            str(req.get("subtask_id") or ""),
            _str_list(req.get("blocked_by")),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "decision_add":
        task = workspace_tasks.add_decision(
            home,
            str(req.get("id") or ""),
            str(req.get("text") or ""),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "ref_attach":
        task = workspace_tasks.attach_ref(
            home,
            str(req.get("id") or ""),
            branch=str(req.get("branch") or ""),
            commit=str(req.get("commit") or ""),
            path=str(req.get("path") or ""),
            lines=str(req.get("lines") or ""),
            note=str(req.get("note") or ""),
            subtask_id=str(req.get("subtask_id") or ""),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "handoff_draft":
        draft = workspace_tasks.draft_handoff_context(
            home, str(req.get("id") or ""), actor=str(req.get("actor") or "") or None
        )
        return {"draft": draft}

    if op == "handoff_post":
        task = workspace_tasks.post_handoff(
            home,
            str(req.get("id") or ""),
            summary=str(req.get("summary") or ""),
            changed=str(req.get("changed") or ""),
            unblocked=str(req.get("unblocked") or ""),
            question=str(req.get("question") or ""),
            refs=_str_list(req.get("refs")),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "comment_add":
        task = workspace_tasks.add_comment(
            home,
            str(req.get("id") or ""),
            str(req.get("body") or ""),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "task_seen":
        task = workspace_tasks.mark_task_seen(home, str(req.get("id") or ""))
        return {"task": task.to_dict()}

    if op == "task_share":
        task = workspace_tasks.share_task_to_repo(
            home, str(req.get("id") or ""), str(req.get("repo_id") or ""), scrubber=scrubber
        )
        return {"task": task.to_dict()}

    if op == "task_from_log":
        task = workspace_tasks.create_task_from_log(
            home,
            str(req.get("entry_id") or ""),
            space=str(req.get("space") or "solo"),
            priority=str(req.get("priority") or "P2"),
            actor=str(req.get("actor") or "") or None,
            scrubber=scrubber,
        )
        return {"task": task.to_dict()}

    if op == "tasks_sync":
        report = workspace_tasks.sync_repo(
            home,
            str(req.get("repo_id") or ""),
            push=bool(req.get("push", True)),
            actor=str(req.get("actor") or "") or None,
        )
        return {"report": report.to_dict()}

    raise ValueError(f"Unknown workspace op: {op!r}")


def serve(home: Path, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("Expected JSON object")
            resp: dict[str, Any] = dispatch(home, req)
        except (ValueError, RuntimeError, OSError) as exc:
            resp = {"error": str(exc)}
        stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        stdout.flush()
    return 0


def main() -> int:
    return serve(resolve_agentos_home(None))


if __name__ == "__main__":
    raise SystemExit(main())
