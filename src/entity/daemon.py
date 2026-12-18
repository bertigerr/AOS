"""Single-threaded sequential ROOT Event Loop, single-owner lock, and Stage 2 syscall dispatcher."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import logging
import os
import shlex
import threading
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from entity import memory, meter
from entity.config import (
    KernelConfig,
    RootConfig,
    WorkbenchManifest,
    atomic_write_text,
    edit_root_settings,
    resolve_secret_ref,
)
from entity.ctl import resolve_skill_dir, resolve_skill_entrypoint, run_brokered_skill, run_sandboxed_skill
from entity.db import InboxEvent, KernelDB, digest, utc_now_iso
from entity.mmu import EpochMMU, RotationRecord
from entity.model import (
    ConfiguredLLMClient,
    EventSink,
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResponse,
    StreamEvent,
    StreamEventKind,
    StreamingLLMClient,
    ToolCall,
    ToolResult,
    ToolSpec,
    TurnCancelledError,
)
from entity.procmgr import ProcessManager
from entity.sandbox import (
    SandboxViolationError,
    SecretScrubber,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
    run_configured_bash,
    safe_list_dir,
    safe_read_file,
    safe_read_target,
)
from entity.watch import check_watches


def _spec(name: str, desc: str, props: dict[str, str], req: tuple[str, ...] = ()) -> ToolSpec:
    schema: dict[str, Any] = {"type": "object", "properties": {k: {"type": v} for k, v in props.items()}}
    if req:
        schema["required"] = list(req)
    return ToolSpec(name=name, description=desc, input_schema=schema)

MEM_TOOL = _spec("mem_search", "Search scoped local memory (past epochs, state, PILOT LOG, workbench docs) as data. "
                 "Private recall blocks web_search until session_rotate.",
                 {"query": "string", "workbench": "string", "from": "string", "to": "string"}, ("query",))
FS_LIST_TOOL = _spec("fs_list", "Read-only dir listing inside workbench/scratch (hides .creds/).",
                     {"workbench": "string", "path": "string"})
FS_READ_TOOL = _spec("fs_read", "Read-only UTF-8 file reader bounded to workbench/scratch (blocks .creds/).",
                     {"path": "string", "workbench": "string", "start_line": "integer", "max_lines": "integer",
                      "cursor": "string"},
                     ("path",))
BWRAP_BASH_TOOL = _spec("bash", "Execute command inside Linux bwrap (filtered read-only copy, offline).",
                        {"cmd": "string", "workbench": "string", "timeout": "integer"}, ("cmd",))
HOST_BASH_TOOL = _spec("bash", "Execute command in UNSANDBOXED host bash with operator permissions.",
                       {"cmd": "string", "workbench": "string", "timeout": "integer"}, ("cmd",))
STATE_UPDATE_TOOL = _spec("state_update", "Atomically update local <workbench>/state.md without touching Zone A/B.",
                          {"workbench": "string", "new_state_md": "string"}, ("workbench", "new_state_md"))
SESSION_ROTATE_TOOL = _spec(
    "session_rotate",
    "Atomically write global/state.md (<120 lines), archive & reboot epoch. "
    "Always include your full visible reply to the Pilot in assistant text or the optional 'reply' field.",
    {"new_global_state_md": "string", "note": "string", "reply": "string"},
    ("new_global_state_md",),
)
PROC_SPAWN_TOOL = _spec("proc_spawn", "Asynchronously spawn an isolated CLI worker and return pid.",
                        {"workbench": "string", "brief": "string", "brief_path": "string", "profile": "string"},
                        ("workbench",))
WATCH_TOOL = _spec("watch_list", "Read operator file watches and decisions for one workbench.",
                   {"workbench": "string"}, ("workbench",))
PROC_CTL_TOOL = _spec("proc_ctl", "Worker status, result, steer, resume (questions only), kill.",
                      {"pid": "string", "action": "string", "payload": "string"}, ("pid", "action"))
ESCALATE_TOOL = _spec("escalate", "Request explicit Pilot approval or decision before a sensitive action.",
                      {"kind": "string", "message": "string", "diff_path": "string"}, ("kind", "message"))
SKILL_RUN_TOOL = ToolSpec(
    name="skill_run",
    description=(
        "Execute an approved deterministic workbench skill (offline bwrap) or broker_skills entry "
        "(out-of-process with .creds and scrubbed output) directly at ~0 LLM tokens."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "workbench": {"type": "string"},
            "skill": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["workbench", "skill"],
    },
)

class ContextDenied(LLMError):
    """An operator decision is required, not a retry."""

class _UnconfiguredLLM:
    def check_configured(self) -> None:
        raise ValueError("Set the ROOT API key or run entity chatgpt login before starting chat")

    def complete(self, request: LLMRequest) -> LLMResponse:
        raise LLMError("No LLM client configured; pass llm=... or open via entity_adapters.runtime.open_runtime()")

@dataclass(frozen=True, slots=True)
class ToolExtension:
    """Optional userland tool wired into KernelRuntime by adapters (never imported by the kernel)."""

    name: str
    spec_fn: Callable[[KernelRuntime], ToolSpec | None]
    handler: Callable[[KernelRuntime, dict[str, Any]], str]
    recipient: str = "local"
    egress: bool = False
    max_output_chars: int = 0

@dataclass(frozen=True, slots=True)
class KernelExtensions:
    """Optional adapter hooks injected into KernelRuntime at startup."""

    tools: tuple[ToolExtension, ...] = ()
    reconcile: Callable[[KernelDB, dict[str, Any]], str] | None = None
    llm_factory: Callable[[RootConfig], LLMClient] | None = None
    on_epoch_rotated: Callable[[KernelRuntime, RotationRecord], Any] | None = None
    footer_fields: Callable[[KernelRuntime], tuple[str, ...]] | None = None

class RuntimeBusyError(RuntimeError):
    """Raised when another live KernelRuntime already holds the exclusive AGENTOS_HOME lock."""

class HomeRuntimeLock:
    """Process-lifetime exclusive OS flock preventing split-brain EpochMMU mutations."""

    def __init__(self, fd: int, lock_path: Path) -> None:
        self._fd, self.lock_path = fd, lock_path

    @classmethod
    def acquire(cls, home: Path, *, owner: str = "kernel") -> HomeRuntimeLock:
        (home / "runtime").mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = home / "runtime" / "kernel.lock"
        if lock_path.resolve() != lock_path or (lock_path.exists() and lock_path.stat().st_nlink != 1):
            raise ValueError("Invalid owner lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.chmod(lock_path, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            holder = "unknown owner"
            with contextlib.suppress(OSError):
                holder = os.pread(fd, 512, 0).decode("utf-8", errors="replace").strip() or holder
            os.close(fd)
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                raise RuntimeBusyError(
                    f"AgentOS home {home} is already owned by an active runtime ({holder})."
                ) from None
            raise
        meta = json.dumps({"pid": os.getpid(), "owner": owner, "acquired_at": utc_now_iso()}, ensure_ascii=False)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (meta + "\n").encode("utf-8"))
        os.fsync(fd)
        return cls(fd, lock_path)

    def release(self) -> None:
        if getattr(self, "_fd", None) is not None:
            fd = self._fd
            self._fd = None  # type: ignore[assignment]
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

@dataclass(frozen=True, slots=True)
class TurnResult:
    reply_text: str
    epoch_id: int
    ctx_pct: float
    kv_hit_pct: float | None
    tool_calls_executed: int
    rotated_to_epoch: int | None = None
    status: str = "completed"

TRACE_ROTATE_BYTES = 128 * 1024 * 1024

@dataclass(slots=True)
class _TurnTrace:
    """Opt-in cold ROOT diagnostics. Never used as input or as an operation journal."""

    path: Path | None
    event_id: int
    run_id: int
    scrub: Callable[[str], str]
    _previous: LLMRequest | None = None

    def request(self, request: LLMRequest, epoch_id: int, *, fits: bool, compacted: bool) -> None:
        if self.path is None:
            return
        # Each turn stands alone. Within it, repeat a snapshot only if the request stopped being append-only.
        prev, self._previous = self._previous, request
        if (prev and not compacted and prev.zone_a == request.zone_a and prev.zone_b == request.zone_b
                and prev.tools == request.tools and prev.force_tool_name == request.force_tool_name
                and request.messages[:len(prev.messages)] == prev.messages):
            self.record("request_delta", epoch_id=epoch_id, fits=fits, offset=len(prev.messages),
                        messages=request.messages[len(prev.messages):])
        else:
            self.record("request", epoch_id=epoch_id, fits=fits, compacted=compacted, request=request)

    def _clean(self, value: object) -> object:
        # Scrub strings before JSON escaping. Opaque provider signatures are not diagnostic data.
        if isinstance(value, str):
            return self.scrub(value)
        if is_dataclass(value):
            return {f.name: self._clean(getattr(value, f.name)) for f in fields(value)
                    if not (isinstance(value, ToolCall) and f.name == "thought_signature")}
        if isinstance(value, dict):
            return {self.scrub(str(k)): self._clean(v) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [self._clean(item) for item in value]
        return value

    def record(self, kind: str, **data: object) -> None:
        if self.path is None:
            return
        try:
            if kind == "start":
                self.path.parent.mkdir(exist_ok=True, mode=0o700)
                if self.path.exists() and self.path.lstat().st_size >= TRACE_ROTATE_BYTES:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))
            row = {"ts": utc_now_iso(), "event_id": self.event_id, "run_id": self.run_id, "kind": kind,
                   **{key: self._clean(value) for key, value in data.items()}}
            line = json.dumps(row, ensure_ascii=False, allow_nan=False)
            with open(self.path, "a", encoding="utf-8", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)) as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(line + "\n")
        except Exception as exc:
            # Never turn an already dispatched operation into a retry over a missing diagnostic.
            self.path = None
            logging.getLogger(__name__).warning("Verbose trace unavailable for event %s: %s",
                                                self.event_id, type(exc).__name__)

class KernelRuntime:
    """Deterministic single-threaded ROOT supervisor loop (single-owner locked, P0 + P1..P3)."""

    def __init__(
        self, config: KernelConfig, db: KernelDB, llm: LLMClient, *, mmu: EpochMMU | None = None,
        scrubber: SecretScrubber | None = None, max_tool_steps: int = 12,
        before_io_hook: Callable[[], None] | None = None, owner: str = "kernel",
        verbose: bool = False, extensions: KernelExtensions | None = None,
        _lock: HomeRuntimeLock | None = None, _owns_db: bool = True, _custom_llm: bool = True,
    ) -> None:
        self._lock = _lock if _lock is not None else HomeRuntimeLock.acquire(config.home, owner=owner)
        self._owns_db, self._closed, self._custom_llm = _owns_db, False, _custom_llm
        try:
            self.config, self.db, self.llm = config, db, llm
            self.extensions = extensions or KernelExtensions()
            self._ext_tools = {ext.name: ext for ext in self.extensions.tools}
            refs = (config.root.api_key_ref, config.telegram.bot_token_ref)
            extra = [v for r in refs if (v := resolve_secret_ref(r, required=False))]
            self.scrubber = scrubber or SecretScrubber.from_environment_and_mounts(config.mounts, extra_secrets=extra)
            self.db.scrub_fn = self.scrubber.scrub
            self.owner, self.verbose = owner, verbose
            self.db.model = config.root.provider + "/" + config.root.model
            private = (config.home / "runtime/continuity.id").exists() or (config.home / "memory").exists()
            if private and (config.security.bash_mode == "host_unsandboxed" or config.security.trusted_local_workers):
                raise ValueError("Continuity requires isolated workers and no host shell")
            self.db.repair_mirror()
            self.db.recover()
            self.run_id = 0
            footer_cb = self.extensions.footer_fields
            extra_footer = (lambda: footer_cb(self)) if footer_cb is not None else None
            self.mmu = mmu or EpochMMU(config, db, scrubber=self.scrubber, extra_footer_fn=extra_footer)
            if not self.db.get_meta("memory_build") and memory.has_indexable_sources(config):
                memory.reindex(config, self.db, self.scrubber)
            self.route = config.recipient()
            self.procmgr = ProcessManager(
                config, self.scrubber, base_secrets=tuple(extra), complete=self.complete
            )
            self.max_tool_steps, self._before_io_hook = max(1, max_tool_steps), before_io_hook
            self.event_sink: EventSink | None = None
            self._cancel_lock = threading.Lock()
            self._cancel_turn: threading.Event | None = None
            self._active_turn_id: int | None = None
        except Exception:
            if self._owns_db:
                db.close()
            self._lock.release()
            raise

    @classmethod
    def open(cls, home: Path | str | None = None, *, llm: LLMClient | None = None, owner: str = "cli",
             verbose: bool = False, extensions: KernelExtensions | None = None) -> KernelRuntime:
        cfg = KernelConfig.load(home)
        ext = extensions or KernelExtensions()
        lock = HomeRuntimeLock.acquire(cfg.home, owner=owner)
        try:
            client: LLMClient = llm if llm is not None else (
                ext.llm_factory(cfg.root) if ext.llm_factory is not None else _UnconfiguredLLM()
            )
            # Attached clients use the service's credentials. Never pin an empty key at first chat.
            if owner == "cli:chat" and llm is None and isinstance(client, (ConfiguredLLMClient, _UnconfiguredLLM)):
                client.check_configured()
            db = KernelDB(cfg.home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=cfg.home / "logs" / "ui_log.jsonl")
        except Exception:
            lock.release()
            raise
        return cls(
            cfg, db, client, owner=owner, verbose=verbose, extensions=ext,
            _lock=lock, _owns_db=True, _custom_llm=(llm is not None),
        )

    def __enter__(self) -> KernelRuntime:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self.procmgr.shutdown(mark_interrupted=True)
                if self._owns_db:
                    self.db.close()
            finally:
                self._lock.release()

    def check_recipient(self) -> None:
        if (self.route != self.mmu.recipient or KernelConfig.load(self.config.home).recipient() != self.route
                or isinstance(self.llm, ConfiguredLLMClient) and self.llm.config != self.config.root):
            raise ContextDenied("Context held: stop the owner and inspect entity context")
        if self.db.get_meta("recipient") != self.route:
            raise ContextDenied("No local recipient grant. Inspect entity context")
        epoch = self.mmu.epoch_id
        log = memory.seen(self.config.home, epoch)
        if log.exists() and json.loads(log.read_bytes())["scope"] != self.db.get_meta(f"focus:{epoch}"):
            raise ContextDenied("Private recall no longer authorized; rotate locally")

    def request_cancel(self) -> bool:
        """Signal cancellation for an in-flight ROOT turn. Thread-safe."""
        with self._cancel_lock:
            if self._active_turn_id is None or self._cancel_turn is None:
                return False
            self._cancel_turn.set()
            return True

    def is_turn_active(self) -> bool:
        with self._cancel_lock:
            return self._active_turn_id is not None

    def _emit(self, kind: StreamEventKind, **data: Any) -> None:
        sink = self.event_sink
        if sink is None:
            return
        clean = {k: (self.scrubber.scrub(v) if isinstance(v, str) else v) for k, v in data.items()}
        try:
            sink(StreamEvent(kind=kind, data=clean))
        except Exception:
            # Never let a disconnected or misbehaving UI listener disrupt a kernel turn.
            logging.getLogger(__name__).debug("Ignored event_sink error on %s", kind)

    def _notify_epoch_rotated(self, rec: RotationRecord) -> None:
        self._emit("epoch_rotated", closed_epoch_id=rec.closed_epoch_id, new_epoch_id=rec.new_epoch_id)
        hook = self.extensions.on_epoch_rotated
        if hook is None:
            return
        self._release_wal_before_io()
        try:
            hook(self, rec)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Post-rotation hook failed after epoch %s: %s", rec.closed_epoch_id, type(exc).__name__
            )

    def complete(self, request: LLMRequest, task: str = "root", timeout: float = 120.0,
                 run: int = 0) -> LLMResponse:
        client = self.llm
        if isinstance(client, ConfiguredLLMClient):
            if client.config != self.config.root:
                raise ContextDenied("Client does not match configured recipient")
            client = client.with_timeout(timeout)
        if task == "root":
            self.check_recipient()
            run = self.run_id
        if self.config.root.chatgpt_session and task not in {"root", "probe"}:
            raise ContextDenied("ChatGPT plan usage is for ROOT only; configure a separate CLI worker")
        if task == "probe" and request != meter.PROBE:
            raise ContextDenied("Only the fixed synthetic probe is allowed")
        with KernelDB(self.db.db_path, initialize=False) as db:
            if task == "probe":
                run = db.start_run("probe")
            worker = db.conn.execute("SELECT max_cost_usd FROM proc_table WHERE pid=?", (task,)).fetchone()
            ceiling = meter.micros(worker[0]) if worker else None
            budget_cfg = meter.policy(self.config.home)
            op = db.intent(run, "model", json.dumps(asdict(request), ensure_ascii=False), self.route, task)
            meter.reserve(db, op, budget_cfg, self.route, task_limit=ceiling)
            try:
                if task != "probe" and (db.get_meta("recipient") != self.route or self.mmu.recipient != self.route
                        or KernelConfig.load(self.config.home).recipient() != self.route):
                    raise ContextDenied("Recipient changed before dispatch")
            except Exception:
                meter.cancel(db, op)
                raise
            meter.dispatch(db, op)
            try:
                with self._cancel_lock:
                    cancel = self._cancel_turn if task == "root" else None
                if task == "root" and (self.event_sink is not None or cancel is not None) and isinstance(
                    client, StreamingLLMClient
                ):
                    result = client.complete_stream(
                        request,
                        on_text=(lambda chunk: self._emit("text_delta", text=chunk))
                        if self.event_sink is not None
                        else None,
                        cancel=cancel,
                    )
                else:
                    result = client.complete(request)
            except BaseException:
                meter.uncertain(db, op)
                raise
            usage = result.usage
            rate_micros = (
                meter.estimate_token_micros(
                    budget_cfg,
                    model=self.config.root.model,
                    provider=self.config.root.provider,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cached_tokens=usage.cached_tokens,
                    reasoning_tokens=usage.reasoning_tokens,
                )
                if usage.reported
                else None
            )
            meter.settle(
                db,
                op,
                units=usage.input_tokens + usage.output_tokens if usage.reported else None,
                cached=usage.cached_tokens if usage.reported else None,
                reasoning=usage.reasoning_tokens if usage.reported else None,
                rate_micros=rate_micros,
            )
            db.outcome(op, "responded", self.scrubber.scrub(result.text))
            if task == "probe":
                db.finish_run(run, "completed", result.text)
            if worker:
                meter.sync_worker(db, task)
            return result

    def _has_callable_skills(self) -> bool:
        if any(ref.partition("/")[0] in self.config.mounts for ref in self.config.security.broker_skills):
            return True
        for wb_root in self.config.mounts.values():
            skills_dir = wb_root / "skills"
            if skills_dir.is_dir() and not skills_dir.is_symlink():
                for cand in skills_dir.iterdir():
                    if cand.is_dir() and not cand.is_symlink() and (cand / "SKILL.md").is_file():
                        return True
        return False

    def active_tools(self) -> tuple[ToolSpec, ...]:
        tools: list[ToolSpec] = [FS_LIST_TOOL, FS_READ_TOOL]
        if self.db.get_meta("memory_build") or memory.has_indexable_sources(self.config):
            tools.append(MEM_TOOL)
        if self._has_callable_skills():
            tools.append(SKILL_RUN_TOOL)
        egress_locked = memory.egress_blocked(self.config.home, self.db, self.mmu.epoch_id)
        if self.config.security.bash_mode == "bwrap":
            tools.append(BWRAP_BASH_TOOL)
        elif self.config.security.bash_mode == "host_unsandboxed":
            tools.append(HOST_BASH_TOOL)
        if self.owner != "cli:chat":
            tools.append(PROC_SPAWN_TOOL)
        ext_specs: list[ToolSpec] = []
        for ext in self.extensions.tools:
            if ext.egress and egress_locked:
                continue
            if (spec := ext.spec_fn(self)) is not None:
                ext_specs.append(spec)
        return (
            *tools, WATCH_TOOL, PROC_CTL_TOOL, STATE_UPDATE_TOOL, SESSION_ROTATE_TOOL, ESCALATE_TOOL,
            *ext_specs,
        )

    def _release_wal_before_io(self) -> None:
        self.db.conn.commit()
        if self._before_io_hook is not None:
            self._before_io_hook()

    def process_p0_interrupts(self) -> list[str]:
        notices: list[str] = []
        for ev in self.db.claim_pending_inbox(min_priority=0, max_priority=0, limit=32):
            payload = _parse_json_dict(ev.payload)
            if ev.event_type in {"kill", "approve", "review", "resume", "reconcile"}:
                try:
                    if ev.event_type != "kill" and ev.source != "operator":
                        raise ValueError("Only local operator requests are accepted")
                    if ev.event_type in {"approve", "resume", "reconcile"}:
                        self._mark_dispatch(ev.id)
                    if ev.event_type == "reconcile":
                        if self.extensions.reconcile is None:
                            raise ValueError("Reconcile handler is not registered in this runtime")
                        result = self.extensions.reconcile(self.db, payload)
                    else:
                        result = self.procmgr.control(
                            str(payload.get("pid", "")), ev.event_type, str(payload.get("answer", "")), operator=True
                        )
                    notice = f"[P0 interrupt] {result}"
                except (ValueError, KeyError, OSError) as exc:
                    notice = f"Error: {self.scrubber.scrub(str(exc))}"
            elif ev.event_type == "status":
                notice = self.mmu.format_telemetry_footer()
            elif ev.event_type == "hot_rotate":
                self._mark_dispatch(ev.id)
                sp = self.config.home / "global" / "state.md"
                cur = sp.read_text(encoding="utf-8") if sp.is_file() else ""
                rec = self.mmu.rotate_epoch(
                    self.scrubber.scrub(str(payload.get("new_global_state_md") or cur)),
                    note=self.scrubber.scrub(str(payload.get("note", "P0 hot-rotate"))),
                    reason="p0_hot_rotate", allow_emergency_clamp=True,
                )
                self._notify_epoch_rotated(rec)
                notice = f"[P0 interrupt] Hot-rotated epoch {rec.closed_epoch_id} -> {rec.new_epoch_id}"
            elif ev.event_type == "switch_model":
                try:
                    if ev.source != "operator":
                        raise ValueError("Only local operator requests are accepted")
                    self._mark_dispatch(ev.id)
                    target_model = str(payload.get("model", "")).strip()
                    if (
                        not target_model
                        or len(target_model) > 255
                        or not target_model.isprintable()
                        or any(ch.isspace() for ch in target_model)
                    ):
                        raise ValueError("Invalid target model name")
                    target_provider = str(payload.get("provider") or "").strip()
                    if target_provider and target_provider not in {"anthropic", "openai_compat", "gemini"}:
                        raise ValueError("Unsupported target provider")
                    has_base_url = "base_url" in payload
                    target_base_url = str(payload.get("base_url") or "").strip().rstrip("/")
                    if has_base_url and target_base_url:
                        parsed_url = urlsplit(target_base_url)
                        if (
                            parsed_url.scheme not in {"http", "https"}
                            or not parsed_url.hostname
                            or parsed_url.username
                            or parsed_url.password
                            or any(ch.isspace() for ch in target_base_url)
                        ):
                            raise ValueError("Invalid base_url")
                    target_key_ref = str(payload.get("api_key_ref") or "").strip()
                    if target_key_ref:
                        if target_key_ref.startswith("file://"):
                            raw_p = Path(target_key_ref.removeprefix("file://")).expanduser()
                            runtime_dir = (self.config.home / "runtime").resolve()
                            resolved = raw_p.resolve()
                            if raw_p.is_symlink() or not resolved.is_file() or not resolved.is_relative_to(runtime_dir):
                                raise ValueError("api_key_ref file must reside inside runtime/")
                        elif not target_key_ref.startswith("env://"):
                            raise ValueError("Unsupported api_key_ref scheme")

                    eff_provider = target_provider or self.config.root.provider
                    if eff_provider == "chatgpt":
                        raise ValueError("Use `entity chatgpt model --model SLUG` for ChatGPT plan accounts")
                    eff_base_url = target_base_url if has_base_url else self.config.root.base_url
                    eff_key_ref = target_key_ref or self.config.root.api_key_ref

                    if (
                        eff_provider == self.config.root.provider
                        and target_model == self.config.root.model
                        and eff_base_url == self.config.root.base_url
                        and eff_key_ref == self.config.root.api_key_ref
                    ):
                        notice = f"[P0 interrupt] Active model is already {eff_provider}/{target_model}"
                    else:
                        updates: dict[str, str | int] = {"model": target_model}
                        if target_provider:
                            updates["provider"] = target_provider
                            updates["chatgpt_account"] = ""
                        if has_base_url:
                            updates["base_url"] = target_base_url
                        if target_key_ref:
                            updates["api_key_ref"] = target_key_ref
                        cfg_path = self.config.home / "kernel.toml"
                        original = cfg_path.read_text(encoding="utf-8")
                        updated_toml = edit_root_settings(self.config.home, original, updates)
                        new_cfg = KernelConfig.from_dict(self.config.home, tomllib.loads(updated_toml))
                        new_llm = (
                            self.extensions.llm_factory(new_cfg.root)
                            if (not self._custom_llm and self.extensions.llm_factory is not None)
                            else self.llm
                        )
                        refs = (new_cfg.root.api_key_ref, new_cfg.telegram.bot_token_ref)
                        extra = [v for r in refs if (v := resolve_secret_ref(r, required=False))]
                        new_scrubber = SecretScrubber.from_environment_and_mounts(new_cfg.mounts, extra_secrets=extra)
                        atomic_write_text(cfg_path, updated_toml, mode=0o600)
                        prev_epoch = self.mmu.epoch_id
                        prev_route = self.route
                        self.config = new_cfg
                        self.mmu.config = new_cfg
                        self.procmgr.config = new_cfg
                        self.scrubber = new_scrubber
                        self.db.scrub_fn = new_scrubber.scrub
                        self.mmu._scrubber = new_scrubber
                        self.procmgr.scrubber = new_scrubber
                        self.procmgr._base_secrets = tuple(extra)
                        self.db.model = f"{new_cfg.root.provider}/{new_cfg.root.model}"
                        self.route = new_cfg.recipient()
                        self.llm = new_llm
                        if self.route != prev_route:
                            self.mmu.authorize(f"{prev_epoch}:{self.route}")
                            self._emit(
                                "epoch_rotated",
                                closed_epoch_id=prev_epoch,
                                new_epoch_id=self.mmu.epoch_id,
                            )
                            notice = (
                                f"[P0 interrupt] Switched ROOT model to {new_cfg.root.provider}/{new_cfg.root.model} "
                                f"(epoch {prev_epoch} -> {self.mmu.epoch_id})"
                            )
                        else:
                            notice = (
                                f"[P0 interrupt] Updated ROOT credentials for "
                                f"{new_cfg.root.provider}/{new_cfg.root.model}"
                            )
                        self._emit(
                            "model_switched",
                            provider=new_cfg.root.provider,
                            model=new_cfg.root.model,
                            epoch_id=self.mmu.epoch_id,
                        )
                except (ValueError, KeyError, OSError) as exc:
                    notice = f"Error: {self.scrubber.scrub(str(exc))}"
            else:
                notice = f"[P0 interrupt] Processed {ev.event_type} from {ev.source}"
            self.db.append_ui_log(sender="system_notice", channel="kernel", epoch_id=self.mmu.epoch_id, content=notice)
            if ev.source == "operator":
                self.db.queue_delivery(ev.id, "cli", notice)
            else:
                self.db.complete_inbox([ev.id])
            notices.append(notice)
        return notices

    def enqueue_user_message(self, text: str, *, channel: str = "cli") -> int:
        payload = json.dumps({"channel": channel, "text": self.scrubber.scrub(text)}, ensure_ascii=False)
        return self.db.enqueue_inbox(priority=1, source="user", event_type="message", payload=payload)

    def handle_user_message(self, text: str, *, channel: str = "cli",
                            on_enqueue: Callable[[int], None] | None = None) -> TurnResult:
        self.process_p0_interrupts()
        eid = self.enqueue_user_message(text, channel=channel)
        if on_enqueue is not None:
            on_enqueue(eid)
        turn = self.process_next_turn(event_id=eid)
        if turn is None:
            raise RuntimeError("Missing chat event")
        return turn

    def pump(self) -> None:
        """Advance each queue independently so steady user traffic cannot starve task delivery."""
        self.process_p0_interrupts()
        check_watches(self.db, self.config, self.scrubber)
        for priority in (2, 1, 3):
            self.process_next_turn(publish=True, priority=priority)

    def _task_notice(self, ev: InboxEvent, data: dict[str, Any]) -> str:
        row = self.db.conn.execute(
            "SELECT state,result_body,blocked_reason FROM proc_table WHERE pid=?", (ev.source,)
        ).fetchone()
        state = data.get("state", "unknown")
        if row and row["state"] != state:
            return f"{ev.source}: {row['state']} (previous status {state} superseded)"
        result = (row["result_body"] or row["blocked_reason"]) if row else None
        check = " (verifier passed)" if data.get("verified") else " (unverified)" if state == "DONE" else ""
        body = str(result or data.get("summary") or ev.payload)
        if len(body) > 12000:
            body = body[:11900] + f"\n[truncated, see entity result {ev.source}]"
        return f"{ev.source} {state}{check}\n{body}"

    def process_next_turn(
        self, *, event_id: int | None = None, publish: bool = False, priority: int | None = None,
    ) -> TurnResult | None:
        if not publish or event_id is not None:
            self.process_p0_interrupts()
        events = self.db.claim_pending_inbox(
            min_priority=priority or 1, max_priority=priority or 3, limit=1, event_id=event_id
        )
        if not events:
            return None
        ev = events[0]
        data = _parse_json_dict(ev.payload)
        channel = str(data.get("channel", "cli"))
        dispatched = False
        try:
            if publish and ev.event_type in {"task_done", "task_blocked"}:
                self.db.queue_delivery(ev.id, str(data.get("target", "cli")), self._task_notice(ev, data))
                return None
            self.run_id = self.db.start_run(f"input-{ev.id}", ev.id)
            if ev.event_type == "spawn":
                self._mark_dispatch(ev.id)
                dispatched = True
                reply = self._syscall_proc_spawn(data, channel)
                self.db.finish_run(self.run_id, "spawned", reply)
                self.db.queue_delivery(ev.id, channel, reply)
                return None
            turn = self._model_turn(ev, channel, data)
            with self.db.conn:
                self.db.conn.execute("UPDATE runs SET status=?,result_hash=? WHERE id=?",
                                     (turn.status, digest(turn.reply_text), self.run_id))
        except Exception as exc:
            with self.db.conn:
                self.db.conn.execute("UPDATE runs SET status='interrupted' WHERE id=? AND event_id=?",
                                     (self.run_id, ev.id))
            status = self.db.conn.execute("SELECT status FROM inbox_queue WHERE id=?", (ev.id,)).fetchone()[0]
            if dispatched or status == "DISPATCHING":
                message = "Turn interrupted after tool dispatch. Check task status before retrying. No replay."
                if ev.event_type == "spawn" and isinstance(exc, (ValueError, OSError)):
                    message = f"Error: {self.scrubber.scrub(str(exc))}"
            elif not publish and ev.priority > 1:
                with self.db.conn:
                    self.db.conn.execute("UPDATE inbox_queue SET status='PENDING' WHERE id=?", (ev.id,))
                raise
            else:
                if isinstance(exc, TurnCancelledError):
                    message = "Turn cancelled by operator."
                elif isinstance(exc, ContextDenied | meter.BudgetError):
                    message = f"Error: {exc}"
                elif isinstance(exc, LLMError) and str(exc).startswith("LLM HTTP "):
                    message = f"Error: {self.scrubber.scrub(str(exc))}. Check provider settings and entity diagnose."
                elif isinstance(exc, LLMError) and str(exc).startswith("Model hit max_output_tokens"):
                    message = f"Error: {self.scrubber.scrub(str(exc))}"
                elif isinstance(exc, ValueError):
                    message = "Error: Check configuration and inputs with entity diagnose."
                else:
                    message = "[kernel: temporary LLM error, no action taken. Please retry.]"
                if ev.priority > 1:
                    message += f" Event {ev.id} ({ev.source}) could not be processed: {ev.payload[:1200]}"
            self.db.queue_delivery(ev.id, channel, message)
            if not publish or not isinstance(exc, (LLMError, ValueError, OSError, TypeError, OverflowError)):
                raise
            return None
        if publish:
            self.db.queue_delivery(ev.id, channel, turn.reply_text)
        else:
            self.db.complete_inbox([ev.id])
        return turn

    def _mark_dispatch(self, eid: int) -> None:
        with self.db.conn:
            self.db.conn.execute("UPDATE inbox_queue SET status='DISPATCHING' WHERE id=?", (eid,))

    def _answer(self, trace: _TurnTrace) -> LLMResponse | None:
        root = self.config.root
        for attempt in range(2):
            request = self.mmu.build_request(self.active_tools(), session_rotate_tool=SESSION_ROTATE_TOOL)
            # Estimate the entire envelope, including schemas. Not an invoice or a hard token cap.
            size = len(json.dumps(asdict(request), ensure_ascii=False).encode())
            output_reserve = min(root.max_output_tokens, max(1, root.context_window_tokens // 2))
            fits = (size + 2) // 3 + output_reserve <= root.context_window_tokens
            trace.request(request, self.mmu.epoch_id, fits=fits, compacted=bool(attempt))
            if fits:
                try:
                    return self.complete(request)
                except LLMError as error:
                    if str(error).split()[-1:] != ["context_length_exceeded"]:
                        raise
                    trace.record("context_length_exceeded")
            if attempt or not self.mmu.compact():
                return None
        return None

    def _attempt_key(self, call: ToolCall) -> tuple[str, str, object]:
        """Do not count call IDs, argument order or implicit read defaults as progress."""
        args = call.arguments
        version: object = None
        if call.name in {"fs_read", "fs_list"}:
            path = str(args.get("path", "." if call.name == "fs_list" else "")).strip()
            wb = args.get("workbench")
            args = {"path": path, "workbench": wb}
            if call.name == "fs_read":
                args.update(start_line=call.arguments.get("start_line", 1), cursor=call.arguments.get("cursor", ""),
                            max_lines=call.arguments.get("max_lines", 200))
            try:
                base, hidden = self._resolve_fs_scope(wb)
                target = safe_read_target(base, path, hidden)
                info = target.stat()
                version = (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)
                args["path"] = str(target)
            except (OSError, ValueError) as error:
                version = type(error).__name__
        elif call.name == "proc_ctl":
            row = self.db.conn.execute("SELECT state,heartbeat_at FROM proc_table WHERE pid=?",
                                       (str(args.get("pid", "")),)).fetchone()
            version = tuple(row) if row else None
        return call.name, json.dumps(args, sort_keys=True), version

    def _model_turn(self, ev: InboxEvent, reply_channel: str, data: dict[str, Any]) -> TurnResult:
        zone_c_checkpoint = len(self.mmu.zone_c)
        verbose = self.verbose or (ev.source == "operator" and data.get("verbose") == "yes")
        trace = _TurnTrace(self.config.home / "logs/verbose.jsonl" if verbose else None,
                           ev.id, self.run_id, self.scrubber.scrub)
        cancel_ev = threading.Event()
        with self._cancel_lock:
            self._active_turn_id = ev.id
            self._cancel_turn = cancel_ev
        try:
            trace.record("start", channel=reply_channel, model=self.db.model, event_type=ev.event_type)
            self._emit("turn_start", event_id=ev.id, epoch_id=self.mmu.epoch_id, channel=reply_channel)
            self.check_recipient()
            prior = self.db.event_entry(ev.id, "user")
            if not prior and self.mmu.input_event != ev.id:
                idle_rec = self.mmu.check_idle_ttl_rollover()
                if idle_rec is not None:
                    self._notify_epoch_rotated(idle_rec)
            zone_c_checkpoint = len(self.mmu.zone_c)
            if ev.priority == 1:
                combined_prompt = self.scrubber.scrub(str(data.get("text", ev.payload)))
                self.db.append_ui_log(
                    sender="user", channel=reply_channel, epoch_id=self.mmu.epoch_id,
                    content=combined_prompt, event_id=ev.id,
                )
            else:
                combined_prompt = f"<inbox_events>\n{self.scrubber.scrub(ev.payload)}\n</inbox_events>"
            self.mmu.append_user_turn(combined_prompt, event_id=ev.id)
            oom_triggered = self.mmu.hard_oom_active
            total_tools, rotated_to, reply_logged = 0, None, False
            final_reply = last_clean = last_substantive = ""
            failures: dict[tuple[str, str, object], tuple[str, int]] = {}
            confirmed, stopped, status = "none", "", "completed"
            for _step in range(self.max_tool_steps):
                self.process_p0_interrupts()
                self._release_wal_before_io()
                step_allowed = (
                    {"session_rotate"} if self.mmu.hard_oom_active else {t.name for t in self.active_tools()}
                )
                resp = self._answer(trace)
                if resp is None:
                    stopped = "context window exceeded; shorten the input or rotate locally"
                    break
                trace.record("response", response=resp)
                last_clean = self.scrubber.scrub(resp.text).strip()
                calls = tuple(ToolCall(
                    tc.call_id, tc.name, json.loads(self.scrubber.scrub(json.dumps(tc.arguments, ensure_ascii=False))),
                    tc.thought_signature,
                ) for tc in resp.tool_calls)
                if not calls and not last_clean and not cancel_ev.is_set():
                    trace.record("empty_response_retry", step=_step, stop_reason=resp.stop_reason)
                    self._release_wal_before_io()
                    retry_resp = self._answer(trace)
                    if retry_resp is not None:
                        resp = retry_resp
                        trace.record("response", response=resp)
                        last_clean = self.scrubber.scrub(resp.text).strip()
                        calls = tuple(ToolCall(
                            tc.call_id, tc.name,
                            json.loads(self.scrubber.scrub(json.dumps(tc.arguments, ensure_ascii=False))),
                            tc.thought_signature,
                        ) for tc in resp.tool_calls)
                if self.owner == "cli:chat" and any(tc.name == "proc_spawn" for tc in calls):
                    raise LLMError("Start entity up before delegating work")
                if not calls and not last_clean:
                    if resp.stop_reason.upper() in {"MAX_TOKENS", "LENGTH"}:
                        trace.record(
                            "empty_response_max_tokens",
                            step=_step,
                            stop_reason=resp.stop_reason,
                            reasoning_tokens=resp.usage.reasoning_tokens,
                        )
                        raise LLMError(
                            f"Model hit max_output_tokens ({self.config.root.max_output_tokens}) "
                            "before producing visible output; increase root.max_output_tokens or split the task."
                        )
                    raise LLMError("Empty model response")
                if last_clean:
                    last_substantive = last_clean
                self.mmu.append_assistant_turn(last_clean, calls, resp.usage)
                oom_triggered = oom_triggered or self.mmu.hard_oom_active
                if not resp.tool_calls:
                    final_reply = last_clean
                    break
                step_results: list[ToolResult] = []
                self._mark_dispatch(ev.id)
                escalation = next((c for c in calls if c.name == "escalate"), None)
                if "escalate" in step_allowed and escalation is not None:
                    op = self.db.intent(self.run_id, "escalate", json.dumps(escalation.arguments), "pilot", "ask")
                    tr, _ = self._execute_syscall(escalation, reply_channel=reply_channel, closing_text="")
                    self.db.outcome(op, "failed" if tr.is_error else "paused", tr.output)
                    step_results = [tr if c is escalation else ToolResult(c.call_id, c.name, "Paused for review", True)
                                    for c in calls]
                    for result in step_results:
                        trace.record("tool", result=result, executed=result is tr)
                    self.mmu.append_tool_results(step_results)
                    total_tools += 1
                    if tr.is_error:
                        # A malformed escalate is a tool error: give it back so the model can retry.
                        continue
                    status, final_reply = "paused", tr.output
                    break
                for tc in calls:
                    if cancel_ev.is_set():
                        raise TurnCancelledError("Turn cancelled by operator")
                    key = self._attempt_key(tc)
                    reason, count = failures.get(key, ("", 0))
                    if count >= 2:
                        stopped = f"repeated {self.scrubber.scrub(tc.name)[:80]} failure ({reason})"
                    if stopped:
                        step_results.append(ToolResult(tc.call_id, tc.name, "Paused: not run", True))
                        trace.record("tool", result=step_results[-1], executed=False)
                        continue
                    self._release_wal_before_io()
                    separate = tc.name == "session_rotate" and len(calls) != 1
                    if separate:
                        tr, rot = ToolResult(tc.call_id, tc.name, "Rotate in a separate round", True), None
                    else:
                        args = json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)
                        allowed_now = step_allowed & {t.name for t in self.active_tools()}
                        authorized = tc.name in allowed_now
                        ext = self._ext_tools.get(tc.name)
                        name = tc.name if authorized else "unauthorized"
                        recipient = ext.recipient if (authorized and ext is not None) else "local"
                        op = self.db.intent(self.run_id, name, args, recipient, "syscall")
                        if not authorized:
                            if ext is not None and ext.egress and memory.egress_blocked(
                                self.config.home, self.db, self.mmu.epoch_id
                            ):
                                err_msg = f"Error: Private recall: {ext.name} is blocked until session_rotate"
                                err_kind = "ValueError"
                            else:
                                err_msg = (
                                    f"Error: Tool {self.scrubber.scrub(tc.name)!r} "
                                    "is not authorized in the current context"
                                )
                                err_kind = "UnauthorizedTool"
                            tr, rot = ToolResult(tc.call_id, tc.name, err_msg, True, err_kind), None
                            self.db.outcome(op, "failed", tr.output)
                        else:
                            skill_brokered = False
                            if name == "bash":
                                meter.reserve(self.db, op, meter.policy(self.config.home), "bash",
                                              local=self.config.security.bash_mode == "bwrap", bounded=False)
                                meter.dispatch(self.db, op)
                            elif name == "skill_run":
                                wb_arg = str(tc.arguments.get("workbench", "")).strip()
                                sk_arg = str(tc.arguments.get("skill", "")).strip()
                                skill_brokered = f"{wb_arg}/{sk_arg}" in self.config.security.broker_skills
                                meter.reserve(
                                    self.db, op, meter.policy(self.config.home), f"skill:{wb_arg}/{sk_arg}",
                                    local=not skill_brokered, bounded=not skill_brokered,
                                )
                                meter.dispatch(self.db, op)
                            self._emit("tool_start", event_id=ev.id, call_id=tc.call_id, name=name)
                            closing = last_clean or last_substantive
                            tr, rot = self._execute_syscall(tc, reply_channel=reply_channel, closing_text=closing)
                            self._emit(
                                "tool_end",
                                event_id=ev.id,
                                call_id=tc.call_id,
                                name=name,
                                is_error=tr.is_error,
                                output_preview=tr.output[:300],
                            )
                            if (name == "bash" or (name == "skill_run" and skill_brokered)) and tr.is_error:
                                meter.uncertain(self.db, op)
                            else:
                                if name == "bash":
                                    meter.settle(self.db, op, units=1, unit="commands")
                                elif name == "skill_run":
                                    meter.settle(self.db, op, units=1, unit="skills")
                                self.db.outcome(op, "failed" if tr.is_error else "confirmed", tr.output)
                        total_tools += 1
                    trace.record("tool", result=tr, executed=not separate)
                    if tr.is_error:
                        kind = tr.error_kind or "tool error"
                        failures[key] = kind, count + 1 if reason == kind else 1
                    else:
                        confirmed = self.scrubber.scrub(f"{tc.name} ({tc.call_id})")[:120]
                        failures.pop(key, None)
                    if rot is not None:
                        rotated_to, reply_logged = rot.new_epoch_id, True
                        explicit_reply = self.scrubber.scrub(str(tc.arguments.get("reply") or "")).strip()
                        fallback = (
                            f"[Session rotated: epoch {rot.closed_epoch_id}->{rotated_to}: {rot.note}]"
                            if rot.note
                            else f"[Session rotated: epoch {rot.closed_epoch_id}->{rotated_to}]"
                        )
                        final_reply = last_clean or explicit_reply or last_substantive or fallback
                        self._notify_epoch_rotated(rot)
                        break
                    step_results.append(tr)
                if rotated_to is not None:
                    break
                self.mmu.append_tool_results(step_results)
                if stopped:
                    break
            else:
                stopped = "tool round limit reached"
            if stopped:
                status = "stopped"
                final_reply = (f"Turn interrupted: {stopped}. Last confirmed: {confirmed}. "
                               "Next: check the input or choose another approach before retrying.")
                self.mmu.append_stop(final_reply)
            if (oom_triggered or self.mmu.hard_oom_active) and rotated_to is None:
                ce = self.mmu.epoch_id
                final_reply = f"{final_reply}\n[Kernel OOM guard rotated epoch {ce} -> {ce + 1}]".strip()
                self.db.append_ui_log(sender="assistant", channel=reply_channel, epoch_id=ce, content=final_reply,
                                      event_id=ev.id)
                sp = self.config.home / "global" / "state.md"
                cur = sp.read_text(encoding="utf-8") if sp.is_file() else ""
                oom_rec = self.mmu.rotate_epoch(
                    cur, note="Emergency OOM fallback", reason="hard_oom_fallback", allow_emergency_clamp=True
                )
                rotated_to = oom_rec.new_epoch_id
                self._notify_epoch_rotated(oom_rec)
                reply_logged = True
            if not reply_logged:
                self.db.append_ui_log(
                    sender="assistant", channel=reply_channel, epoch_id=self.mmu.epoch_id,
                    content=final_reply, event_id=ev.id,
                )
            turn = TurnResult(
                final_reply, self.mmu.epoch_id, self.mmu.last_ctx_pct, self.mmu.last_kv_hit_pct, total_tools,
                rotated_to, status,
            )
            trace.record("finish", turn=turn)
            self._emit(
                "turn_done",
                event_id=ev.id,
                epoch_id=turn.epoch_id,
                status=turn.status,
                reply_text=turn.reply_text,
                ctx_pct=turn.ctx_pct,
                kv_hit_pct=turn.kv_hit_pct,
                rotated_to_epoch=turn.rotated_to_epoch,
            )
            return turn
        except Exception as exc:
            self.mmu.rollback_unanswered_user_turn(zone_c_checkpoint)
            trace.record("error", error=type(exc).__name__, detail=str(exc))
            code = "cancelled" if isinstance(exc, TurnCancelledError) else type(exc).__name__
            self._emit("turn_error", event_id=ev.id, error=code)
            raise
        finally:
            with self._cancel_lock:
                self._active_turn_id = None
                self._cancel_turn = None
            self.mmu.heal_dangling_tool_calls()

    def _resolve_mounted_workbench(self, workbench_id: str) -> Path:
        wb_key = workbench_id.strip()
        if wb_key not in self.config.mounts:
            raise ValueError(f"Unknown workbench {wb_key!r}; mounted: {sorted(self.config.mounts)}")
        wb_root = self.config.mounts[wb_key].resolve()
        if not wb_root.is_dir():
            raise ValueError(f"Mounted workbench directory does not exist: {wb_root}")
        WorkbenchManifest.load_optional(wb_key, wb_root)
        return wb_root

    def _resolve_fs_scope(self, wb_arg: Any) -> tuple[Path, tuple[Path, ...]]:
        scratch = self.config.home / "runtime" / "scratch"
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        all_s = [resolve_workbench_secrets_dir(p) for p in self.config.mounts.values()]
        if wb_arg is not None and str(wb_arg).strip():
            return self._resolve_mounted_workbench(str(wb_arg)), (self.config.home, *all_s)
        return scratch, tuple(all_s)

    def _execute_syscall(
        self, tc: ToolCall, *, reply_channel: str, closing_text: str
    ) -> tuple[ToolResult, RotationRecord | None]:
        a = tc.arguments
        try:
            if tc.name == "mem_search":
                if not self.db.get_meta("memory_build") and memory.has_indexable_sources(self.config):
                    memory.reindex(self.config, self.db, self.scrubber)
                text = memory.search(self.db, self.config, a, scrubber=self.scrubber)
                return ToolResult(tc.call_id, tc.name, self.scrubber.scrub(text)), None
            if tc.name == "session_rotate":
                seen_log = memory.seen(self.config.home, self.mmu.epoch_id)
                if seen_log.exists():
                    seen_scope = _parse_json_dict(seen_log.read_text(encoding="utf-8", errors="replace")).get("scope")
                    if isinstance(seen_scope, str) and seen_scope != "global":
                        current = (self.config.home / "global/state.md").read_text(encoding="utf-8")
                        a = {"new_global_state_md": current, "note": "End private recall"}
            if tc.name == "watch_list":
                key = str(a.get("workbench", ""))
                root = self._resolve_mounted_workbench(key)
                rows = self.db.conn.execute(
                    "SELECT id,path,state,context FROM watches WHERE workbench=? AND root=? ORDER BY id DESC LIMIT 20",
                    (key, str(root)),
                )
                text = json.dumps([dict(row) for row in rows], ensure_ascii=False)
                return ToolResult(tc.call_id, tc.name, self.scrubber.scrub(text)[:16000]), None
            if tc.name == "fs_list":
                b, ex = self._resolve_fs_scope(a.get("workbench"))
                out = safe_list_dir(b, str(a.get("path", ".") or "."), excluded_dirs=ex, scrubber=self.scrubber)
                return ToolResult(tc.call_id, tc.name, out, False), None
            if tc.name == "fs_read":
                b, ex = self._resolve_fs_scope(a.get("workbench"))
                out = safe_read_file(
                    b, str(a.get("path", "")), excluded_dirs=ex, scrubber=self.scrubber,
                    cursor=str(a.get("cursor", "")),
                    start_line=int(a.get("start_line", 1) or 1), max_lines=int(a.get("max_lines", 200) or 200),
                )
                return ToolResult(tc.call_id, tc.name, out, False), None
            if (ext := self._ext_tools.get(tc.name)) is not None:
                if ext.egress and memory.egress_blocked(self.config.home, self.db, self.mmu.epoch_id):
                    raise ValueError(f"Private recall: {ext.name} is blocked until session_rotate")
                self._release_wal_before_io()
                out = self.scrubber.scrub(ext.handler(self, a))
                if ext.max_output_chars:
                    out = out[:ext.max_output_chars]
                return ToolResult(tc.call_id, tc.name, out, False), None
            if tc.name == "bash":
                out, is_err = self._syscall_bash(a)
                return ToolResult(tc.call_id, tc.name, out, is_err), None
            if tc.name == "skill_run":
                out, is_err = self._syscall_skill_run(a)
                return ToolResult(tc.call_id, tc.name, out, is_err, "SkillFailed" if is_err else ""), None
            if tc.name == "proc_spawn":
                return ToolResult(tc.call_id, tc.name, self._syscall_proc_spawn(a, reply_channel), False), None
            if tc.name == "proc_ctl":
                act = str(a.get("action", "")).strip().lower()
                if self.owner == "cli:chat" and act == "resume":
                    raise ValueError("Start entity up first")
                out = self.procmgr.control(str(a.get("pid", "")), act, str(a.get("payload") or ""))
                if act == "result" and len(out) > 16000:
                    out = out[:16000] + "\n[truncated, use entity result for full output]"
                return ToolResult(tc.call_id, tc.name, out, False), None
            if tc.name == "escalate":
                kind = str(a.get("kind", "approval")).strip().lower()
                msg = self.scrubber.scrub(str(a.get("message", "")).strip())
                diff = self.scrubber.scrub(str(a.get("diff_path", "")).strip())
                if kind not in {"question", "approval"} or not msg:
                    raise ValueError("escalate requires kind in {'question', 'approval'} and non-empty message")
                notice = f"[ESCALATE:{kind.upper()}] {msg}" + (f" (diff: {diff})" if diff else "")
                self.db.append_ui_log(sender="system_notice", channel="kernel", epoch_id=self.mmu.epoch_id,
                                      content=notice)
                return ToolResult(tc.call_id, tc.name, notice, False), None
            if tc.name == "state_update":
                return ToolResult(tc.call_id, tc.name, self._syscall_state_update(a), False), None
            if tc.name == "session_rotate":
                rec = self._syscall_session_rotate(a, reply_channel=reply_channel, closing_text=closing_text)
                msg = f"Rotated epoch {rec.closed_epoch_id} -> {rec.new_epoch_id}"
                return ToolResult(tc.call_id, tc.name, msg, False), rec
            return ToolResult(tc.call_id, tc.name, f"Unknown syscall: {tc.name!r}", True), None
        except (ValueError, TypeError, KeyError, OSError) as exc:
            error = f"Error: {self.scrubber.scrub(str(exc))}"
            return ToolResult(tc.call_id, tc.name, error, True, type(exc).__name__), None

    def _syscall_bash(self, args: dict[str, Any]) -> tuple[str, bool]:
        scratch = self.config.home / "runtime" / "scratch"
        cwd, s_name = scratch, ".creds"
        s_paths = [resolve_workbench_secrets_dir(p) for p in self.config.mounts.values()]
        if (wb_arg := args.get("workbench")) is not None and str(wb_arg).strip():
            cwd = self._resolve_mounted_workbench(str(wb_arg))
            s_name = resolve_workbench_secrets_dir(cwd).name
        res = run_configured_bash(
            str(args.get("cmd", "")), mode=self.config.security.bash_mode, cwd=cwd, scratch_home=scratch,
            agentos_home=self.config.home, scrubber=self.scrubber, hidden_secret_dirs=s_paths,
            secrets_dir_name=s_name, extra_forbidden_dirs={p.name for p in s_paths},
            timeout_sec=int(args.get("timeout", 30) or 30),
        )
        return f"[exit_code={res.exit_code}]\n{res.output}".rstrip(), res.exit_code != 0

    def _syscall_skill_run(self, args: dict[str, Any]) -> tuple[str, bool]:
        wb_id = str(args.get("workbench", "")).strip()
        skill_name = str(args.get("skill", "")).strip()
        if not wb_id or not skill_name:
            raise ValueError("skill_run requires 'workbench' and 'skill'")
        raw_args = args.get("args", [])
        if raw_args is None:
            skill_args: list[str] = []
        elif isinstance(raw_args, list):
            skill_args = [str(item) for item in raw_args][:64]
        elif isinstance(raw_args, str):
            skill_args = shlex.split(raw_args)[:64] if raw_args.strip() else []
        else:
            raise ValueError("skill_run 'args' must be a list of strings")

        wb_root = self._resolve_mounted_workbench(wb_id)
        manifest = WorkbenchManifest.load_optional(wb_id, wb_root)
        skill_dir, is_wb_local = resolve_skill_dir(manifest, skill_name)
        entrypoint = resolve_skill_entrypoint(skill_dir, skill_name)
        scratch = self.config.home / "runtime" / "scratch"
        is_brokered = f"{wb_id}/{skill_name}" in self.config.security.broker_skills

        self._release_wal_before_io()
        if is_brokered:
            refs = (self.config.root.api_key_ref, self.config.telegram.bot_token_ref)
            base_secrets = [v for r in refs if (v := resolve_secret_ref(r, required=False))]
            rc, output = run_brokered_skill(
                workbench=manifest,
                entrypoint=entrypoint,
                skill_args=skill_args,
                scratch_home=scratch,
                base_secrets=base_secrets,
            )
        else:
            skill_md = skill_dir / "SKILL.md"
            if not is_wb_local or not skill_md.is_file() or skill_md.is_symlink():
                raise SandboxViolationError(
                    f"Skill {wb_id}/{skill_name} is not an approved workbench skill "
                    "(requires SKILL.md or broker_skills)"
                )
            hidden_secrets = [resolve_workbench_secrets_dir(p) for p in self.config.mounts.values()]
            rc, output = run_sandboxed_skill(
                workbench=manifest,
                entrypoint=entrypoint,
                skill_args=skill_args,
                agentos_home=self.config.home,
                scratch_home=scratch,
                scrubber=self.scrubber,
                hidden_secret_dirs=hidden_secrets,
            )
        output = self.scrubber.scrub(output)
        signal_codes = _skill_signal_exit_codes(skill_dir / "SKILL.md")
        if rc != 0 and rc in signal_codes:
            sig = f"[skill_signal exit_code={rc} skill={wb_id}/{skill_name}]"
            return (f"{sig}\n{output}" if output else sig), False
        if rc != 0:
            rel_entry = (
                entrypoint.resolve().relative_to(wb_root).as_posix()
                if entrypoint.resolve().is_relative_to(wb_root)
                else entrypoint.name
            )
            diag = f"[skill_failed exit_code={rc} skill={wb_id}/{skill_name} entrypoint={rel_entry}]"
            return (f"{diag}\n{output}" if output else diag), True
        return output or f"[skill_ok exit_code=0 skill={wb_id}/{skill_name}]", False

    def _syscall_proc_spawn(self, args: dict[str, Any], channel: str) -> str:
        if self.owner == "cli:chat":
            raise ValueError("Start entity up before delegating work")
        wb_id = str(args.get("workbench", "")).strip()
        if "verifier_cmd" in args:
            raise ValueError("Only a workbench manifest can configure a verifier")
        brief = str(args.get("brief") or "").strip()
        if not brief and (path := args.get("brief_path")):
            base, excluded = self._resolve_fs_scope(wb_id)
            brief = safe_read_file(base, str(path), excluded_dirs=excluded, scrubber=self.scrubber, whole=True)
        pid = self.procmgr.spawn(
            workbench_id=wb_id, brief_text=brief, parent_epoch=self.mmu.epoch_id, target=channel,
            parent_run=self.run_id,
            profile_name=str(args["profile"]) if args.get("profile") else None,
        )
        return json.dumps({"pid": pid, "state": "RUNNING"}, ensure_ascii=False)

    def _syscall_state_update(self, args: dict[str, Any]) -> str:
        wb_id = str(args.get("workbench", "")).strip()
        if not wb_id or "new_state_md" not in args:
            raise ValueError("state_update requires 'workbench' and 'new_state_md'")
        new_content = self.scrubber.scrub(str(args["new_state_md"])).rstrip() + "\n"
        wb_root = self._resolve_mounted_workbench(wb_id)
        if (raw_state := wb_root / "state.md").is_symlink():
            raise SandboxViolationError("Refusing to write workbench state.md through a symlink.")
        target = ensure_within_directory(raw_state, wb_root)
        s_dir = resolve_workbench_secrets_dir(wb_root)
        if target == s_dir or target.is_relative_to(s_dir):
            raise SandboxViolationError("state.md cannot resolve inside workbench secrets_dir.")
        atomic_write_text(target, new_content, mode=0o600)
        return f"Updated {wb_id}/state.md ({len(new_content.splitlines())} lines)."

    def _syscall_session_rotate(self, args: dict[str, Any], *, reply_channel: str, closing_text: str) -> RotationRecord:
        if "new_global_state_md" not in args:
            raise ValueError("session_rotate requires 'new_global_state_md'")
        raw_global = self.scrubber.scrub(str(args["new_global_state_md"]))
        _ = self.mmu.normalize_global_state(raw_global)
        ce = self.mmu.epoch_id
        note = self.scrubber.scrub(str(args.get("note", ""))).strip()
        explicit_reply = self.scrubber.scrub(str(args.get("reply") or "")).strip()
        fallback = (
            f"[Session rotated: epoch {ce} -> {ce + 1}: {note}]"
            if note
            else f"[Session rotated: epoch {ce} -> {ce + 1}]"
        )
        visible = closing_text or explicit_reply or fallback
        self.db.append_ui_log(
            sender="assistant", channel=reply_channel, epoch_id=ce,
            content=visible,
            event_id=self.mmu.input_event,
        )
        reason = "hard_oom_rotate" if self.mmu.hard_oom_active else "session_rotate"
        return self.mmu.rotate_epoch(raw_global, note=note, reason=reason)


def _skill_signal_exit_codes(skill_md: Path) -> frozenset[int]:
    """Read optional `signal_exit_codes: [2, ...]` from SKILL.md YAML frontmatter."""
    if not skill_md.is_file() or skill_md.is_symlink():
        return frozenset()
    try:
        raw = skill_md.read_bytes()[:4096].decode("utf-8", errors="replace")
    except OSError:
        return frozenset()
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return frozenset()
    for line in lines[1:40]:
        stripped = line.strip()
        if stripped == "---":
            break
        if stripped.startswith("signal_exit_codes:"):
            val = stripped.partition(":")[2].strip().strip("[]")
            codes: set[int] = set()
            for part in val.replace(",", " ").split():
                if part.isdigit():
                    num = int(part)
                    if 1 <= num <= 125:
                        codes.add(num)
            return frozenset(codes)
    return frozenset()


def _parse_json_dict(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}
