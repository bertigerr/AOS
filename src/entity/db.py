"""SQLite WAL + FTS5 persistence layer for AgentOS kernel state (ARCHITECTURE.md Section 3)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ui_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, sender TEXT NOT NULL,
    channel TEXT NOT NULL, epoch_id INTEGER NOT NULL, content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT, priority INTEGER NOT NULL, source TEXT NOT NULL,
    event_type TEXT NOT NULL, payload TEXT NOT NULL, status TEXT DEFAULT 'PENDING', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inbox_status_prio ON inbox_queue(status, priority, id);
CREATE TABLE IF NOT EXISTS event_log (
    event_id INTEGER REFERENCES inbox_queue(id), role TEXT NOT NULL, ui_id INTEGER UNIQUE REFERENCES ui_log(id),
    PRIMARY KEY(event_id,role)
);
CREATE TABLE IF NOT EXISTS telegram_decisions (
    proof TEXT PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES inbox_queue(id), owner INTEGER NOT NULL,
    decision TEXT NOT NULL, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, event_id INTEGER REFERENCES inbox_queue(id),
    started TEXT NOT NULL, status TEXT NOT NULL, result_hash TEXT
);
CREATE INDEX IF NOT EXISTS runs_task ON runs(task_id,id);
CREATE TABLE IF NOT EXISTS artifacts (
    run_id INTEGER REFERENCES runs(id), name TEXT NOT NULL, size INTEGER NOT NULL, sha TEXT NOT NULL,
    portable INTEGER NOT NULL, PRIMARY KEY(run_id,name)
);
CREATE TABLE IF NOT EXISTS spawned (
    pid TEXT PRIMARY KEY REFERENCES proc_table(pid), parent_run INTEGER NOT NULL REFERENCES runs(id)
);
CREATE TABLE IF NOT EXISTS task_cards (
    task TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL, goal TEXT NOT NULL, criterion TEXT NOT NULL,
    status TEXT NOT NULL, question TEXT, blocker TEXT, next_step TEXT NOT NULL, resume_when TEXT, due TEXT,
    accepted_hash TEXT
);
CREATE INDEX IF NOT EXISTS due_tasks ON task_cards(owner,status,due);
CREATE TABLE IF NOT EXISTS grounds (
    id INTEGER PRIMARY KEY, task TEXT REFERENCES task_cards(task), run_id INTEGER REFERENCES runs(id),
    kind TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL, version TEXT NOT NULL,
    first_line INTEGER, last_line INTEGER, replaces INTEGER UNIQUE REFERENCES grounds(id), at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES runs(id), kind TEXT NOT NULL,
    source_hash TEXT NOT NULL, recipient TEXT NOT NULL, permission TEXT NOT NULL, status TEXT NOT NULL,
    result_hash TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS charges (
    op INTEGER PRIMARY KEY REFERENCES operations(id), window TEXT NOT NULL, task TEXT NOT NULL, executor TEXT NOT NULL,
    price TEXT NOT NULL, held INTEGER NOT NULL, actual INTEGER, state TEXT NOT NULL, receipt TEXT UNIQUE,
    units INTEGER, cached INTEGER, reasoning INTEGER, unit TEXT
);
CREATE INDEX IF NOT EXISTS charges_day ON charges(window);
CREATE INDEX IF NOT EXISTS charges_task ON charges(task);
CREATE TABLE IF NOT EXISTS budget_alerts(window TEXT, level INTEGER, PRIMARY KEY(window,level));
CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY, workbench TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL,
    context TEXT NOT NULL, baseline TEXT NOT NULL, interval INTEGER NOT NULL, next_check REAL NOT NULL,
    target TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'WAITING'
);
CREATE INDEX IF NOT EXISTS idx_watch_due ON watches(state,next_check);
CREATE TABLE IF NOT EXISTS deliveries (
    event_id INTEGER PRIMARY KEY REFERENCES inbox_queue(id), target TEXT NOT NULL, body TEXT NOT NULL,
    sent_chunks INTEGER NOT NULL DEFAULT 0, delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS proc_table (
    pid TEXT PRIMARY KEY, auth_token TEXT NOT NULL, parent_epoch INTEGER NOT NULL,
    workbench TEXT NOT NULL, profile TEXT NOT NULL, harness TEXT NOT NULL, harness_sid TEXT,
    state TEXT NOT NULL, sandbox_path TEXT NOT NULL, brief_path TEXT NOT NULL, result_path TEXT,
    verifier_cmd TEXT, depth INTEGER DEFAULT 1, tokens_used INTEGER DEFAULT 0, max_tokens INTEGER NOT NULL,
    cost_usd REAL, max_cost_usd REAL NOT NULL, started_at TEXT, deadline_at TEXT NOT NULL,
    heartbeat_at TEXT, blocked_reason TEXT
);
CREATE TABLE IF NOT EXISTS memory_chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT, workbench TEXT NOT NULL, source_path TEXT NOT NULL,
    line_start INTEGER NOT NULL, line_end INTEGER NOT NULL, content TEXT NOT NULL,
    embedding BLOB, valid_from TEXT NOT NULL, valid_until TEXT
);
CREATE INDEX IF NOT EXISTS recent_chunks ON memory_chunks(workbench,valid_from,chunk_id);
CREATE TABLE IF NOT EXISTS memory_grams (
    scope TEXT NOT NULL, gram TEXT NOT NULL, private INTEGER NOT NULL, chunk INTEGER NOT NULL,
    PRIMARY KEY(scope,gram,private,chunk)
) WITHOUT ROWID;
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    content, workbench UNINDEXED, content='memory_chunks', content_rowid='chunk_id'
);
CREATE TRIGGER IF NOT EXISTS memory_chunks_ai AFTER INSERT ON memory_chunks BEGIN
    INSERT INTO memory_fts(rowid, content, workbench) VALUES (new.chunk_id, new.content, new.workbench);
END;
CREATE TRIGGER IF NOT EXISTS memory_chunks_ad AFTER DELETE ON memory_chunks BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, workbench)
    VALUES ('delete', old.chunk_id, old.content, old.workbench);
END;
CREATE TRIGGER IF NOT EXISTS memory_chunks_au AFTER UPDATE ON memory_chunks BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, workbench)
    VALUES ('delete', old.chunk_id, old.content, old.workbench);
    INSERT INTO memory_fts(rowid, content, workbench) VALUES (new.chunk_id, new.content, new.workbench);
END;
CREATE TABLE IF NOT EXISTS kernel_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")

@dataclass(frozen=True, slots=True)
class UILogEntry:
    id: int
    ts: str
    sender: str
    channel: str
    epoch_id: int
    content: str

@dataclass(frozen=True, slots=True)
class InboxEvent:
    id: int
    priority: int
    source: str
    event_type: str
    payload: str
    status: str
    created_at: str

class KernelDB:
    """Deterministic SQLite WAL store. Commits every write transaction immediately before I/O."""

    def __init__(
        self, db_path: Path, ui_log_jsonl_path: Path | None = None, *,
        scrub_fn: Callable[[str], str] | None = None, initialize: bool = True
    ) -> None:
        self.db_path, self.ui_log_jsonl_path = db_path, ui_log_jsonl_path
        self.scrub_fn = scrub_fn
        self.model = ""
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        os.chmod(self.db_path, 0o600)
        for pragma in (
            "journal_mode=WAL", "synchronous=FULL", "foreign_keys=ON", "busy_timeout=5000", "secure_delete=ON"
        ):
            self.conn.execute(f"PRAGMA {pragma};")
        self.initialize = initialize
        if not initialize:
            return
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > 2:
            raise ValueError("Newer schema: use the matching engine")
        self.conn.executescript(SCHEMA_SQL)
        if not version:
            # No event links in legacy versions. Text equality cannot establish identity.
            self.conn.execute("UPDATE inbox_queue SET status='HELD:PROCESSING' WHERE status='PROCESSING'")
        if version < 2:
            self.conn.execute("UPDATE proc_table SET cost_usd=NULL WHERE cost_usd=0")
            self.conn.execute("PRAGMA user_version=2")
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(proc_table)")}
        if "target" not in columns:
            self.conn.execute("ALTER TABLE proc_table ADD COLUMN target TEXT NOT NULL DEFAULT 'cli'")
        if "result_body" not in columns:
            self.conn.execute("ALTER TABLE proc_table ADD COLUMN result_body TEXT")
        charge_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(charges)")}
        if "reasoning" not in charge_cols:
            self.conn.execute("ALTER TABLE charges ADD COLUMN reasoning INTEGER")
        self.conn.execute("INSERT OR IGNORE INTO kernel_meta(key, value) VALUES (?, ?)", ("current_epoch_id", "1"))
        self.conn.execute("INSERT OR IGNORE INTO kernel_meta VALUES('node_nonce',?)", (os.urandom(24).hex(),))
        self.conn.commit()

    def __enter__(self) -> KernelDB:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.conn.rollback()
            if self.initialize:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            self.conn.close()

    def queue_delivery(self, event_id: int, target: str, body: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO deliveries(event_id,target,body) VALUES(?,?,?)",
                (event_id, target, self.scrub_fn(body) if self.scrub_fn else body),
            )
            self.conn.execute("UPDATE inbox_queue SET status='DONE',payload='' WHERE id=?", (event_id,))

    def recover(self) -> None:
        # Only the flock owner may reclaim events. Never replay a possible side effect.
        with self.conn:
            self.conn.execute(
                "UPDATE inbox_queue SET status='DISPATCHING' WHERE status='PROCESSING' AND id IN ("
                "SELECT r.event_id FROM runs r JOIN operations o ON o.run_id=r.id "
                "JOIN charges c ON c.op=o.id WHERE r.status='running' AND c.state NOT IN ('cancelled','reserved'))")
            self.conn.execute("UPDATE charges SET state='held' WHERE state IN ('reserved','sent')")
            self.conn.execute("UPDATE operations SET status='unknown' WHERE status='intent'")
            self.conn.execute("UPDATE runs SET status='interrupted' WHERE status='running'")
            self.conn.execute("UPDATE inbox_queue SET status='PENDING' WHERE status='PROCESSING'")
        for done in self.conn.execute(
            "SELECT q.id,u.channel,u.content FROM inbox_queue q JOIN event_log e ON e.event_id=q.id "
            "JOIN ui_log u ON u.id=e.ui_id WHERE e.role='assistant' AND q.status IN ('PENDING','DISPATCHING')"
        ).fetchall():
            self.queue_delivery(done["id"], done["channel"], done["content"])
        for row in self.conn.execute("SELECT id,payload FROM inbox_queue WHERE status='DISPATCHING'").fetchall():
            target = json.loads(row["payload"]).get("channel", "cli")
            self.queue_delivery(row["id"], target, "Turn interrupted. Check task status before retrying. No replay.")
        for row in self.conn.execute(
            "SELECT pid FROM proc_table WHERE state IN ('QUEUED','RUNNING','VERIFYING')"
        ).fetchall():
            self.transition(row["pid"], "INTERRUPTED", "Supervisor stopped. Check artifacts before retrying.")

    def transition(self, pid: str, state: str, detail: str) -> bool:
        # Status and notification must commit together, even across SIGKILL.
        clean = self.scrub_fn(detail) if self.scrub_fn else detail
        terminal = state in {"DONE", "FAILED"}
        with self.conn:
            row = self.conn.execute(
                "UPDATE proc_table SET state=?, heartbeat_at=?,blocked_reason=?,result_body=? "
                "WHERE pid=? AND (state IN ('RUNNING','QUEUED','VERIFYING') OR "
                "(?='KILLED' AND state IN ('BLOCKED_APPROVAL','BLOCKED_QUESTION'))) "
                "RETURNING result_path,verifier_cmd,target",
                (state, utc_now_iso(), None if terminal else clean, clean if terminal else None, pid, state),
            ).fetchone()
            if row is None:
                return False
            data = {"pid": pid, "state": state, "summary": clean[:400], "truncated": len(clean) > 400,
                    "target": row["target"], "verified": state == "DONE" and bool(row["verifier_cmd"]),
                    "result_path": row["result_path"] if terminal else None}
            kind = "task_blocked" if state.startswith("BLOCKED") else "task_done"
            self.conn.execute(
                "INSERT INTO inbox_queue(priority,source,event_type,payload,created_at) VALUES(2,?,?,?,?)",
                (pid, kind, json.dumps(data, ensure_ascii=False), utc_now_iso()),
            )
        return True

    def journal_mode(self) -> str:
        return str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kernel_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        clean_val = self.scrub_fn(value) if self.scrub_fn is not None else value
        self.conn.execute(
            "INSERT INTO kernel_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, clean_val))
        self.conn.commit()

    def current_epoch_id(self) -> int:
        return int(self.get_meta("current_epoch_id") or 1)

    def set_current_epoch_id(self, epoch_id: int) -> None:
        if epoch_id < 1:
            raise ValueError(f"epoch_id must be >= 1, got {epoch_id}")
        self.set_meta("current_epoch_id", str(epoch_id))

    def repair_mirror(self) -> None:
        """Owner lock required. Accept only an exact prefix, never repair interior damage."""
        path = self.ui_log_jsonl_path
        if not path:
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.resolve() != path or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError("Unsafe UI mirror")
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            fixed = Path(tmp) / "mirror"
            dirty, last = False, 0
            with (path if path.exists() else Path(os.devnull)).open("rb") as old, fixed.open("xb") as out:
                for row in self.conn.execute("SELECT * FROM ui_log ORDER BY id"):
                    last += 1
                    expected = (json.dumps(dict(row), ensure_ascii=False) + "\n").encode()
                    actual = old.readline(len(expected) + 1)
                    if row["id"] != last or not expected.startswith(actual):
                        raise ValueError(f"History conflict at position {last}")
                    if not dirty and actual != expected:
                        offset = old.tell() - len(actual)
                        old.seek(0)
                        while offset:
                            part = old.read(min(65536, offset))
                            if not part:
                                raise ValueError("UI mirror changed during repair")
                            out.write(part)
                            offset -= len(part)
                        old.seek(0, os.SEEK_END)
                        dirty = True
                    if dirty:
                        out.write(expected)
                seq = self.conn.execute("SELECT seq FROM sqlite_sequence WHERE name='ui_log'").fetchone()
                if old.read(1) or last != (seq[0] if seq else 0):
                    raise ValueError(f"History length conflict after position {last}")
                if not dirty:
                    return
                out.flush()
                os.fsync(out.fileno())
            if path.exists():
                backup = path.with_suffix(f".original-{os.urandom(8).hex()}")
                with path.open("rb") as src, backup.open("xb") as dest:
                    os.fchmod(dest.fileno(), 0o600)
                    shutil.copyfileobj(src, dest)
                    dest.flush()
                    os.fsync(dest.fileno())
            fixed.chmod(0o600)
            os.replace(fixed, path)
            folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        self.repair_mirror()

    def start_run(self, task: str, event: int | None = None) -> int:
        with self.conn:
            row = self.conn.execute("INSERT INTO runs(task_id,event_id,started,status) VALUES(?,?,?,'running')",
                                    (task, event, utc_now_iso()))
            return int(row.lastrowid or 0)

    def finish_run(self, run: int, state: str, result: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE runs SET status=?,result_hash=? WHERE id=?", (state, digest(result), run))

    def intent(self, run: int, kind: str, source: str, recipient: str, permission: str) -> int:
        with self.conn:
            row = self.conn.execute(
                "INSERT INTO operations(run_id,kind,source_hash,recipient,permission,status,at) "
                "VALUES(?,?,?,?,?,'intent',?)", (run, kind, digest(source), recipient, permission, utc_now_iso()))
            return int(row.lastrowid or 0)

    def outcome(self, op: int, status: str, body: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE operations SET status=?,result_hash=? WHERE id=? AND status='intent'",
                              (status, digest(body), op))

    def event_entry(self, event: int, role: str) -> UILogEntry | None:
        row = self.conn.execute("SELECT u.* FROM ui_log u JOIN event_log e ON u.id=e.ui_id "
                                "WHERE e.event_id=? AND e.role=?", (event, role)).fetchone()
        return UILogEntry(*row) if row else None

    def append_ui_log(
        self, *, sender: str, channel: str, epoch_id: int, content: str, ts: str | None = None,
        event_id: int | None = None,
    ) -> UILogEntry:
        clean_content = self.scrub_fn(content) if self.scrub_fn is not None else content
        if event_id is not None and (prev := self.event_entry(event_id, sender)):
            if (channel, epoch_id, clean_content) != (prev.channel, prev.epoch_id, prev.content):
                raise ValueError(f"Inconsistent input for event {event_id}; reconciliation required")
            return prev
        stamp = ts or utc_now_iso()
        cur = self.conn.execute(
            "INSERT INTO ui_log(ts, sender, channel, epoch_id, content) VALUES (?, ?, ?, ?, ?)",
            (stamp, sender, channel, epoch_id, clean_content))
        if event_id is not None:
            self.conn.execute("INSERT INTO event_log VALUES(?,?,?)", (event_id, sender, cur.lastrowid))
        if self.model and sender == "assistant":
            self.set_meta(f"model:{cur.lastrowid}", self.model)
        self.conn.commit()
        entry = UILogEntry(int(cur.lastrowid or 0), stamp, sender, channel, epoch_id, clean_content)
        if self.ui_log_jsonl_path is not None:
            self.ui_log_jsonl_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self.ui_log_jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
            os.chmod(self.ui_log_jsonl_path, 0o600)
        return entry

    def recent_ui_log(self, limit: int = 8) -> list[UILogEntry]:
        if limit <= 0:
            return []
        rows = self.conn.execute(
            "SELECT id, ts, sender, channel, epoch_id, content FROM ("
            "SELECT id, ts, sender, channel, epoch_id, content FROM ui_log ORDER BY id DESC LIMIT ?"
            ") ORDER BY id ASC",
            (limit,),
        ).fetchall()
        return [UILogEntry(*r) for r in rows]

    def enqueue_inbox(
        self, *, priority: int, source: str, event_type: str, payload: str, created_at: str | None = None
    ) -> int:
        if not 0 <= priority <= 3:
            raise ValueError(f"Inbox priority must be in 0..3, got {priority}")
        clean_payload = self.scrub_fn(payload) if self.scrub_fn is not None else payload
        cur = self.conn.execute(
            "INSERT INTO inbox_queue(priority, source, event_type, payload, status, created_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', ?)",
            (priority, source, event_type, clean_payload, created_at or utc_now_iso()),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def claim_pending_inbox(
        self, *, min_priority: int = 0, max_priority: int = 3, limit: int = 32, event_id: int | None = None
    ) -> list[InboxEvent]:
        with self.conn:
            rows = self.conn.execute(
                "UPDATE inbox_queue SET status='PROCESSING' WHERE id IN (SELECT id FROM inbox_queue "
                "WHERE status='PENDING' AND priority BETWEEN ? AND ? AND (? IS NULL OR id=?) "
                "ORDER BY priority, id LIMIT ?) "
                "RETURNING id, priority, source, event_type, payload, status, created_at",
                (min_priority, max_priority, event_id, event_id, limit),
            ).fetchall()
        return sorted((InboxEvent(*r) for r in rows), key=lambda e: (e.priority, e.id))

    def complete_inbox(self, event_ids: Sequence[int]) -> None:
        if event_ids:
            self.conn.executemany(
                "UPDATE inbox_queue SET status = 'DONE', payload = '' WHERE id = ?", [(eid,) for eid in event_ids])
            self.conn.commit()

    def running_process_summaries(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT pid, harness FROM proc_table WHERE state = 'RUNNING' ORDER BY pid ASC").fetchall()
        return [f"{r['pid']}({r['harness']})" for r in rows]
