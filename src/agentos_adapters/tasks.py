"""Operator-only task cards. Never injected into a model or interpreted as grants."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

from agentos import artifacts
from agentos.config import KernelConfig, WorkbenchManifest
from agentos.db import KernelDB, utc_now_iso
from agentos.sandbox import safe_read_file
from agentos_adapters.operator import node_scrubber

Row = dict[str, Any]


def record(db: KernelDB, cfg: KernelConfig, task: str, data: Row) -> None:
    """Bind a local observation to a real run. External claims cannot amend the card or a decision."""
    attempt = db.conn.execute("SELECT id FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (task,)).fetchone()
    if not attempt or not isinstance(data, dict):
        raise ValueError("Expected an existing task and a record")
    scrub = node_scrubber(cfg)
    for value in data.values():
        if isinstance(value, str) and (len(value) > 1024 or scrub.scrub(value) != value or str(cfg.home) in value):
            raise ValueError("Remove private data or shorten the record")
        if type(value) not in (int, str, type(None)):
            raise ValueError("Expected plain fields")
    current = db.conn.execute("SELECT * FROM task_cards WHERE task=?", (task,)).fetchone()
    kind = data.get("kind")
    if kind == "card":
        keys = ("scope", "goal", "criterion", "status", "question", "blocker", "next_step", "resume_when", "due")
        if set(data) - {"kind", *keys} or not all(isinstance(data.get(k, ""), str) for k in keys):
            raise ValueError("Unexpected card fields")
        row = dict(current) if current else {}
        row.update(data)
        if not all(row.get(k, "").strip() for k in ("scope", "goal", "criterion", "next_step")):
            raise ValueError("Missing assignment or allowed next step")
        if current and current["accepted_hash"]:
            raise ValueError("An accepted result cannot be amended")
        if current and any(current[k] != row[k] for k in keys[:3]):
            raise ValueError("New assignment needs a new input")
        if row.get("status") not in ("open", "blocked", "review", "cancelled"):
            raise ValueError("Unknown task status")
        if row["status"] == "blocked" and not (row.get("blocker") and row.get("resume_when")):
            raise ValueError("Identify blocker and condition for resuming")
        if row.get("due"):
            date.fromisoformat(row["due"])
        with db.conn:
            db.conn.execute(
                "INSERT INTO task_cards VALUES(?,'pilot',?,?,?,?,?,?,?,?,?,NULL) ON CONFLICT(task) DO UPDATE SET "
                "status=excluded.status, question=excluded.question,blocker=excluded.blocker,"
                "next_step=excluded.next_step,resume_when=excluded.resume_when,due=excluded.due",
                (task, *(row.get(k) for k in keys)))
        return
    if not current:
        raise ValueError("Record the assignment first")
    if kind == "accept":
        report = db.conn.execute(
            "SELECT result_hash FROM runs WHERE task_id=? AND status IN ('verified','reported','completed') "
            "ORDER BY id DESC LIMIT 1", (task,)).fetchone()
        if not report or not report[0] or data.get("hash") != report[0] or current["status"] != "review":
            raise ValueError("Review the current result first")
        artifacts.inventory(db.conn, cfg.home)
        with db.conn:
            db.conn.execute("UPDATE task_cards SET accepted_hash=?,status='accepted' WHERE task=?", (report[0], task))
        return
    first = last = None
    source = data.get("source", "")
    if not isinstance(source, str) or not source or Path(source).is_absolute() or ".." in Path(source).parts:
        raise ValueError("Use a relative source")
    if kind == "observation":
        root = cfg.mounts[current["scope"]]
        wb = WorkbenchManifest.load(root)
        text = safe_read_file(root, source, excluded_dirs=[root / wb.secrets_dir], scrubber=scrub, whole=True)
        first, last = data.get("first"), data.get("last")
        lines = text.splitlines()
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= len(lines):
            raise ValueError("Invalid line range")
        body = "\n".join(lines[first - 1:last])
        version = hashlib.sha256(text.encode()).hexdigest()
        author = "tool"
    elif kind in ("decision", "hypothesis", "external", "promise", "proposal", "withdrawn"):
        body, version = data.get("body", ""), data.get("version", "")
        author = "external" if kind == "external" else "pilot"
    else:
        raise ValueError("Unknown evidence type")
    if not isinstance(body, str) or not body or len(body) > 1024 or not isinstance(version, str) or not version:
        raise ValueError("Supply concise evidence and a source version")
    prior = data.get("replaces")
    with db.conn:
        db.conn.execute("BEGIN IMMEDIATE")
        if prior is not None:
            old = db.conn.execute("SELECT * FROM grounds WHERE task=? AND id=?", (task, prior)).fetchone()
            if not old or author == "external" or (kind != "withdrawn" and
                    (old["kind"] != kind or source != old["source"])):
                raise ValueError("Not authorized to replace evidence")
        db.conn.execute(
            "INSERT INTO grounds VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)",
            (task, attempt[0], kind, author, body, source, version, first, last, prior, utc_now_iso()))


def view(db: KernelDB, cfg: KernelConfig, task: str | None) -> Row:
    if not task:
        return {"open": [dict(row) for row in db.conn.execute(
            "SELECT * FROM task_cards WHERE owner='pilot' AND status IN ('open','review','blocked') "
            "ORDER BY due IS NULL,due,task")]}
    card = db.conn.execute("SELECT * FROM task_cards WHERE task=?", (task,)).fetchone()
    children = [r[0] for r in db.conn.execute(
        "SELECT pid FROM spawned JOIN runs ON parent_run=runs.id WHERE task_id=?", (task,))]
    ids = json.dumps([task, *children])

    def rows(sql: str, value: str = ids) -> list[Row]:
        return [dict(row) for row in db.conn.execute(sql, (value,))]

    runs = rows("SELECT * FROM runs WHERE task_id IN (SELECT value FROM json_each(?)) ORDER BY id")
    if not runs:
        raise ValueError("Task not found")
    ops = rows("SELECT o.*,c.price,c.actual,c.held,c.state,c.units,c.unit,c.receipt FROM operations o "
               "JOIN runs r ON r.id=o.run_id LEFT JOIN charges c ON c.op=o.id "
               "WHERE r.task_id IN (SELECT value FROM json_each(?)) ORDER BY o.id")
    files = rows("SELECT a.*,r.task_id,r.status AS verification,r.result_hash FROM artifacts a "
                 "JOIN runs r ON r.id=a.run_id WHERE r.task_id IN (SELECT value FROM json_each(?)) "
                 "ORDER BY a.run_id,a.name")
    if files:
        artifacts.inventory(db.conn, cfg.home)
    for entry in files:
        path = Path("runtime/tasks") / entry["task_id"] / "artifacts" / str(entry["run_id"]) / entry["name"]
        entry.update(path=str(path) if (cfg.home / path).exists() else None, retention="until task removal")
        if not entry["path"]:
            entry["restore"] = "Source only: request an authorized copy and compare SHA-256 before use"
    return {"card": dict(card) if card else None, "effect": "local review only", "acceptor": "pilot",
            "runs": runs, "operations": ops, "artifacts": files,
            "confirmed_micros": sum(o["actual"] or 0 for o in ops),
            "unknown": sum(o["state"] not in (None, "settled", "cancelled") for o in ops),
            "current": rows("SELECT * FROM grounds g WHERE g.task=? AND g.kind!='withdrawn' AND NOT EXISTS "
                            "(SELECT 1 FROM grounds n WHERE n.replaces=g.id) ORDER BY g.id", task),
            "delivery": rows("SELECT DISTINCT d.event_id,d.target,d.sent_chunks,d.delivered_at FROM deliveries d "
                             "JOIN runs r ON r.event_id=d.event_id "
                             "WHERE r.task_id IN (SELECT value FROM json_each(?))")}
