"""Operator-only updates for the private uv installation created by install.sh."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from entity import __version__
from entity.daemon import HomeRuntimeLock

REPO = "https://github.com/bertigerr/AOS"
API = "https://api.github.com/repos/bertigerr/AOS"
ROOT = Path.home() / ".local/share/entity"
TOOL = ROOT / "tools/agentos"
PREVIOUS = ROOT / "previous"


def _get(url: str, limit: int = 65536) -> bytes:
    # Only fixed GitHub endpoints with validated version/commit components.
    try:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310
            data = response.read(limit + 1)
    except http.client.HTTPException as exc:
        raise RuntimeError(f"GitHub download failed: {exc}") from exc
    if len(data) > limit:
        raise ValueError("Release download exceeds size limit")
    return bytes(data)


def _key(version: str) -> tuple[int, ...]:
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:rc([0-9]+))?", version)
    if not match:
        raise ValueError("Expected a version like 0.2.3 or 0.2.3rc1")
    major, minor, patch, rc = match.groups()
    return int(major), int(minor), int(patch), int(rc is None), int(rc or 0)


def _latest() -> str:
    try:
        release = json.loads(_get(f"{API}/releases/latest", 1024 * 1024))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        raise RuntimeError("No accessible stable GitHub release. Use --channel dev only to opt in to main.") from exc
    tag = release.get("tag_name") if isinstance(release, dict) else None
    if not isinstance(tag, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("No stable vX.Y.Z release found")
    return tag[1:]


def notify() -> None:
    """Best effort only, never delay chat or perform installation."""
    if Path(sys.prefix) != TOOL or os.environ.get("ENTITY_NO_UPDATE_CHECK") == "1":
        return

    def check() -> None:
        try:
            with (ROOT / "last-check").open("a+") as stamp:
                fcntl.flock(stamp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                stamp.seek(0)
                if time.time() - float(stamp.read() or 0) < 86400:
                    return
                stamp.seek(0)
                stamp.truncate()
                stamp.write(str(time.time()))
            latest = _latest()
            if _key(latest) > _key(__version__):
                print(f"\nEntity {__version__} → {latest}: entity update ({REPO}/releases/tag/v{latest})",
                      file=sys.stderr)
        except (OSError, ValueError, RuntimeError) as exc:
            if os.environ.get("ENTITY_UPDATE_DEBUG") == "1":
                print(f"Update check skipped: {exc}", file=sys.stderr)

    threading.Thread(target=check, daemon=True).start()


def _release(version: str) -> tuple[str, str]:
    base = f"{REPO}/releases/download/v{version}"
    name = f"agentos-{version}-py3-none-any.whl"
    sums = _get(f"{base}/SHA256SUMS").decode().splitlines()
    expected = [line.split()[0] for line in sums if re.fullmatch(r"[a-f0-9]{64}  " + re.escape(name), line)]
    if len(expected) != 1:
        raise ValueError(f"No unique checksum for {name}")
    return f"{base}/{name}", expected[0]


def _wheel(version: str, directory: Path) -> str:
    url, checksum = _release(version)
    name = url.rsplit("/", 1)[1]
    data = _get(url, 32 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("Wheel checksum mismatch")
    path = directory / name
    path.write_bytes(data)
    return str(path)


def _snapshot(source: Path, target: Path) -> None:
    # SQLite backup includes committed WAL frames and does not copy stale sidecars.
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite integrity check failed")


_MIGRATE = """
from pathlib import Path
import sys
from entity.db import KernelDB
with KernelDB(Path(sys.argv[1])) as db:
    if db.conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
        raise ValueError('Database check failed')
"""


def _validate(version: str | None, database: Path) -> str:
    python = str(TOOL / "bin/python")
    output = subprocess.check_output(
        [python, "-I", "-m", "entity_adapters", "--version"], text=True, timeout=20
    ).strip()
    if not output.startswith("entity ") or (version and output != f"entity {version}"):
        raise RuntimeError(f"Unexpected installed version: {output}")
    subprocess.run([python, "-I", "-m", "entity_adapters", "update", "--help"], check=True,
                   stdout=subprocess.DEVNULL, timeout=20)
    if database.exists():
        subprocess.run([python, "-I", "-c", _MIGRATE, str(database)], check=True, timeout=120)
    return output


def _replace(home: Path, staging: Path, package: str | None, version: str | None, restore: bool) -> str:
    """Keep the old environment intact until the replacement passes its offline probe."""
    db = home / "runtime/kernel.sqlite"
    backup = staging / "backup"
    backup.mkdir(mode=0o700)
    (backup / "home").write_text(str(home))
    (backup / "version").write_text(__version__)
    if db.is_symlink():
        raise ValueError("Refusing to migrate a symlinked database")
    if db.exists():
        _snapshot(db, backup / "kernel.sqlite")
    if restore and not (PREVIOUS / "kernel.sqlite").is_file():
        raise ValueError("No previous database snapshot")
    if restore and not db.exists():
        raise ValueError("Cannot roll back a missing database")
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    env = dict(os.environ, UV_TOOL_DIR=str(TOOL.parent))
    bindir = Path(subprocess.check_output([uv, "tool", "dir", "--bin"], env=env, text=True).strip())
    links = [bindir / name for name in ("entity", "entity-ctl")]
    if not all(link.is_symlink() and link.resolve() == TOOL / "bin" / link.name for link in links):
        raise ValueError("Expected install.sh entry points; refusing to replace another installation")
    shutil.copytree(TOOL, backup / "agentos", symlinks=True)
    # Keep recovery data outside TemporaryDirectory if restoration itself fails.
    backup = backup.rename(ROOT / "pending")
    migrating = False
    try:
        if package:
            subprocess.run([uv, "tool", "install", "--no-config", "--python", "3.12", "--reinstall", package],
                           check=True, env=env, timeout=300)
        else:
            TOOL.rename(staging / "old")
            shutil.copytree(PREVIOUS / "agentos", TOOL, symlinks=True)
        migrating = db.exists()
        if restore:
            _snapshot(PREVIOUS / "kernel.sqlite", db)
        output = _validate(version, db)
        if not all(link.is_file() and link.resolve() == TOOL / "bin" / link.name for link in links):
            raise RuntimeError("Installed CLI entry points are missing")
        if PREVIOUS.exists():
            PREVIOUS.rename(staging / "retired")
        backup.rename(PREVIOUS)
    except BaseException:
        if TOOL.exists():
            TOOL.rename(staging / "failed")
        (backup / "agentos").rename(TOOL)
        for link in links:
            link.unlink(missing_ok=True)
            link.symlink_to(TOOL / "bin" / link.name)
        if (staging / "retired").exists():
            (staging / "retired").rename(PREVIOUS)
        if migrating:
            _snapshot(backup / "kernel.sqlite", db)
        backup.rename(staging / "restored")
        raise
    return output


def run(args: argparse.Namespace, home: Path) -> int:
    if (args.check and args.rollback) or (args.restore_db and not args.rollback):
        raise ValueError("Use --rollback alone or with --restore-db")
    version: str | None = None
    commit = ""
    if args.channel == "dev":
        info = json.loads(_get(f"{API}/commits/main", 4 * 1024 * 1024))
        commit = str(info.get("sha")) if isinstance(info, dict) else ""
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("Invalid main commit")
        print(f"Entity {__version__}; dev: {commit}")
    elif not args.rollback:
        version = args.version if args.version is not None else _latest()
        newer = _key(version) > _key(__version__)
        print(f"Entity {__version__}; target: {version} ({REPO}/releases/tag/v{version})")
        if args.version is None and not newer:
            print("Already up to date.")
            return 0
    if args.check:
        if version:
            print(f"Wheel SHA-256: {_release(version)[1]}")
        return 0
    if Path(sys.prefix) != TOOL or not (TOOL / "uv-receipt.toml").is_file():
        raise ValueError("Only the private install.sh installation can self-update")
    with (ROOT / "update.lock").open("a") as mutex, tempfile.TemporaryDirectory(dir=ROOT) as temp:
        fcntl.flock(mutex, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (ROOT / "pending").exists():
            raise RuntimeError(f"Interrupted update: inspect recovery data in {ROOT / 'pending'}")
        staging = Path(temp)
        package = None
        if args.rollback:
            if not PREVIOUS.exists() or (PREVIOUS / "home").read_text() != str(home):
                raise ValueError("No previous installation for this home")
            version = (PREVIOUS / "version").read_text()
        elif commit:
            package = f"agentos @ {REPO}/archive/{commit}.zip"
        elif version:
            package = _wheel(version, staging)
        lock = HomeRuntimeLock.acquire(home, owner="update")
        try:
            installed = _replace(home, staging, package, version, args.restore_db)
        except subprocess.SubprocessError as exc:
            raise RuntimeError(f"Update failed: {exc}") from exc
        finally:
            lock.release()
    print(f"Installed {installed}. Restart Entity.")
    return 0
