"""Offline recovery drills against synthetic nodes, including a committed WAL tail."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agentos.config import KernelConfig, init_agentos_home, mount_workbench
from agentos.daemon import HomeRuntimeLock
from agentos.db import KernelDB
from agentos.mmu import EpochMMU

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/continuity.py"
DB = "runtime/kernel.sqlite"
EPOCH = "runtime/active_epoch.json"
# Run the public CLI with no provider credentials. Fail even on attempted network or child I/O.
OFFLINE = """
import runpy, sys
from pathlib import Path
# Isolated Python deliberately ignores PYTHONPATH. Test the candidate, not an installed distribution.
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1] / "src"))
def guard(event, args):
    if event.startswith(('socket.', 'subprocess.', 'os.exec', 'os.system', 'os.posix_spawn')):
        raise AssertionError(event)
sys.addaudithook(guard)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def cli(*args: str | Path, fails: bool = False, setup: str = "") -> dict[str, object]:
    proc = subprocess.run([sys.executable, "-I", "-c", setup + OFFLINE, SCRIPT, *args], env={"LC_ALL": "C.UTF-8"},
                          capture_output=True, text=True, timeout=10)
    if fails:
        assert proc.returncode != 0 and "continuity:" in proc.stderr and "Traceback" not in proc.stderr, proc
        return {}
    assert proc.returncode == 0, proc.stderr
    return dict(json.loads(proc.stdout))


def contents(root: Path) -> dict[Path, bytes]:
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def node(tmp_path: Path) -> Path:
    home = init_agentos_home(tmp_path / "node").home
    lock = HomeRuntimeLock.acquire(home)
    try:
        with KernelDB(home / DB, home / "logs/ui_log.jsonl") as db:
            mmu = EpochMMU(KernelConfig.load(home), db)
            db.append_ui_log(sender="user", channel="cli", epoch_id=1, content="first")
            mmu.append_user_turn("first")
            mmu.rotate_epoch("new state")
            mmu.append_user_turn("последняя реплика")
            db.append_ui_log(sender="user", channel="cli", epoch_id=2, content="последняя реплика")
    finally:
        lock.release()
    return home


def test_drill_is_detached_preserves_context_and_cannot_replay(node: Path, tmp_path: Path) -> None:
    snapshot, drill = tmp_path / "copy", tmp_path / "drill"
    for key in ("demo", "other"):
        wb = tmp_path / key
        wb.mkdir()
        (wb / "workbench.toml").write_text(f'[workbench]\nid="{key}"\n[security]\nsecrets_dir="local/private"')
        (wb / "state.md").write_text(f"{key} draft")
        mount_workbench(node, wb)
    for rel in (".creds/key", "local/private/data", ".env.dev", ".git/config", ".runtime/store", "backup.key", "ref"):
        secret = tmp_path / "demo" / rel
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("never-publish")
    cfg = node / "kernel.toml"
    cfg.write_text(cfg.read_text().replace('enabled = false', 'enabled = true', 1)
                   .replace("env://AGENTOS_ROOT_API_KEY", f"file://{tmp_path / 'demo/ref'}")
                   .replace('base_url = ""', 'base_url = "https://never-publish.invalid"')
                   .replace('[security]', '[security]\ntrusted_local_workers=["demo"]\nbroker_skills=["demo/run"]'))
    (node / "identity/SOUL.md").write_text("next epoch only")
    task = node / "runtime/tasks/task_0001"
    task.mkdir()
    (task / "result.md").write_text("draft result")
    with KernelDB(node / DB) as db:
        db.set_meta("approval_hold", "never-publish")
        db.set_meta("telegram_pending_reply", "never-publish")
        eid = db.enqueue_inbox(priority=1, source="operator", event_type="message", payload="{}")
        db.queue_delivery(eid, "telegram:7", "do not send")
        db.enqueue_inbox(priority=0, source="operator", event_type="approve", payload="never-publish")
        pending = db.enqueue_inbox(priority=1, source="operator", event_type="spawn", payload="{}")
        with db.conn:
            db.conn.execute("UPDATE inbox_queue SET status='DISPATCHING' WHERE id=?", (pending,))
            db.conn.execute(
                "INSERT INTO proc_table(pid,auth_token,parent_epoch,workbench,profile,harness,state,sandbox_path,"
                "brief_path,max_tokens,max_cost_usd,deadline_at,harness_sid) "
                "VALUES('task_0001',?,2,'demo','p','h','BLOCKED_APPROVAL','','',1,1,'2099',?)",
                ("never-publish", "never-publish"),
            )
            db.conn.execute("INSERT INTO watches(workbench,root,path,context,baseline,interval,next_check,target) "
                            "VALUES('demo',?,'state.md','decision','old',10,0,'cli')", (str(tmp_path / "demo"),))
    before = contents(node)
    written = cli("snapshot", node, snapshot, "--workbench", "demo")
    assert contents(node) == before
    assert written["status"] == "written" and written["last_ui_id"] == 2
    assert all(b"never-publish" not in data for data in contents(snapshot).values())
    assert not (snapshot / "workbenches/other").exists()
    assert not (snapshot / "home/runtime/kernel.lock").exists()
    assert snapshot.stat().st_mode & 0o077 == 0
    frozen = contents(snapshot)
    # The original node and both mounts are now unavailable.
    for name in ("node", "demo", "other"):
        (tmp_path / name).rename(tmp_path / f"unavailable-{name}")
    assert cli("verify", snapshot)["status"] == "verified"
    drill.mkdir()
    report = cli("restore", snapshot, drill)
    assert report["status"] == "restored" and report["epoch_id"] == 2
    assert report["snapshot_id"] == written["snapshot_id"] == hashlib.sha256(frozen[Path("manifest.json")]).hexdigest()
    assert json.loads((drill / "recovery.json").read_text()) == report
    assert contents(snapshot) == frozen
    home = drill / "home"
    restored = KernelConfig.load(home)
    assert not restored.mounts and not restored.harnesses and not restored.telegram.enabled
    assert not restored.security.broker_skills and not restored.security.trusted_local_workers
    assert not restored.root.api_key_ref and not restored.telegram.bot_token_ref
    assert (drill / "workbenches/demo/state.md").read_text() == "demo draft"
    assert (home / "runtime/tasks/task_0001/result.md").read_text() == "draft result"
    for rel in (EPOCH, "identity/SOUL.md", "global/state.md", "logs/ui_log.jsonl", "logs/epochs/epoch_0001.jsonl"):
        assert (home / rel).read_bytes() == before[Path(rel)]
    with KernelDB(home / DB) as db:
        db.recover()
        assert not db.claim_pending_inbox() and db.current_epoch_id() == 2
        assert db.recent_ui_log(1)[0].content == "последняя реплика"
        assert not db.get_meta("approval_hold") and not db.get_meta("telegram_pending_reply")
        assert tuple(db.conn.execute("SELECT state,auth_token,harness_sid FROM proc_table").fetchone()) == (
            "INTERRUPTED", "", None)
        live = db.conn.execute("SELECT 1 FROM deliveries WHERE target='telegram:7' AND delivered_at IS NULL")
        assert not live.fetchone()
        assert not db.conn.execute("SELECT 1 FROM watches WHERE state IN ('WAITING','UNAVAILABLE')").fetchone()
        event = db.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (pending,)).fetchone()
        assert event[0] == "HELD:DISPATCHING"


def test_snapshot_requires_exclusive_owner_and_keeps_last_wal_commit(node: Path, tmp_path: Path) -> None:
    target = tmp_path / "snapshot"
    lock = HomeRuntimeLock.acquire(node, owner="service")
    try:
        before = contents(node)
        cli("snapshot", node, target, fails=True)
        assert not target.exists() and contents(node) == before
    finally:
        lock.release()
    with KernelDB(node / DB, node / "logs/ui_log.jsonl") as db:
        db.conn.execute("PRAGMA wal_autocheckpoint=0")
        entry = db.append_ui_log(sender="system_notice", channel="cli", epoch_id=2, content="WAL only")
        with closing(sqlite3.connect((node / DB).as_uri() + "?immutable=1", uri=True)) as stale:
            assert stale.execute("SELECT max(id) FROM ui_log").fetchone()[0] < entry.id
        before = contents(node)
        assert cli("snapshot", node, target)["last_ui_id"] == entry.id
        assert before == contents(node)
    assert not list((target / "home/runtime").glob("kernel.sqlite-*"))
    cli("restore", target, tmp_path / "drill")
    with KernelDB(tmp_path / "drill/home" / DB) as restored:
        assert restored.recent_ui_log(1)[0].content == "WAL only"


def test_detect_an_external_writer_ignoring_the_lock(node: Path, tmp_path: Path) -> None:
    race = """
import sys
from pathlib import Path
def race(event, args):
    if event == 'shutil.copyfile' and Path(args[0]).name == 'USER.md':
        Path(args[0]).with_name('SOUL.md').write_text('external change')
sys.addaudithook(race)
"""
    cli("snapshot", node, tmp_path / "snapshot", setup=race, fails=True)
    assert (node / "identity/SOUL.md").read_text() == "external change"
    assert not (tmp_path / "snapshot").exists()


@pytest.mark.parametrize("problem", ["identity", "epoch", "state", "mirror", "database", "link", "hardlink", "archive"])
def test_reject_incomplete_or_inconsistent_source(node: Path, tmp_path: Path, problem: str) -> None:
    if problem == "identity":
        (node / "identity/USER.md").unlink()
    elif problem == "epoch":
        with KernelDB(node / DB) as db:
            db.set_current_epoch_id(3)
    elif problem == "state":
        (node / "global/state.md").write_text("interrupted rotation")
    elif problem == "mirror":
        path = node / "logs/ui_log.jsonl"
        path.write_text(path.read_text().replace("first", "different"))
    elif problem == "database":
        (node / DB).write_bytes(b"not a database")
    elif problem == "archive":
        (node / "logs/epochs/epoch_0001.jsonl").unlink()
    else:
        src, dst = node / "identity/SOUL.md", node / "global/state.md"
        dst.unlink()
        if problem == "link":
            dst.symlink_to(src)
        else:
            os.link(src, dst)
    before = contents(tmp_path)
    cli("snapshot", node, tmp_path / "snapshot", fails=True)
    assert contents(tmp_path) == before and not (tmp_path / "snapshot").exists()


@pytest.mark.parametrize("problem", ["missing", "corrupt", "extra", "version", "link", "checksum"])
def test_never_publish_a_damaged_snapshot(node: Path, tmp_path: Path, problem: str) -> None:
    target, drill = tmp_path / "copy", tmp_path / "drill"
    cli("snapshot", node, target)
    if problem == "missing":
        (target / "home/identity/USER.md").unlink()
    elif problem == "corrupt":
        (target / "home" / DB).write_bytes(b"damaged")
    elif problem == "checksum":
        (target / "home/identity/SOUL.md").write_text("altered")
    elif problem == "extra":
        (target / "home/runtime/kernel.sqlite-wal").touch()
    elif problem == "link":
        (target / "home/identity/USER.md").unlink()
        (target / "home/identity/USER.md").symlink_to(node / "identity/USER.md")
    else:
        path = target / "manifest.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "format": 42}))
    cli("verify", target, fails=True)
    cli("restore", target, drill, fails=True)
    assert not drill.exists()


def test_original_format_without_engine_pins_remains_readable(node: Path, tmp_path: Path) -> None:
    target = tmp_path / "snapshot"
    cli("snapshot", node, target)
    path = target / "manifest.json"
    record = json.loads(path.read_bytes())
    assert record.pop("engine") and record["format"] == 2
    record["format"] = 1
    path.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    assert cli("verify", target)["format"] == 1
    assert cli("restore", target, tmp_path / "restored")["last_ui_id"] == 2


def test_integrity_alone_does_not_prove_context_can_be_restored(node: Path, tmp_path: Path) -> None:
    # A syntactically valid tail which the MMU would silently coerce to a blank user message.
    active = node / EPOCH
    data = json.loads(active.read_text())
    data["zone_c"].append({"role": "unknown"})
    active.write_text(json.dumps(data))
    target = tmp_path / "copy"
    cli("snapshot", node, target)
    assert cli("verify", target)["status"] == "verified"
    cli("restore", target, tmp_path / "drill", fails=True)
    assert not (tmp_path / "drill").exists()


def test_refuse_live_overlap_and_nonempty_destinations(node: Path, tmp_path: Path) -> None:
    target = tmp_path / "copy"
    cli("snapshot", node, target, "--workbench", "missing", fails=True)
    cli("snapshot", node, node / "child", fails=True)
    cli("snapshot", node, target)
    before = contents(tmp_path)
    cli("snapshot", node, target, fails=True)
    cli("restore", target, node, fails=True)
    cli("restore", target, node / "child", fails=True)
    cli("restore", target, target / "child", fails=True)
    assert contents(tmp_path) == before


def test_repeated_recovery_does_not_stack_quarantine_labels(node: Path, tmp_path: Path) -> None:
    with KernelDB(node / DB) as db:
        event = db.enqueue_inbox(priority=1, source="user", event_type="message", payload="held")
        reply = db.enqueue_inbox(priority=1, source="user", event_type="message", payload="reply")
        db.queue_delivery(reply, "cli", "response")
    for step in (1, 2):
        snap, drill = tmp_path / f"s{step}", tmp_path / f"d{step}"
        cli("snapshot", node, snap)
        cli("restore", snap, drill)
        node = drill / "home"
        lock = HomeRuntimeLock.acquire(node)
        lock.release()
        with KernelDB(node / DB) as db:
            status = db.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (event,)).fetchone()[0]
            assert status == "HELD:PENDING"
            assert db.conn.execute("SELECT target FROM deliveries").fetchone()[0] == "held:cli"
