"""Operator-only, opt-in encrypted generations. No model hooks or delete-capable HTTP client."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agentos.config import KernelConfig, atomic_write_text
from agentos.daemon import KernelRuntime
from scripts import capsule, continuity
from scripts.continuity import require

type Row = dict[str, Any]
ERRORS = (OSError, ValueError, sqlite3.Error, http.client.HTTPException, EOFError, tarfile.TarError,
          subprocess.TimeoutExpired)
SLUG = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}")
MONTH = 30 * 86400


def private(path: Path) -> None:
    info = capsule.regular(path)
    require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "Owner-only file required")


def sha(path: Path) -> str:
    capsule.regular(path)
    with path.open("rb") as stream:
        return capsule.digest(stream)


def sync_dir(root: Path) -> None:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def kept(rows: list[Row], now: int) -> set[str]:
    """Full, independent objects. Keep newest per UTC bucket and every pin and tested restore."""
    keep: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for r in sorted(reversed(rows), key=lambda x: x["at"], reverse=True):
        if r.get("pin") or r["at"] > now:
            keep.add(r["id"])
        for fmt, days in (("%Y%j%H", 3), ("%Y%j", 90), ("%G%V", 365), ("%Y%m", 1826), ("%Y", float("inf"))):
            key = fmt, datetime.fromtimestamp(r["at"], UTC).strftime(fmt)
            if now - r["at"] < days * 86400 and key not in seen:
                seen.add(key)
                keep.add(r["id"])
    for field in ("restored", "integrity"):
        if successful := [r for r in rows if r.get(field) is True]:
            keep.add(max(reversed(successful), key=lambda r: r["at"])["id"])
    return keep


class Target:
    def __init__(self, vault: Vault, name: str, spec: Row) -> None:
        self.name, self.kind = name, spec["kind"]
        require(bool(SLUG.fullmatch(name)) and self.kind in ("local", "removable", "offsite"), "Invalid target")
        self.interval = int(spec.get("every", 604800 if self.kind == "removable" else 3600))
        require(self.interval >= 60, "Minimum interval: 60s")
        self.marker = f"{vault.node}:{name}"
        self.root: Path | None = None
        if self.kind == "offsite":
            self.url = urlsplit(spec["url"])
            require(self.url.scheme == "https" and bool(self.url.hostname) and not self.url.username
                    and not self.url.query and not self.url.fragment, "Expected HTTPS object prefix")
            self.auth = vault.external(spec["token_file"])
            address = spec["url"]
        else:
            self.root = vault.external(spec["directory"])
            address = str(self.root)
        self.binding = hashlib.sha256(f"{self.marker}:{self.kind}:{address}".encode()).hexdigest()

    def remote(self, name: str, *, upload: Path | None = None, download: Path | None = None) -> bytes:
        private(self.auth)
        token = self.auth.read_text().strip()
        require(bool(token) and token.isascii() and token.isprintable(), "Invalid object credential")
        conn = http.client.HTTPSConnection(str(self.url.hostname), self.url.port, timeout=30)
        headers = {"Authorization": "Bearer " + token}
        path = self.url.path.rstrip("/") + "/" + name
        try:
            if upload:
                headers.update({"If-None-Match": "*", "Content-Length": str(upload.stat().st_size)})
                with upload.open("rb") as data:
                    conn.request("PUT", path, data, headers)
            else:
                conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                require(response.status in ((200, 201, 204) if upload else (200,)), "Object transfer failed")
                if download:
                    with download.open("xb") as dest:
                        shutil.copyfileobj(response, dest)
                elif not upload:
                    return response.read(256)
                return b""
        finally:
            conn.close()

    def check(self) -> None:
        if self.root is None:
            marker = self.remote("aos-target")
        else:
            path = self.root / "aos-target"
            require(capsule.regular(path).st_size < 256, "Invalid marker")
            marker = path.read_bytes()
        require(marker.strip() == self.marker.encode(), "Missing or foreign target")

    def upload(self, name: str, source: Path) -> None:
        self.check()
        if self.root is None:
            self.remote(name, upload=source)
            return
        dest = self.root / name
        with dest.open("xb") as output, source.open("rb") as stream:
            os.fchmod(output.fileno(), 0o600)
            shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        sync_dir(self.root)

    def fetch(self, name: str, dest: Path) -> None:
        self.check()
        if self.root is None:
            self.remote(name, download=dest)
        else:
            path = self.root / name
            capsule.regular(path)
            shutil.copyfile(path, dest)


type Capture = Callable[[Path, tuple[str, ...]], dict[str, object]]


class Vault:
    def __init__(self, home: Path, *, enroll: bool = False) -> None:
        self.home = home.resolve()
        self.cfg = KernelConfig.load(self.home)
        require(not self.cfg.security.trusted_local_workers and self.cfg.security.bash_mode != "host_unsandboxed",
                "Continuity requires isolated workers and no host shell")
        path = self.home / "continuity.toml"
        private(path)
        spec = tomllib.loads(path.read_text())
        self.cert, self.key = self.external(spec["certificate"]), self.external(spec["key"])
        self.benches = tuple(spec.get("workbenches", []))
        require(all(name in self.cfg.mounts for name in self.benches), "Unknown workbench")
        self.state = self.home / "runtime/continuity.json"
        identity = self.home / "runtime/continuity.id"
        if enroll:
            require(not self.state.exists(), "Node already has a history")
            self.node = secrets.token_hex(16) + ":" + sha(self.cert)
        else:
            private(identity)
            self.node = identity.read_text().strip()
        require(bool(re.fullmatch("[a-f0-9]{32}:[a-f0-9]{64}", self.node)), "Invalid enrollment")
        self.targets = {name: Target(self, name, data) for name, data in spec["targets"].items()}
        require(bool(self.targets), "No targets")
        locations = [t.root for t in self.targets.values() if t.root is not None]
        keys = [self.cert, self.key, *(t.auth for t in self.targets.values() if t.root is None)]
        for root in locations:
            require(sum(p.is_relative_to(root) for p in locations) == 1, "Overlapping targets")
            require(not any(k.is_relative_to(root) for k in keys), "Separate keys from storage")
        if enroll:
            with identity.open("x") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(self.node)
                handle.flush()
                os.fsync(handle.fileno())
            sync_dir(identity.parent)
        self.rows: list[Row] = []
        self._load()

    def external(self, name: str) -> Path:
        path = Path(name)
        require(path.is_absolute() and path.resolve() == path, "Absolute, unlinked locations required")
        for root in (self.home, *self.cfg.mounts.values(), capsule.ROOT):
            require(not path.is_relative_to(root) and not root.is_relative_to(path), "Location overlaps a source")
        require(not any((d / m).exists() for d in (path, *path.parents)
                        for m in (".git", "kernel.toml", "workbench.toml")), "Use a private location")
        return path

    def _load(self) -> None:
        if self.state.exists():
            private(self.state)
            data = json.loads(self.state.read_bytes())
            require(data["node"] == self.node, "Foreign journal")
            self.rows = data["rows"]
            for row in self.rows:
                require(bool(re.fullmatch("[a-f0-9]{32}", row["id"])), "Bad generation ID")

    def _save(self) -> None:
        atomic_write_text(self.state, json.dumps({"node": self.node, "rows": self.rows}) + "\n")
        sync_dir(self.state.parent)

    @contextmanager
    def locked(self) -> Iterator[None]:
        with (self.home / "runtime/continuity.id").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._load()
            yield

    def versions(self, target: Target) -> list[Row]:
        return [r for r in self.rows if r["binding"] == target.binding and not r.get("pruned")]

    def health(self, now: int | None = None) -> Row:
        now = int(time.time()) if now is None else now
        status: Row = {}
        for name, target in self.targets.items():
            rows = self.versions(target)
            latest = rows[-1] if rows else {}
            usable = next((r for r in reversed(rows) if r.get("integrity") and r.get("restored") is not False), {})
            written = next((r for r in reversed(rows) if r["written"]), {})
            drill = max((r for r in reversed(rows) if "restored" in r), key=lambda r: r["tested"], default={})
            available = None
            if target.root is not None:
                try:
                    target.check()
                    available = True
                    if usable and not (target.root / (usable["id"] + ".cms")).is_file():
                        usable = {}
                except (OSError, ValueError):
                    available = False
            age = now - usable["at"] if usable else None
            due = age is None or not 0 <= age < target.interval
            # A missing key or disconnected drive should not cause minute-by-minute full exports.
            start = latest.get("at", 0)
            retry = target.interval if latest.get("integrity") else min(900, target.interval)
            ready = available is not False and (not latest or now - start >= retry)
            status[name] = dict(kind=target.kind, age_s=age, overdue=due, latest=latest.get("id"),
                                testable=written.get("id") if available is not False else None, backup_due=ready,
                                usable=usable.get("id"), available=available,
                                written=latest.get("written"), integrity=latest.get("integrity"),
                                error=latest.get("error"), restored=drill.get("restored"), drill_id=drill.get("id"),
                                drill_at=drill.get("tested"), drill_due=not drill.get("restored")
                                or not 0 <= now - drill["tested"] < MONTH)
        try:
            private(self.key)
            key = "present"
        except (ValueError, OSError):
            key = "unavailable"
        return {"key": key, "targets": status}

    def seal(self, root: Path, owner: KernelRuntime | Capture | None) -> Row:
        require(self.node.endswith(":" + sha(self.cert)), "Recovery certificate changed")
        snap = root / "snapshot"
        if owner is None:
            receipt = continuity.snapshot(self.home, snap, self.benches)
        elif not isinstance(owner, KernelRuntime):
            receipt = owner(snap, self.benches)
        else:
            require(owner.config.home == self.home and not owner._closed, "Wrong runtime owner")
            active = owner.db.conn.execute(
                "SELECT 1 FROM proc_table WHERE state IN ('RUNNING','VERIFYING') LIMIT 1").fetchone()
            require(not active, "Wait for idle workers")
            receipt = continuity._capture(self.home, snap, self.benches, owner.db.conn)
        return capsule.process(snap, root / "sealed", self.cert, str(receipt["snapshot_id"]), pack=True)

    def backup(self, *, owner: KernelRuntime | Capture | None = None, due_only: bool = False,
               pin: str = "") -> list[Row]:
        require(not pin or bool(SLUG.fullmatch(pin)), "Invalid pin")
        with self.locked(), tempfile.TemporaryDirectory() as temp:
            start = int(time.time())
            health = self.health(start)["targets"]
            targets = [t for t in self.targets.values() if not due_only or health[t.name]["backup_due"]]
            if not targets:
                return []
            root = Path(temp)
            receipt = self.seal(root, owner)
            results = []
            for t in targets:
                rid = secrets.token_hex(16)
                row = dict(id=rid, target=t.name, binding=t.binding, pin=pin, at=start, written=False,
                           sha256=receipt["sha256"], snapshot_id=receipt["snapshot_id"])
                results.append(row)
                self.rows.append(row)
                self._save()
                try:
                    t.upload(rid + ".cms", root / "sealed")
                    row.update(written=True, integrity=False)
                    self._save()
                    self._verify(t, row, root / rid)
                except ERRORS as exc:
                    row.update(error=type(exc).__name__)
                self._save()
            return results

    def _verify(self, target: Target, row: Row, dest: Path) -> None:
        target.fetch(row["id"] + ".cms", dest)
        require(sha(dest) == row["sha256"], "Corrupt copy")
        row.update(integrity=True)
        row.pop("error", None)

    def drill(self, name: str, generation: str = "") -> Row:
        with self.locked(), tempfile.TemporaryDirectory() as temp:
            target = self.targets[name]
            rows = [r for r in self.versions(target) if r["written"] and (not generation or r["id"] == generation)]
            require(bool(rows), "No such generation")
            row, root = rows[-1], Path(temp)
            row.update(tested=int(time.time()), restored=False, integrity=False)
            self._save()
            try:
                self._verify(target, row, root / "sealed")
                private(self.key)
                capsule.process(root / "sealed", root / "open", self.key, row["sha256"], pack=False)
                result = continuity.restore(root / "open/snapshot", root / "drill")
                require(result["snapshot_id"] == row["snapshot_id"], "Unexpected restored snapshot")
                row.update(restored=True)
            except ERRORS as exc:
                row.update(error=type(exc).__name__)
            self._save()
            return row

    def scheduled(self, owner: KernelRuntime | Capture | None = None) -> Row:
        self.backup(owner=owner, due_only=True)
        health = self.health()
        for name, state in health["targets"].items():
            if (state["drill_due"] and state["testable"] and state["integrity"] and health["key"] == "present"
                    and (state["drill_id"] != state["testable"] or time.time() - state["drill_at"] >= 3600)):
                self.drill(name)
        return self.health()

    def prune(self, name: str, *, apply: bool = False) -> list[str]:
        with self.locked():
            target = self.targets[name]
            if target.root is None:
                raise ValueError("Remote retention belongs to object storage")
            target.check()
            rows = self.versions(target)
            keep = kept([r for r in rows if r.get("integrity")], int(time.time()))
            require(any(r.get("restored") and r.get("integrity") for r in rows), "No tested recovery")
            candidates = [r for r in rows if r["id"] not in keep and r.get("integrity") and not r.get("pin")]
            if apply:
                for r in rows:
                    if r["id"] in keep:
                        require(sha(target.root / (r["id"] + ".cms")) == r["sha256"], "Damaged retained copy")
                for r in candidates:
                    path = target.root / (r["id"] + ".cms")
                    require(sha(path) == r["sha256"], "Refusing to delete unknown data")
                    path.unlink()
                    r.update(pruned=True)
                    self._save()
            return [r["id"] for r in candidates]


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("enroll", "status", "history", "due"):
        actions.add_parser(action)
    actions.add_parser("backup").add_argument("--pin", default="", help="Named milestone, e.g. pre-upgrade")
    test = actions.add_parser("drill")
    test.add_argument("target")
    test.add_argument("--generation", default="")
    prune = actions.add_parser("prune")
    prune.add_argument("target")
    prune.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        vault = Vault(args.home, enroll=args.action == "enroll")
        result: object
        match args.action:
            case "enroll":
                result = {name: t.marker for name, t in vault.targets.items()}
            case "history":
                result = vault.rows
            case "backup":
                result = vault.backup(pin=args.pin)
            case "prune":
                result = vault.prune(args.target, apply=args.apply)
            case "drill":
                result = vault.drill(args.target, args.generation)
            case "due":
                result = vault.scheduled()
            case _:
                result = vault.health()
        print(json.dumps(result, sort_keys=True))
        if args.action == "drill" and isinstance(result, dict) and not result["restored"]:
            parser.exit(1)
        if args.action in {"due", "backup"} and any(
            t["overdue"] or t["error"] or (args.action == "due" and t["drill_due"])
            for t in vault.health()["targets"].values()
        ):
            parser.exit(1)
    except (*ERRORS, KeyError, TypeError) as exc:
        parser.exit(1, f"vault: {type(exc).__name__}; check enrollment, media and receipts\n")


if __name__ == "__main__":
    main()
