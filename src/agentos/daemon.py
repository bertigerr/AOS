"""Single-threaded sequential ROOT Event Loop, single-owner lock, and Stage 1 syscall dispatcher."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentos.config import KernelConfig, atomic_write_text, resolve_secret_ref
from agentos.db import InboxEvent, KernelDB, utc_now_iso
from agentos.llm import HttpLLMClient, LLMClient, ToolCall, ToolResult, ToolSpec
from agentos.mmu import EpochMMU, RotationRecord
from agentos.sandbox import (
    SandboxViolationError,
    SecretScrubber,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
    run_configured_bash,
    safe_list_dir,
    safe_read_file,
)


def make_tool_spec(name: str, description: str, props: dict[str, str], required: tuple[str, ...] = ()) -> ToolSpec:
    schema: dict[str, Any] = {"type": "object", "properties": {k: {"type": v} for k, v in props.items()}}
    if required:
        schema["required"] = list(required)
    return ToolSpec(name=name, description=description, input_schema=schema)


FS_LIST_TOOL = make_tool_spec(
    "fs_list", "Read-only directory listing inside a mounted workbench (or scratch workspace). Hides .creds/.",
    {"workbench": "string", "path": "string"}
)
FS_READ_TOOL = make_tool_spec(
    "fs_read",
    "Read-only UTF-8 file reader bounded to a mounted workbench (or scratch workspace). Blocks .creds/.",
    {"path": "string", "workbench": "string", "start_line": "integer", "max_lines": "integer"}, ("path",)
)
BWRAP_BASH_TOOL = make_tool_spec(
    "bash",
    "Execute a diagnostic command inside OS-enforced Linux bubblewrap (read-only FS, empty tmpfs over .creds/ & home).",
    {"cmd": "string", "workbench": "string", "timeout": "integer"},
    ("cmd",),
)
HOST_UNSANDBOXED_BASH_TOOL = make_tool_spec(
    "bash", "Execute a command in UNSANDBOXED host bash with full operator permissions (no OS isolation).",
    {"cmd": "string", "workbench": "string", "timeout": "integer"}, ("cmd",)
)
STATE_UPDATE_TOOL = make_tool_spec(
    "state_update", "Atomically update local <workbench>/state.md without mutating the current ROOT prefix.",
    {"workbench": "string", "new_state_md": "string"}, ("workbench", "new_state_md")
)
SESSION_ROTATE_TOOL = make_tool_spec(
    "session_rotate", "Atomically write global/state.md (< 120 lines), archive current epoch, and reboot prefix.",
    {"new_global_state_md": "string", "note": "string"}, ("new_global_state_md",)
)


class RuntimeBusyError(RuntimeError):
    """Raised when another live KernelRuntime already holds the exclusive AGENTOS_HOME lock."""


class HomeRuntimeLock:
    """Process-lifetime exclusive OS flock preventing split-brain EpochMMU mutations."""

    def __init__(self, fd: int, lock_path: Path) -> None:
        self._fd: int | None = fd
        self.lock_path = lock_path

    @classmethod
    def acquire(cls, home: Path, *, owner: str = "kernel") -> HomeRuntimeLock:
        (home / "runtime").mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = home / "runtime" / "kernel.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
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
                    f"AgentOS home {home} is already owned by an active runtime ({holder}). "
                    "Close the other CLI/Telegram process before opening a new runtime."
                ) from None
            raise
        meta = json.dumps({"pid": os.getpid(), "owner": owner, "acquired_at": utc_now_iso()}, ensure_ascii=False)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (meta + "\n").encode("utf-8"))
        os.fsync(fd)
        return cls(fd, lock_path)

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                os.close(fd)


@dataclass(frozen=True, slots=True)
class TurnResult:
    reply_text: str
    epoch_id: int
    ctx_pct: float
    kv_hit_pct: float
    tool_calls_executed: int
    rotated_to_epoch: int | None = None


class KernelRuntime:
    """Deterministic single-threaded ROOT supervisor loop (single-owner locked, P0 + P1..P3)."""

    def __init__(
        self, config: KernelConfig, db: KernelDB, llm: LLMClient, *, mmu: EpochMMU | None = None,
        scrubber: SecretScrubber | None = None, max_tool_steps: int = 12,
        before_io_hook: Callable[[], None] | None = None, owner: str = "kernel",
        _lock: HomeRuntimeLock | None = None, _owns_db: bool = True
    ) -> None:
        self._lock = _lock if _lock is not None else HomeRuntimeLock.acquire(config.home, owner=owner)
        self._owns_db, self._closed = _owns_db, False
        try:
            self.config, self.db, self.llm = config, db, llm
            if scrubber is not None:
                self.scrubber = scrubber
            else:
                refs = (config.root.api_key_ref, config.telegram.bot_token_ref)
                extra = [v for r in refs if (v := resolve_secret_ref(r, required=False))]
                self.scrubber = SecretScrubber.from_environment_and_mounts(config.mounts, extra_secrets=extra)
            self.db.scrub_fn = self.scrubber.scrub
            self.mmu = mmu if mmu is not None else EpochMMU(config, db)
            self.max_tool_steps = max(1, max_tool_steps)
            self._before_io_hook = before_io_hook
        except Exception:
            self._lock.release()
            raise

    @classmethod
    def open(cls, home: Path | str | None = None, *, llm: LLMClient | None = None, owner: str = "cli") -> KernelRuntime:
        cfg = KernelConfig.load(home)
        lock = HomeRuntimeLock.acquire(cfg.home, owner=owner)
        try:
            db = KernelDB(cfg.home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=cfg.home / "logs" / "ui_log.jsonl")
        except Exception:
            lock.release()
            raise
        client = llm if llm is not None else HttpLLMClient(cfg.root)
        return cls(cfg, db, client, owner=owner, _lock=lock, _owns_db=True)

    def __enter__(self) -> KernelRuntime:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                if self._owns_db:
                    self.db.close()
            finally:
                self._lock.release()

    def active_tools(self) -> tuple[ToolSpec, ...]:
        tools: list[ToolSpec] = [FS_LIST_TOOL, FS_READ_TOOL]
        if self.config.security.bash_mode == "bwrap":
            tools.append(BWRAP_BASH_TOOL)
        elif self.config.security.bash_mode == "host_unsandboxed":
            tools.append(HOST_UNSANDBOXED_BASH_TOOL)
        tools.extend((STATE_UPDATE_TOOL, SESSION_ROTATE_TOOL))
        return tuple(tools)

    def _release_wal_before_io(self) -> None:
        if self.db.conn.in_transaction:
            self.db.conn.commit()
        if self._before_io_hook is not None:
            self._before_io_hook()

    def process_p0_interrupts(self) -> list[str]:
        notices: list[str] = []
        for ev in self.db.claim_pending_inbox(min_priority=0, max_priority=0, limit=32):
            payload = _parse_json_dict(ev.payload)
            if ev.event_type == "kill":
                pid = str(payload.get("pid", "")).strip()
                if pid:
                    self.db.conn.execute(
                        "UPDATE proc_table SET state = 'KILLED', blocked_reason = ? WHERE pid = ?",
                        ("Killed by P0 supervisor interrupt", pid),
                    )
                    self.db.conn.commit()
                notice = f"[P0 interrupt] Killed process {pid or 'unknown'}"
            elif ev.event_type == "hot_rotate":
                state_p = self.config.home / "global" / "state.md"
                cur_state = state_p.read_text(encoding="utf-8") if state_p.is_file() else ""
                rec = self.mmu.rotate_epoch(
                    self.scrubber.scrub(str(payload.get("new_global_state_md") or cur_state)),
                    note=self.scrubber.scrub(str(payload.get("note", "P0 hot-rotate"))), reason="p0_hot_rotate",
                    allow_emergency_clamp=True
                )
                notice = f"[P0 interrupt] Hot-rotated epoch {rec.closed_epoch_id} -> {rec.new_epoch_id}"
            else:
                notice = f"[P0 interrupt] Processed {ev.event_type} from {ev.source}"
            self.db.append_ui_log(sender="system_notice", channel="kernel", epoch_id=self.mmu.epoch_id, content=notice)
            self.db.complete_inbox([ev.id])
            notices.append(notice)
        return notices

    def enqueue_user_message(self, text: str, *, channel: str = "cli") -> int:
        payload = json.dumps({"channel": channel, "text": self.scrubber.scrub(text)}, ensure_ascii=False)
        return self.db.enqueue_inbox(priority=1, source="user", event_type="message", payload=payload)

    def handle_user_message(self, text: str, *, channel: str = "cli") -> TurnResult:
        self.process_p0_interrupts()
        self.enqueue_user_message(text, channel=channel)
        return self.process_next_turn() or TurnResult(
            "", self.mmu.epoch_id, self.mmu.last_ctx_pct, self.mmu.last_kv_hit_pct, 0
        )

    def process_next_turn(self) -> TurnResult | None:
        self.process_p0_interrupts()
        events = self.db.claim_pending_inbox(min_priority=1, max_priority=3, limit=16)
        if not events:
            return None

        zone_c_checkpoint = len(self.mmu.zone_c)
        try:
            self.mmu.check_idle_ttl_rollover()
            zone_c_checkpoint = len(self.mmu.zone_c)
            reply_channel, combined_prompt = self._coalesce_and_log_inputs(events)
            self.mmu.append_user_turn(combined_prompt)
            oom_triggered = self.mmu.hard_oom_active
            total_tools, rotated_to, final_reply, last_clean, reply_logged = 0, None, "", "", False
            tools = self.active_tools()

            for _step in range(self.max_tool_steps):
                self.process_p0_interrupts()
                self._release_wal_before_io()
                resp = self.llm.complete(self.mmu.build_request(tools, session_rotate_tool=SESSION_ROTATE_TOOL))
                last_clean = self.scrubber.scrub(resp.text).strip()
                self.mmu.append_assistant_turn(last_clean, resp.tool_calls, resp.usage)
                oom_triggered = oom_triggered or self.mmu.hard_oom_active
                if not resp.tool_calls:
                    final_reply = last_clean
                    break

                step_results: list[ToolResult] = []
                for tc in resp.tool_calls:
                    self._release_wal_before_io()
                    tr, rot = self._execute_syscall(tc, reply_channel=reply_channel, closing_text=last_clean)
                    total_tools += 1
                    if rot is not None:
                        rotated_to, reply_logged = rot.new_epoch_id, True
                        final_reply = (
                            last_clean or f"[Session rotated: epoch {rot.closed_epoch_id} -> {rot.new_epoch_id}]"
                        )
                        break
                    step_results.append(tr)
                if rotated_to is not None:
                    break
                self.mmu.append_tool_results(step_results)
            else:
                final_reply = last_clean or "[kernel: max syscall steps reached for this turn]"

            if (oom_triggered or self.mmu.hard_oom_active) and rotated_to is None:
                closing_epoch = self.mmu.epoch_id
                final_reply = (
                    f"{final_reply}\n[Kernel OOM guard rotated epoch {closing_epoch} -> {closing_epoch + 1}]".strip()
                )
                self.db.append_ui_log(
                    sender="assistant", channel=reply_channel, epoch_id=closing_epoch, content=final_reply
                )
                reply_logged = True
                rotated_to = self._emergency_oom_rotate().new_epoch_id

            if not reply_logged:
                self.db.append_ui_log(
                    sender="assistant", channel=reply_channel, epoch_id=self.mmu.epoch_id, content=final_reply
                )
            return TurnResult(
                final_reply, self.mmu.epoch_id, self.mmu.last_ctx_pct, self.mmu.last_kv_hit_pct, total_tools, rotated_to
            )
        except Exception:
            self.mmu.rollback_unanswered_user_turn(zone_c_checkpoint)
            raise
        finally:
            self.mmu.heal_dangling_tool_calls()
            self.db.complete_inbox([ev.id for ev in events])

    def _coalesce_and_log_inputs(self, events: list[InboxEvent]) -> tuple[str, str]:
        reply_channel, user_chunks, bg_chunks = "cli", [], []
        for idx, ev in enumerate(events):
            data = _parse_json_dict(ev.payload)
            if ev.priority == 1 and ev.event_type == "message":
                channel = str(data.get("channel", "cli"))
                if idx == 0:
                    reply_channel = channel
                scrubbed = self.scrubber.scrub(str(data.get("text", ev.payload)))
                self.db.append_ui_log(sender="user", channel=channel, epoch_id=self.mmu.epoch_id, content=scrubbed)
                user_chunks.append(scrubbed)
            else:
                bg_chunks.append(
                    f'<inbox_event priority="{ev.priority}" source="{ev.source}" type="{ev.event_type}">\n'
                    f"{self.scrubber.scrub(ev.payload)}\n</inbox_event>"
                )
        sections = ["\n\n".join(user_chunks)] if user_chunks else []
        if bg_chunks:
            sections.append("<inbox_events>\n" + "\n".join(bg_chunks) + "\n</inbox_events>")
        return reply_channel, "\n\n".join(sections)

    def _emergency_oom_rotate(self) -> RotationRecord:
        state_p = self.config.home / "global" / "state.md"
        existing = state_p.read_text(encoding="utf-8") if state_p.is_file() else ""
        return self.mmu.rotate_epoch(
            existing, note="Emergency OOM fallback", reason="hard_oom_fallback", allow_emergency_clamp=True
        )

    def _execute_syscall(
        self, tc: ToolCall, *, reply_channel: str, closing_text: str
    ) -> tuple[ToolResult, RotationRecord | None]:
        try:
            if tc.name == "fs_list":
                return ToolResult(tc.call_id, tc.name, self._syscall_fs_list(tc.arguments), False), None
            if tc.name == "fs_read":
                return ToolResult(tc.call_id, tc.name, self._syscall_fs_read(tc.arguments), False), None
            if tc.name == "bash":
                out, is_err = self._syscall_bash(tc.arguments)
                return ToolResult(tc.call_id, tc.name, out, is_err), None
            if tc.name == "state_update":
                return ToolResult(tc.call_id, tc.name, self._syscall_state_update(tc.arguments), False), None
            if tc.name == "session_rotate":
                rec = self._syscall_session_rotate(tc.arguments, reply_channel=reply_channel, closing_text=closing_text)
                return ToolResult(
                    tc.call_id, tc.name, f"Rotated epoch {rec.closed_epoch_id} -> {rec.new_epoch_id}", False
                ), rec
            return ToolResult(tc.call_id, tc.name, f"Unknown syscall: {tc.name!r}", True), None
        except (ValueError, SandboxViolationError, OSError) as exc:
            return ToolResult(tc.call_id, tc.name, f"Error: {self.scrubber.scrub(str(exc))}", True), None

    def _resolve_mounted_workbench(self, workbench_id: str) -> Path:
        wb_key = workbench_id.strip()
        if wb_key not in self.config.mounts:
            raise ValueError(f"Unknown workbench {wb_key!r}; mounted: {sorted(self.config.mounts)}")
        wb_root = self.config.mounts[wb_key].resolve()
        if not wb_root.is_dir():
            raise ValueError(f"Mounted workbench directory does not exist: {wb_root}")
        return wb_root

    def _resolve_fs_scope(self, wb_arg: Any) -> tuple[Path, tuple[Path, ...]]:
        scratch = self.config.home / "runtime" / "scratch"
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        all_secret_dirs = [resolve_workbench_secrets_dir(p) for p in self.config.mounts.values()]
        if wb_arg is not None and str(wb_arg).strip():
            return self._resolve_mounted_workbench(str(wb_arg)), tuple([self.config.home, *all_secret_dirs])
        return scratch, tuple(all_secret_dirs)

    def _syscall_fs_list(self, args: dict[str, Any]) -> str:
        base, excluded = self._resolve_fs_scope(args.get("workbench"))
        return safe_list_dir(base, str(args.get("path", ".") or "."), excluded_dirs=excluded, scrubber=self.scrubber)

    def _syscall_fs_read(self, args: dict[str, Any]) -> str:
        base, excluded = self._resolve_fs_scope(args.get("workbench"))
        return safe_read_file(
            base, str(args.get("path", "")), excluded_dirs=excluded, scrubber=self.scrubber,
            start_line=int(args.get("start_line", 1) or 1), max_lines=int(args.get("max_lines", 200) or 200)
        )

    def _syscall_bash(self, args: dict[str, Any]) -> tuple[str, bool]:
        scratch = self.config.home / "runtime" / "scratch"
        cwd, secrets_dir_name = scratch, ".creds"
        secret_paths = [resolve_workbench_secrets_dir(p) for p in self.config.mounts.values()]
        wb_arg = args.get("workbench")
        if wb_arg is not None and str(wb_arg).strip():
            cwd = self._resolve_mounted_workbench(str(wb_arg))
            secrets_dir_name = resolve_workbench_secrets_dir(cwd).name
        res = run_configured_bash(
            str(args.get("cmd", "")), mode=self.config.security.bash_mode, cwd=cwd, scratch_home=scratch,
            agentos_home=self.config.home, scrubber=self.scrubber, hidden_secret_dirs=secret_paths,
            secrets_dir_name=secrets_dir_name, extra_forbidden_dirs={p.name for p in secret_paths},
            timeout_sec=int(args.get("timeout", 30) or 30)
        )
        return f"[exit_code={res.exit_code}]\n{res.output}".rstrip(), res.exit_code != 0

    def _syscall_state_update(self, args: dict[str, Any]) -> str:
        wb_id = str(args.get("workbench", "")).strip()
        if not wb_id or "new_state_md" not in args:
            raise ValueError("state_update requires 'workbench' and 'new_state_md'")
        new_content = self.scrubber.scrub(str(args["new_state_md"])).rstrip() + "\n"
        wb_root = self._resolve_mounted_workbench(wb_id)
        raw_state_path = wb_root / "state.md"
        if raw_state_path.is_symlink():
            raise SandboxViolationError("Refusing to write workbench state.md through a symlink.")
        target = ensure_within_directory(raw_state_path, wb_root)
        secrets_dir = resolve_workbench_secrets_dir(wb_root)
        if target == secrets_dir or target.is_relative_to(secrets_dir):
            raise SandboxViolationError("state.md cannot resolve inside workbench secrets_dir.")
        atomic_write_text(target, new_content, mode=0o600)
        return f"Updated {wb_id}/state.md ({len(new_content.splitlines())} lines)."

    def _syscall_session_rotate(self, args: dict[str, Any], *, reply_channel: str, closing_text: str) -> RotationRecord:
        if "new_global_state_md" not in args:
            raise ValueError("session_rotate requires 'new_global_state_md'")
        raw_global = self.scrubber.scrub(str(args["new_global_state_md"]))
        _ = self.mmu.normalize_global_state(raw_global)
        closing_epoch = self.mmu.epoch_id
        reply_for_log = closing_text or f"[Session rotated: epoch {closing_epoch} -> {closing_epoch + 1}]"
        self.db.append_ui_log(sender="assistant", channel=reply_channel, epoch_id=closing_epoch, content=reply_for_log)
        reason = "hard_oom_rotate" if self.mmu.hard_oom_active else "session_rotate"
        return self.mmu.rotate_epoch(raw_global, note=self.scrubber.scrub(str(args.get("note", ""))), reason=reason)


def _parse_json_dict(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}
