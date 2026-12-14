"""Scoped local retrieval. No LLM, implicit scope inference, or worker-selected authority."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from array import array
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentos.config import KernelConfig, WorkbenchManifest, atomic_write_text
from agentos.db import KernelDB
from agentos.sandbox import SecretScrubber, safe_read_file

type Row = dict[str, Any]
type Chunk = tuple[str, str, int, int, str, bytes, str]
PUBLIC = ("AGENTS.md", "state.md")


def recovered(home: Path) -> bool:
    try:
        journal = json.loads((home / "runtime/continuity.json").read_bytes())
        return (journal["node"] == (home / "runtime/continuity.id").read_text().strip()
                and any(r.get("restored") is True and r.get("integrity") is True and not r.get("pruned")
                        for r in journal["rows"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def scope(cfg: KernelConfig, name: str) -> str:
    if name == "global" and name not in cfg.mounts:
        return name
    root = cfg.mounts.get(name)
    if not root or root.resolve() != root or WorkbenchManifest.load(root).id != name or name == "global":
        raise ValueError("Invalid memory scope or mount")
    return name + ":" + hashlib.sha256(os.fsencode(root)).hexdigest()


def seen(home: Path, epoch: int) -> Path:
    return home / "memory" / "seen" / f"{epoch}.json"


def journal_path(home: Path) -> Path:
    return home / "memory/history-v1.jsonl"


def fingerprint(home: Path) -> str:
    path = journal_path(home)
    if not path.exists():
        return "-"
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_key(cfg: KernelConfig) -> str:
    return f"{cfg.recipient()}:{fingerprint(cfg.home)}"


def vector(text: str) -> array[float]:
    """Signed character trigrams: local fuzzy matching, not an external embedding service."""
    vec = array("f", [0.0]) * 512
    for word in re.findall(r"\w+", text.casefold()):
        word = "^" + word + "$"
        for pos in range(len(word) - 2):
            key = hashlib.blake2s(word[pos:pos + 3].encode(), digest_size=2).digest()
            vec[int.from_bytes(key) % len(vec)] += 1 if key[0] & 128 else -1
    norm = math.sqrt(sum(x * x for x in vec)) or 1
    return array("f", (x / norm for x in vec))


def chunks(binding: str, path: str, text: str, stamp: str) -> Iterable[Chunk]:
    stamp = boundary(stamp, False)
    start, body = 1, ""
    end = 0
    for number, line in enumerate(text.splitlines(), 1):
        for pos in range(0, max(1, len(line)), 1200):
            part = line[pos:pos + 1200]
            if body and len(body) + len(part) >= 1200:
                yield binding, path, start, end, body, vector(body).tobytes(), stamp
                start, body = number, ""
            body += ("\n" if body else "") + part
            end = number
    if body.strip():
        yield binding, path, start, end, body, vector(body).tobytes(), stamp


def documents(cfg: KernelConfig, scrubber: SecretScrubber, *, only: str | None = None) -> Iterable[Chunk]:
    for name, root in cfg.mounts.items():
        if only is not None and name != only:
            continue
        wb = WorkbenchManifest.load(root)
        binding = scope(cfg, name)
        for rel in PUBLIC:
            path = root / rel
            if not path.exists() or path.is_symlink() or path.is_relative_to(root / wb.secrets_dir):
                continue
            stamp = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds")
            text = safe_read_file(root, rel, excluded_dirs=[root / wb.secrets_dir], scrubber=scrubber, whole=True)
            yield from chunks(binding, rel, text, stamp)


def grams(text: str) -> set[str]:
    return {word[i:i + 3] for word in re.findall(r"\w+", text.casefold()) for i in range(len(word) - 2)}


def rare(db: KernelDB, binding: str, query: str, private: bool) -> set[int]:
    # Saturating postings lists make both work and memory independent of corpus size.
    lists = []
    for gram in sorted(grams(query))[:32]:
        ids = [r[0] for r in db.conn.execute(
            "SELECT chunk FROM memory_grams WHERE scope=? AND gram=? AND private<=? LIMIT 65",
            (binding, gram, int(private)))]
        if 0 < len(ids) <= 64:
            lists.append(ids)
    return {uid for group in sorted(lists, key=len)[:4] for uid in group}


def rebuild(db: KernelDB, items: Iterable[Chunk], version: str) -> None:
    data = list(items)  # No filesystem I/O under the write lock.
    with db.conn:
        db.conn.execute("DELETE FROM memory_chunks")
        db.conn.executemany("INSERT INTO memory_chunks(workbench,source_path,line_start,line_end,content,"
                            "embedding,valid_from) VALUES(?,?,?,?,?,?,?)", data)
        db.conn.execute("DELETE FROM memory_grams")
        postings = ((scope, gram, int(path not in PUBLIC), uid)
                    for uid, scope, path, text in db.conn.execute(
                        "SELECT chunk_id,workbench,source_path,content FROM memory_chunks")
                    for gram in grams(text))
        db.conn.executemany("INSERT INTO memory_grams VALUES(?,?,?,?)", postings)
        db.conn.execute("INSERT OR REPLACE INTO kernel_meta(key,value) VALUES('memory_build',?)", (version,))


def boundary(value: object, upper: bool) -> str:
    if value is None:
        return "9999" if upper else ""
    if not isinstance(value, str):
        raise ValueError("Use ISO dates or timestamps")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    if upper and len(value) == 10:
        stamp += timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)
    return stamp.astimezone(UTC).isoformat()


def search(db: KernelDB, cfg: KernelConfig, args: Row, *, worker: str | None = None,
           scrubber: SecretScrubber | None = None) -> str:
    if cfg.security.bash_mode == "host_unsandboxed" or cfg.security.trusted_local_workers:
        raise ValueError("Memory requires isolated workers")
    name = worker if worker is not None else args.get("workbench", "global")
    if not isinstance(name, str) or args.get("workbench", name) != name or (worker and name == "global"):
        raise ValueError("Scope mismatch")
    binding = scope(cfg, name)
    epoch = db.current_epoch_id()
    private = worker is None and db.get_meta(f"focus:{epoch}") == binding
    log = seen(cfg.home, epoch)
    previous = json.loads(log.read_bytes()) if worker is None and log.exists() else None
    if previous and previous["scope"] != binding:
        raise ValueError("Rotate before changing private scope")
    query = args.get("query")
    if not isinstance(query, str) or len(query) > 512 or not (words := re.findall(r"\w+", query)):
        raise ValueError("Expected a query of 1–512 characters")
    try:
        lo, hi = boundary(args.get("from"), False), boundary(args.get("to"), True)
    except OverflowError as exc:
        raise ValueError("Invalid date range") from exc
    if lo > hi:
        raise ValueError("Invalid time range")
    version = db.get_meta("memory_build")
    params = binding, lo, hi, int(private), *PUBLIC
    match = " OR ".join(f'"{w}"' for w in words[:24])
    q = vector(query)
    ranked: list[tuple[float, Row]] = []
    try:
        native = db.conn.execute(
            "SELECT 1 FROM pragma_function_list WHERE name='vec_distance_cosine' LIMIT 1").fetchone()
        exact = dict(db.conn.execute(
            "SELECT f.rowid,f.rank FROM memory_fts f JOIN memory_chunks a ON a.chunk_id=f.rowid "
            "WHERE memory_fts MATCH ? AND a.workbench=? AND a.valid_until IS NULL "
            "AND valid_from BETWEEN ? AND ? AND (? OR source_path IN (?,?)) ORDER BY f.rank LIMIT 128",
            (match, *params)))
        candidates = set(exact)
        if len(exact) < 6:
            candidates.update(rare(db, binding, query, private))
            candidates.update(r[0] for r in db.conn.execute(
                "SELECT chunk_id FROM memory_chunks WHERE workbench=? AND valid_until IS NULL "
                "AND valid_from BETWEEN ? AND ? AND (? OR source_path IN (?,?)) "
                "ORDER BY valid_from DESC,chunk_id DESC LIMIT 64", params))
        rows = db.conn.execute(
            "SELECT * FROM memory_chunks WHERE chunk_id IN (SELECT value FROM json_each(?)) "
            "AND workbench=? AND valid_until IS NULL AND valid_from BETWEEN ? AND ? "
            "AND (? OR source_path IN (?,?))", (json.dumps(sorted(candidates)), *params))
        for row in rows:
            if native:
                similarity = 1.0 - db.conn.execute(
                    "SELECT vec_distance_cosine(?,?)", (q.tobytes(), row["embedding"])).fetchone()[0]
            else:
                v = array("f", row["embedding"])
                similarity = sum(x*y for x, y in zip(q, v, strict=True))
            rank = exact.get(row["chunk_id"])
            if rank is None and similarity < 0.20:
                continue
            relevance = abs(rank or 0)
            score = similarity + (0.5 + relevance / (1 + relevance) if rank is not None else 0)
            ranked.append((score, {"source": row["source_path"], "lines": [row["line_start"], row["line_end"]],
                                   "at": row["valid_from"], "text": row["content"]}))
    except sqlite3.Error as exc:
        raise ValueError("Memory index unavailable") from exc
    if any(r["source"] in PUBLIC for _, r in ranked):
        # A rebuilt index must not retain workbench grants after a file was removed or reclassified.
        fresh = {(rel, first, last, text) for _, rel, first, last, text, _, _ in
                 documents(cfg, scrubber or SecretScrubber.from_environment_and_mounts(cfg.mounts), only=name)}
        ranked = [(score, r) for score, r in ranked if r["source"] not in PUBLIC
                  or (r["source"], *r["lines"], r["text"]) in fresh]
    selected = [r for _, r in sorted(ranked, key=lambda x: -x[0])[:6]]
    sources = [r["source"] for r in selected if r["source"] not in PUBLIC]
    if sources:
        if not private or version != build_key(cfg) or version != db.get_meta("memory_build"):
            raise ValueError("Refresh the private index")
        uid = db.conn.execute("SELECT COALESCE(MAX(id),0) FROM ui_log").fetchone()[0]
        record = previous or {"scope": binding, "reads": []}
        record["reads"].append({"after": uid, "sources": sources})
        atomic_write_text(log, json.dumps(record))
    return json.dumps(selected, ensure_ascii=False)


def worker_search(cfg: KernelConfig, name: str, args: Row, scrubber: SecretScrubber) -> str:
    with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False) as db:
        return scrubber.scrub(search(db, cfg, args, worker=name, scrubber=scrubber))


def read_history(home: Path, conn: sqlite3.Connection) -> list[Row]:
    """Portable graph validation. Links point backwards, stay in scope and retain primary IDs."""
    path = journal_path(home)
    history: dict[str, Row] = {}
    claimed: set[int] = set()
    if path.exists():
        if path.is_symlink() or path.stat().st_nlink != 1:
            raise ValueError("Unsafe memory journal")
        for line in path.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            identity, binding = item["id"], item["scope"]
            if (not re.fullmatch("[a-f0-9]{24}", identity) or identity in history
                    or not re.fullmatch(r"global|[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}:[a-f0-9]{64}", binding)):
                raise ValueError("Duplicate or unscoped record")
            datetime.fromisoformat(item["at"])
            links = item["links"]
            if not isinstance(links, list) or any(k not in history or history[k]["scope"] != binding for k in links):
                raise ValueError("Broken or cross-scope memory link")
            if item["kind"] == "episode":
                if links != item["exposed"]:
                    raise ValueError("Inconsistent exposure links")
                events = item["events"]
                if not events or events != sorted(set(events)) or claimed.intersection(events):
                    raise ValueError("Missing or repeated primary evidence")
                for uid in events:
                    if type(uid) is not int or not conn.execute("SELECT 1 FROM ui_log WHERE id=?", (uid,)).fetchone():
                        raise ValueError("Broken primary reference")
                claimed.update(events)
            elif item["kind"] == "version":
                evidence = item["support"] + item["contrary"]
                prior = item["previous"]
                if (not item["support"] or len(set(evidence)) != len(evidence)
                        or links != evidence + ([prior] if prior else [])
                        or (prior and history[prior]["kind"] != "version")):
                    raise ValueError("Broken version links")
                for key in evidence:
                    source = history[key]
                    if (source["kind"] != "episode" or source["exposed"] or source["basis"] != "choice"
                            or any(source[f] != item[f] for f in ("model", "topic", "layer"))):
                        raise ValueError("Ineligible observation evidence")
            elif item["kind"] == "question":
                if item["thread"] != identity or len(links) != 1 or history[links[0]]["kind"] != "version":
                    raise ValueError("Broken question link")
            elif item["kind"] == "response":
                if len(links) != 2 or links[0] != item["thread"] or history[links[0]]["kind"] != "question":
                    raise ValueError("Broken discussion link")
            else:
                raise ValueError("Unknown memory record")
            history[identity] = item
    for exposure in (home / "memory/seen").glob("*.json"):
        reads = json.loads(exposure.read_bytes())
        for read in reads["reads"]:
            for source in read["sources"]:
                if source not in history or history[source]["scope"] != reads["scope"]:
                    raise ValueError("Broken exposure link")
    return list(history.values())
