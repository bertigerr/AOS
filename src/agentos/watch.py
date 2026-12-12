"""Operator-owned one-shot file watches, independent of the model context."""
from __future__ import annotations

import difflib
import time
from pathlib import Path

from agentos.config import KernelConfig, WorkbenchManifest
from agentos.db import KernelDB, utc_now_iso
from agentos.sandbox import SecretScrubber, safe_read_file


def _snapshot(cfg: KernelConfig, scrubber: SecretScrubber, key: str, root: str, path: str) -> str:
    if key not in cfg.mounts or str(cfg.mounts[key].resolve()) != root or Path(path).is_absolute():
        raise ValueError("Invalid source or changed mount")
    wb = WorkbenchManifest.load_optional(key, cfg.mounts[key])
    if wb.id != key:
        raise ValueError("Workbench identity changed")
    return safe_read_file(wb.root, path, excluded_dirs=(cfg.home, wb.root / wb.secrets_dir),
                          scrubber=scrubber, whole=True)


def add_watch(
    db: KernelDB, cfg: KernelConfig, scrubber: SecretScrubber, key: str, path: str,
    reason: str, decision: str, next_step: str, interval: int, telegram: bool,
) -> int:
    if not 1 <= interval <= 86400 or key not in cfg.mounts:
        raise ValueError("Expected a mounted workbench and an interval of 1..86400 seconds")
    if telegram and (not cfg.telegram.enabled or cfg.telegram.allowed_user_id <= 0):
        raise ValueError("Configure Telegram first")
    root = str(cfg.mounts[key])
    snapshot = _snapshot(cfg, scrubber, key, root, path)
    context = scrubber.scrub(f"Waiting for {reason}\nDecision: {decision}\nNext: {next_step}")
    target = f"telegram:{cfg.telegram.allowed_user_id}" if telegram else "cli"
    with db.conn:
        row = db.conn.execute(
            "INSERT INTO watches(workbench,root,path,context,baseline,interval,next_check,target) "
            "VALUES(?,?,?,?,?,?,?,?) RETURNING id",
            (key, root, path, context, snapshot, interval, time.time()+interval, target),
        ).fetchone()
    return int(row[0])


def cancel_watch(db: KernelDB, watch_id: int) -> None:
    with db.conn:
        if not db.conn.execute(
            "UPDATE watches SET state='CANCELLED',baseline='' WHERE id=? AND state IN ('WAITING','UNAVAILABLE')",
            (watch_id,),
        ).rowcount:
            raise ValueError("No active watch with that id")


def check_watches(db: KernelDB, cfg: KernelConfig, scrubber: SecretScrubber) -> None:
    now = time.time()
    rows = db.conn.execute(
        "SELECT * FROM watches WHERE state IN ('WAITING','UNAVAILABLE') AND next_check<=? ORDER BY next_check LIMIT 16",
        (now,),
    ).fetchall()
    for row in rows:
        key, path, wid = row["workbench"], row["path"], row["id"]
        state, notice = "WAITING", ""
        try:
            current = _snapshot(cfg, scrubber, key, row["root"], path)
            if current != row["baseline"]:
                state = "CHANGED"
                lines = difflib.unified_diff(row["baseline"].splitlines(), current.splitlines(),
                                             fromfile="previous", tofile="current", n=1, lineterm="")
                notice = "\n".join(lines) or "Whitespace or newline changed."
                if len(notice) > 2500:
                    notice = notice[:2500] + "\n[diff truncated]"
        except (OSError, ValueError, RuntimeError):
            state = "UNAVAILABLE"
            if row["state"] != state:
                notice = f"Source unavailable. Retrying in {row['interval']} seconds."
        with db.conn:
            updated = db.conn.execute(
                "UPDATE watches SET state=?,next_check=?,baseline=CASE WHEN ?='CHANGED' THEN '' ELSE baseline END "
                "WHERE id=? AND state=? AND next_check=?",
                (state, now+row["interval"], state, wid, row["state"], row["next_check"]),
            )
            if updated.rowcount and notice:
                body = f"Watch {wid} {state} · {key}/{path}\n{row['context']}\n{notice}"
                event = db.conn.execute(
                    "INSERT INTO inbox_queue(priority,source,event_type,payload,status,created_at) "
                    "VALUES(3,?,'watch','','DONE',?)", (f"watch:{wid}", utc_now_iso()),
                )
                db.conn.execute(
                    "INSERT INTO deliveries(event_id,target,body) VALUES(?,?,?)",
                    (event.lastrowid, row["target"], scrubber.scrub(body)),
                )
