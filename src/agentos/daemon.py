"""Single-threaded sequential ROOT Event Loop and Stage 1 syscall dispatcher (`daemon.py`)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentos.config import KernelConfig, atomic_write_text, resolve_secret_ref
from agentos.db import InboxEvent, KernelDB
from agentos.llm import HttpLLMClient, LLMClient, ToolCall, ToolResult, ToolSpec
from agentos.mmu import EpochMMU, RotationRecord
from agentos.sandbox import (
    SandboxViolationError,
    SecretScrubber,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
    run_sandboxed_bash,
)

BASH_TOOL = ToolSpec(
    name="bash",
    description="Execute a fast read/diagnostic command in the sandbox without access to .creds/.",
    input_schema={
        "type": "object",
        "properties": {"cmd": {"type": "string"}, "workbench": {"type": "string"}, "timeout": {"type": "integer"}},
        "required": ["cmd"],
    },
)
STATE_UPDATE_TOOL = ToolSpec(
    name="state_update",
    description="Atomically update local <workbench>/state.md without mutating the current ROOT prefix.",
    input_schema={
        "type": "object",
        "properties": {"workbench": {"type": "string"}, "new_state_md": {"type": "string"}},
        "required": ["workbench", "new_state_md"],
    },
)
SESSION_ROTATE_TOOL = ToolSpec(
    name="session_rotate",
    description="Atomically write global/state.md (< 120 lines), archive current epoch, and reboot prefix.",
    input_schema={
        "type": "object",
        "properties": {"new_global_state_md": {"type": "string"}, "note": {"type": "string"}},
        "required": ["new_global_state_md"],
    },
)
STAGE1_TOOLS: tuple[ToolSpec, ...] = (BASH_TOOL, STATE_UPDATE_TOOL, SESSION_ROTATE_TOOL)


@dataclass(frozen=True, slots=True)
class TurnResult:
    reply_text: str
    epoch_id: int
    ctx_pct: float
    kv_hit_pct: float
    tool_calls_executed: int
    rotated_to_epoch: int | None = None


class KernelRuntime:
    """Deterministic single-threaded ROOT supervisor loop (P0 interrupts + coalesced P1..P3 turns)."""

    def __init__(
        self,
        config: KernelConfig,
        db: KernelDB,
        llm: LLMClient,
        *,
        mmu: EpochMMU | None = None,
        scrubber: SecretScrubber | None = None,
        max_tool_steps: int = 12,
        before_io_hook: Callable[[], None] | None = None,
    ) -> None:
        self.config, self.db, self.llm = config, db, llm
        self.mmu = mmu if mmu is not None else EpochMMU(config, db)
        if scrubber is not None:
            self.scrubber = scrubber
        else:
            extra = [
                v
                for ref in (config.root.api_key_ref, config.telegram.bot_token_ref)
                if (v := resolve_secret_ref(ref, required=False))
            ]
            self.scrubber = SecretScrubber.from_environment_and_mounts(config.mounts, extra_secrets=extra)
        self.max_tool_steps = max(1, max_tool_steps)
        self._before_io_hook = before_io_hook

    @classmethod
    def open(cls, home: Path | str | None = None, *, llm: LLMClient | None = None) -> KernelRuntime:
        cfg = KernelConfig.load(home)
        db = KernelDB(cfg.home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=cfg.home / "logs" / "ui_log.jsonl")
        return cls(cfg, db, llm if llm is not None else HttpLLMClient(cfg.root))

    def __enter__(self) -> KernelRuntime:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    def _release_wal_before_io(self) -> None:
        if self.db.conn.in_transaction:
            self.db.conn.commit()
        if self._before_io_hook is not None:
            self._before_io_hook()

    def process_p0_interrupts(self) -> list[str]:
        p0_events = self.db.claim_pending_inbox(min_priority=0, max_priority=0, limit=32)
        notices: list[str] = []
        for ev in p0_events:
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
                    str(payload.get("new_global_state_md") or cur_state),
                    note=str(payload.get("note", "P0 hot-rotate")),
                    reason="p0_hot_rotate",
                    allow_emergency_clamp=True,
                )
                notice = f"[P0 interrupt] Hot-rotated epoch {rec.closed_epoch_id} -> {rec.new_epoch_id}"
            else:
                notice = f"[P0 interrupt] Processed {ev.event_type} from {ev.source}"
            self.db.append_ui_log(sender="system_notice", channel="kernel", epoch_id=self.mmu.epoch_id, content=notice)
            self.db.complete_inbox([ev.id])
            notices.append(notice)
        return notices

    def enqueue_user_message(self, text: str, *, channel: str = "cli") -> int:
        return self.db.enqueue_inbox(
            priority=1,
            source="user",
            event_type="message",
            payload=json.dumps({"channel": channel, "text": text}, ensure_ascii=False),
        )

    def handle_user_message(self, text: str, *, channel: str = "cli") -> TurnResult:
        self.process_p0_interrupts()
        self.enqueue_user_message(text, channel=channel)
        res = self.process_next_turn()
        return res or TurnResult("", self.mmu.epoch_id, self.mmu.last_ctx_pct, self.mmu.last_kv_hit_pct, 0)

    def process_next_turn(self) -> TurnResult | None:
        self.process_p0_interrupts()
        events = self.db.claim_pending_inbox(min_priority=1, max_priority=3, limit=16)
        if not events:
            return None

        try:
            # Roll over expired idle epochs BEFORE logging the new turn to ui_log (avoids duplicating prompt in Zone B)
            self.mmu.check_idle_ttl_rollover()
            reply_channel, combined_prompt = self._coalesce_and_log_inputs(events)
            self.mmu.append_user_turn(combined_prompt)
            oom_triggered = self.mmu.hard_oom_active
            total_tools, rotated_to, final_reply, last_clean, reply_logged = 0, None, "", "", False

            for _step in range(self.max_tool_steps):
                self.process_p0_interrupts()
                self._release_wal_before_io()
                resp = self.llm.complete(self.mmu.build_request(STAGE1_TOOLS, session_rotate_tool=SESSION_ROTATE_TOOL))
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
                        rotated_to = rot.new_epoch_id
                        final_reply = (
                            last_clean or f"[Session rotated: epoch {rot.closed_epoch_id} -> {rot.new_epoch_id}]"
                        )
                        reply_logged = True
                        break
                    step_results.append(tr)
                if rotated_to is not None:
                    break
                self.mmu.append_tool_results(step_results)
            else:
                final_reply = last_clean or "[kernel: max syscall steps reached for this turn]"

            if (oom_triggered or self.mmu.hard_oom_active) and rotated_to is None:
                closing_epoch = self.mmu.epoch_id
                notice = f"[Kernel OOM guard rotated epoch {closing_epoch} -> {closing_epoch + 1}]"
                final_reply = f"{final_reply}\n{notice}".strip()
                self.db.append_ui_log(
                    sender="assistant", channel=reply_channel, epoch_id=closing_epoch, content=final_reply
                )
                reply_logged = True
                rec = self._emergency_oom_rotate()
                rotated_to = rec.new_epoch_id

            if not reply_logged:
                self.db.append_ui_log(
                    sender="assistant", channel=reply_channel, epoch_id=self.mmu.epoch_id, content=final_reply
                )
            return TurnResult(
                final_reply, self.mmu.epoch_id, self.mmu.last_ctx_pct, self.mmu.last_kv_hit_pct, total_tools, rotated_to
            )
        finally:
            self.mmu.heal_dangling_tool_calls()
            self.db.complete_inbox([ev.id for ev in events])

    def _coalesce_and_log_inputs(self, events: list[InboxEvent]) -> tuple[str, str]:
        reply_channel = "cli"
        user_chunks: list[str] = []
        bg_chunks: list[str] = []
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
            if tc.name == "bash":
                out, is_err = self._syscall_bash(tc.arguments)
                return ToolResult(tc.call_id, tc.name, out, is_err), None
            if tc.name == "state_update":
                return ToolResult(tc.call_id, tc.name, self._syscall_state_update(tc.arguments), False), None
            if tc.name == "session_rotate":
                rec = self._syscall_session_rotate(tc.arguments, reply_channel=reply_channel, closing_text=closing_text)
                msg = f"Rotated epoch {rec.closed_epoch_id} -> {rec.new_epoch_id}"
                return ToolResult(tc.call_id, tc.name, msg, False), rec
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

    def _syscall_bash(self, args: dict[str, Any]) -> tuple[str, bool]:
        cmd = str(args.get("cmd", ""))
        wb_arg = args.get("workbench")
        scratch = self.config.home / "runtime" / "scratch"
        cwd, secrets_dir_name = scratch, ".creds"
        all_secret_dirs = {resolve_workbench_secrets_dir(p).name for p in self.config.mounts.values()}
        if wb_arg is not None and str(wb_arg).strip():
            cwd = self._resolve_mounted_workbench(str(wb_arg))
            secrets_dir_name = resolve_workbench_secrets_dir(cwd).name
        res = run_sandboxed_bash(
            cmd,
            cwd=cwd,
            scratch_home=scratch,
            scrubber=self.scrubber,
            secrets_dir_name=secrets_dir_name,
            extra_forbidden_dirs=all_secret_dirs,
            timeout_sec=int(args.get("timeout", 30) or 30),
        )
        return f"[exit_code={res.exit_code}]\n{res.output}".rstrip(), res.exit_code != 0

    def _syscall_state_update(self, args: dict[str, Any]) -> str:
        wb_id = str(args.get("workbench", "")).strip()
        if not wb_id or "new_state_md" not in args:
            raise ValueError("state_update requires 'workbench' and 'new_state_md'")
        new_content = str(args["new_state_md"]).rstrip() + "\n"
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
        raw_global = str(args["new_global_state_md"])
        # Validate line limit BEFORE persisting closing reply to ui_log
        _ = self.mmu.normalize_global_state(raw_global)
        closing_epoch = self.mmu.epoch_id
        reply_for_log = closing_text or f"[Session rotated: epoch {closing_epoch} -> {closing_epoch + 1}]"
        self.db.append_ui_log(sender="assistant", channel=reply_channel, epoch_id=closing_epoch, content=reply_for_log)
        reason = "hard_oom_rotate" if self.mmu.hard_oom_active else "session_rotate"
        return self.mmu.rotate_epoch(raw_global, note=str(args.get("note", "")), reason=reason)


def _parse_json_dict(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}
