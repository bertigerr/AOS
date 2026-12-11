"""SQLite WAL + FTS5 persistence layer for AgentOS kernel state (ARCHITECTURE.md Section 3)."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ui_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    sender      TEXT NOT NULL,
    channel     TEXT NOT NULL,
    epoch_id    INTEGER NOT NULL,
    content     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    priority    INTEGER NOT NULL,
    source      TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    payload     TEXT NOT NULL,
    status      TEXT DEFAULT 'PENDING',
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inbox_status_prio
    ON inbox_queue(status, priority, id);

CREATE TABLE IF NOT EXISTS proc_table (
    pid             TEXT PRIMARY KEY,
    auth_token      TEXT NOT NULL,
    parent_epoch    INTEGER NOT NULL,
    workbench       TEXT NOT NULL,
    profile         TEXT NOT NULL,
    harness         TEXT NOT NULL,
    harness_sid     TEXT,
    state           TEXT NOT NULL,
    sandbox_path    TEXT NOT NULL,
    brief_path      TEXT NOT NULL,
    result_path     TEXT,
    verifier_cmd    TEXT,
    depth           INTEGER DEFAULT 1,
    tokens_used     INTEGER DEFAULT 0,
    max_tokens      INTEGER NOT NULL,
    cost_usd        REAL DEFAULT 0.0,
    max_cost_usd    REAL NOT NULL,
    started_at      TEXT,
    deadline_at     TEXT NOT NULL,
    heartbeat_at    TEXT,
    blocked_reason  TEXT
);

CREATE TABLE IF NOT EXISTS memory_chunks (
    chunk_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    workbench   TEXT NOT NULL,
    source_path TEXT NOT NULL,
    line_start  INTEGER NOT NULL,
    line_end    INTEGER NOT NULL,
    content     TEXT NOT NULL,
    embedding   BLOB,
    valid_from  TEXT NOT NULL,
    valid_until TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    content, workbench UNINDEXED, content='memory_chunks', content_rowid='chunk_id'
);

CREATE TRIGGER IF NOT EXISTS memory_chunks_ai AFTER INSERT ON memory_chunks BEGIN
    INSERT INTO memory_fts(rowid, content, workbench)
    VALUES (new.chunk_id, new.content, new.workbench);
END;

CREATE TRIGGER IF NOT EXISTS memory_chunks_ad AFTER DELETE ON memory_chunks BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, workbench)
    VALUES ('delete', old.chunk_id, old.content, old.workbench);
END;

CREATE TRIGGER IF NOT EXISTS memory_chunks_au AFTER UPDATE ON memory_chunks BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, workbench)
    VALUES ('delete', old.chunk_id, old.content, old.workbench);
    INSERT INTO memory_fts(rowid, content, workbench)
    VALUES (new.chunk_id, new.content, new.workbench);
END;

CREATE TABLE IF NOT EXISTS kernel_meta (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);
"""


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

    def __init__(self, db_path: Path, ui_log_jsonl_path: Path | None = None) -> None:
        self.db_path = db_path
        self.ui_log_jsonl_path = ui_log_jsonl_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)
        self._configure_and_migrate()

    def _configure_and_migrate(self) -> None:
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute(
            "INSERT OR IGNORE INTO kernel_meta(key, value) VALUES (?, ?)",
            ("current_epoch_id", "1"),
        )
        self.conn.commit()

    def __enter__(self) -> KernelDB:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    def journal_mode(self) -> str:
        row = self.conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row is not None else ""

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kernel_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kernel_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def current_epoch_id(self) -> int:
        raw = self.get_meta("current_epoch_id", "1")
        return int(raw) if raw is not None else 1

    def set_current_epoch_id(self, epoch_id: int) -> None:
        if epoch_id < 1:
            raise ValueError(f"epoch_id must be >= 1, got {epoch_id}")
        self.set_meta("current_epoch_id", str(epoch_id))

    def append_ui_log(
        self,
        *,
        sender: str,
        channel: str,
        epoch_id: int,
        content: str,
        ts: str | None = None,
    ) -> UILogEntry:
        stamp = ts or utc_now_iso()
        cur = self.conn.execute(
            "INSERT INTO ui_log(ts, sender, channel, epoch_id, content) VALUES (?, ?, ?, ?, ?)",
            (stamp, sender, channel, epoch_id, content),
        )
        row_id = int(cur.lastrowid or 0)
        self.conn.commit()
        entry = UILogEntry(
            id=row_id,
            ts=stamp,
            sender=sender,
            channel=channel,
            epoch_id=epoch_id,
            content=content,
        )
        if self.ui_log_jsonl_path is not None:
            self.ui_log_jsonl_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            record = {
                "id": entry.id,
                "ts": entry.ts,
                "sender": entry.sender,
                "channel": entry.channel,
                "epoch_id": entry.epoch_id,
                "content": entry.content,
            }
            with self.ui_log_jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
            os.chmod(self.ui_log_jsonl_path, 0o600)
        return entry

    def recent_ui_log(self, limit: int = 8) -> list[UILogEntry]:
        if limit <= 0:
            return []
        rows = self.conn.execute(
            "SELECT id, ts, sender, channel, epoch_id, content FROM ("
            "  SELECT id, ts, sender, channel, epoch_id, content "
            "  FROM ui_log ORDER BY id DESC LIMIT ?"
            ") ORDER BY id ASC",
            (limit,),
        ).fetchall()
        return [
            UILogEntry(
                id=int(r["id"]),
                ts=str(r["ts"]),
                sender=str(r["sender"]),
                channel=str(r["channel"]),
                epoch_id=int(r["epoch_id"]),
                content=str(r["content"]),
            )
            for r in rows
        ]

    def enqueue_inbox(
        self,
        *,
        priority: int,
        source: str,
        event_type: str,
        payload: str,
        created_at: str | None = None,
    ) -> int:
        if not 0 <= priority <= 3:
            raise ValueError(f"Inbox priority must be in 0..3, got {priority}")
        stamp = created_at or utc_now_iso()
        cur = self.conn.execute(
            "INSERT INTO inbox_queue(priority, source, event_type, payload, status, created_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', ?)",
            (priority, source, event_type, payload, stamp),
        )
        row_id = int(cur.lastrowid or 0)
        self.conn.commit()
        return row_id

    def claim_pending_inbox(
        self,
        *,
        min_priority: int = 0,
        max_priority: int = 3,
        limit: int = 32,
    ) -> list[InboxEvent]:
        rows = self.conn.execute(
            "SELECT id, priority, source, event_type, payload, status, created_at "
            "FROM inbox_queue "
            "WHERE status = 'PENDING' AND priority >= ? AND priority <= ? "
            "ORDER BY priority ASC, id ASC LIMIT ?",
            (min_priority, max_priority, limit),
        ).fetchall()
        if not rows:
            return []
        events: list[InboxEvent] = []
        for r in rows:
            event_id = int(r["id"])
            self.conn.execute(
                "UPDATE inbox_queue SET status = 'PROCESSING' WHERE id = ?",
                (event_id,),
            )
            events.append(
                InboxEvent(
                    id=event_id,
                    priority=int(r["priority"]),
                    source=str(r["source"]),
                    event_type=str(r["event_type"]),
                    payload=str(r["payload"]),
                    status="PROCESSING",
                    created_at=str(r["created_at"]),
                )
            )
        self.conn.commit()
        return events

    def complete_inbox(self, event_ids: Sequence[int]) -> None:
        if not event_ids:
            return
        for event_id in event_ids:
            self.conn.execute(
                "UPDATE inbox_queue SET status = 'DONE' WHERE id = ?",
                (event_id,),
            )
        self.conn.commit()

    def running_process_summaries(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT pid, harness FROM proc_table WHERE state = 'RUNNING' ORDER BY pid ASC"
        ).fetchall()
        return [f"{r['pid']}({r['harness']})" for r in rows]
