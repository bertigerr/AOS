"""Declarative Worker Process Manager, PCB lifecycle, and `VERIFYING` oracle loop (`procmgr.py`)."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentos.config import HarnessConfig, KernelConfig, ProfileConfig, WorkbenchManifest, atomic_write_text
from agentos.ctl import WorkerSocketBroker
from agentos.db import KernelDB, utc_now_iso
from agentos.llm import ChatMessage, HttpLLMClient, LLMClient, LLMRequest
from agentos.sandbox import (
    SandboxViolationError,
    SecretScrubber,
    build_sanitized_env,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
)

DEFAULT_MAX_TOKENS = 200_000
MAX_VERIFY_RETRIES = 2
PCB_STATUS_KEYS = (
    "pid", "state", "workbench", "harness", "harness_sid", "tokens_used", "cost_usd", "result_path", "blocked_reason",
)
USAGE_TOKEN_KEYS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "prompt_tokens", "completion_tokens",
)

@dataclass(slots=True)
class _WorkerRun:
    pid: str
    wb: WorkbenchManifest
    profile: ProfileConfig
    harness_cfg: HarnessConfig | None
    auth_token: str
    task_dir: Path
    work_dir: Path
    initial_prompt: str
    initial_sid: str
    verifier_cmd: str
    max_tokens: int
    deadline_ts: float
    proc: subprocess.Popen[str] | None = None
    broker: WorkerSocketBroker | None = None
    thread: threading.Thread | None = None
    killed_event: threading.Event = field(default_factory=threading.Event)
    escalated_state: str = ""
    done_event: threading.Event = field(default_factory=threading.Event)

def _kill_process_group(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    for sig, wait_s in ((signal.SIGTERM, 1.5), (signal.SIGKILL, 1.0)):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=wait_s)
            return

def _three_line_summary(text: str) -> str:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return "\n".join(lines[:3])[:400] if lines else "(no textual output)"

class ProcessManager:
    """Supervises isolated declarative CLI workers (`pi`, `claude_code`, `codex`, `agy`, `native_lite`)."""

    def __init__(
        self, config: KernelConfig, scrubber: SecretScrubber, *, base_secrets: tuple[str, ...] = (),
        llm_factory: Callable[[], LLMClient] | None = None,
    ) -> None:
        self.config, self.scrubber, self._base_secrets = config, scrubber, base_secrets
        self._llm_factory = llm_factory or (lambda: HttpLLMClient(self.config.root))
        self._lock = threading.Lock()
        self._handles: dict[str, _WorkerRun] = {}

    def _open_db(self) -> KernelDB:
        return KernelDB(
            self.config.home / "runtime" / "kernel.sqlite",
            ui_log_jsonl_path=self.config.home / "logs" / "ui_log.jsonl", scrub_fn=self.scrubber.scrub,
        )

    def _db_exec(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with self._open_db() as db:
            db.conn.execute(sql, params)
            db.conn.commit()

    def _resolve_profile(self, wb: WorkbenchManifest, explicit: str | None) -> ProfileConfig:
        name = (explicit or "").strip() or wb.default_profile
        if not explicit and not self.config.profiles:
            return ProfileConfig(name, "native_lite", 1.0, 900)
        if name not in self.config.profiles:
            raise ValueError(f"Unknown worker profile {name!r}; available: {sorted(self.config.profiles)}")
        return self.config.profiles[name]

    def _resolve_harness(self, name: str) -> HarnessConfig | None:
        if name == "native_lite":
            return None
        if (h := self.config.harnesses.get(name)) is None or not h.enabled or not h.cmd:
            raise ValueError(f"Worker harness {name!r} is missing or disabled in kernel.toml")
        return h

    def _prepare_work_dir(self, wb: WorkbenchManifest, work_dir: Path) -> None:
        # A detached worktree can expose tracked credentials and symlinks,
        # and links back to the original repository through .git.
        skip = {".git", ".creds", ".runtime", "SOUL.md", Path(wb.secrets_dir).parts[0]}
        def ignore(parent: str, names: list[str]) -> set[str]:
            return {n for n in names if n in skip or n.startswith(".env") or (Path(parent) / n).is_symlink()}
        shutil.copytree(wb.root, work_dir, ignore=ignore)
        for name in ("AGENTS.md", "state.md"):
            if (work_dir / name).is_file():
                os.chmod(work_dir / name, 0o444)

    def _validate_verifier_cmd(self, verifier_cmd: str, wb_root: Path) -> list[str]:
        if not (argv := shlex.split(verifier_cmd)):
            raise ValueError("Empty verifier_cmd")
        if any(".." in Path(tok).parts for tok in argv):
            raise SandboxViolationError("verifier_cmd must not contain '..' path traversal")
        if not Path(argv[0]).is_absolute() and ("/" in argv[0] or argv[0].startswith(".")):
            resolved = ensure_within_directory((wb_root / argv[0]).resolve(), wb_root)
            s_dir = resolve_workbench_secrets_dir(wb_root)
            if resolved == s_dir or resolved.is_relative_to(s_dir):
                raise SandboxViolationError("verifier_cmd cannot reference secrets_dir")
        return argv

    def _compose_prompt(self, task_dir: Path, extra_feedback: str = "") -> str:
        brief = (task_dir / "brief.md").read_text(encoding="utf-8").strip()
        inbox_p = task_dir / "inbox.md"
        inbox = inbox_p.read_text(encoding="utf-8").strip() if inbox_p.is_file() else ""
        parts = [
            "Execute the task in the working directory. Read AGENTS.md and state.md if present.",
            "Use `agentos-ctl run-skill <skill> [args]` for credentialed tools; "
            '`agentos-ctl escalate --question "..."` if blocked.',
            f"<brief>\n{brief}\n</brief>",
        ]
        if inbox:
            parts.append(f"<steering_inbox>\n{inbox}\n</steering_inbox>")
        if extra_feedback:
            parts.append(f"<verifier_or_resume_feedback>\n{extra_feedback}\n</verifier_or_resume_feedback>")
        return "\n\n".join(parts)

    def _launch_run(self, run: _WorkerRun) -> None:
        run.thread = threading.Thread(target=self._supervise_worker, args=(run,), name=f"worker-{run.pid}", daemon=True)
        self._handles[run.pid] = run
        run.thread.start()

    def spawn(
        self, *, workbench_id: str, brief_text: str, parent_epoch: int, profile_name: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS, depth: int = 1,
    ) -> str:
        wb_key = workbench_id.strip()
        if wb_key not in self.config.mounts:
            raise ValueError(f"Unknown workbench {wb_key!r}; mounted: {sorted(self.config.mounts)}")
        if depth > self.config.supervisor.max_spawn_depth:
            raise ValueError(f"Spawn depth {depth} exceeds max_spawn_depth={self.config.supervisor.max_spawn_depth}")
        if not brief_text.strip():
            raise ValueError("proc_spawn requires non-empty brief content")
        wb = WorkbenchManifest.load_optional(wb_key, self.config.mounts[wb_key].resolve())
        profile = self._resolve_profile(wb, profile_name)
        harness_cfg = self._resolve_harness(profile.harness)
        eff_verifier = wb.verifier_cmd
        if eff_verifier:
            self._validate_verifier_cmd(eff_verifier, wb.root)
        with self._lock, self._open_db() as db:
            count = db.conn.execute(
                "SELECT COUNT(*) FROM proc_table WHERE state IN ('QUEUED', 'RUNNING', 'VERIFYING')"
            ).fetchone()[0]
            if count >= self.config.supervisor.max_concurrent_workers:
                raise ValueError("max_concurrent_workers reached")
            last = db.conn.execute("SELECT MAX(CAST(SUBSTR(pid, 6) AS INTEGER)) FROM proc_table").fetchone()[0]
            pid, auth_tok = f"task_{(last or 0) + 1:04d}", secrets.token_hex(24)
            task_dir = self.config.home / "runtime" / "tasks" / pid
            work_dir, brief_path = task_dir / "work", task_dir / "brief.md"
            task_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            tail = db.recent_ui_log(limit=max(1, self.config.root.ui_tail_messages))
            lref = f"lines {tail[0].id}..{tail[-1].id}" if tail else "lines 0..0"
            atomic_write_text(
                brief_path,
                f"{self.scrubber.scrub(brief_text).rstrip()}\n\n---\nSource UI Log: logs/ui_log.jsonl ({lref})\n",
                mode=0o600,
            )
            atomic_write_text(task_dir / "inbox.md", "", mode=0o600)
            self._prepare_work_dir(wb, work_dir)
            now_dt = datetime.now(UTC)
            dl_dt, tok_cap = now_dt + timedelta(seconds=max(5, profile.timeout_sec)), max(1000, max_tokens)
            s_iso = now_dt.isoformat(timespec="seconds")
            db.conn.execute(
                "INSERT INTO proc_table(pid, auth_token, parent_epoch, workbench, profile, harness, state, "
                "sandbox_path, brief_path, result_path, verifier_cmd, depth, tokens_used, max_tokens, cost_usd, "
                "max_cost_usd, started_at, deadline_at, heartbeat_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?, 0, ?, 0.0, ?, ?, ?, ?)",
                (pid, auth_tok, parent_epoch, wb.id, profile.name, profile.harness, str(work_dir), str(brief_path),
                 str(task_dir / "result.md"), eff_verifier or None, depth, tok_cap, max(0.01, profile.max_cost_usd),
                 s_iso, dl_dt.isoformat(timespec="seconds"), s_iso),
            )
            db.conn.commit()
            self._launch_run(_WorkerRun(
                pid, wb, profile, harness_cfg, auth_tok, task_dir, work_dir, self._compose_prompt(task_dir), "",
                eff_verifier, tok_cap, dl_dt.timestamp(),
            ))
            return pid

    def _supervise_worker(self, run: _WorkerRun) -> None:
        sock_path = self.config.home / "runtime" / "sockets" / f"{run.pid}.sock"
        scratch = self.config.home / "runtime" / "scratch"
        t_scrub = SecretScrubber([*self._base_secrets, run.auth_token])

        def _on_escalate(kind: str, message: str, diff_path: str) -> None:
            run.escalated_state = "BLOCKED_APPROVAL" if kind == "approval" else "BLOCKED_QUESTION"
            with self._open_db() as db:
                db.conn.execute(
                    "UPDATE proc_table SET state = ?, blocked_reason = ?, heartbeat_at = ? WHERE pid = ?",
                    (run.escalated_state, message, utc_now_iso(), run.pid),
                )
                db.conn.commit()
                ev_payload = json.dumps(
                    {"pid": run.pid, "kind": kind, "message": message, "diff_path": diff_path}, ensure_ascii=False
                )
                db.enqueue_inbox(priority=2, source=run.pid, event_type="task_blocked", payload=ev_payload)
            _kill_process_group(run.proc)

        broker = WorkerSocketBroker(
            pid=run.pid, sock_path=sock_path, auth_token=run.auth_token, workbench=run.wb, work_dir=run.work_dir,
            scratch_home=scratch, base_secrets=self._base_secrets, on_escalate=_on_escalate,
        )
        run.broker = broker
        try:
            broker.start()
            sid, prompt, last_out = run.initial_sid, run.initial_prompt, ""
            for attempt in range(MAX_VERIFY_RETRIES + 1):
                if run.killed_event.is_set():
                    return
                rc, out_txt, sid, fail_why = self._exec_attempt(
                    run, sock_path, scratch, t_scrub, prompt, sid, bool(run.initial_sid) or attempt > 0
                )
                last_out = out_txt or last_out
                if run.killed_event.is_set() or run.escalated_state:
                    return
                if fail_why or rc != 0:
                    why = fail_why or f"exit_code={rc}"
                    self._finalize_task(run.pid, run.task_dir, "FAILED", f"Failed ({why}):\n{last_out}")
                    return
                if not run.verifier_cmd:
                    self._finalize_task(run.pid, run.task_dir, "DONE", last_out or "Completed.")
                    return
                v_ok, v_out = self._run_verifier(run, scratch, t_scrub)
                if run.killed_event.is_set():
                    return
                if v_ok:
                    self._finalize_task(
                        run.pid, run.task_dir, "DONE", f"{last_out}\n\n[Verifier passed]\n{v_out}".strip()
                    )
                    return
                if attempt >= MAX_VERIFY_RETRIES or (run.harness_cfg is not None and not run.harness_cfg.resume_cmd):
                    self._finalize_task(
                        run.pid, run.task_dir, "FAILED", f"Verifier failed ({attempt + 1}x):\n{v_out}\n\n{last_out}"
                    )
                    return
                self._db_exec(
                    "UPDATE proc_table SET state = 'RUNNING', heartbeat_at = ? WHERE pid = ?", (utc_now_iso(), run.pid)
                )
                prompt = self._compose_prompt(
                    run.task_dir, f"Verifier `{run.verifier_cmd}` failed (attempt {attempt + 1}):\n{v_out}"
                )
        except Exception as exc:
            err = self.scrubber.scrub(t_scrub.scrub(str(exc)))
            self._finalize_task(run.pid, run.task_dir, "FAILED", f"Supervisor error: {err}")
        finally:
            broker.close()
            run.done_event.set()

    def _exec_attempt(
        self, run: _WorkerRun, sock_path: Path, scratch: Path, t_scrub: SecretScrubber,
        prompt: str, sid: str, use_resume: bool,
    ) -> tuple[int, str, str, str]:
        if run.harness_cfg is None:
            try:
                req = LLMRequest("AgentOS native_lite worker.", "", (ChatMessage(role="user", content=prompt),))
                resp = self._llm_factory().complete(req)
                self._add_usage(run.pid, resp.usage.input_tokens + resp.usage.output_tokens, 0.0, sid)
                return 0, self.scrubber.scrub(t_scrub.scrub(resp.text)), sid, ""
            except Exception as exc:
                return 1, self.scrubber.scrub(str(exc)), sid, "native_lite_error"
        r_cmd = run.harness_cfg.resume_cmd
        tmpl = r_cmd if (use_resume and r_cmd and (sid or "{sid}" not in " ".join(r_cmd))) else run.harness_cfg.cmd
        argv = [p.replace("{prompt}", prompt).replace("{sid}", sid) for p in tmpl]
        if shutil.which(argv[0]) is None and not Path(argv[0]).is_file():
            return 127, f"Harness binary not found: {argv[0]}", sid, "binary_not_found"
        if (rem := run.deadline_ts - time.time()) <= 0:
            return 124, "Deadline exceeded", sid, "deadline_exceeded"
        wb_rt = (run.wb.root / ".runtime").resolve()
        for d in (wb_rt, scratch):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        env = {
            **build_sanitized_env(scratch), "AGENTOS_PID": run.pid, "AGENTOS_SOCKET": str(sock_path),
            "AGENTOS_AUTH_TOKEN": run.auth_token, "WORKBENCH_RUNTIME": str(wb_rt),
        }
        env["PATH"] = f"{Path(sys.executable).absolute().parent}:{env.get('PATH', '/usr/bin:/bin')}"
        if run.profile.base_url:
            env["OPENAI_BASE_URL"] = run.profile.base_url
        if run.profile.model:
            env["AGENTOS_WORKER_MODEL"] = run.profile.model
        proc = subprocess.Popen(
            argv, cwd=str(run.work_dir), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )
        run.proc = proc
        timed_out = threading.Event()
        timer = threading.Timer(max(0.1, rem), lambda: (timed_out.set(), _kill_process_group(proc)))  # type: ignore[func-returns-value]
        timer.daemon = True
        timer.start()
        texts, breach, trace_p = [], "", run.task_dir / "trace.jsonl"
        try:
            if proc.stdout is not None:
                with trace_p.open("a", encoding="utf-8") as fh:
                    os.chmod(trace_p, 0o600)
                    for raw_ln in proc.stdout:
                        clean_ln = self.scrubber.scrub(t_scrub.scrub(raw_ln.rstrip("\n")))
                        fh.write(clean_ln + "\n")
                        fh.flush()
                        sid, t_d, c_d, txt = _parse_ndjson_event(clean_ln, sid)
                        if txt:
                            texts.append(txt)
                        tot_t, tot_c = self._add_usage(run.pid, t_d, c_d, sid)
                        if tot_t > run.max_tokens or tot_c > run.profile.max_cost_usd:
                            breach = "budget_exceeded"
                            _kill_process_group(proc)
                            break
            rc = proc.wait(timeout=5.0)
        finally:
            timer.cancel()
            _kill_process_group(proc)
        if timed_out.is_set():
            return 124, "\n".join(texts), sid, "deadline_exceeded"
        return rc, "\n".join(texts).strip(), sid, breach

    def _add_usage(self, pid: str, tok_delta: int, cost_delta: float, sid: str) -> tuple[int, float]:
        with self._open_db() as db:
            db.conn.execute(
                "UPDATE proc_table SET tokens_used = tokens_used + ?, cost_usd = cost_usd + ?, "
                "harness_sid = COALESCE(NULLIF(?, ''), harness_sid), heartbeat_at = ? WHERE pid = ?",
                (max(0, tok_delta), max(0.0, cost_delta), sid, utc_now_iso(), pid),
            )
            db.conn.commit()
            row = db.conn.execute("SELECT tokens_used, cost_usd FROM proc_table WHERE pid = ?", (pid,)).fetchone()
            return (int(row["tokens_used"]), float(row["cost_usd"])) if row else (0, 0.0)

    def _run_verifier(self, run: _WorkerRun, scratch: Path, t_scrub: SecretScrubber) -> tuple[bool, str]:
        self._db_exec(
            "UPDATE proc_table SET state = 'VERIFYING', heartbeat_at = ? WHERE pid = ?", (utc_now_iso(), run.pid)
        )
        argv = shlex.split(run.verifier_cmd)
        if not Path(argv[0]).is_absolute() and ("/" in argv[0] or argv[0].startswith(".")):
            argv[0] = str(ensure_within_directory((run.work_dir / argv[0]).resolve(), run.work_dir))
        try:
            proc = subprocess.run(
                argv, cwd=str(run.work_dir), env=build_sanitized_env(scratch), stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=max(1.0, min(120.0, run.deadline_ts - time.time())),
                check=False,
            )
            out = "\n".join(p for p in (proc.stdout, proc.stderr) if p).strip()
            return proc.returncode == 0, self.scrubber.scrub(t_scrub.scrub(out))[:4000]
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, f"Verifier execution failed: {self.scrubber.scrub(str(exc))}"

    def _finalize_task(self, pid: str, task_dir: Path, final_state: str, result_body: str) -> None:
        clean_body = self.scrubber.scrub(result_body).strip() or f"Task {pid} finished ({final_state})."
        result_path = task_dir / "result.md"
        atomic_write_text(result_path, clean_body + "\n", mode=0o600)
        with self._open_db() as db:
            cur = db.conn.execute("SELECT state FROM proc_table WHERE pid = ?", (pid,)).fetchone()
            if cur is not None and str(cur["state"]) == "KILLED":
                return
            db.conn.execute(
                "UPDATE proc_table SET state = ?, result_path = ?, heartbeat_at = ? WHERE pid = ?",
                (final_state, str(result_path), utc_now_iso(), pid),
            )
            db.conn.commit()
            payload = json.dumps(
                {"pid": pid, "state": final_state, "summary": _three_line_summary(clean_body),
                 "result_path": str(result_path)},
                ensure_ascii=False,
            )
            db.enqueue_inbox(priority=2, source=pid, event_type="task_done", payload=payload)

    def control(self, pid: str, action: str, payload: str = "") -> str:
        act, clean_payload = action.strip().lower(), self.scrubber.scrub(payload).strip()
        if act == "kill":
            return self.kill(pid, reason=clean_payload or "Killed via proc_ctl")
        with self._lock, self._open_db() as db:
            if (row := db.conn.execute("SELECT * FROM proc_table WHERE pid = ?", (pid,)).fetchone()) is None:
                raise ValueError(f"Unknown process pid: {pid!r}")
            if act == "status":
                return json.dumps({k: row[k] for k in PCB_STATUS_KEYS}, ensure_ascii=False)
            task_dir = Path(str(row["brief_path"])).resolve().parent
            inbox_p = task_dir / "inbox.md"
            prev = inbox_p.read_text(encoding="utf-8") if inbox_p.is_file() else ""
            if act == "steer":
                if not clean_payload:
                    raise ValueError("proc_ctl steer requires non-empty payload")
                atomic_write_text(inbox_p, f"{prev}[{utc_now_iso()}] STEER: {clean_payload}\n", mode=0o600)
                return f"Appended steering note to {pid}/inbox.md."
            if act == "resume":
                if str(row["state"]) not in {"BLOCKED_QUESTION", "BLOCKED_APPROVAL"}:
                    raise ValueError(f"Cannot resume process {pid} in state {row['state']!r}")
                atomic_write_text(inbox_p, f"{prev}[{utc_now_iso()}] RESUME: {clean_payload}\n", mode=0o600)
                wb_id = str(row["workbench"])
                wb = WorkbenchManifest.load_optional(wb_id, self.config.mounts[wb_id].resolve())
                profile = self._resolve_profile(wb, str(row["profile"]))
                harness_cfg = self._resolve_harness(str(row["harness"]))
                dl_dt = datetime.now(UTC) + timedelta(seconds=max(5, profile.timeout_sec))
                db.conn.execute(
                    "UPDATE proc_table SET state = 'RUNNING', blocked_reason = NULL, deadline_at = ?, "
                    "heartbeat_at = ? WHERE pid = ?",
                    (dl_dt.isoformat(timespec="seconds"), utc_now_iso(), pid),
                )
                db.conn.commit()
                self._launch_run(_WorkerRun(
                    pid, wb, profile, harness_cfg, str(row["auth_token"]), task_dir, Path(str(row["sandbox_path"])),
                    self._compose_prompt(task_dir, f"Pilot/ROOT answer: {clean_payload}"),
                    str(row["harness_sid"] or ""), str(row["verifier_cmd"] or ""), int(row["max_tokens"]),
                    dl_dt.timestamp(),
                ))
                return f"Resumed {pid}."
        raise ValueError(f"Unsupported proc_ctl action: {action!r}")

    def kill(self, pid: str, *, reason: str = "Killed") -> str:
        with self._lock:
            if (run := self._handles.get(pid)) is not None:
                run.killed_event.set()
                _kill_process_group(run.proc)
                if run.broker is not None:
                    run.broker.close()
        self._db_exec(
            "UPDATE proc_table SET state = 'KILLED', blocked_reason = ?, heartbeat_at = ? WHERE pid = ?",
            (self.scrubber.scrub(reason), utc_now_iso(), pid),
        )
        return f"Killed {pid}."

    def wait(self, pid: str, timeout: float = 10.0) -> bool:
        with self._lock:
            run = self._handles.get(pid)
        return run.done_event.wait(timeout=timeout) if run is not None else True

    def shutdown(self, *, mark_interrupted: bool = True) -> None:
        with self._lock:
            runs = list(self._handles.values())
        for r in runs:
            if not r.done_event.is_set():
                r.killed_event.set()
                _kill_process_group(r.proc)
                if r.broker is not None:
                    r.broker.close()
            if r.thread is not None:
                r.thread.join(timeout=2.0)
        if mark_interrupted:
            self._db_exec(
                "UPDATE proc_table SET state = 'INTERRUPTED', heartbeat_at = ? "
                "WHERE state IN ('QUEUED', 'RUNNING', 'VERIFYING')",
                (utc_now_iso(),),
            )

def _nested_str(val: Any, key: str) -> str | None:
    return str(val[key]) if isinstance(val, dict) and isinstance(val.get(key), str) else None

def _parse_ndjson_event(line: str, cur_sid: str) -> tuple[str, int, float, str]:
    if not (s := line.strip()).startswith("{"):
        return cur_sid, 0, 0.0, s
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        return cur_sid, 0, 0.0, s
    if not isinstance(obj, dict):
        return cur_sid, 0, 0.0, ""
    sid = str(obj.get("session_id") or obj.get("thread_id") or obj.get("sid") or cur_sid)
    u = obj.get("usage")
    tok = sum(int(u.get(k, 0) or 0) for k in USAGE_TOKEN_KEYS) if isinstance(u, dict) else int(
        obj.get("tokens_used", 0) or 0
    )
    cost = float(obj.get("total_cost_usd") or obj.get("cost_usd") or 0.0)
    cands = (
        obj.get("result"), obj.get("text"), _nested_str(obj.get("message"), "content"),
        _nested_str(obj.get("item"), "text"),
    )
    return sid, tok, cost, next((str(c) for c in cands if isinstance(c, str) and c), "")
