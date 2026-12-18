"""Userland PILOT LOG: personal daily Markdown journal with rebuildable SQLite FTS5 index.

Never stored in kernel.sqlite and never synced to shared team repositories.
Entity may append entries (only on explicit Pilot request) and search/read them
in Zone C without mutating Zones A/B. Only the Pilot edits or deletes entries.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from entity.config import atomic_write_text
from entity.sandbox import REDACTED, SecretScrubber, ensure_within_directory

VALID_KINDS = ("idea", "problem", "decision", "note", "summary")
_KIND_LABELS = {
    "idea": "IDEA",
    "problem": "PROBLEM",
    "decision": "DECISION",
    "note": "NOTE",
    "summary": "SUMMARY",
}
_META_PREFIX = "<!-- aos-pilot-log: "
_META_SUFFIX = " -->"
_ID_RE = re.compile(r"^pl-[0-9a-f]{8,16}$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9._:/ -]{1,64}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    by TEXT NOT NULL,
    event_id INTEGER,
    task_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pilot_log_day_ts ON entries(day DESC, ts DESC);
CREATE INDEX IF NOT EXISTS idx_pilot_log_kind_scope ON entries(kind, scope);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    title, body, scope, tags,
    content='entries', content_rowid='rowid',
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS pilot_entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, title, body, scope, tags)
    VALUES (new.rowid, new.title, new.body, new.scope, new.tags_json);
END;
CREATE TRIGGER IF NOT EXISTS pilot_entries_ad AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, title, body, scope, tags)
    VALUES ('delete', old.rowid, old.title, old.body, old.scope, old.tags_json);
END;
CREATE TRIGGER IF NOT EXISTS pilot_entries_au AFTER UPDATE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, title, body, scope, tags)
    VALUES ('delete', old.rowid, old.title, old.body, old.scope, old.tags_json);
    INSERT INTO entries_fts(rowid, title, body, scope, tags)
    VALUES (new.rowid, new.title, new.body, new.scope, new.tags_json);
END;
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class PilotLogEntry:
    id: str
    day: str
    ts: str
    kind: str
    scope: str
    title: str
    body: str
    tags: tuple[str, ...]
    by: str
    event_id: int | None = None
    task_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tags"] = list(self.tags)
        return data


def log_dir(home: Path) -> Path:
    return home / "pilot-log"


def index_db_path(home: Path) -> Path:
    return home / "workspace" / "pilot_log.sqlite"


def _normalize_kind(kind: str) -> str:
    clean = kind.strip().lower()
    if clean not in VALID_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(VALID_KINDS)}")
    return clean


def _normalize_scope(scope: str | None) -> str:
    clean = (scope or "personal").strip() or "personal"
    if not _SCOPE_RE.match(clean) or ".." in clean:
        raise ValueError("Invalid PILOT LOG scope")
    return clean


def _normalize_tags(tags: Sequence[str] | str | None) -> tuple[str, ...]:
    if tags is None:
        return ()
    raw_items = tags.split(",") if isinstance(tags, str) else list(tags)
    seen: list[str] = []
    for item in raw_items:
        tag = item.strip().lstrip("#")
        if not tag:
            continue
        if len(tag) > 32 or "\n" in tag or "\r" in tag:
            raise ValueError("Tags must be single-line and <= 32 characters")
        if tag not in seen:
            seen.append(tag)
        if len(seen) > 8:
            raise ValueError("At most 8 tags per PILOT LOG entry")
    return tuple(seen)


def _normalize_text(value: str, *, field: str, max_len: int, single_line: bool = False) -> str:
    clean = value.strip()
    if single_line:
        clean = " ".join(clean.splitlines()).strip()
    if not clean:
        raise ValueError(f"PILOT LOG {field} cannot be empty")
    if len(clean) > max_len:
        raise ValueError(f"PILOT LOG {field} exceeds {max_len} characters")
    if _META_PREFIX in clean:
        raise ValueError(f"PILOT LOG {field} contains reserved metadata marker")
    return clean


def _check_scrubbed(text: str, scrubber: SecretScrubber | None) -> str:
    if scrubber is None:
        return text
    scrubbed = scrubber.scrub(text)
    if scrubbed != text or REDACTED in scrubbed:
        raise ValueError("Remove secrets before writing to PILOT LOG")
    return scrubbed


def _validate_day(day: str) -> str:
    if not _DAY_RE.match(day):
        raise ValueError("Expected date in YYYY-MM-DD format")
    date.fromisoformat(day)
    return day


def _format_entry_md(entry: PilotLogEntry) -> str:
    hhmm = entry.ts[11:16] if len(entry.ts) >= 16 else "00:00"
    label = _KIND_LABELS.get(entry.kind, entry.kind.upper())
    meta = json.dumps(
        {
            "id": entry.id,
            "ts": entry.ts,
            "kind": entry.kind,
            "scope": entry.scope,
            "tags": list(entry.tags),
            "by": entry.by,
            "event_id": entry.event_id,
            "task_id": entry.task_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    tag_line = f"\nTags: {' '.join(f'#{t}' for t in entry.tags)}" if entry.tags else ""
    return (
        f"## {hhmm} · [{label}] · {entry.scope} · #{entry.id}\n"
        f"**{entry.title}**\n\n"
        f"{entry.body}{tag_line}\n"
        f"{_META_PREFIX}{meta}{_META_SUFFIX}\n"
    )


def _render_day_file(day: str, entries: Sequence[PilotLogEntry]) -> str:
    header = f"# PILOT LOG · {day}\n\n"
    return header + "\n".join(_format_entry_md(e) for e in entries)


def _parse_day_file(day: str, text: str) -> list[PilotLogEntry]:
    entries: list[PilotLogEntry] = []
    blocks = re.split(r"(?m)^(?=## )", text)
    for block in blocks:
        stripped = block.strip()
        if not stripped.startswith("## "):
            continue
        lines = stripped.splitlines()
        meta: dict[str, Any] | None = None
        meta_idx = -1
        for idx in range(len(lines) - 1, -1, -1):
            line = lines[idx].strip()
            if line.startswith(_META_PREFIX) and line.endswith(_META_SUFFIX):
                raw_json = line[len(_META_PREFIX) : -len(_META_SUFFIX)]
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, dict):
                        meta = parsed
                        meta_idx = idx
                except ValueError:
                    meta = None
                break
        if meta is None:
            continue
        entry_id = str(meta.get("id") or "")
        if not _ID_RE.match(entry_id):
            continue
        content_lines = lines[1:meta_idx]
        while content_lines and not content_lines[0].strip():
            content_lines.pop(0)
        title = ""
        if content_lines:
            first = content_lines[0].strip()
            if first.startswith("**") and first.endswith("**") and len(first) >= 4:
                title = first[2:-2].strip()
                content_lines = content_lines[1:]
            else:
                title = first
                content_lines = content_lines[1:]
        while content_lines and not content_lines[0].strip():
            content_lines.pop(0)
        while content_lines and content_lines[-1].strip().startswith("Tags:"):
            content_lines.pop()
        while content_lines and not content_lines[-1].strip():
            content_lines.pop()
        body = "\n".join(content_lines).strip() or title
        kind = str(meta.get("kind") or "note").lower()
        if kind not in VALID_KINDS:
            kind = "note"
        scope = str(meta.get("scope") or "personal")
        ts = str(meta.get("ts") or f"{day}T00:00:00+00:00")
        raw_tags = meta.get("tags")
        tags = tuple(str(t) for t in raw_tags if isinstance(t, str)) if isinstance(raw_tags, list) else ()
        by = str(meta.get("by") or "pilot")
        raw_ev = meta.get("event_id")
        event_id = raw_ev if isinstance(raw_ev, int) and not isinstance(raw_ev, bool) else None
        task_id = str(meta.get("task_id") or "")
        entries.append(
            PilotLogEntry(
                id=entry_id,
                day=day,
                ts=ts,
                kind=kind,
                scope=scope,
                title=title or "(untitled)",
                body=body,
                tags=tags,
                by=by,
                event_id=event_id,
                task_id=task_id,
            )
        )
    return entries


def _day_file(home: Path, day: str) -> Path:
    _validate_day(day)
    base = log_dir(home)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ensure_within_directory(base / f"{day}.md", base)


def _files_fingerprint(home: Path) -> str:
    base = log_dir(home)
    if not base.is_dir():
        return ""
    parts: list[str] = []
    for path in sorted(base.glob("*.md")):
        if not _DAY_RE.match(path.stem) or path.is_symlink():
            continue
        st = path.stat()
        parts.append(f"{path.name}:{st.st_mtime_ns}:{st.st_size}")
    return "|".join(parts)


def _open_index(home: Path) -> sqlite3.Connection:
    db_path = index_db_path(home)
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA_SQL)
    return conn


def _ensure_index_fresh(home: Path, conn: sqlite3.Connection) -> None:
    fp = _files_fingerprint(home)
    row = conn.execute("SELECT value FROM index_meta WHERE key='fingerprint'").fetchone()
    if row is not None and str(row["value"]) == fp:
        return
    base = log_dir(home)
    all_entries: list[PilotLogEntry] = []
    if base.is_dir():
        for path in sorted(base.glob("*.md")):
            if not _DAY_RE.match(path.stem) or path.is_symlink():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            all_entries.extend(_parse_day_file(path.stem, text))
    with conn:
        conn.execute("DELETE FROM entries")
        for e in all_entries:
            conn.execute(
                "INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    e.id,
                    e.day,
                    e.ts,
                    e.kind,
                    e.scope,
                    e.title,
                    e.body,
                    json.dumps(list(e.tags), ensure_ascii=False),
                    e.by,
                    e.event_id,
                    e.task_id,
                ),
            )
        conn.execute("INSERT OR REPLACE INTO index_meta VALUES ('fingerprint', ?)", (fp,))


def _row_to_entry(row: sqlite3.Row) -> PilotLogEntry:
    raw_tags = json.loads(str(row["tags_json"]))
    tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ()
    raw_ev = row["event_id"]
    event_id = int(raw_ev) if raw_ev is not None else None
    return PilotLogEntry(
        id=str(row["id"]),
        day=str(row["day"]),
        ts=str(row["ts"]),
        kind=str(row["kind"]),
        scope=str(row["scope"]),
        title=str(row["title"]),
        body=str(row["body"]),
        tags=tags,
        by=str(row["by"]),
        event_id=event_id,
        task_id=str(row["task_id"]),
    )


def rebuild_index(home: Path) -> int:
    """Force full rebuild of the SQLite FTS5 index from daily Markdown files."""
    conn = _open_index(home)
    try:
        with conn:
            conn.execute("DELETE FROM index_meta WHERE key='fingerprint'")
        _ensure_index_fresh(home, conn)
        row = conn.execute("SELECT COUNT(*) AS n FROM entries").fetchone()
        return int(row["n"]) if row else 0
    finally:
        conn.close()


def append_entry(
    home: Path,
    *,
    kind: str,
    title: str,
    body: str,
    scope: str = "personal",
    tags: Sequence[str] | str | None = None,
    by: str = "pilot",
    event_id: int | None = None,
    task_id: str = "",
    scrubber: SecretScrubber | None = None,
    now: datetime | None = None,
) -> PilotLogEntry:
    """Append a new entry to the day's Markdown log file and refresh the index."""
    clean_kind = _normalize_kind(kind)
    clean_scope = _check_scrubbed(_normalize_scope(scope), scrubber)
    clean_title = _check_scrubbed(_normalize_text(title, field="title", max_len=160, single_line=True), scrubber)
    clean_body = _check_scrubbed(_normalize_text(body, field="body", max_len=4000), scrubber)
    clean_tags = tuple(_check_scrubbed(t, scrubber) for t in _normalize_tags(tags))
    clean_task_id = task_id.strip()[:64]
    clean_by = "entity" if by == "entity" else "pilot"

    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    day = stamp.date().isoformat()
    ts = stamp.isoformat(timespec="seconds")
    entry = PilotLogEntry(
        id=f"pl-{secrets.token_hex(4)}",
        day=day,
        ts=ts,
        kind=clean_kind,
        scope=clean_scope,
        title=clean_title,
        body=clean_body,
        tags=clean_tags,
        by=clean_by,
        event_id=event_id,
        task_id=clean_task_id,
    )
    path = _day_file(home, day)
    existing = _parse_day_file(day, path.read_text(encoding="utf-8")) if path.exists() else []
    existing.append(entry)
    atomic_write_text(path, _render_day_file(day, existing))
    conn = _open_index(home)
    try:
        _ensure_index_fresh(home, conn)
    finally:
        conn.close()
    return entry


def get_entry(home: Path, entry_id: str) -> PilotLogEntry | None:
    if not _ID_RE.match(entry_id):
        return None
    conn = _open_index(home)
    try:
        _ensure_index_fresh(home, conn)
        row = conn.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        return _row_to_entry(row) if row else None
    finally:
        conn.close()


def list_entries(
    home: Path,
    *,
    kind: str = "",
    scope: str = "",
    day: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list[PilotLogEntry]:
    clean_kind = _normalize_kind(kind) if kind.strip() else ""
    clean_scope = scope.strip()
    clean_day = _validate_day(day.strip()) if day.strip() else ""
    clean_from = _validate_day(date_from.strip()) if date_from.strip() else ""
    clean_to = _validate_day(date_to.strip()) if date_to.strip() else ""
    bounded_limit = max(1, min(int(limit), 200))
    bounded_offset = max(0, int(offset))
    conn = _open_index(home)
    try:
        _ensure_index_fresh(home, conn)
        rows = conn.execute(
            "SELECT * FROM entries "
            "WHERE (? = '' OR kind = ?) AND (? = '' OR scope = ?) "
            "AND (? = '' OR day = ?) AND (? = '' OR day >= ?) AND (? = '' OR day <= ?) "
            "ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            (
                clean_kind, clean_kind,
                clean_scope, clean_scope,
                clean_day, clean_day,
                clean_from, clean_from,
                clean_to, clean_to,
                bounded_limit,
                bounded_offset,
            ),
        ).fetchall()
        return [_row_to_entry(r) for r in rows]
    finally:
        conn.close()


def _fts_query(query: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(query) if t]
    if not tokens:
        return ""
    return " AND ".join(f'"{tok}"*' for tok in tokens[:8])


def search_entries(
    home: Path,
    query: str = "",
    *,
    kind: str = "",
    scope: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 20,
    offset: int = 0,
) -> list[PilotLogEntry]:
    """Search PILOT LOG via FTS5 with Unicode casefold substring fallback."""
    clean_q = query.strip()
    bounded_limit = max(1, min(int(limit), 50))
    bounded_offset = max(0, int(offset))
    fetch_cap = min(bounded_offset + bounded_limit, 500)
    if not clean_q:
        return list_entries(
            home,
            kind=kind,
            scope=scope,
            date_from=date_from,
            date_to=date_to,
            limit=bounded_limit,
            offset=bounded_offset,
        )

    clean_kind = _normalize_kind(kind) if kind.strip() else ""
    clean_scope = scope.strip()
    clean_from = _validate_day(date_from.strip()) if date_from.strip() else ""
    clean_to = _validate_day(date_to.strip()) if date_to.strip() else ""
    filter_params: tuple[Any, ...] = (
        clean_kind, clean_kind,
        clean_scope, clean_scope,
        clean_from, clean_from,
        clean_to, clean_to,
    )

    conn = _open_index(home)
    try:
        _ensure_index_fresh(home, conn)
        found: list[PilotLogEntry] = []
        seen_ids: set[str] = set()
        fts_expr = _fts_query(clean_q)
        if fts_expr:
            rows = conn.execute(
                "SELECT e.* FROM entries e JOIN entries_fts f ON e.rowid = f.rowid "
                "WHERE entries_fts MATCH ? "
                "AND (? = '' OR e.kind = ?) AND (? = '' OR e.scope = ?) "
                "AND (? = '' OR e.day >= ?) AND (? = '' OR e.day <= ?) "
                "ORDER BY bm25(entries_fts), e.ts DESC LIMIT ?",
                (fts_expr, *filter_params, fetch_cap),
            ).fetchall()
            for row in rows:
                entry = _row_to_entry(row)
                found.append(entry)
                seen_ids.add(entry.id)
        if len(found) < fetch_cap:
            # Unicode casefold fallback catches Cyrillic substrings and punctuation queries.
            needle = clean_q.casefold()
            rows = conn.execute(
                "SELECT e.* FROM entries e "
                "WHERE (? = '' OR e.kind = ?) AND (? = '' OR e.scope = ?) "
                "AND (? = '' OR e.day >= ?) AND (? = '' OR e.day <= ?) "
                "ORDER BY e.ts DESC, e.id DESC LIMIT 500",
                filter_params,
            ).fetchall()
            for row in rows:
                entry = _row_to_entry(row)
                if entry.id in seen_ids:
                    continue
                haystack = " ".join((entry.title, entry.body, entry.scope, " ".join(entry.tags))).casefold()
                if needle in haystack:
                    found.append(entry)
                    seen_ids.add(entry.id)
                    if len(found) >= fetch_cap:
                        break
        return found[bounded_offset : bounded_offset + bounded_limit]
    finally:
        conn.close()


def update_entry(
    home: Path,
    entry_id: str,
    *,
    title: str | None = None,
    body: str | None = None,
    kind: str | None = None,
    scope: str | None = None,
    tags: Sequence[str] | str | None = None,
    task_id: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> PilotLogEntry:
    """Operator-only edit of an existing PILOT LOG entry in its Markdown file."""
    current = get_entry(home, entry_id)
    if current is None:
        raise ValueError(f"PILOT LOG entry not found: {entry_id}")
    updated = PilotLogEntry(
        id=current.id,
        day=current.day,
        ts=current.ts,
        kind=_normalize_kind(kind) if kind is not None else current.kind,
        scope=_check_scrubbed(_normalize_scope(scope), scrubber) if scope is not None else current.scope,
        title=(
            _check_scrubbed(_normalize_text(title, field="title", max_len=160, single_line=True), scrubber)
            if title is not None
            else current.title
        ),
        body=(
            _check_scrubbed(_normalize_text(body, field="body", max_len=4000), scrubber)
            if body is not None
            else current.body
        ),
        tags=tuple(_check_scrubbed(t, scrubber) for t in _normalize_tags(tags)) if tags is not None else current.tags,
        by=current.by,
        event_id=current.event_id,
        task_id=task_id.strip()[:64] if task_id is not None else current.task_id,
    )
    path = _day_file(home, current.day)
    entries = _parse_day_file(current.day, path.read_text(encoding="utf-8"))
    replaced = [updated if e.id == entry_id else e for e in entries]
    atomic_write_text(path, _render_day_file(current.day, replaced))
    conn = _open_index(home)
    try:
        _ensure_index_fresh(home, conn)
    finally:
        conn.close()
    return updated


def delete_entry(home: Path, entry_id: str) -> bool:
    """Operator-only removal of an entry from its daily Markdown file."""
    current = get_entry(home, entry_id)
    if current is None:
        return False
    path = _day_file(home, current.day)
    entries = _parse_day_file(current.day, path.read_text(encoding="utf-8"))
    remaining = [e for e in entries if e.id != entry_id]
    if remaining:
        atomic_write_text(path, _render_day_file(current.day, remaining))
    else:
        path.unlink(missing_ok=True)
    conn = _open_index(home)
    try:
        _ensure_index_fresh(home, conn)
    finally:
        conn.close()
    return True


def tool_append(
    home: Path,
    args: dict[str, Any],
    *,
    event_id: int | None,
    scrubber: SecretScrubber,
) -> str:
    """Thin ROOT tool handler for pilot_log_append."""
    entry = append_entry(
        home,
        kind=str(args.get("kind", "note")),
        title=str(args.get("title", "")),
        body=str(args.get("body", "")),
        scope=str(args.get("scope") or "personal"),
        tags=str(args.get("tags") or ""),
        by="entity",
        event_id=event_id,
        task_id=str(args.get("task_id") or ""),
        scrubber=scrubber,
    )
    return json.dumps(
        {
            "saved": True,
            "id": entry.id,
            "day": entry.day,
            "kind": entry.kind,
            "scope": entry.scope,
            "title": entry.title,
        },
        ensure_ascii=False,
    )


_TOOL_SEARCH_MAX_CHARS = 10_500


def tool_search(home: Path, args: dict[str, Any]) -> str:
    """Thin ROOT tool handler for pilot_log_search with explicit pagination and byte budget."""
    raw_limit = args.get("limit", 15)
    limit = int(raw_limit) if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 15
    bounded_limit = min(max(limit, 1), 20)
    raw_offset = args.get("offset", 0)
    offset = max(0, int(raw_offset)) if isinstance(raw_offset, int) and not isinstance(raw_offset, bool) else 0
    fetched = search_entries(
        home,
        str(args.get("query") or ""),
        kind=str(args.get("kind") or ""),
        scope=str(args.get("scope") or ""),
        date_from=str(args.get("from") or ""),
        date_to=str(args.get("to") or ""),
        limit=bounded_limit + 1,
        offset=offset,
    )
    has_more_rows = len(fetched) > bounded_limit
    page = fetched[:bounded_limit]
    packed: list[dict[str, Any]] = []
    truncated = False
    budget_used = 256
    for entry in page:
        item = entry.to_dict()
        item_len = len(json.dumps(item, ensure_ascii=False)) + 2
        if packed and budget_used + item_len > _TOOL_SEARCH_MAX_CHARS:
            truncated = True
            break
        packed.append(item)
        budget_used += item_len
    has_more = truncated or has_more_rows
    payload: dict[str, Any] = {
        "pilot_log_entries": packed,
        "offset": offset,
        "returned": len(packed),
        "truncated": truncated,
        "has_more": has_more,
        "next_offset": (offset + len(packed)) if has_more else None,
    }
    if has_more:
        payload["hint"] = (
            "More entries available; call pilot_log_search again with offset=next_offset or narrower filters."
        )
    return json.dumps(payload, ensure_ascii=False)
