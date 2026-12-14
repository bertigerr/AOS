"""Private experience ledger and rebuildable index. Only the operator attributes an event to a scope."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentos.config import KernelConfig, atomic_write_text
from agentos.db import KernelDB
from agentos_adapters import memory as index
from agentos_adapters.operator import node_scrubber

type Row = dict[str, Any]


def field(value: object, limit: int = 1024) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Expected bounded non-empty text")
    return value.strip()


def identifier(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:24]


def current(rows: list[Row], as_of: str | None = None) -> list[Row]:
    until = index.boundary(as_of, True)
    versions = {(r["scope"], r["layer"], r["topic"]): r for r in rows
                if r["kind"] == "version" and index.boundary(r["at"], False) <= until}
    return [v for v in versions.values() if v["status"] in ("active", "weakened")]


class Ledger:
    def __init__(self, cfg: KernelConfig, db: KernelDB) -> None:
        self.cfg, self.db = cfg, db
        self.path = index.journal_path(cfg.home)
        self.scrub = node_scrubber(cfg).scrub

    def _guard(self) -> None:
        if not index.recovered(self.cfg.home):
            raise ValueError("Test recovery before enabling memory")
        if self.cfg.security.bash_mode == "host_unsandboxed" or self.cfg.security.trusted_local_workers:
            raise ValueError("Memory requires isolated workers")
        if self.path.parent.is_symlink():
            raise ValueError("Unexpected memory link")

    @contextmanager
    def edit(self) -> Iterator[list[Row]]:
        self._guard()
        with (self.cfg.home / "runtime/memory.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = index.read_history(self.cfg.home, self.db.conn)
            old = len(rows)
            yield rows
            if len(rows) > old:
                raw = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
                atomic_write_text(self.path, raw)

    def focus(self, name: str) -> None:
        self._guard()
        epoch = self.db.current_epoch_id()
        if index.seen(self.cfg.home, epoch).exists():
            raise ValueError("Rotate to change private recall scope")
        self.db.set_meta(f"focus:{epoch}", index.scope(self.cfg, name))

    def episode(self, name: str, data: Row) -> Row:
        binding = index.scope(self.cfg, name)
        case = self.scrub(field(data["case"], 120))
        identity = identifier(binding, case)
        ids = data["events"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 64 or not all(type(i) is int for i in ids):
            raise ValueError("Provide 1–64 primary ui_log IDs")
        with self.edit() as rows:
            events = sorted(set(ids))
            for row in rows:
                if row["id"] == identity and row["events"] == events:
                    return row
                if row["id"] == identity or set(row.get("events", [])).intersection(events):
                    raise ValueError("This incident or event is already linked")
            models, exposed = set(), set()
            assistant = []
            for uid in events:
                entry = self.db.conn.execute("SELECT * FROM ui_log WHERE id=?", (uid,)).fetchone()
                if not entry or entry["sender"] not in ("assistant", "user"):
                    raise ValueError("Expected a primary dialogue event")
                if entry["sender"] == "assistant":
                    assistant.append(entry["content"])
                    models.add(self.db.get_meta(f"model:{uid}") or "unknown")
                log = index.seen(self.cfg.home, entry["epoch_id"])
                if log.exists():
                    trace = json.loads(log.read_bytes())
                    for read in trace["reads"]:
                        if read["after"] < uid:
                            if trace["scope"] != binding:
                                raise ValueError("Cannot transfer an exposed event")
                            exposed.update(read["sources"])
            basis = data.get("basis", "experience")
            if basis not in ("experience", "choice", "mandatory", "assignment", "pilot", "self", "state"):
                raise ValueError("Unknown evidence type")
            options, picked = data.get("alternatives", []), data.get("choice", "")
            if not isinstance(options, list) or len(options) > 10 or not isinstance(picked, str):
                raise ValueError("Invalid choice")
            options = [self.scrub(field(o, 120)) for o in options]
            picked = self.scrub(picked.strip())
            if basis == "choice" and (len({o.casefold() for o in options}) < 2 or picked not in options
                                      or not any(picked.casefold() in msg.casefold() for msg in assistant)):
                raise ValueError("Choice requires alternatives and observed assistant behavior")
            layer = data.get("layer", "Personality")
            if layer not in ("Personality", "Relationship"):
                raise ValueError("Identity edits are separate")
            item = dict(kind="episode", id=identity, case=case, at=entry["ts"], scope=binding, events=events,
                        model=next(iter(models)) if len(models) == 1 else "unknown", exposed=sorted(exposed),
                        context=self.scrub(field(data["context"])), outcome=self.scrub(field(data["outcome"])),
                        topic=self.scrub(field(data.get("topic", case), 120)), layer=layer, basis=basis,
                        alternatives=options, choice=picked, links=sorted(exposed))
            rows.append(item)
            return item

    def reindex(self) -> int:
        with self.edit() as rows:
            items = list(index.documents(self.cfg, node_scrubber(self.cfg)))
            allowed = {index.scope(self.cfg, n) for n in ("global", *self.cfg.mounts)}
            model = self.cfg.root.provider + "/" + self.cfg.root.model
            for row in [r for r in rows if r["kind"] == "episode"] + current(rows):
                if row["scope"] not in allowed:
                    continue
                if row["kind"] == "version":
                    if row["model"] != model:
                        continue
                    body = f'{row["layer"]} ({row["status"]}): {row["claim"]}'
                else:
                    body = f'{row["case"]}: {row["context"]}\n{row["outcome"]} [ui_log: {row["events"]}]'
                items.extend(index.chunks(row["scope"], row["id"], self.scrub(body), row["at"]))
            index.rebuild(self.db, items, index.build_key(self.cfg))
            return len(items)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("focus", "episode"):
        actions.add_parser(name).add_argument("scope")
    actions.add_parser("reindex")
    actions.add_parser("reflect")
    actions.add_parser("portrait").add_argument("--at", help="Inclusive ISO timestamp or UTC date")
    args = parser.parse_args()
    try:
        cfg = KernelConfig.load(args.home)
        with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False) as db:
            ledger = Ledger(cfg, db)
            if args.action == "reflect":
                from toolbox.reflection import reflect
                print(json.dumps(reflect(ledger), ensure_ascii=False))
                ledger.reindex()
            elif args.action == "portrait":
                with ledger.edit() as rows:
                    for version in current(rows, args.at):
                        print(version["scope"], version["claim"], version["status"])
            elif args.action == "episode":
                print(json.dumps(ledger.episode(args.scope, json.load(sys.stdin)), ensure_ascii=False))
            elif args.action == "focus":
                ledger.focus(args.scope)
            else:
                print(ledger.reindex())
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"memory: {exc}\n")


if __name__ == "__main__":
    os.umask(0o077)
    main()
