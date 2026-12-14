"""Private cold snapshots and detached recovery drills. Never start the node or load credentials."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict
from itertools import zip_longest
from pathlib import Path

import agentos
import agentos_adapters
from agentos import __version__, artifacts
from agentos.config import SUPPORTED_ROOT_PROVIDERS, KernelConfig, WorkbenchManifest
from agentos.daemon import HomeRuntimeLock
from agentos.db import KernelDB, utc_now_iso
from agentos.mmu import EpochMMU
from agentos_adapters.memory import read_history

DB = Path("runtime/kernel.sqlite")
WAL = Path("runtime/kernel.sqlite-wal")
EPOCH = Path("runtime/active_epoch.json")
MIRROR = Path("logs/ui_log.jsonl")
REQUIRED = ("identity/SOUL.md", "identity/USER.md", "index.md", "global/state.md", EPOCH)
PRIVATE = {".git", ".creds", ".runtime", ".ssh", ".gnupg", ".aws", ".config", "__pycache__", "mission.token",
           "continuity.toml", "triggers.toml", "continuity.json", "continuity.id", "aos-target"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def regular(path: Path) -> os.stat_result:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Links and special files not allowed: {path.name}")
    return info


def files(root: Path, excluded: set[Path] | None = None) -> Iterator[Path]:
    """Never traverse links. Only the source walk filters private files; verify sees everything."""
    require(stat.S_ISDIR(root.lstat().st_mode), f"Expected a directory: {root.name}")
    for path in sorted(root.iterdir()):
        if excluded is not None and (path in excluded or path.name in PRIVATE or path.name.startswith(".env")
                                     or path.suffix.lower() in {".key", ".pem", ".p12", ".agekey", ".cms"}):
            continue
        if stat.S_ISDIR(path.lstat().st_mode):
            yield from files(path, excluded)
        else:
            regular(path)
            yield path


@contextmanager
def staging(destination: Path, *sources: Path) -> Iterator[Path]:
    require(not destination.is_symlink(), "Destination must not be a link")
    target = destination.resolve()
    for source in (*sources, Path(__file__).resolve().parents[1]):
        require(not target.is_relative_to(source), "Destination overlaps a source or the engine")
    for parent in target.parents:
        require(not any((parent / marker).exists() for marker in ("kernel.toml", "workbench.toml", ".git")),
                "Use a private destination outside nodes, workbenches and repositories")
    require(not target.exists() or (target.is_dir() and not any(target.iterdir())), "Destination must be empty")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".continuity-") as temp:
        yield Path(temp)
        # POSIX rename refuses a nonempty directory even if it appeared during the drill.
        os.rename(temp, target)


def node_config(cfg: KernelConfig) -> str:
    # Allowlist inert settings. Never persist URLs, key references, CLI arguments, mounts or grants.
    root = cfg.root
    return (f"[node]\nname = {json.dumps(cfg.node.name, ensure_ascii=False)}\n"
            '[channels.telegram]\nenabled = false\nbot_token_ref = ""\n'
            f'[root]\nprovider = "{root.provider}"\nmodel = {json.dumps(root.model, ensure_ascii=False)}\n'
            'api_key_ref = ""\n'
            f"context_window_tokens = {root.context_window_tokens}\nmax_output_tokens = {root.max_output_tokens}\n"
            f"cache_ttl_minutes = {root.cache_ttl_minutes}\nui_tail_messages = {root.ui_tail_messages}\n"
            f"rotate_soft_pct = {root.rotate_soft_pct}\nrotate_hard_oom_pct = {root.rotate_hard_oom_pct}\n"
            f"[supervisor]\nmax_concurrent_workers = {cfg.supervisor.max_concurrent_workers}\n"
            f"max_spawn_depth = {cfg.supervisor.max_spawn_depth}\n")


def credentials(cfg: KernelConfig) -> set[Path]:
    refs = (cfg.root.api_key_ref.strip(), cfg.telegram.bot_token_ref.strip())
    return {Path(ref.removeprefix("file://")).expanduser().resolve() for ref in refs if ref.startswith("file://")}


def plan(home: Path, selected: Sequence[str]) -> tuple[dict[Path, Path | str], dict[Path, tuple[int, ...]]]:
    """Map private output names to source files or generated text. Fingerprint even non-copied inputs."""
    stamps: dict[Path, tuple[int, ...]] = {}

    def track(path: Path) -> Path:
        s = regular(path)
        stamps[path] = s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns
        return path

    for name in ("identity", "global", "logs", "runtime"):
        require(stat.S_ISDIR((home / name).lstat().st_mode), f"Invalid node directory: {name}")
    for rel in ("runtime/kernel.lock", "kernel.toml", DB):
        track(home / rel)
    if (home / WAL).exists():
        track(home / WAL)
    require(not (home / "runtime/kernel.sqlite-journal").exists(), "Unresolved SQLite rollback journal")
    cfg = KernelConfig.load(home)
    excluded = credentials(cfg)
    out: dict[Path, Path | str] = {Path("home/kernel.toml"): node_config(cfg)}
    for rel in (*REQUIRED, MIRROR):
        path = home / rel
        if rel != MIRROR or path.exists():
            require(path not in excluded, "Credential overlaps required node data")
            out[Path("home") / rel] = track(path)
    for name in ("logs/epochs", "memory", "runtime/staging", "identity/history"):
        if (home / name).exists():
            for path in files(home / name, excluded):
                out[Path("home") / path.relative_to(home)] = track(path)
    tasks = home / "runtime/tasks"
    require(stat.S_ISDIR(tasks.lstat().st_mode), "Invalid task directory")
    for task in tasks.iterdir():
        require(stat.S_ISDIR(task.lstat().st_mode), "Invalid task")
        for name in ("brief.md", "inbox.md", "result.md", "trace.jsonl"):
            path = task / name
            if path.exists() and path not in excluded:
                out[Path("home") / path.relative_to(home)] = track(path)
    for key in selected:
        require(key in cfg.mounts, "Unknown workbench")
        root = cfg.mounts[key]
        track(root / "workbench.toml")
        wb = WorkbenchManifest.load(root)
        require(wb.id == key, "Mounted workbench identity changed")
        base = Path("workbenches") / key
        out[base / "workbench.toml"] = f'[workbench]\nid = "{key}"\nname = {json.dumps(wb.name, ensure_ascii=False)}\n'
        for path in files(root, excluded | {root / wb.secrets_dir, root / "workbench.toml"}):
            out[base / path.relative_to(root)] = track(path)
    return out, stamps


def check_sqlite(db: sqlite3.Connection) -> None:
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed")
    require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "Broken SQLite references")


def model_sources(db: sqlite3.Connection) -> list[tuple[str, str]]:
    """Unclassified assistant messages still need their original model after recovery."""
    rows = db.execute("SELECT m.key,m.value FROM ui_log u JOIN kernel_meta m ON m.key='model:'||u.id "
                      "WHERE u.sender='assistant'")
    return [(key, value) for key, value in rows if isinstance(value, str)
            and value.partition("/")[0] in SUPPORTED_ROOT_PROVIDERS
            and re.fullmatch(r"[a-z_]+/[a-zA-Z0-9._:/@+-]{1,255}", value)]


def database(home: Path, target: Path, live: sqlite3.Connection | None = None) -> None:
    # Only under the owner lock. SQLite readers may write to -shm even with mode=ro.
    # Recover a residual WAL on a private pair; never open the live files in write mode.
    with tempfile.TemporaryDirectory(dir=target.parent) as temp, closing(sqlite3.connect("")) as db:
        if live is not None:
            require(not live.in_transaction, "Finish writes before live capture")
            live.backup(db)
            check_sqlite(db)
        else:
            source = home / DB
            options = "?mode=ro&immutable=1"
            if (home / WAL).exists():
                source = Path(temp) / DB.name
                shutil.copyfile(home / DB, source)
                shutil.copyfile(home / WAL, Path(temp) / WAL.name)
                options = "?mode=ro"
            with closing(sqlite3.connect(source.as_uri() + options, uri=True)) as raw:
                check_sqlite(raw)
                raw.backup(db)
        # Quarantine uncertain operations without fabricating a successful delivery or reissuing a grant.
        with db:
            require(not db.execute("SELECT 1 FROM kernel_meta WHERE key='rotation_in_progress' AND value!=''")
                    .fetchone(), "Incomplete rotation")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='operations'").fetchone():
                db.execute("UPDATE operations SET status='unknown' WHERE status='intent'")
                db.execute("UPDATE runs SET status='interrupted' WHERE status='running'")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='charges'").fetchone():
                db.execute("UPDATE charges SET state='held' WHERE state IN ('sent','reserved')")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_grams'").fetchone():
                db.execute("DELETE FROM memory_grams")
            db.execute("DELETE FROM memory_chunks")
            db.execute("INSERT INTO memory_fts(memory_fts) VALUES('rebuild')")
            models = model_sources(db)
            db.execute("DELETE FROM kernel_meta WHERE key NOT IN ('current_epoch_id','telegram_update_offset',"
                       "'telegram_owner')")
            db.executemany("INSERT INTO kernel_meta(key,value) VALUES(?,?)", models)
            db.execute("UPDATE proc_table SET auth_token='',harness_sid=NULL,verifier_cmd=NULL,"
                       "sandbox_path='',brief_path='',result_path=NULL,"
                       "state=CASE WHEN state IN ('DONE','FAILED','KILLED') THEN state ELSE 'INTERRUPTED' END")
            db.execute("UPDATE inbox_queue SET status='HELD:'||status WHERE status!='DONE' "
                       "AND status NOT GLOB 'HELD:*'")
            db.execute("UPDATE inbox_queue SET payload='' WHERE event_type IN ('approve','resume')")
            db.execute("UPDATE deliveries SET target='held:'||target WHERE delivered_at IS NULL "
                       "AND target NOT GLOB 'held:*' AND target NOT GLOB 'cancelled:*'")
            db.execute("UPDATE watches SET root='',state=CASE WHEN state IN ('WAITING','UNAVAILABLE') "
                       "THEN 'HELD:'||state ELSE state END")
        # A logical rebuild also removes deleted credentials from freelist pages.
        db.execute("VACUUM INTO ?", (str(target),))


def history(home: Path) -> tuple[int, int]:
    with closing(sqlite3.connect((home / DB).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        check_sqlite(db)
        unsafe = db.execute(
            "SELECT 1 FROM proc_table WHERE auth_token!='' OR harness_sid IS NOT NULL OR verifier_cmd IS NOT NULL "
            "OR state NOT IN ('INTERRUPTED','DONE','FAILED','KILLED') "
            "UNION ALL SELECT 1 FROM inbox_queue WHERE status NOT LIKE 'HELD:%' "
            "AND status!='DONE' UNION ALL SELECT 1 FROM deliveries WHERE delivered_at IS NULL "
            "AND target NOT LIKE 'held:%' AND target NOT LIKE 'cancelled:%' "
            "UNION ALL SELECT 1 FROM watches WHERE state IN ('WAITING','UNAVAILABLE')"
        ).fetchone()
        require(unsafe is None, "Snapshot retains credentials or live operations")
        extra = db.execute("SELECT COUNT(*) FROM kernel_meta WHERE key NOT IN ('current_epoch_id','telegram_owner',"
                           "'telegram_update_offset')").fetchone()[0]
        require(extra == len(model_sources(db)), "Unexpected metadata or unbound model provenance")
        row = db.execute("SELECT value FROM kernel_meta WHERE key='current_epoch_id'").fetchone()
        require(row is not None and int(row[0]) > 0, "Missing current epoch")
        epoch = int(row[0])
        permitted = {path for path, portable in artifacts.inventory(db, home).items() if portable}
        actual = {p for p in (home / "runtime/tasks").glob("*/artifacts/**/*") if p.is_file()}
        require(actual == permitted, "Undeclared or missing artifact")
        read_history(home, db)
        db.row_factory = sqlite3.Row
        last = 0
        with (home / MIRROR).open(encoding="utf-8") as mirror:
            for entry, line in zip_longest(db.execute("SELECT * FROM ui_log ORDER BY id"), mirror):
                require(entry is not None and line is not None and dict(entry) == json.loads(line)
                        and 0 < entry["epoch_id"] <= epoch, "History and SQLite disagree")
                last = entry["id"]
        seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='ui_log'").fetchone()
        require(last == (seq[0] if seq else 0), "Missing committed history tail")
    active = json.loads((home / EPOCH).read_bytes())
    state = (home / "global/state.md").read_text(encoding="utf-8").strip()
    prefix = f'<epoch_snapshot epoch="{epoch}">\n{state}\n</epoch_snapshot>'
    require(isinstance(active, dict) and active.get("epoch_id") == epoch and isinstance(active.get("zone_c"), list)
            and isinstance(active.get("zone_a"), str) and bool(active["zone_a"])
            and isinstance(active.get("zone_b"), str) and active["zone_b"].startswith(prefix),
            "Active epoch, global state and SQLite disagree")
    archives = list((home / "logs/epochs").glob("*.jsonl"))
    require(len(archives) == epoch - 1, "Missing or unexpected epoch archive")
    for number in range(1, epoch):
        with (home / f"logs/epochs/epoch_{number:04d}.jsonl").open(encoding="utf-8") as stream:
            header = json.loads(stream.readline())
            require(isinstance(header, dict) and header.get("type") == "epoch_meta"
                    and header.get("epoch_id") == number and isinstance(header.get("zone_b_snapshot"), str)
                    and hashlib.sha256(header["zone_b_snapshot"].encode()).hexdigest() == header.get("zone_b_sha256"),
                    "Mismatched epoch archive")
            for seq, line in enumerate(stream):
                turn = json.loads(line)
                require(isinstance(turn, dict) and turn.get("type") == "turn" and turn.get("seq") == seq,
                        "Invalid archived turn")
    return epoch, last


def engine_files() -> dict[str, str]:
    # Pin the actual installed modules, not just a release number or arbitrary checkout contents.
    hashes = {}
    for package, names in (
        (agentos, "__init__ __main__ artifacts cli config ctl daemon db guard llm meter mmu model "
                  "procmgr sandbox telegram watch"),
        (agentos_adapters, "__init__ cli http memory operator tasks telegram"),
    ):
        if not package.__file__:
            raise ValueError("Missing engine source")
        for name in names.split():
            path = Path(package.__file__).with_name(f"{name}.py")
            hashes[f"src/{package.__name__}/{path.name}"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def manifest(root: Path, version: int) -> dict[str, object]:
    hashes = {}
    for path in files(root):
        if path != root / "manifest.json":
            with path.open("rb") as stream:
                hashes[str(path.relative_to(root))] = hashlib.file_digest(stream, "sha256").hexdigest()
    required = {f"home/{name}" for name in (*REQUIRED, DB, MIRROR, "kernel.toml")}
    require(required <= hashes.keys() and not any(p.startswith(f"home/{DB}-") for p in hashes), "Incomplete snapshot")
    home = root / "home"
    require((home / "kernel.toml").read_text(encoding="utf-8") == node_config(KernelConfig.load(home)),
            "Unsafe node config")
    epoch, last = history(home)
    record: dict[str, object] = {"format": version, "agentos": __version__, "epoch_id": epoch, "last_ui_id": last,
                                 "files": hashes}
    if version == 2:
        record["engine"] = engine_files()
    return record


def read_manifest(root: Path) -> bytes:
    # Reject an accidental live home before walking or copying any of its contents.
    path = root / "manifest.json"
    regular(path)
    encoded = path.read_bytes()
    data = json.loads(encoded)
    require(isinstance(data, dict) and data.get("format") in (1, 2) and data.get("agentos") == __version__,
            "Unsupported snapshot or engine version")
    return encoded


def report(root: Path, expected: bytes | None = None) -> dict[str, object]:
    record = manifest(root, 2 if expected is None else int(json.loads(expected)["format"]))
    encoded = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
    if expected is None:
        (root / "manifest.json").write_bytes(encoded)
    else:
        require(expected == encoded, "Snapshot file set or checksum mismatch")
    record.pop("files")
    record.pop("engine", None)
    status = "written" if expected is None else "verified"
    return {**record, "snapshot_id": hashlib.sha256(encoded).hexdigest(), "status": status, "at": utc_now_iso()}


def prepare_copy(home: Path) -> None:
    """Only on an operator-supplied duplicate of a stopped node. Never infer quiescence from a missing lock."""
    home = home.resolve()
    regular(home / DB)
    regular(home / EPOCH)
    for folder in ("runtime", "logs"):
        require((home / folder).resolve() == home / folder, "Unsafe copy")
    lock = HomeRuntimeLock.acquire(home, owner="cold-copy")
    try:
        with KernelDB(home / DB, home / MIRROR) as db:
            require(not db.get_meta("rotation_in_progress"), "Incomplete rotation")
            db.repair_mirror()
    finally:
        lock.release()


def snapshot(home: Path, target: Path, selected: Sequence[str]) -> dict[str, object]:
    home = home.resolve()
    lock_path = home / "runtime/kernel.lock"
    regular(lock_path)
    # Same flock as HomeRuntimeLock, but do not rewrite the last owner's metadata on a cold node.
    with lock_path.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Live owner: stop the service and all writers before taking a cold snapshot") from None
        return _capture(home, target, selected)


def _capture(home: Path, target: Path, selected: Sequence[str],
             live: sqlite3.Connection | None = None) -> dict[str, object]:
    """Only at an owner-loop safe point or under the cold flock. Fail on any input drift."""
    inputs, stamps = plan(home, selected)
    with staging(target, home, *KernelConfig.load(home).mounts.values()) as root:
        for name, src in inputs.items():
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(src, Path):
                shutil.copyfile(src, dest)
            else:
                dest.write_text(src, encoding="utf-8")
        # A node with no turns has not created its JSONL mirror yet.
        (root / "home/logs").mkdir(exist_ok=True)
        (root / "home" / MIRROR).touch(exist_ok=True)
        copy = root / "home" / DB
        database(home, copy, live)
        # Query the frozen database: even a read-only connection can create a WAL on the source.
        with closing(sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            excluded = credentials(KernelConfig.load(home))
            for path, portable in artifacts.inventory(reader, home).items():
                if portable:
                    require(path not in excluded, "Credential overlaps declared output")
                    dest = root / "home" / path.relative_to(home)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(artifacts.read(path))
        require(plan(home, selected) == (inputs, stamps), "Source changed during snapshot")
        return report(root)


def restore(source: Path, destination: Path) -> dict[str, object]:
    expected = read_manifest(source)
    with staging(destination, source.resolve()) as root:
        # Derive paths from actual regular files, never from untrusted manifest strings.
        for path in files(source):
            if path != source / "manifest.json":
                target = root / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        receipt = report(root, expected)
        (root / "home/runtime/tasks").mkdir(mode=0o700, exist_ok=True)
        home = root / "home"
        config = KernelConfig.load(home)
        active = json.loads((home / EPOCH).read_bytes())
        # No KernelRuntime, recovery pump, transports or tools. MMU may close dangling calls as interrupted.
        with KernelDB(home / DB, initialize=False) as db:
            request = EpochMMU(config, db).build_request(())
            messages = [asdict(m) for m in request.messages[:len(active["zone_c"])]]
            require((request.zone_a, request.zone_b) == (active["zone_a"], active["zone_b"])
                    and json.loads(json.dumps(messages)) == active["zone_c"], "Context did not round-trip")
        receipt.update(status="restored", at=utc_now_iso())
        (root / "recovery.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return receipt


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="continuity", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    cold = commands.add_parser("prepare-copy", help="Migrate and reconcile only a stopped disposable duplicate")
    cold.add_argument("--stopped-copy", type=Path, required=True)
    save = commands.add_parser("snapshot", help="Capture a stopped node outside its home and mounts")
    save.add_argument("home", type=Path)
    save.add_argument("destination", type=Path)
    save.add_argument("--workbench", action="append", default=[], metavar="ID")
    commands.add_parser("verify", help="Check a private snapshot in place").add_argument("source", type=Path)
    drill = commands.add_parser("restore", help="Test recovery into a new or empty directory")
    drill.add_argument("source", type=Path)
    drill.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "prepare-copy":
            prepare_copy(args.stopped_copy)
            print("Copy prepared. Snapshot and restore still required.")
            return
        if args.action == "snapshot":
            result = snapshot(args.home, args.destination, args.workbench)
        elif args.action == "verify":
            result = report(args.source, read_manifest(args.source))
        else:
            result = restore(args.source, args.destination)
    except (ValueError, OSError, sqlite3.Error, TypeError, OverflowError, KeyError, AttributeError) as exc:
        parser.exit(1, f"continuity: {exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
