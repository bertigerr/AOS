"""Offline operator update checks; isolate both the tool prefix and the assistant home."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from entity.daemon import HomeRuntimeLock
from entity_adapters import updater as u
from entity_adapters.cli import main


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tool = tmp_path / "tools/agentos"
    monkeypatch.setattr(u, "ROOT", tmp_path)
    monkeypatch.setattr(u, "TOOL", tool)
    monkeypatch.setattr(u, "PREVIOUS", tmp_path / "previous")
    monkeypatch.setattr(sys, "prefix", str(tool))
    (tool / "bin").mkdir(parents=True)
    (tool / "uv-receipt.toml").touch()
    (tmp_path / "bin").mkdir()
    for name in ("entity", "entity-ctl"):
        (tool / "bin" / name).write_text("old")
        (tmp_path / "bin" / name).symlink_to(tool / "bin" / name)
    home = tmp_path / "home"
    (home / "runtime").mkdir(parents=True)
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    with closing(sqlite3.connect(home / "runtime/kernel.sqlite")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA user_version=1")

    def download(url: str, *args: int) -> bytes:
        if url.endswith("/latest"):
            return b'{"tag_name":"v1.0.0"}'
        if url.endswith("SHA256SUMS"):
            return f"{hashlib.sha256(b'new').hexdigest()}  agentos-1.0.0-py3-none-any.whl\n".encode()
        if url.endswith("/commits/main"):
            return json.dumps({"sha": "f" * 40}).encode()
        assert url.endswith("/v1.0.0/agentos-1.0.0-py3-none-any.whl")
        return b"new"

    def install(argv: list[str], **kwargs: Any) -> None:
        assert argv[1:3] == ["tool", "install"] and kwargs["check"]
        if argv[-1].startswith("agentos @"):
            assert argv[-1] == f"agentos @ {u.REPO}/archive/{'f' * 40}.zip"
        else:
            assert Path(argv[-1]).read_bytes() == b"new"
        (tool / "bin/entity").write_text("new")

    monkeypatch.setattr(u, "__version__", "0.9.0")
    monkeypatch.setattr(u, "_get", download)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: str(tmp_path / "bin"))
    monkeypatch.setattr(subprocess, "run", install)
    monkeypatch.setattr(u, "_validate", lambda version, db: f"entity {version}")
    return home


def test_notice_once_per_day(
    managed: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []

    def latest() -> str:
        calls.append("check")
        return "99.0.0"

    monkeypatch.setattr(u, "_latest", latest)
    monkeypatch.setattr(threading.Thread, "start", threading.Thread.run)
    monkeypatch.setenv("ENTITY_NO_UPDATE_CHECK", "1")
    u.notify()
    assert not calls
    monkeypatch.delenv("ENTITY_NO_UPDATE_CHECK")
    u.notify()
    u.notify()
    assert calls == ["check"]
    assert "entity update" in capsys.readouterr().err
    (u.ROOT / "last-check").write_text("0")
    u.notify()
    assert calls == ["check", "check"]


def test_check_only_and_version_order(managed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert u._key("1.0.0rc10") < u._key("1.0.0") < u._key("1.0.10")
    assert main(["update", "--check"]) == 0
    assert main(["update", "--version", "../bad"]) == 1
    assert main(["update", "--restore-db"]) == 1
    monkeypatch.setattr(u, "__version__", "2.0.0")
    assert main(["update"]) == 0
    assert not u.PREVIOUS.exists()
    assert not (managed / "runtime/kernel.lock").exists()


def test_reject_bad_checksum_and_busy_home(managed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = HomeRuntimeLock.acquire(managed)
    try:
        assert main(["update"]) == 1
    finally:
        lock.release()
    original = u._get
    monkeypatch.setattr(u, "_get", lambda url, *args: b"tampered" if url.endswith(".whl") else original(url, *args))
    assert main(["update"]) == 1
    assert (u.TOOL / "bin/entity").read_text() == "old"
    assert not u.PREVIOUS.exists()


@pytest.mark.parametrize("restore", [False, True])
def test_offline_rollback(managed: Path, restore: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["update", "--channel", "dev"] if restore else ["update", "--version", "1.0.0"]) == 0
    assert (u.TOOL / "bin/entity").read_text() == "new"
    monkeypatch.setattr(u, "_get", lambda *a: pytest.fail("rollback reached network"))
    assert main(["update", "--rollback", "--home", str(managed / "other")]) == 1
    database = managed / "runtime/kernel.sqlite"
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA user_version=2")
    assert main(["update", "--rollback"] + (["--restore-db"] if restore else [])) == 0
    assert (u.TOOL / "bin/entity").read_text() == "old"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == (1 if restore else 2)


def test_failed_migration_restores_tool_and_wal(managed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(version: str, database: Path) -> None:
        with closing(sqlite3.connect(database)) as db:
            db.execute("PRAGMA user_version=3")
        raise RuntimeError("failed migration")

    monkeypatch.setattr(u, "_validate", fail)
    with closing(sqlite3.connect(managed / "runtime/kernel.sqlite")) as db:
        db.execute("PRAGMA user_version=2")
        assert main(["update"]) == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    assert (u.ROOT / "bin/entity").read_text() == "old"
    assert not (u.ROOT / "pending").exists()
