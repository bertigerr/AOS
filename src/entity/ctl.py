"""Sandbox bridge `entity-ctl` and Out-of-Process `.creds/` Secret Broker over `<pid>.sock`."""

from __future__ import annotations

import argparse
import contextlib
import hmac
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, TextIO

from entity.config import WorkbenchManifest
from entity.guard import capture
from entity.sandbox import (
    MAX_OUTPUT_CHARS,
    SandboxViolationError,
    SecretScrubber,
    build_sanitized_env,
    copy_workspace,
    ensure_within_directory,
    load_workbench_credentials,
    resolve_workbench_secrets_dir,
    worker_command,
)

SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
MAX_RPC_BYTES = 65_536
EscalateCallback = Callable[[str, str, str], None]

class BrokerError(RuntimeError):
    """Raised when `entity-ctl` cannot complete an RPC with the supervisor socket."""

def _open_unix_addr(sock_path: Path) -> tuple[str, int | None]:
    raw = str(sock_path)
    if len(raw.encode("utf-8")) <= 96 or not Path("/proc/self/fd").is_dir():
        return raw, None
    dir_fd = os.open(sock_path.parent, os.O_RDONLY | os.O_DIRECTORY)
    return f"/proc/self/fd/{dir_fd}/{sock_path.name}", dir_fd

def resolve_skill_dir(
    workbench: WorkbenchManifest, skill_name: str, *, toolbox_root: Path | None = None
) -> tuple[Path, bool]:
    """Resolve a skill directory under <workbench>/skills/<name> or allowed shared toolbox/<name>."""
    if not SKILL_NAME_RE.match(skill_name):
        raise SandboxViolationError(f"Invalid skill name: {skill_name!r}")
    wb_skills_root = workbench.root / "skills"
    if wb_skills_root.is_symlink():
        raise SandboxViolationError("Symlinked skill root")
    if (wb_cand := wb_skills_root / skill_name).exists():
        if wb_cand.is_symlink() or not wb_cand.is_dir():
            raise SandboxViolationError(f"Workbench skill {skill_name!r} must be a regular directory")
        return ensure_within_directory(wb_cand, wb_skills_root), True
    if skill_name not in workbench.toolbox_allow:
        raise SandboxViolationError(f"Skill {skill_name!r} not in workbench and not permitted by toolbox.allow")
    tb_root = toolbox_root or (Path(__file__).resolve().parents[2] / "toolbox")
    if (tb_cand := tb_root / skill_name).is_symlink() or not tb_cand.is_dir():
        raise FileNotFoundError(f"Allowed toolbox skill {skill_name!r} is not installed")
    return ensure_within_directory(tb_cand, tb_root), False


def resolve_skill_entrypoint(skill_dir: Path, skill_name: str) -> Path:
    alt = skill_name.replace("-", "_")
    for rel in (
        "scripts/run.py", f"scripts/{skill_name}.py", f"scripts/{alt}.py", "run.py", "scripts/run.sh", "run.sh"
    ):
        if (cand := skill_dir / rel).is_file() and not cand.is_symlink():
            return ensure_within_directory(cand, skill_dir)
    if (scripts_dir := skill_dir / "scripts").is_dir() and not scripts_dir.is_symlink():
        found = [p for p in sorted(scripts_dir.iterdir())
                 if not p.is_symlink() and p.is_file() and p.suffix in {".py", ".sh"}]
        if len(found) == 1:
            return ensure_within_directory(found[0], skill_dir)
    raise FileNotFoundError(f"No executable skill script found in {skill_dir}")


_resolve_skill_entrypoint = resolve_skill_entrypoint


def run_brokered_skill(
    *,
    workbench: WorkbenchManifest,
    entrypoint: Path,
    skill_args: Sequence[str],
    scratch_home: Path,
    base_secrets: Sequence[str] = (),
    timeout_sec: int = 60,
    cancelled: threading.Event | None = None,
    invoke: Callable[[Callable[[], tuple[int, str]]], tuple[int, str]] | None = None,
) -> tuple[int, str]:
    """Execute a broker-authorized skill out-of-process with workbench .creds and output scrubbing."""
    cred_env, cred_secrets = load_workbench_credentials(resolve_workbench_secrets_dir(workbench.root))
    scrubber = SecretScrubber([*base_secrets, *cred_secrets])
    wb_runtime = workbench.root / ".runtime"
    if wb_runtime.is_symlink():
        raise SandboxViolationError("invalid workbench runtime")
    for d in (wb_runtime, scratch_home):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    child_env = {**build_sanitized_env(scratch_home), **cred_env, "WORKBENCH_RUNTIME": str(wb_runtime)}
    runner = sys.executable if entrypoint.suffix == ".py" else (shutil.which("bash") or "/bin/bash")
    clamped = max(1, min(int(timeout_sec), 120))
    args_list = [str(a) for a in skill_args][:64]

    def execute() -> tuple[int, str]:
        return capture([runner, str(entrypoint), *args_list], entrypoint.parent, child_env, clamped,
                       cancelled=cancelled)

    rc, combined = invoke(execute) if invoke else execute()
    scrubbed = scrubber.scrub(combined)
    if len(scrubbed) > MAX_OUTPUT_CHARS:
        scrubbed = scrubbed[:MAX_OUTPUT_CHARS] + "\n...[truncated by broker]"
    return rc, scrubbed


def run_sandboxed_skill(
    *,
    workbench: WorkbenchManifest,
    entrypoint: Path,
    skill_args: Sequence[str],
    agentos_home: Path,
    scratch_home: Path,
    scrubber: SecretScrubber,
    hidden_secret_dirs: Iterable[Path] = (),
    timeout_sec: int = 60,
    staged_override: tuple[str, Path] | None = None,
) -> tuple[int, str]:
    """Execute a deterministic workbench skill offline inside Linux bwrap without .creds."""
    if not shutil.which("bwrap"):
        raise SandboxViolationError("bwrap unavailable for sandboxed skill execution; refusing host fallback.")
    scratch_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    clamped = max(1, min(int(timeout_sec), 120))
    args_list = [str(a) for a in skill_args][:64]
    env = build_sanitized_env(scratch_home)
    with tempfile.TemporaryDirectory(dir=agentos_home / "runtime") as directory:
        work = Path(directory) / "work"
        copy_workspace(
            workbench.root,
            work,
            {*hidden_secret_dirs, agentos_home},
            include_git_ro=workbench.expose_git_ro,
        )
        if staged_override is not None:
            slug, staged_dir = staged_override
            dest_skill = work / "skills" / slug
            if dest_skill.exists():
                shutil.rmtree(dest_skill)
            dest_skill.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy_workspace(staged_dir, dest_skill, set())
            rel_entry = Path("skills") / slug / entrypoint.resolve().relative_to(staged_dir.resolve())
        else:
            rel_entry = entrypoint.resolve().relative_to(workbench.root.resolve())
        sandbox_entry = f"/work/{rel_entry.as_posix()}"
        if entrypoint.suffix == ".py":
            cmd = ["/usr/bin/python3", "-I", "-B", sandbox_entry, *args_list]
        else:
            cmd = ["/bin/bash", sandbox_entry, *args_list]
        argv = worker_command(cmd, work, env, socket=None)
        rc, output = capture(argv, work, env, clamped)
    scrubbed = scrubber.scrub(output)
    if rc and scrubbed.startswith("bwrap:"):
        raise SandboxViolationError(f"OS bwrap sandbox unavailable ({scrubbed.splitlines()[0]}).")
    if len(scrubbed) > MAX_OUTPUT_CHARS:
        scrubbed = scrubbed[:MAX_OUTPUT_CHARS] + "\n...[truncated by kernel]"
    return rc, scrubbed

class WorkerSocketBroker:
    """Per-worker Unix socket RPC server brokering `.creds/` skills and escalations out-of-process."""

    def __init__(
        self, *, pid: str, sock_path: Path, auth_token: str, workbench: WorkbenchManifest, work_dir: Path,
        scratch_home: Path, base_secrets: Sequence[str] = (), toolbox_root: Path | None = None,
        allowed_skills: tuple[str, ...] = (), recall: Callable[[dict[str, Any]], str] | None = None,
        on_escalate: EscalateCallback | None = None, skill_timeout_sec: int = 60,
        invoke: Callable[[str, str, Callable[[], tuple[int, str]]], tuple[int, str]] | None = None,
    ) -> None:
        if not auth_token:
            raise ValueError("WorkerSocketBroker requires a non-empty auth_token")
        self.pid, self.sock_path, self._auth_token = pid, sock_path, auth_token
        self.workbench, self.work_dir, self.scratch_home = workbench, work_dir, scratch_home
        self._base_secrets = tuple(base_secrets)
        self.toolbox_root = toolbox_root or (Path(__file__).resolve().parents[2] / "toolbox")
        self.invoke = invoke
        self.allowed_skills, self.recall = allowed_skills, recall
        self._on_escalate = on_escalate
        self.skill_timeout_sec = max(1, min(skill_timeout_sec, 120))
        self._server_sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.sock_path.parent, 0o700)
        self.sock_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        addr, dir_fd = _open_unix_addr(self.sock_path)
        try:
            srv.bind(addr)
            os.chmod(self.sock_path, 0o600)
            srv.listen(8)
            srv.settimeout(0.2)
        except Exception:
            srv.close()
            raise
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        self._server_sock = srv
        self._thread = threading.Thread(target=self._serve_loop, name=f"broker-{self.pid}", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._server_sock is not None:
            with contextlib.suppress(OSError):
                self._server_sock.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.sock_path.unlink(missing_ok=True)

    def __enter__(self) -> WorkerSocketBroker:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _serve_loop(self) -> None:
        if (srv := self._server_sock) is None:
            return
        while not self._stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(10.0)
                try:
                    raw = conn.makefile("rb").readline(MAX_RPC_BYTES).decode("utf-8", errors="replace")
                except OSError:
                    continue
                try:
                    resp = self._dispatch_json(raw.strip())
                except (OSError, ValueError, TypeError, RecursionError):
                    resp = {"ok": False, "error": "broker request failed"}
                with contextlib.suppress(OSError):
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))

    def _dispatch_json(self, raw_line: str) -> dict[str, Any]:
        try:
            req = json.loads(raw_line)
        except json.JSONDecodeError:
            return {"ok": False, "error": "invalid_json"}
        if not isinstance(req, dict) or not hmac.compare_digest(str(req.get("auth_token", "")), self._auth_token):
            return {"ok": False, "error": "unauthorized"}
        op = str(req.get("op", ""))
        if self._stop.is_set():
            return {"ok": False, "error": "broker closed"}
        if op == "mem_search" and self.recall:
            return {"ok": True, "output": self.recall(req)}
        if op == "run_skill":
            return self._op_run_skill(req)
        if op == "escalate":
            return self._op_escalate(req)
        return {"ok": False, "error": f"unknown_op:{op}"}

    def _resolve_skill_dir(self, skill_name: str) -> Path:
        skill_dir, _ = resolve_skill_dir(self.workbench, skill_name, toolbox_root=self.toolbox_root)
        return skill_dir

    def _op_run_skill(self, req: dict[str, Any]) -> dict[str, Any]:
        skill_name = str(req.get("skill", "")).strip()
        if f"{self.workbench.id}/{skill_name}" not in self.allowed_skills:
            return {"ok": False, "error": "skill not authorized by node"}
        raw_args = req.get("args", [])
        skill_args = [str(a) for a in raw_args][:64] if isinstance(raw_args, list) else []
        _, cred_secrets = load_workbench_credentials(resolve_workbench_secrets_dir(self.workbench.root))
        scrubber = SecretScrubber([*self._base_secrets, *cred_secrets, self._auth_token])
        try:
            entrypoint = resolve_skill_entrypoint(self._resolve_skill_dir(skill_name), skill_name)
        except (SandboxViolationError, FileNotFoundError, ValueError) as exc:
            return {"ok": False, "exit_code": 126, "output": scrubber.scrub(str(exc))}
        if (self.workbench.root / ".runtime").is_symlink():
            return {"ok": False, "error": "invalid workbench runtime"}
        self.work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        inv = self.invoke
        invoke_fn = (
            (lambda fn: inv(skill_name, json.dumps(skill_args), fn))
            if inv is not None
            else None
        )
        rc, scrubbed = run_brokered_skill(
            workbench=self.workbench,
            entrypoint=entrypoint,
            skill_args=skill_args,
            scratch_home=self.scratch_home,
            base_secrets=(*self._base_secrets, self._auth_token),
            timeout_sec=self.skill_timeout_sec,
            cancelled=self._stop,
            invoke=invoke_fn,
        )
        return {"ok": True, "exit_code": rc, "output": scrubbed}

    def _op_escalate(self, req: dict[str, Any]) -> dict[str, Any]:
        kind, msg = str(req.get("kind", "question")).strip().lower(), str(req.get("message", "")).strip()
        if kind not in {"question", "approval"} or not msg:
            return {"ok": False, "error": "invalid_escalation"}
        scrubber = SecretScrubber([*self._base_secrets, self._auth_token])
        if self._on_escalate is not None:
            self._stop.set()
            self._on_escalate(kind, scrubber.scrub(msg), scrubber.scrub(str(req.get("diff_path", "")).strip()))
        return {"ok": True, "state": f"BLOCKED_{kind.upper()}"}

def rpc_call(sock_path: Path, payload: dict[str, Any], *, timeout_sec: float = 125.0) -> dict[str, Any]:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout_sec)
    addr, dir_fd = _open_unix_addr(sock_path)
    try:
        client.connect(addr)
        client.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        raw = client.makefile("rb").readline(MAX_RPC_BYTES).decode("utf-8", errors="replace").strip()
    except OSError as exc:
        raise BrokerError(f"Failed contacting supervisor socket {sock_path}: {exc}") from None
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
        client.close()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise BrokerError("Malformed JSON reply from supervisor broker") from None
    if not isinstance(parsed, dict):
        raise BrokerError("Unexpected reply type from supervisor broker")
    return parsed

def build_ctl_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="entity-ctl", description="AgentOS worker sandbox RPC client")
    parser.add_argument("--socket", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    search = sub.add_parser("mem-search", help="Search this workbench’s shared documents only")
    search.add_argument("query")
    search.add_argument("--from", dest="since", metavar="DATE")
    search.add_argument("--to", metavar="DATE")
    p_run = sub.add_parser("run-skill", help="Execute a credentialed skill out-of-process")
    p_run.add_argument("skill")
    p_run.add_argument("skill_args", nargs=argparse.REMAINDER)
    p_esc = sub.add_parser("escalate", help="Pause worker and escalate a question or approval")
    p_esc.add_argument("--kind", choices=("question", "approval"), default=None)
    for opt in ("--message", "--question", "--approval"):
        p_esc.add_argument(opt, default=None)
    p_esc.add_argument("--diff", default="")
    return parser

def run_ctl(
    argv: Sequence[str], *, environ: dict[str, str] | None = None,
    stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr,
) -> int:
    env = dict(os.environ if environ is None else environ)
    args = build_ctl_parser().parse_args(list(argv))
    sock_raw, auth_val = args.socket or env.get("AGENTOS_SOCKET", "").strip(), env.get("AGENTOS_AUTH_TOKEN", "").strip()
    if not sock_raw or not auth_val:
        stderr.write("Error: AGENTOS_SOCKET and AGENTOS_AUTH_TOKEN must be set.\n")
        return 2
    req: dict[str, Any] = {"auth_token": auth_val}
    if args.command == "mem-search":
        req.update({"op": "mem_search", "query": args.query, "from": args.since, "to": args.to})
    elif args.command == "run-skill":
        fwd = args.skill_args[1:] if args.skill_args[:1] == ["--"] else args.skill_args
        req.update(op="run_skill", skill=args.skill, args=fwd)
    else:
        kind = "question" if args.question else "approval" if args.approval else args.kind or "question"
        msg = args.question or args.approval or args.message or ""
        if not msg.strip():
            stderr.write("Error: escalate requires --question, --approval, or --message.\n")
            return 2
        req.update(op="escalate", kind=kind, message=msg, diff_path=args.diff)
    try:
        resp = rpc_call(Path(sock_raw), req)
    except BrokerError as exc:
        stderr.write(f"Error: {exc}\n")
        return 1
    if args.command == "mem-search":
        (stdout if resp.get("ok") else stderr).write(str(resp.get("output") or resp.get("error")) + "\n")
        return int(not resp.get("ok"))
    if args.command == "run-skill":
        out_text = str(resp.get("output", ""))
        if not resp.get("ok"):
            stderr.write(f"Broker rejected skill {args.skill!r}: {out_text or resp.get('error', 'error')}\n")
            return int(resp.get("exit_code", 126) or 126)
        if out_text:
            stdout.write(f"{out_text}\n")
        return int(resp.get("exit_code", 0) or 0)
    if not resp.get("ok"):
        stderr.write(f"Escalation failed: {resp.get('error', 'unknown')}\n")
        return 1
    stdout.write(f"Escalated ({resp.get('state', 'BLOCKED')}).\n")
    return 0

def main(argv: Sequence[str] | None = None) -> int:
    return run_ctl(sys.argv[1:] if argv is None else argv)
