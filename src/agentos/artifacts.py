"""Owner-selected UTF-8 data, never executable attachments or an implicit workspace backup."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import tomllib
from pathlib import Path

from agentos.config import atomic_write_text
from agentos.db import KernelDB
from agentos.sandbox import SecretScrubber


def declarations(home: Path, bench: str) -> dict[str, bool]:
    table = tomllib.loads((home / "kernel.toml").read_text()).get("outputs", {}).get(bench, {})
    if not isinstance(table, dict) or set(table) - {"portable", "local"}:
        raise ValueError("Invalid output policy")
    result: dict[str, bool] = {}
    for key, names in table.items():
        if not isinstance(names, list):
            raise ValueError("Use an explicit output list")
        for name in names:
            if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,80}\.(md|txt|csv|json)", name):
                raise ValueError("Expected a text filename without directories")
            if name in result or len(result) >= 16:
                raise ValueError("Duplicate or too many outputs")
            result[name] = key == "portable"
    return result


def read(path: Path) -> bytes:
    if path.resolve() != path:
        raise ValueError("Unsafe output path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o111:
            raise ValueError("Expected a single, non-executable regular file")
        data = stream.read(1_048_577)
        if not data or len(data) > 1_048_576 or len(data) != info.st_size or b"\0" in data:
            raise ValueError("Empty, changed, binary or oversized output")
        data.decode("utf-8")
        return data


def register(db: KernelDB, task: Path, run: int, names: dict[str, bool], scrubber: SecretScrubber) -> None:
    attempt = db.conn.execute("SELECT status FROM runs WHERE id=? AND task_id=?", (run, task.name)).fetchone()
    if not attempt or attempt[0] not in ("verified", "reported"):
        raise ValueError("Missing worker result")
    rows = []
    for name, portable in names.items():
        data = read(task / "work" / name)
        text = data.decode()
        if scrubber.scrub(text) != text or str(task.parents[2]) in text:
            raise ValueError("Remove private paths and secrets from output")
        dest = task / "artifacts" / str(run) / name
        if dest.resolve() != dest or dest.exists():
            raise ValueError("Unsafe output destination")
        dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write_text(dest, text)
        if read(dest) != data:
            raise ValueError("Output did not round-trip")
        rows.append((run, name, len(data), hashlib.sha256(data).hexdigest(), portable))
    report = read(task / "result.md")
    with db.conn:
        db.conn.executemany("INSERT INTO artifacts VALUES(?,?,?,?,?)", rows)
        db.conn.execute("UPDATE runs SET result_hash=? WHERE id=?", (hashlib.sha256(report).hexdigest(), run))


def inventory(conn: sqlite3.Connection, home: Path) -> dict[Path, bool]:
    """Fail closed on changed reports/outputs, including on an independently restored copy."""
    files: dict[Path, bool] = {}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='artifacts'").fetchone():
        return files
    for pid, run, name, size, sha, portable, report in conn.execute(
        "SELECT r.task_id,a.run_id,a.name,a.size,a.sha,a.portable,r.result_hash FROM artifacts a "
        "JOIN runs r ON r.id=a.run_id"):
        if (not re.fullmatch(r"task_\d+", pid) or not isinstance(run, int) or portable not in (0, 1)
                or not re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,80}\.(md|txt|csv|json)", name)):
            raise ValueError("Unsafe artifact metadata")
        base = home / "runtime/tasks" / pid
        target = base / "artifacts" / str(run) / name
        if portable or target.exists():
            data = read(target)
            if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("Artifact digest mismatch")
        if hashlib.sha256(read(base / "result.md")).hexdigest() != report:
            raise ValueError("Report digest mismatch")
        files[target] = bool(portable)
    return files
