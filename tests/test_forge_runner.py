"""Actual namespace, output and lifecycle tests, with synthetic tools only."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import pytest

from scripts.forge import runner as r


@pytest.fixture
def isolated() -> None:
    exe = shutil.which("bwrap", path=os.defpath)
    if not exe or subprocess.run(
        [exe, "--unshare-all", "--unshare-user", "--disable-userns", "--ro-bind", "/usr", "/usr",
         "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64", "/usr/bin/true"],
        capture_output=True,
    ).returncode:
        pytest.skip("Linux user namespaces and bubblewrap required")


def test_no_fallback_even_if_isolation_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = tmp_path / "host"
    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    with pytest.raises(r.RunError, match="refusing host"):
        r.run(["touch", str(sentinel)], role="developer", workspace={}, deadline=time.monotonic() + 1)
    assert not sentinel.exists()


@pytest.mark.parametrize("name", [".git/config", ".beads/x", "a/.env.test", "a/.creds/x", "../job", "/root", "a//b"])
def test_private_input_refused_before_process_creation(name: str) -> None:
    with pytest.raises(r.RunError, match="Private"):
        r.run(["true"], role="developer", workspace={name: r.File(b"hidden")}, deadline=time.monotonic() + 1)


def test_fake_worker_only_sees_an_allowed_copy(
    isolated: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (".creds/key", ".beads/db", ".git/config", "other-task/a", "home/personal"):
        path = tmp_path / name
        path.parent.mkdir()
        path.write_text("sentinel")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PROVIDER_API_KEY", "secret-sentinel")
    args = [str(tmp_path), "$(touch bad)", "; echo no", "with spaces", "", "--help", "привет"]
    files = {"AGENTS.md": r.File(b"rules"), "tool": r.File(b"""#!/usr/bin/python3
import json, os, socket, sys
from pathlib import Path
assert os.environ["HOME"] == "/worker" and "PROVIDER_API_KEY" not in os.environ
assert not Path(sys.argv[1]).exists() and not Path("/tools").exists()
assert {p.name for p in Path.cwd().iterdir()} == {"AGENTS.md", "tool"}
assert all(name == "lo" for _, name in socket.if_nameindex())
try:
    Path("AGENTS.md").write_text("no")
except OSError:
    Path("result").write_text("yes")
print(json.dumps(sys.argv[1:]))
print("diagnostic", file=sys.stderr)
""", True)}
    result = r.run(["./tool", *args], role="developer", workspace=files, deadline=time.monotonic() + 5)
    assert result.code == 0 and json.loads(result.stdout) == args
    assert result.stderr == b"diagnostic\n" and "sentinel" not in repr(result)
    assert result.files == {**files, "result": r.File(b"yes")}


def test_read_only_reviewer_and_nonzero_tool_do_not_publish_changes(isolated: None) -> None:
    script = """from pathlib import Path
for name in ('original', 'new'):
    try:
        Path(name).write_text('overwrite')
    except OSError:
        continue
    raise SystemExit(1)
print('read only')
"""
    files = {"original": r.File(b"input")}
    result = r.run(["python3", "-c", script], role="reviewer", workspace=files, deadline=time.monotonic() + 3)
    assert result.code == 0 and result.stdout == b"read only\n" and not result.files
    bad = r.run(["python3", "-c", "open('new','w').close();raise SystemExit(17)"], role="developer",
                workspace=files, deadline=time.monotonic() + 3)
    assert bad.code == 17 and not bad.files


@pytest.mark.parametrize("script", ["os.symlink('/etc', 'link')", "os.mkfifo('pipe')",
                                    "open('x','w').close(); os.link('x','y')"])
def test_reject_unsafe_tool_output(isolated: None, script: str) -> None:
    with pytest.raises(r.RunError, match="independent regular"):
        r.run(["python3", "-c", "import os; " + script], role="developer", workspace={}, deadline=time.monotonic() + 3)


def test_one_byte_budget_for_both_pipes_even_without_newlines(isolated: None) -> None:
    cmd = ["python3", "-c", "import os; os.write(2,b'x'*100000); os.write(1,b'y'*100000)"]
    result = r.run(cmd, role="reviewer", workspace={}, deadline=time.monotonic() + 3, limit=200000)
    assert result.code == 0 and len(result.stdout) == len(result.stderr) == 100000
    with pytest.raises(r.RunError, match="output limit"):
        r.run(cmd, role="reviewer", workspace={}, deadline=time.monotonic() + 3, limit=199999)


@pytest.mark.parametrize("cancel", [True, False])
def test_stop_silent_process_and_detached_descendants(
    isolated: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    # Observe the otherwise ephemeral work directory after cancellation.
    monkeypatch.setattr("scripts.forge.runner.tempfile.TemporaryDirectory", lambda **_: nullcontext(str(tmp_path)))
    script = """import os, time
from pathlib import Path
if not os.fork():
    os.setsid()
    Path("started").touch()
    time.sleep(.8)
    Path("late").touch()
else:
    os.close(1)
    os.close(2)
    time.sleep(10)
"""
    event = threading.Event()
    start = time.monotonic()
    if cancel:
        threading.Timer(0.35, event.set).start()
    with pytest.raises(r.RunError, match="Cancelled" if cancel else "Deadline"):
        r.run(["python3", "-c", script], role="developer", workspace={}, deadline=start + (5 if cancel else 0.35),
              cancel=event)
    assert time.monotonic() - start < 2 and (tmp_path / "work/started").exists()
    time.sleep(0.9)
    assert not (tmp_path / "work/late").exists()
