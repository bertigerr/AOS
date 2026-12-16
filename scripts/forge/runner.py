"""One Linux process boundary for untrusted Forge tools. No host fallback or model credentials."""
from __future__ import annotations

import math
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

type Role = Literal["developer", "reviewer", "check"]
PRIVATE = {".git", ".beads", ".dolt", ".creds", ".agentos", ".venv", ".ssh", "agent-home", "SOUL.md", "raw-docs",
           "WORKLOG.md", "gemini-api-curl-example.txt", "mission.token", "continuity.toml", "triggers.toml",
           "continuity.json", "continuity.id", "aos-target"}
MAX_WORK_BYTES = 64 * 1024 * 1024
MAX_FILES = 5000


class RunError(RuntimeError):
    """Stop the attempt. Partial output is never a successful protocol response."""


@dataclass(frozen=True)
class File:
    data: bytes = field(repr=False)
    executable: bool = False


type Tree = Mapping[str, File]


@dataclass(frozen=True)
class Result:
    code: int
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    files: Tree = field(default_factory=dict, repr=False)


def check_path(name: str) -> None:
    path = Path(name)
    if (path.is_absolute() or not path.parts or path.as_posix() != name or not name.isprintable()
            or "\\" in name or ".." in path.parts or any(
                p in PRIVATE or p.startswith((".env", ".beads.")) or ".secret." in p
                or p.lower().endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".pem", ".key", ".cms", ".p12",
                                      ".agekey"))
                for p in path.parts)):
        raise RunError("Private or invalid work path")


def _stage(work: Path, files: Tree) -> None:
    if len(files) > MAX_FILES or sum(len(f.data) for f in files.values()) > MAX_WORK_BYTES:
        raise RunError("Workspace limit exceeded")
    for name, file in files.items():
        check_path(name)
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(file.data)
        path.chmod(0o755 if file.executable else 0o644)


def read_tree(root: Path, *, skip: frozenset[str] = frozenset()) -> dict[str, File]:
    """Collect a stopped tool's regular files, never follow links or open FIFOs."""
    files: dict[str, File] = {}
    remaining = MAX_WORK_BYTES
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            name = path.relative_to(root).as_posix()
            if name in skip:
                continue
            check_path(name)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RunError("Expected independent regular files")
            remaining -= info.st_size
            if remaining < 0 or len(files) >= MAX_FILES:
                raise RunError("Workspace limit exceeded")
            files[name] = File(path.read_bytes(), bool(info.st_mode & stat.S_IXUSR))
    return files


def _check_tools(args: list[str], env: dict[str, str], tools: Path) -> None:
    # Only the trusted development environment, never a candidate's .venv.
    # Do not mount the operator's home, editable install paths or script wrappers.
    packages = Path(sysconfig.get_path("purelib"))
    if sys.prefix == sys.base_prefix or not (packages / "pytest").is_dir():
        raise RunError("Run Forge from the project development venv")
    for item in packages.iterdir():
        if (item.is_symlink() or item.suffix == ".pth"
                or item.name.startswith(("agentos", "entity", "_editable", "__pycache__"))):
            continue
        args.extend(["--ro-bind", str(item), "/tools/lib/" + item.name])
    # Recreate the console entry points against the candidate instead of
    # forwarding installed scripts with absolute host interpreter paths.
    for name, module in (("entity", "cli"), ("entity-ctl", "ctl")):
        script = tools / name
        script.write_text("#!/usr/bin/env python3\nimport sys\nsys.path.insert(0, '/work/src')\n"
                          f"from entity.{module} import main\nsys.exit(main())\n")
        script.chmod(0o500)
        args.extend(["--ro-bind", str(script), "/tools/bin/" + name])
    args.extend(["--ro-bind", str(Path(sys.prefix) / "bin/ruff"), "/tools/bin/ruff"])
    if sys.base_prefix != "/usr":
        args.extend(["--ro-bind", sys.base_prefix, "/tools/python"])
        env["PATH"] = "/tools/python/bin:" + env["PATH"]
    env.update(PATH="/tools/bin:" + env["PATH"], PYTHONPATH="/tools/lib:/work/src",
               MYPY_CACHE_DIR="/scratch/mypy", RUFF_CACHE_DIR="/scratch/ruff", PYTEST_ADDOPTS="-p no:cacheprovider")


def _sandbox(work: Path, role: Role) -> tuple[list[str], dict[str, str]]:
    binary = shutil.which("bwrap", path=os.defpath)
    if not binary:
        raise RunError("bubblewrap required; refusing host execution")
    args = [binary, "--die-with-parent", "--unshare-all", "--unshare-user", "--disable-userns", "--new-session",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/scratch", "--dir", "/worker", "--chdir", "/work"]
    env = {"HOME": "/worker", "TMPDIR": "/scratch", "PATH": os.defpath, "LC_ALL": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1"}
    for path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    args.extend(["--bind" if role == "developer" else "--ro-bind", str(work), "/work"])
    if role == "developer":
        for name in ("AGENTS.md", "state.md", "skills", "verifiers"):
            if (work / name).exists():
                args.extend(["--ro-bind", str(work / name), "/work/" + name])
    elif role == "check":
        _check_tools(args, env, work.parent)
    return args, env


def _capture(command: list[str], env: dict[str, str], deadline: float, limit: int,
             cancel: threading.Event | None) -> Result:
    def remaining() -> float:
        if cancel is not None and cancel.is_set():
            raise RunError("Cancelled")
        left = deadline - time.monotonic()
        if left <= 0:
            raise RunError("Deadline exceeded")
        return min(left, 0.05)

    remaining()
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as streams, subprocess.Popen(
        command, cwd="/", env=env, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    ) as proc:
        try:
            if proc.stdout is None or proc.stderr is None:
                raise RunError("Pipes unavailable")
            streams.register(proc.stdout, selectors.EVENT_READ, out)
            streams.register(proc.stderr, selectors.EVENT_READ, err)
            while streams.get_map() or proc.poll() is None:
                for key, _ in streams.select(remaining()):
                    data = os.read(key.fd, min(65536, limit + 1))
                    if not data:
                        streams.unregister(key.fileobj)
                        continue
                    limit -= len(data)
                    if limit < 0:
                        raise RunError("Combined output limit exceeded")
                    key.data.extend(data)
            if proc.returncode and err.startswith(b"bwrap:"):
                raise RunError("Sandbox refused execution")
            return Result(proc.returncode, bytes(out), bytes(err))
        finally:
            # Namespace teardown also removes descendants that opened a new session.
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def run(argv: list[str], *, role: Role, workspace: Tree, deadline: float,
        cancel: threading.Event | None = None, limit: int = 1024 * 1024) -> Result:
    """Run explicit argv in a fresh copy of the allowed files until an absolute monotonic deadline."""
    if (not isinstance(argv, list) or not argv or not argv[0] or not all(isinstance(s, str) for s in argv)
            or role not in ("developer", "reviewer", "check") or not math.isfinite(deadline) or limit < 1):
        raise RunError("Invalid process request")
    with tempfile.TemporaryDirectory(prefix="forge-") as directory:
        work = Path(directory) / "work"
        work.mkdir()
        _stage(work, workspace)
        args, env = _sandbox(work, role)
        result = _capture([*args, "--", *argv], env, deadline, limit, cancel)
        if role == "developer" and result.code == 0:
            return Result(result.code, result.stdout, result.stderr, read_tree(work))
        return result
