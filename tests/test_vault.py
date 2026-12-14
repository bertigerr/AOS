"""Encrypted, versioned copies with independent media and an in-memory HTTPS object fixture."""
from __future__ import annotations

import http.client
import shutil
import time
import tomllib
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from test_capsule import keys
from test_continuity import node as node

from agentos.daemon import KernelRuntime
from scripts import capsule, continuity
from scripts.vault import MONTH, Vault, kept


@pytest.fixture
def vault(node: Path, tmp_path: Path) -> Vault:
    key, cert = keys(tmp_path, "recover")
    token = tmp_path / "auth"
    token.write_text("test-only")
    token.chmod(0o600)
    config = node / "continuity.toml"
    config.write_text(f"""
certificate="{cert}"
key="{key}"
[targets.disk]
kind="local"
directory="{tmp_path}/disk"
[targets.usb]
kind="removable"
directory="{tmp_path}/usb"
[targets.cold]
kind="offsite"
url="https://objects.invalid/private"
token_file="{token}"
""")
    config.chmod(0o600)
    vault = Vault(node, enroll=True)
    (tmp_path / "disk").mkdir()
    (tmp_path / "disk/aos-target").write_text(vault.targets["disk"].marker)
    return vault


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, vault: Vault) -> dict[str, bytes]:
    objects = {"/private/aos-target": vault.targets["cold"].marker.encode()}

    class Http:
        def __init__(self, host: str, port: int | None, timeout: int) -> None:
            assert host == "objects.invalid" and port is None and timeout == 30
            self.status = 200
            self.offset = 0

        def request(self, method: str, path: str, body: BinaryIO | None = None,
                    headers: dict[str, str] | None = None) -> None:
            assert headers and headers["Authorization"] == "Bearer test-only"
            self.path = path
            if method == "PUT":
                assert body and headers["If-None-Match"] == "*" and path not in objects
                data = body.read()
                assert b"SOUL.md" not in data and b"test-only" not in data
                assert len(data) == int(headers["Content-Length"])
                objects[path] = data
            else:
                assert method == "GET"

        def getresponse(self) -> Http:
            return self

        def read(self, size: int) -> bytes:
            self.offset += size
            return objects[self.path][self.offset-size:self.offset]

        def __enter__(self) -> Http:
            return self

        def __exit__(self, *_: Any) -> None:
            self.close()

        def close(self) -> None:
            self.offset = 0

    monkeypatch.setattr(http.client, "HTTPSConnection", Http)
    return objects


def test_scheduled_freshness_drill_and_failures(vault: Vault, store: dict[str, bytes], tmp_path: Path) -> None:
    assert not vault.rows
    report = vault.scheduled()["targets"]
    for name in ("disk", "cold"):
        assert report[name]["restored"] and report[name]["integrity"] and not report[name]["overdue"]
        assert not report[name]["drill_due"]
    assert report["usb"]["overdue"] and not report["usb"]["available"]
    assert not (tmp_path / "usb").exists()
    assert len(store) == 2 and not vault.backup(due_only=True)
    later = Vault(vault.home).health(int(time.time()) + MONTH + 1)["targets"]
    assert all(t["overdue"] and t["drill_due"] for t in later.values())
    (tmp_path / "usb").mkdir()
    (tmp_path / "usb/aos-target").write_text("another-node")
    assert not vault.backup(due_only=True)
    assert len(list((tmp_path / "usb").iterdir())) == 1
    (tmp_path / "usb/aos-target").write_text(vault.targets["usb"].marker)
    assert vault.scheduled()["targets"]["usb"]["restored"]
    store["/private/aos-target"] = b"wrong-node"
    failed = vault.backup()[-1]
    assert not failed["written"] and len(store) == 2
    assert vault.health()["targets"]["cold"]["usable"] == report["cold"]["latest"]
    with pytest.raises(ValueError, match="Remote"):
        vault.prune("cold", apply=True)


def test_integrity_is_not_recovery(vault: Vault, store: dict[str, bytes], tmp_path: Path) -> None:
    row = vault.backup()[0]
    assert row["integrity"] and "restored" not in row
    wrong, _ = keys(tmp_path, "other")
    vault.key = wrong
    result = vault.drill("disk")
    assert not result["restored"] and result["integrity"]
    with pytest.raises(ValueError, match="tested"):
        vault.prune("disk", apply=True)
    path = tmp_path / "disk" / (row["id"] + ".cms")
    path.write_bytes(b"corrupt")
    result = vault.drill("disk")
    assert not result["integrity"] and not result["restored"]
    assert vault.health()["targets"]["disk"]["overdue"]


def test_pin_survives_prune_and_total_source_loss(
    vault: Vault, store: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep the three versions in the same retention bucket even across an actual UTC hour boundary.
    monkeypatch.setattr(time, "time", lambda: 1800000000.0)
    artifact = vault.home / "runtime/staging/artifacts/task_0001/notes.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("reviewed research result")
    pin = vault.backup(pin="pre-upgrade")[0]
    assert vault.drill("disk", pin["id"])["restored"]
    original = (vault.home / "identity/SOUL.md").read_bytes()
    (vault.home / "identity/SOUL.md").write_text("replacement")
    stale = vault.backup()[0]
    current = vault.backup()[0]
    assert vault.drill("disk", current["id"])["restored"]
    assert vault.prune("disk") == [stale["id"]]
    assert vault.prune("disk", apply=True) == [stale["id"]]
    frozen = tmp_path / "disk" / (pin["id"] + ".cms")
    assert frozen.exists() and not (tmp_path / "disk" / (stale["id"] + ".cms")).exists()
    shutil.rmtree(vault.home)
    store.clear()
    capsule.process(frozen, tmp_path / "opened", vault.key, pin["sha256"], pack=False)
    receipt = continuity.restore(tmp_path / "opened/snapshot", tmp_path / "restored")
    assert receipt["snapshot_id"] == pin["snapshot_id"]
    assert (tmp_path / "restored" / "home/identity/SOUL.md").read_bytes() == original
    recovered = tmp_path / "restored/home" / artifact.relative_to(vault.home)
    assert recovered.read_text() == "reviewed research result"


def test_live_owner_capture_and_pinned_certificate(vault: Vault, store: dict[str, bytes]) -> None:
    with KernelRuntime.open(vault.home, owner="service") as rt:
        with pytest.raises(ValueError, match="Live owner"):
            vault.backup()
        rt.db.append_ui_log(sender="user", channel="cli", epoch_id=2, content="live tail")
        with rt.db.conn:
            rt.db.conn.execute("UPDATE kernel_meta SET value=value")
            with pytest.raises(ValueError, match="Finish writes"):
                vault.backup(owner=rt)
        assert vault.backup(owner=rt)[0]["integrity"]
        assert vault.drill("disk")["restored"]
    vault.cert.write_bytes(b"changed")
    with pytest.raises(ValueError, match="certificate"):
        vault.backup()
    assert len(store) == 2


def test_retention_utc_tiers() -> None:
    now = 1800000000
    rows = [{"id": str(days), "at": now - days * 86400} for days in (0, 3, 10, 89, 180, 400, 900, 6000)]
    assert kept(rows, now) == {str(r["id"]) for r in rows}


def test_scheduled_copies_skip_missing_media_and_monthly_drill_repeats(
    vault: Vault, store: dict[str, bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = int(time.time())
    monkeypatch.setattr(time, "time", lambda: float(start))
    first = vault.scheduled()["targets"]
    assert first["disk"]["drill_at"] == start and not first["usb"]["available"]
    assert len(vault.rows) == 2
    assert vault.scheduled()["targets"] == first and len(vault.rows) == 2
    monkeypatch.setattr(time, "time", lambda: float(start + 3600))
    hourly = vault.scheduled()["targets"]
    assert hourly["disk"]["drill_at"] == start and hourly["disk"]["latest"] != first["disk"]["latest"]
    monkeypatch.setattr(time, "time", lambda: float(start + MONTH))
    monthly = vault.scheduled()["targets"]
    assert monthly["disk"]["drill_at"] == monthly["cold"]["drill_at"] == start + MONTH
    assert monthly["disk"]["restored"] and monthly["cold"]["restored"]
    assert len(vault.rows) == 6 and len(store) == 4


def test_separate_locations_and_private_credentials(vault: Vault, tmp_path: Path) -> None:
    config = vault.home / "continuity.toml"
    original = config.read_text()
    config.write_text(original.replace(str(vault.key), str(tmp_path / "disk/private.key")))
    with pytest.raises(ValueError, match="Separate"):
        Vault(vault.home)
    config.write_text(original.replace(str(tmp_path / "usb"), str(tmp_path / "disk/subfolder")))
    with pytest.raises(ValueError, match="Overlapping"):
        Vault(vault.home)
    config.write_text(original)
    config.chmod(0o644)
    with pytest.raises(ValueError, match="Owner-only"):
        Vault(vault.home)


def test_real_https_object_roundtrip(vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from test_capsule import openssl

    key, cert = tmp_path / "server.key", tmp_path / "server.crt"
    openssl("req", "-config", "/dev/null", "-x509", "-newkey", "rsa:2048", "-noenc", "-keyout", key,
            "-out", cert, "-subj", "/CN=localhost", "-days", "1", "-addext", "subjectAltName=IP:127.0.0.1")
    objects = {"/private/aos-target": vault.targets["cold"].marker.encode()}
    methods = []

    class Gateway(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            methods.append("PUT")
            if self.headers.get("If-None-Match") != "*" or self.path in objects:
                self.send_error(412)
                return
            objects[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(201)
            self.end_headers()

        def do_GET(self) -> None:
            methods.append("GET")
            if self.headers.get("Authorization") != "Bearer test-only":
                self.send_error(403)
                return
            data = objects[self.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with HTTPServer(("127.0.0.1", 0), Gateway) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = vault.home / "continuity.toml"
            config.write_text(config.read_text().replace("objects.invalid", f"127.0.0.1:{server.server_port}"))
            remote = Vault(vault.home)
            # Unknown issuer must stop before any credential or HTTP body is sent.
            assert not remote.backup()[-1]["written"] and methods == []
            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            row = remote.backup()[-1]
            assert row["written"] and row["integrity"] and methods.count("PUT") == 1
            data = objects[f'/private/{row["id"]}.cms']
            assert b"RECOVERY.md" not in data and b"test-only" not in data
            assert remote.drill("cold", row["id"])["restored"]
        finally:
            server.shutdown()
            thread.join(3)


@pytest.mark.parametrize("protected", ["disk", "usb", "token", "key", "below"])
def test_new_mount_must_not_cover_existing_enrollment(vault: Vault, tmp_path: Path, protected: str) -> None:
    from agentos.config import KernelConfig, mount_workbench

    work = tmp_path / "new"
    config = vault.home / "continuity.toml"
    if protected == "below":
        work = tmp_path / "disk/subdir"
    else:
        path = {"token": tmp_path / "auth", "key": vault.key}.get(protected, tmp_path / protected)
        config.write_text(config.read_text().replace(str(path), str(work / "private")))
    work.mkdir(parents=True)
    (work / "workbench.toml").write_text('[workbench]\nid="new"\n')
    kernel = vault.home / "kernel.toml"
    original = kernel.read_text()
    with pytest.raises(ValueError, match="recovery"):
        mount_workbench(vault.home, work)
    assert kernel.read_text() == original
    # The same rule applies to hand-written mount tables, not only to the CLI.
    assert not KernelConfig.load(vault.home).mounts
    with pytest.raises(ValueError, match="recovery"):
        KernelConfig.from_dict(vault.home, {**tomllib.loads(original), "mounts": {"new": str(work)}})


def test_do_not_share_or_nest_recovery_files(node: Path, tmp_path: Path) -> None:
    from agentos.config import mount_workbench
    from agentos.sandbox import SecretScrubber, copy_workspace, safe_read_file
    from scripts.forge.runner import RunError, check_path

    wb = tmp_path / "tree"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid="tree"')
    (wb / "paper.md").write_text("share")
    names = ("prior.cms", "private.key", "mission.token", "continuity.toml")
    for name in names:
        (wb / name).write_text("private")
    mount_workbench(node, wb)
    copy_workspace(wb, tmp_path / "worker", set())
    continuity.snapshot(node, tmp_path / "cold", ["tree"])
    for tree in (tmp_path / "worker", tmp_path / "cold/workbenches/tree"):
        assert not any((tree / name).exists() for name in names)
        assert (tree / "paper.md").read_text() == "share"
    for name in names:
        with pytest.raises(PermissionError):
            safe_read_file(wb, name, excluded_dirs=[], scrubber=SecretScrubber())
        with pytest.raises(RunError):
            check_path("inputs/" + name)
