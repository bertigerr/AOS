"""Small POSIX child guard for local tools. Never signal a PID loaded from disk."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path


def guarded(argv: list[str]) -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve()), str(os.getpid()), *argv]


def stop_group(proc: subprocess.Popen[str] | None) -> None:
    if proc is None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=0.5)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def capture(
    argv: list[str], cwd: Path, env: dict[str, str], timeout: float, *, cancelled: threading.Event | None = None,
) -> tuple[int, str]:
    """Bound output in memory and stop a whole process group on timeout/cancellation."""
    if timeout <= 0 or (cancelled and cancelled.is_set()):
        return 124, "deadline exceeded or cancelled"
    with subprocess.Popen(guarded(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True) as proc:
        done, expired = threading.Event(), threading.Event()

        def watch() -> None:
            import time
            deadline = time.monotonic() + timeout
            while not done.wait(0.05):
                if time.monotonic() >= deadline or (cancelled and cancelled.is_set()):
                    expired.set()
                    stop_group(proc)
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            output = proc.stdout.read(262145) if proc.stdout else ""
            if len(output) > 262144:
                return 125, "output limit exceeded"
            code = proc.wait()
            return (124, "deadline exceeded or cancelled") if expired.is_set() else (code, output.strip())
        finally:
            done.set()
            watcher.join()
            stop_group(proc)


if __name__ == "__main__":
    parent = int(sys.argv[1])
    if os.getpgrp() != os.getpid() or os.getppid() != parent:
        sys.exit(125)
    child = subprocess.Popen(sys.argv[2:])
    while os.getppid() == parent:
        with contextlib.suppress(subprocess.TimeoutExpired):
            sys.exit(child.wait(timeout=0.1))
    os.killpg(os.getpgrp(), signal.SIGKILL)
