"""Portable recovery with disposable RSA identities, real CMS and no installed engine at read time."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from test_continuity import cli

from agentos.config import KernelConfig, init_agentos_home, mount_workbench
from agentos.daemon import HomeRuntimeLock
from agentos.db import KernelDB
from agentos.mmu import EpochMMU

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/capsule.py"


def openssl(*args: str | Path, data: bytes = b"") -> bytes:
    binary = shutil.which("openssl")
    assert binary, "OpenSSL 3 is required for the capsule tests"
    return subprocess.run([binary, *args], input=data, capture_output=True, check=True, timeout=15).stdout


def keys(root: Path, label: str) -> tuple[Path, Path]:
    key, cert = root / f"{label}.key", root / f"{label}.crt"
    openssl("req", "-config", "/dev/null", "-x509", "-newkey", "rsa:2048", "-noenc", "-keyout", key, "-out", cert,
            "-subj", "/CN=offline-test", "-days", "1")
    return key, cert


def capsule(*args: str | Path, fails: bool = False, script: Path = SCRIPT) -> dict[str, str]:
    proc = subprocess.run([sys.executable, "-I", "-S", script, *args], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=15)
    if fails:
        assert proc.returncode != 0 and "capsule:" in proc.stderr and "Traceback" not in proc.stderr, proc
        return {}
    assert proc.returncode == 0, proc.stderr
    return dict(json.loads(proc.stdout))


@pytest.fixture
def pinned(tmp_path: Path) -> tuple[Path, str]:
    node = init_agentos_home(tmp_path / "node").home
    wb = tmp_path / "demo"
    (wb / "skills/note").mkdir(parents=True)
    (wb / "skills/note/SKILL.md").write_text("draft skill")
    (wb / "workbench.toml").write_text('[workbench]\nid="demo"\n')
    (wb / ".creds").mkdir()
    (wb / ".creds/credential").write_text("not-in-archive")
    mount_workbench(node, wb)
    lock = HomeRuntimeLock.acquire(node)
    try:
        with KernelDB(node / "runtime/kernel.sqlite", node / "logs/ui_log.jsonl") as db:
            mmu = EpochMMU(KernelConfig.load(node), db)
            db.append_ui_log(sender="user", channel="cli", epoch_id=1, content="первичный эпизод")
            mmu.append_user_turn("первичный эпизод")
    finally:
        lock.release()
    (node / "memory").mkdir()
    (node / "memory/episodes.jsonl").write_text('{"id":"e1","ui_log_id":1}\n')
    snapshot = tmp_path / "snapshot"
    pin = cli("snapshot", node, snapshot, "--workbench", "demo")["snapshot_id"]
    return snapshot, str(pin)


def test_read_detached_capsule_without_agentos_and_drill_with_included_source(
    tmp_path: Path, pinned: tuple[Path, str],
) -> None:
    source, pin = pinned
    key, cert = keys(tmp_path, "owner")
    sealed, dest = tmp_path / "copy.cms", tmp_path / "opened"
    receipt = capsule("pack", source, sealed, "--cert", cert, "--snapshot-id", pin)
    assert receipt["snapshot_id"] == pin and receipt["status"] == "sealed"
    assert receipt["sha256"] == hashlib.sha256(sealed.read_bytes()).hexdigest()
    assert b"RECOVERY.md" not in sealed.read_bytes() and sealed.stat().st_mode & 0o077 == 0
    # The manual recovery path only needs OpenSSL, gzip/tar and SHA-256.
    raw = openssl("cms", "-decrypt", "-binary", "-inform", "DER", "-in", sealed, "-inkey", key)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        inventory = tar.extractfile("checksums.sha256")
        assert inventory is not None
        for line in inventory.read().decode().splitlines():
            expected, name = line.split("  ", 1)
            entry_file = tar.extractfile(name)
            assert entry_file and hashlib.sha256(entry_file.read()).hexdigest() == expected
    for folder in (source, tmp_path / "node", tmp_path / "demo"):
        folder.rename(folder.with_suffix(".offline"))
    reader = tmp_path / "reader.py"
    shutil.copyfile(SCRIPT, reader)
    result = capsule("unpack", sealed, dest, "--sha256", receipt["sha256"], "--key", key, script=reader)
    assert result["snapshot_id"] == pin and result["status"] == "unpacked"
    assert dest.stat().st_mode & 0o077 == 0
    assert json.loads((dest / "manifest.json").read_bytes())["version"] == 1
    assert (dest / "RECOVERY.md").is_file() and (dest / "checksums.sha256").is_file()
    for path in dest.rglob("*"):
        if path.is_file():
            assert b"not-in-archive" not in path.read_bytes() and key.read_bytes() not in path.read_bytes()
            assert path.stat().st_mode & 0o177 == 0
    home = dest / "snapshot/home"
    episode = json.loads((home / "memory/episodes.jsonl").read_text())
    entry = json.loads((home / "logs/ui_log.jsonl").read_text())
    assert entry["id"] == episode["ui_log_id"] and entry["content"] == "первичный эпизод"
    assert (dest / "snapshot/workbenches/demo/skills/note/SKILL.md").read_text() == "draft skill"
    for module in (ROOT / "src").rglob("*.py"):
        assert (dest / "engine" / module.relative_to(ROOT)).read_bytes() == module.read_bytes()
    run = subprocess.run([sys.executable, "-S", "engine/scripts/continuity.py", "restore", "snapshot", "drill"],
                         cwd=dest, env={"PYTHONPATH": "engine/src", "LC_ALL": "C.UTF-8"}, text=True,
                         capture_output=True, timeout=15)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["snapshot_id"] == pin
    restored = dest / "drill" / "home"
    assert (restored / "logs/ui_log.jsonl").read_bytes() == (home / "logs/ui_log.jsonl").read_bytes()


def test_wrong_key_bad_tag_and_changed_envelope_publish_nothing(tmp_path: Path, pinned: tuple[Path, str]) -> None:
    source, pin = pinned
    key, cert = keys(tmp_path, "owner")
    wrong, _ = keys(tmp_path, "other")
    sealed, out = tmp_path / "copy.cms", tmp_path / "out"
    sha = capsule("pack", source, sealed, "--cert", cert, "--snapshot-id", pin)["sha256"]
    capsule("unpack", sealed, out, "--sha256", sha, "--key", wrong, fails=True)
    data = sealed.read_bytes()
    sealed.write_bytes(data + b"extra")
    capsule("unpack", sealed, out, "--sha256", sha, "--key", key, fails=True)
    # Even with a new outer digest, a corrupt GCM tag must prevent extraction.
    sealed.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    sha = hashlib.sha256(sealed.read_bytes()).hexdigest()
    capsule("unpack", sealed, out, "--sha256", sha, "--key", key, fails=True)
    assert not out.exists()


def test_cannot_package_unpinned_or_modified_files(tmp_path: Path, pinned: tuple[Path, str]) -> None:
    source, pin = pinned
    _, cert = keys(tmp_path, "owner")
    dest = tmp_path / "copy.cms"
    capsule("pack", source, dest, "--cert", cert, "--snapshot-id", "0" * 64, fails=True)
    (source / "home/identity/SOUL.md").write_text("changed")
    capsule("pack", source, dest, "--cert", cert, "--snapshot-id", pin, fails=True)
    assert not dest.exists()


def test_snapshot_from_a_different_engine_build_cannot_be_sealed(tmp_path: Path, pinned: tuple[Path, str]) -> None:
    source, _ = pinned
    _, cert = keys(tmp_path, "owner")
    path = source / "manifest.json"
    record = json.loads(path.read_bytes())
    record["engine"]["src/agentos/db.py"] = "0" * 64
    path.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    pin = hashlib.sha256(path.read_bytes()).hexdigest()
    cli("verify", source, fails=True)
    capsule("pack", source, tmp_path / "copy.cms", "--cert", cert, "--snapshot-id", pin, fails=True)
    assert not (tmp_path / "copy.cms").exists()


def test_authenticated_archive_cannot_write_outside_drill(tmp_path: Path) -> None:
    key, cert = keys(tmp_path, "owner")
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        tar.addfile(tarfile.TarInfo("../outside"))
    data = openssl("cms", "-encrypt", "-binary", "-outform", "DER", "-aes-256-gcm", "-recip", cert,
                   data=stream.getvalue())
    sealed = tmp_path / "unsafe.cms"
    sealed.write_bytes(data)
    capsule("unpack", sealed, tmp_path / "out", "--sha256", hashlib.sha256(data).hexdigest(), "--key", key, fails=True)
    assert not (tmp_path / "outside").exists() and not (tmp_path / "out").exists()
