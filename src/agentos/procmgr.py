"""Declarative Worker Process Manager, PCB lifecycle, and `VERIFYING` oracle loop (`procmgr.py`)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agentos import artifacts, meter
from agentos.config import HarnessConfig, KernelConfig, ProfileConfig, WorkbenchManifest, atomic_write_text
from agentos.ctl import WorkerSocketBroker
from agentos.db import KernelDB, utc_now_iso
from agentos.guard import capture, guarded, stop_group, suspend
from agentos.llm import ChatMessage, LLMRequest, LLMResponse
from agentos.sandbox import (
    SandboxViolationError,
    SecretScrubber,
    build_sanitized_env,
    copy_workspace,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
    worker_command,
)
from agentos_adapters.memory import worker_search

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
    outputs: dict[str, bool] = field(default_factory=dict)
    paused: bool = False
    attempt: int = 0
    units: int = 0
    reported_cost: int | None = None
    broker: WorkerSocketBroker | None = None
    thread: threading.Thread | None = None
    killed_event: threading.Event = field(default_factory=threading.Event)
    resuming: bool = False
    escalated_state: str = ""
    done_event: threading.Event = field(default_factory=threading.Event)

def _revision(task: Path, message: str) -> str:
    digest = hashlib.sha256(message.encode())
    for path in sorted(task.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Cannot approve a task with links or special files")
        digest.update(str(path.relative_to(task)).encode() + b"\0")
        if path.is_file():
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()

class ProcessManager:
    """Supervises isolated declarative CLI workers (`pi`, `claude_code`, `codex`, `agy`, `native_lite`)."""

    def __init__(
        self, config: KernelConfig, scrubber: SecretScrubber, *, base_secrets: tuple[str, ...] = (),
        complete: Callable[[LLMRequest, str, float, int], LLMResponse],
    ) -> None:
        self.config, self.scrubber, self._base_secrets = config, scrubber, base_secrets
        self._complete = complete
        self._lock = threading.Lock()
        self._handles: dict[str, _WorkerRun] = {}

    def _open_db(self) -> KernelDB:
        return KernelDB(
            self.config.home / "runtime" / "kernel.sqlite",
            scrub_fn=self.scrubber.scrub, initialize=False,
        )

    def _db_exec(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with self._open_db() as db:
            db.conn.execute(sql, params)
            db.conn.commit()

    def _check_policy(self, wb: WorkbenchManifest, key: str) -> None:
        if wb.id != key or wb.egress_allowlist or wb.sandbox == "docker":
            raise ValueError("Mount id mismatch or unsupported egress/docker policy")
        if wb.sandbox == "local" and key not in self.config.security.trusted_local_workers:
            raise SandboxViolationError("Local worker requires explicit trusted_local_workers permission")

    def _resolve_profile(self, wb: WorkbenchManifest, explicit: str | None) -> ProfileConfig:
        name = (explicit or "").strip() or wb.default_profile
        if name not in self.config.profiles:
            raise ValueError(f"Unknown worker profile {name!r}; available: {sorted(self.config.profiles)}")
        return self.config.profiles[name]

    def _resolve_harness(self, name: str) -> HarnessConfig | None:
        if name == "native_lite":
            return None
        if (h := self.config.harnesses.get(name)) is None or not h.enabled or not h.cmd:
            raise ValueError(f"Worker harness {name!r} is missing or disabled in kernel.toml")
        return h

    def _validate_verifier_cmd(self, verifier_cmd: str, wb_root: Path) -> list[str]:
        if not (argv := shlex.split(verifier_cmd)):
            raise ValueError("Empty verifier_cmd")
        if any(".." in Path(tok).parts for tok in argv):
            raise SandboxViolationError("verifier_cmd must not contain '..' path traversal")
        if "/" in argv[0] and not Path(argv[0]).is_absolute():
            resolved = ensure_within_directory(wb_root / argv[0], wb_root)
            if resolved.is_relative_to(resolve_workbench_secrets_dir(wb_root)):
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
        self._handles = {pid: r for pid, r in self._handles.items() if not r.done_event.is_set()}
        self._handles[run.pid] = run
        try:
            run.thread.start()
        except RuntimeError:
            self._handles.pop(run.pid)
            self._finalize_task(run.pid, run.task_dir, "FAILED", "Could not start worker thread")

    def spawn(
        self, *, workbench_id: str, brief_text: str, parent_epoch: int, profile_name: str | None = None,
        max_tokens: int = DEFAULT_MAX_TOKENS, depth: int = 1, target: str = "cli", parent_run: int = 0,
    ) -> str:
        wb_key = workbench_id.strip()
        if wb_key not in self.config.mounts:
            raise ValueError(f"Unknown workbench {wb_key!r}; mounted: {sorted(self.config.mounts)}")
        if depth > self.config.supervisor.max_spawn_depth:
            raise ValueError(f"Spawn depth {depth} exceeds max_spawn_depth={self.config.supervisor.max_spawn_depth}")
        if not brief_text.strip():
            raise ValueError("proc_spawn requires non-empty brief content")
        wb = WorkbenchManifest.load_optional(wb_key, self.config.mounts[wb_key].resolve())
        self._check_policy(wb, wb_key)
        profile = self._resolve_profile(wb, profile_name)
        harness_cfg = self._resolve_harness(profile.harness)
        outputs = artifacts.declarations(self.config.home, wb.id)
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
            while task_dir.exists() or task_dir.is_symlink():
                last = (last or 0) + 1
                pid = f"task_{last + 1:04d}"
                task_dir = task_dir.parent / pid
            work_dir, brief_path = task_dir / "work", task_dir / "brief.md"
            task_dir.mkdir(parents=True, mode=0o700)
            tail = db.recent_ui_log(limit=max(1, self.config.root.ui_tail_messages))
            lref = f"lines {tail[0].id}..{tail[-1].id}" if tail else "lines 0..0"
            atomic_write_text(
                brief_path,
                f"{self.scrubber.scrub(brief_text).rstrip()}\n\n---\nSource UI Log: logs/ui_log.jsonl ({lref})\n",
                mode=0o600,
            )
            atomic_write_text(task_dir / "inbox.md", "", mode=0o600)
            now_dt = datetime.now(UTC)
            dl_dt, tok_cap = now_dt + timedelta(seconds=profile.timeout_sec), max(1, max_tokens)
            s_iso = now_dt.isoformat(timespec="seconds")
            db.conn.execute(
                "INSERT INTO proc_table(pid, auth_token, parent_epoch, workbench, profile, harness, state, "
                "sandbox_path, brief_path, result_path, verifier_cmd, depth, tokens_used, max_tokens, cost_usd, "
                "max_cost_usd, started_at, deadline_at, heartbeat_at, target) "
                "VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?, ?)",
                (pid, auth_tok, parent_epoch, wb.id, profile.name, profile.harness, str(work_dir), str(brief_path),
                 str(task_dir / "result.md"), eff_verifier or None, depth, tok_cap, profile.max_cost_usd,
                 s_iso, dl_dt.isoformat(timespec="seconds"), s_iso, target),
            )
            if parent_run:
                db.conn.execute("INSERT INTO spawned VALUES(?,?)", (pid, parent_run))
            db.conn.commit()
            self._launch_run(_WorkerRun(
                pid, wb, profile, harness_cfg, auth_tok, task_dir, work_dir,
                self._compose_prompt(task_dir) if harness_cfg else self.scrubber.scrub(brief_text), "",
                eff_verifier, tok_cap, dl_dt.timestamp(), outputs=outputs,
            ))
            return pid

    def _supervise_worker(self, run: _WorkerRun) -> None:
        sock_path = self.config.home / "runtime" / "sockets" / f"{run.pid}.sock"
        scratch = run.task_dir / "scratch"
        t_scrub = SecretScrubber([*self._base_secrets, run.auth_token])

        def _on_escalate(kind: str, message: str, diff_path: str) -> None:
            run.escalated_state = "BLOCKED_APPROVAL" if kind == "approval" else "BLOCKED_QUESTION"
            stop_group(run.proc)
            detail = message + (f" (diff: {diff_path})" if diff_path else "")
            with self._open_db() as db:
                db.transition(run.pid, run.escalated_state, detail)

        def skill(name: str, args: str, execute: Callable[[], tuple[int, str]]) -> tuple[int, str]:
            with self._open_db() as db:
                op = db.intent(run.attempt, "skill", args, name, run.wb.id)
                meter.reserve(db, op, meter.policy(self.config.home), name, bounded=False)
                meter.dispatch(db, op)
                try:
                    code, response = execute()
                except BaseException:
                    meter.uncertain(db, op)
                    raise
                if code:
                    meter.uncertain(db, op)
                else:
                    meter.settle(db, op, units=1, unit="calls")
                    db.outcome(op, "responded", response)
                meter.sync_worker(db, run.pid)
                return code, response

        broker = WorkerSocketBroker(invoke=skill,
            pid=run.pid, sock_path=sock_path, auth_token=run.auth_token, workbench=run.wb, work_dir=run.work_dir,
            allowed_skills=self.config.security.broker_skills,
            recall=lambda args: worker_search(self.config, run.wb.id, args, self.scrubber),
            scratch_home=run.task_dir / "broker", base_secrets=self._base_secrets, on_escalate=_on_escalate,
        )
        run.broker = broker
        try:
            if run.harness_cfg is None and not run.verifier_cmd:
                run.work_dir.mkdir(mode=0o700, exist_ok=True)
            elif not run.work_dir.exists():
                copy_workspace(run.wb.root, run.work_dir, {run.wb.root / run.wb.secrets_dir})
            if run.killed_event.is_set():
                return
            scratch.mkdir(mode=0o700, exist_ok=True)
            if run.harness_cfg:
                broker.start()
            sid, prompt, last_out = run.initial_sid, run.initial_prompt, ""
            for attempt in range(MAX_VERIFY_RETRIES + 1):
                if run.killed_event.is_set() or run.escalated_state:
                    return
                with self._open_db() as db:
                    run.attempt = db.start_run(run.pid)
                    run.units, run.reported_cost = 0, None
                    if run.harness_cfg:
                        call = db.intent(run.attempt, "cli", prompt, run.profile.harness, run.wb.id)
                        meter.reserve(db, call, meter.policy(self.config.home), run.profile.harness, bounded=False)
                        meter.dispatch(db, call)
                rc, out_txt, sid, fail_why = self._exec_attempt(
                    run, sock_path, scratch, t_scrub, prompt, sid, run.resuming or attempt > 0
                )
                with self._open_db() as db:
                    if run.harness_cfg:
                        if fail_why or rc:
                            meter.uncertain(db, call)
                        else:
                            meter.settle(db, call, units=run.units or None, actual=run.reported_cost,
                                         receipt=f"worker:{call}")
                            db.outcome(call, "reported", out_txt)
                        meter.sync_worker(db, run.pid)
                    db.finish_run(run.attempt, "failed" if fail_why or rc else "reported", out_txt)
                last_out = out_txt
                if run.killed_event.is_set() or run.escalated_state:
                    return
                if fail_why or rc != 0:
                    why = fail_why or f"exit_code={rc}"
                    self._finalize_task(run.pid, run.task_dir, "FAILED", f"Failed ({why}):\n{last_out}")
                    return
                if not last_out.strip():
                    self._finalize_task(run.pid, run.task_dir, "FAILED", "Worker produced no textual result.")
                    return
                if not run.verifier_cmd:
                    self._finalize_task(run.pid, run.task_dir, "DONE", last_out)
                    return
                with self._open_db() as db:
                    check = db.intent(run.attempt, "verify", run.verifier_cmd, "local", run.wb.id)
                    meter.reserve(db, check, meter.policy(self.config.home), "verifier",
                                  local=run.wb.sandbox == "bwrap", bounded=False)
                    meter.dispatch(db, check)
                v_ok, v_out = self._run_verifier(run, scratch, t_scrub)
                with self._open_db() as db:
                    meter.settle(db, check, units=1, unit="checks")
                    meter.sync_worker(db, run.pid)
                    db.outcome(check, "passed" if v_ok else "failed", last_out)
                    db.finish_run(run.attempt, "verified" if v_ok else "rejected", last_out)
                if run.killed_event.is_set() or run.escalated_state:
                    return
                if v_ok:
                    self._finalize_task(
                        run.pid, run.task_dir, "DONE", f"{last_out}\n\n[Verifier passed]\n{v_out}".strip()
                    )
                    return
                if attempt >= MAX_VERIFY_RETRIES or not run.harness_cfg or not run.harness_cfg.resume_cmd:
                    self._finalize_task(
                        run.pid, run.task_dir, "FAILED", f"Verifier failed ({attempt + 1}x):\n{v_out}\n\n{last_out}"
                    )
                    return
                self._db_exec(
                    "UPDATE proc_table SET state = 'RUNNING', heartbeat_at = ? WHERE pid=? AND state='VERIFYING'",
                    (utc_now_iso(), run.pid)
                )
                prompt = self._compose_prompt(
                    run.task_dir, f"Verifier `{run.verifier_cmd}` failed (attempt {attempt + 1}):\n{v_out}"
                )
        except Exception as exc:
            if run.killed_event.is_set() or run.escalated_state:
                return
            err = self.scrubber.scrub(t_scrub.scrub(str(exc)))
            self._finalize_task(run.pid, run.task_dir, "FAILED", f"Supervisor error: {err}")
        finally:
            broker.close()
            run.done_event.set()

    def _exec_attempt(
        self, run: _WorkerRun, sock_path: Path, scratch: Path, t_scrub: SecretScrubber,
        prompt: str, sid: str, use_resume: bool,
    ) -> tuple[int, str, str, str]:
        if run.deadline_ts <= time.time():
            return 124, "", sid, "deadline_exceeded"
        if run.harness_cfg is None:
            try:
                req = LLMRequest("Answer from the supplied brief only. No tools or filesystem access.",
                                 "", (ChatMessage(role="user", content=prompt),))
                resp = self._complete(req, run.pid, run.deadline_ts - time.time(), run.attempt)
                if run.killed_event.is_set():
                    return 1, "", sid, "cancelled"
                used, _ = self._add_usage(run.pid, resp.usage.input_tokens + resp.usage.output_tokens, 0.0, sid)
                if used > run.max_tokens or time.time() > run.deadline_ts:
                    return 1, "", sid, "budget_or_deadline_exceeded"
                return 0, self.scrubber.scrub(t_scrub.scrub(resp.text)), sid, ""
            except Exception as exc:
                return 1, self.scrubber.scrub(str(exc)), sid, "native_lite_error"
        r_cmd = run.harness_cfg.resume_cmd
        if use_resume and (not r_cmd or (not sid and "{sid}" in " ".join(r_cmd))):
            return 1, "", sid, "missing_resume_command_or_session"
        tmpl = r_cmd if use_resume else run.harness_cfg.cmd
        argv = [p.replace("{prompt}", prompt).replace("{sid}", sid) for p in tmpl]
        if (rem := run.deadline_ts - time.time()) <= 0:
            return 124, "Deadline exceeded", sid, "deadline_exceeded"
        env = {
            **build_sanitized_env(scratch), "AGENTOS_PID": run.pid, "AGENTOS_SOCKET": str(sock_path),
            "AGENTOS_AUTH_TOKEN": run.auth_token, "WORKBENCH_RUNTIME": str(scratch),
        }
        env["PATH"] = f"{Path(sys.executable).absolute().parent}:{env.get('PATH', '/usr/bin:/bin')}"
        if run.profile.base_url:
            env["OPENAI_BASE_URL"] = run.profile.base_url
        if run.profile.model:
            env["AGENTOS_WORKER_MODEL"] = run.profile.model
        argv = (worker_command(argv, run.work_dir, env, socket=sock_path)
                if run.wb.sandbox == "bwrap" else guarded(argv))
        proc = subprocess.Popen(
            argv, cwd=str(run.work_dir), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )
        run.proc, run.paused = proc, False
        if run.killed_event.is_set():
            stop_group(proc)
        timed_out = threading.Event()
        def expire() -> None:
            timed_out.set()
            stop_group(proc)
        timer = threading.Timer(rem, expire)
        timer.daemon = True
        timer.start()
        texts, breach, trace_p = [], "", run.task_dir / "trace.jsonl"
        try:
            if proc.stdout is not None:
                with trace_p.open("a", encoding="utf-8") as fh:
                    os.chmod(trace_p, 0o600)
                    stream = proc.stdout
                    total = 0
                    while raw_ln := stream.readline(262145):
                        total += len(raw_ln)
                        if len(raw_ln) > 262144 or total > 4_194_304:
                            breach = "output_limit"
                            stop_group(proc)
                            break
                        clean_ln = self.scrubber.scrub(t_scrub.scrub(raw_ln.rstrip("\n")))
                        sid, t_d, c_d, txt = _parse_ndjson_event(clean_ln, sid)
                        run.units += t_d
                        if c_d:
                            run.reported_cost = (run.reported_cost or 0) + meter.micros(c_d)
                        fh.write(json.dumps({"call": run.attempt, "tokens": t_d, "result": bool(txt)}) + "\n")
                        if txt:
                            texts.append(txt)
                        tot_t, tot_c = self._add_usage(run.pid, t_d, c_d, sid)
                        if tot_t > run.max_tokens or tot_c > run.profile.max_cost_usd:
                            breach = "budget_exceeded"
                            stop_group(proc)
                            break
            rc = proc.wait()
        finally:
            timer.cancel()
            run.proc = None
            if proc.stdout:
                proc.stdout.close()
            stop_group(proc)
        if timed_out.is_set():
            return 124, "\n".join(texts), sid, "deadline_exceeded"
        return rc, "\n".join(texts).strip(), sid, breach

    def _add_usage(self, pid: str, tok_delta: int, cost_delta: float, sid: str) -> tuple[int, float]:
        if not math.isfinite(cost_delta):
            raise ValueError("Invalid reported cost")
        with self._open_db() as db:
            db.conn.execute(
                "UPDATE proc_table SET tokens_used=tokens_used+?, "
                "cost_usd=CASE WHEN ?>0 THEN COALESCE(cost_usd,0)+? ELSE cost_usd END, "
                "harness_sid = COALESCE(NULLIF(?, ''), harness_sid), heartbeat_at = ? WHERE pid = ?",
                (max(0, tok_delta), cost_delta, cost_delta, sid, utc_now_iso(), pid),
            )
            db.conn.commit()
            row = db.conn.execute("SELECT tokens_used, cost_usd FROM proc_table WHERE pid = ?", (pid,)).fetchone()
            return (int(row["tokens_used"]), float(row["cost_usd"] or 0)) if row else (0, 0.0)

    def _run_verifier(self, run: _WorkerRun, scratch: Path, t_scrub: SecretScrubber) -> tuple[bool, str]:
        self._db_exec(
            "UPDATE proc_table SET state = 'VERIFYING', heartbeat_at = ? WHERE pid=? AND state='RUNNING'",
            (utc_now_iso(), run.pid)
        )
        argv, env = shlex.split(run.verifier_cmd), build_sanitized_env(scratch)
        if run.wb.sandbox == "bwrap":
            argv = worker_command(argv, run.work_dir, env, socket=None)
        if run.killed_event.is_set() or run.deadline_ts <= time.time():
            raise TimeoutError("deadline_exceeded")
        rc, output = capture(argv, run.work_dir, env, min(120, run.deadline_ts - time.time()),
                             cancelled=run.killed_event)
        return rc == 0, self.scrubber.scrub(t_scrub.scrub(output))[:4000]

    def _finalize_task(self, pid: str, task_dir: Path, final_state: str, result_body: str) -> None:
        body = self.scrubber.scrub(result_body).strip()
        try:
            atomic_write_text(task_dir / "result.md", body + "\n")
            if final_state == "DONE":
                run = self._handles[pid]
                if artifacts.declarations(self.config.home, run.wb.id) != run.outputs:
                    raise ValueError("Output policy changed")
                with self._open_db() as db:
                    artifacts.register(db, task_dir, run.attempt, run.outputs,
                                       SecretScrubber([*self._base_secrets, run.auth_token]))
        except (OSError, ValueError):
            final_state, body = "FAILED", "Unable to store report or declared outputs. Check policy and permissions."
        with self._open_db() as db:
            db.transition(pid, final_state, body)

    def control(self, pid: str, action: str, payload: str = "", *, operator: bool = False) -> str:
        act, clean_payload = action.strip().lower(), self.scrubber.scrub(payload).strip()
        if act == "kill":
            return self.kill(pid, reason=clean_payload or "Killed via proc_ctl")
        with self._lock, self._open_db() as db:
            if (row := db.conn.execute("SELECT * FROM proc_table WHERE pid = ?", (pid,)).fetchone()) is None:
                raise ValueError(f"Unknown process pid: {pid!r}")
            if act in ("pause", "continue") and operator:
                run = self._handles.get(pid)
                if not run or not (proc := run.proc) or proc.poll() is not None or row["state"] != "RUNNING":
                    raise ValueError("Only a live CLI process can be paused")
                pause = act == "pause"
                if pause == run.paused:
                    raise ValueError("Process already in requested state")
                suspend(proc, pause)
                run.paused = pause
                return f"{pid}: {act} (original deadline unchanged)"
            if act == "status":
                return json.dumps({k: row[k] for k in PCB_STATUS_KEYS}, ensure_ascii=False)
            if act == "result":
                if not row["result_body"] or row["state"] not in {"DONE", "FAILED"}:
                    raise ValueError("No recorded result")
                return str(row["result_body"])
            task_dir = Path(str(row["brief_path"])).resolve().parent
            if row["state"] == "BLOCKED_APPROVAL":
                if not operator or act not in {"review", "approve"} or not self.wait_unlocked(pid):
                    raise ValueError("Only the operator can review and approve a stopped task")
                manifest = WorkbenchManifest.load_optional(row["workbench"], self.config.mounts[row["workbench"]])
                policy = repr((manifest, self.config.security, self.config.harnesses, self.config.profiles))
                revision = _revision(task_dir, row["blocked_reason"] + row["auth_token"] + policy)
                if act == "review":
                    return f"{row['blocked_reason']}\nRevision: {revision}\nExpires: {row['deadline_at']}"
                if clean_payload != revision or datetime.fromisoformat(row["deadline_at"]) <= datetime.now(UTC):
                    raise ValueError("Revision changed or approval expired")
                act, clean_payload = "resume", f"Approved revision {revision}"
            inbox_p = task_dir / "inbox.md"
            prev = inbox_p.read_text(encoding="utf-8") if inbox_p.is_file() else ""
            if act == "steer":
                if row["state"] not in {"RUNNING", "VERIFYING", "BLOCKED_QUESTION"}:
                    raise ValueError("Task cannot accept steering")
                if not clean_payload:
                    raise ValueError("proc_ctl steer requires non-empty payload")
                atomic_write_text(inbox_p, f"{prev}[{utc_now_iso()}] STEER: {clean_payload}\n", mode=0o600)
                return f"Appended steering note to {pid}/inbox.md."
            if act == "resume":
                if str(row["state"]) not in {"BLOCKED_QUESTION", "BLOCKED_APPROVAL"}:
                    raise ValueError(f"Cannot resume process {pid} in state {row['state']!r}")
                if not clean_payload or not self.wait_unlocked(pid):
                    raise ValueError("Missing answer or worker still stopping")
                count = db.conn.execute("SELECT COUNT(*) FROM proc_table WHERE state IN ('RUNNING','VERIFYING')")
                if count.fetchone()[0] >= self.config.supervisor.max_concurrent_workers:
                    raise ValueError("max_concurrent_workers reached")
                wb_id = str(row["workbench"])
                wb = WorkbenchManifest.load_optional(wb_id, self.config.mounts[wb_id].resolve())
                self._check_policy(wb, wb_id)
                if wb.verifier_cmd != (row["verifier_cmd"] or ""):
                    raise ValueError("Verifier changed")
                profile = self._resolve_profile(wb, str(row["profile"]))
                harness_cfg = self._resolve_harness(str(row["harness"]))
                dl_dt = datetime.now(UTC) + timedelta(seconds=profile.timeout_sec)
                if harness_cfg and not row["harness_sid"] and "{sid}" in " ".join(harness_cfg.resume_cmd):
                    raise ValueError("Missing worker session id")
                if harness_cfg and not harness_cfg.resume_cmd:
                    raise ValueError("No resume command configured")
                token = secrets.token_hex(24)
                atomic_write_text(inbox_p, f"{prev}[{utc_now_iso()}] RESUME: {clean_payload}\n")
                db.conn.execute(
                    "UPDATE proc_table SET state='RUNNING',auth_token=?,blocked_reason=NULL, deadline_at = ?, "
                    "heartbeat_at = ? WHERE pid = ?",
                    (token, dl_dt.isoformat(timespec="seconds"), utc_now_iso(), pid),
                )
                db.conn.commit()
                self._launch_run(_WorkerRun(
                    pid, wb, profile, harness_cfg, token, task_dir, Path(str(row["sandbox_path"])),
                    self._compose_prompt(task_dir, f"Pilot/ROOT answer: {clean_payload}"),
                    str(row["harness_sid"] or ""), str(row["verifier_cmd"] or ""), int(row["max_tokens"]),
                    dl_dt.timestamp(), resuming=True, outputs=artifacts.declarations(self.config.home, wb.id),
                ))
                return f"Resumed {pid}."
        raise ValueError(f"Unsupported proc_ctl action: {action!r}")

    def paused(self) -> list[str]:
        with self._lock:
            return [pid for pid, run in self._handles.items() if run.paused and run.proc is not None]

    def wait_unlocked(self, pid: str) -> bool:
        return pid not in self._handles or self._handles[pid].done_event.is_set()

    def kill(self, pid: str, *, reason: str = "Killed") -> str:
        with self._lock, self._open_db() as db:
            if not db.transition(pid, "KILLED", reason):
                raise ValueError(f"Unknown or inactive process: {pid}")
            if (run := self._handles.get(pid)) and not run.done_event.is_set():
                run.killed_event.set()
                stop_group(run.proc)
                if run.broker:
                    run.broker.close()
        return f"Killed {pid}."

    def wait(self, pid: str, timeout: float = 10.0) -> bool:
        with self._lock:
            run = self._handles.get(pid)
        return run.done_event.wait(timeout=timeout) if run is not None else True

    def shutdown(self, *, mark_interrupted: bool = True) -> None:
        with self._lock:
            runs = list(self._handles.values())
        for run in runs:
            if not run.done_event.is_set():
                run.killed_event.set()
                stop_group(run.proc)
        with self._open_db() as db:
            for run in runs:
                if run.thread:
                    run.thread.join(timeout=2.0)
                if mark_interrupted:
                    db.transition(run.pid, "INTERRUPTED", "Supervisor stopped. Check artifacts before retrying.")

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
