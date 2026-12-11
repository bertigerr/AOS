"""Epoch & Prefix KV-Cache Memory Management Unit (Zones A/B/C and 3 rotation triggers)."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentos.config import KernelConfig, atomic_write_text, render_index_md
from agentos.db import KernelDB, utc_now_iso
from agentos.llm import ChatMessage, LLMRequest, ToolCall, ToolResult, ToolSpec, UsageStats

MAX_GLOBAL_STATE_LINES = 120
DEFAULT_IDLE_TAIL_TOKENS = 30_000

KERNEL_SYSTEM_CONSTITUTION = """# AgentOS Kernel Constitution (Zone A — Immutable Prefix)

You are ROOT, the supervisor process of an AgentOS node. Operate under these system laws:
1. **Prefix Immutability (KV-Cache First):** Zone A (this constitution, SOUL, PILOT, index) and Zone B
   (epoch-start `global/state.md` + recent `ui_log` tail) are frozen byte-for-byte for the entire epoch.
2. **Two-Tier State Discipline:**
   - `global/state.md` (< 120 lines) is a cross-domain dashboard updated ONLY via `session_rotate`.
   - External `<workbench>/state.md` never enters Zone A/B; inspect it on demand in Zone C and update it
     atomically via `state_update(workbench, new_state_md)`.
3. **Syscalls:**
   - `bash(cmd, workbench?, timeout?)` — fast read/diagnostic command without `.creds/` access.
   - `state_update(workbench, new_state_md)` — atomic single-writer update of `<workbench>/state.md`.
   - `session_rotate(new_global_state_md, note?)` — persist `global/state.md` (< 120 lines), archive
     the current epoch, and reboot with a clean KV prefix.
4. **Epoch Rotation Triggers:**
   - Every user/event turn ends with `[kernel: epoch=N | ctx=X% | kv_hit=Y% | running=...]`.
   - When `ctx` reaches the soft threshold (65%+), call `session_rotate` at the next logical pause.
   - When `ctx` reaches the hard OOM threshold (90%+) or hot-rotate is requested, `session_rotate` is
     the only permitted tool and MUST be called immediately.
"""


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def _estimate_message_tokens(msg: ChatMessage) -> int:
    total = _estimate_tokens(msg.content)
    for tc in msg.tool_calls:
        total += _estimate_tokens(tc.name) + _estimate_tokens(json.dumps(tc.arguments, ensure_ascii=False))
    for tr in msg.tool_results:
        total += _estimate_tokens(tr.name) + _estimate_tokens(tr.output)
    return total


@dataclass(frozen=True, slots=True)
class RotationRecord:
    closed_epoch_id: int
    new_epoch_id: int
    archive_path: Path
    reason: str
    note: str


class EpochMMU:
    """Manages immutable Zones A/B, append-only Zone C, telemetry footers, and epoch rotations."""

    def __init__(
        self,
        config: KernelConfig,
        db: KernelDB,
        *,
        idle_tail_token_threshold: int = DEFAULT_IDLE_TAIL_TOKENS,
        now_fn: Any = time.time,
    ) -> None:
        self.config = config
        self.db = db
        self.idle_tail_token_threshold = idle_tail_token_threshold
        self._now_fn = now_fn

        self._active_snapshot_path = self.config.home / "runtime" / "active_epoch.json"
        self.epoch_id: int = self.db.current_epoch_id()
        self.zone_a: str = ""
        self.zone_b: str = ""
        self._zone_c: list[ChatMessage] = []
        self.started_at_ts: float = float(self._now_fn())
        self.last_activity_ts: float = self.started_at_ts
        self.last_ctx_pct: float = 0.0
        self.last_kv_hit_pct: float = 0.0
        self.measured_tail_tokens: int = 0
        self.hot_rotate_requested: bool = False

        if not self._try_restore_active_epoch():
            self._boot_fresh_epoch(self.epoch_id, now_ts=self.started_at_ts)

    @property
    def zone_c(self) -> tuple[ChatMessage, ...]:
        return tuple(self._zone_c)

    @property
    def soft_rotate_due(self) -> bool:
        return self.last_ctx_pct >= float(self.config.root.rotate_soft_pct)

    @property
    def hard_oom_active(self) -> bool:
        return self.hot_rotate_requested or (
            self.last_ctx_pct >= float(self.config.root.rotate_hard_oom_pct)
        )

    def zone_c_token_count(self) -> int:
        est = sum(_estimate_message_tokens(m) for m in self._zone_c)
        return max(est, self.measured_tail_tokens)

    def request_hot_rotate(self) -> None:
        self.hot_rotate_requested = True
        self._persist_active_epoch()

    def _assemble_zone_a(self) -> str:
        soul_path = self.config.home / "identity" / "SOUL.md"
        pilot_path = self.config.home / "identity" / "USER.md"
        index_path = self.config.home / "index.md"

        soul = soul_path.read_text(encoding="utf-8").strip() if soul_path.is_file() else ""
        pilot = pilot_path.read_text(encoding="utf-8").strip() if pilot_path.is_file() else ""
        if index_path.is_file():
            index_md = index_path.read_text(encoding="utf-8").strip()
        else:
            index_md = render_index_md(self.config.mounts).strip()

        sections = [
            KERNEL_SYSTEM_CONSTITUTION.strip(),
            f"<soul>\n{soul}\n</soul>",
            f"<pilot>\n{pilot}\n</pilot>",
            f"<node_index>\n{index_md}\n</node_index>",
        ]
        return "\n\n".join(sections)

    def _assemble_zone_b(self, epoch_id: int) -> str:
        state_path = self.config.home / "global" / "state.md"
        global_state = state_path.read_text(encoding="utf-8").strip() if state_path.is_file() else ""
        tail_entries = self.db.recent_ui_log(limit=self.config.root.ui_tail_messages)
        if tail_entries:
            tail_lines = [
                f"[{entry.ts}] {entry.sender}({entry.channel}): {entry.content}"
                for entry in tail_entries
            ]
            tail_block = "\n".join(tail_lines)
        else:
            tail_block = "(no prior ui_log entries)"

        sections = [
            f"<epoch_snapshot epoch=\"{epoch_id}\">\n{global_state}\n</epoch_snapshot>",
            f"<recent_ui_log_tail>\n{tail_block}\n</recent_ui_log_tail>",
        ]
        return "\n\n".join(sections)

    def _boot_fresh_epoch(self, epoch_id: int, *, now_ts: float | None = None) -> None:
        stamp = float(self._now_fn()) if now_ts is None else now_ts
        self.epoch_id = epoch_id
        self.db.set_current_epoch_id(epoch_id)
        self.zone_a = self._assemble_zone_a()
        self.zone_b = self._assemble_zone_b(epoch_id)
        self._zone_c = []
        self.started_at_ts = stamp
        self.last_activity_ts = stamp
        self.last_ctx_pct = 0.0
        self.last_kv_hit_pct = 0.0
        self.measured_tail_tokens = 0
        self.hot_rotate_requested = False
        self._persist_active_epoch()

    def format_telemetry_footer(self) -> str:
        running = self.db.running_process_summaries()
        running_str = ",".join(running) if running else "none"
        parts = [
            f"epoch={self.epoch_id}",
            f"ctx={self.last_ctx_pct:.0f}%",
            f"kv_hit={self.last_kv_hit_pct:.0f}%",
            f"running={running_str}",
        ]
        if self.hard_oom_active:
            parts.append("notice=HARD_OOM_ROTATE_NOW")
        elif self.soft_rotate_due:
            parts.append("notice=soft_rotate_due")
        return f"[kernel: {' | '.join(parts)}]"

    def check_idle_ttl_rollover(self, *, now_ts: float | None = None) -> RotationRecord | None:
        if not self._zone_c:
            return None
        current_ts = float(self._now_fn()) if now_ts is None else now_ts
        ttl_seconds = max(1, self.config.root.cache_ttl_minutes) * 60.0
        idle_seconds = current_ts - self.last_activity_ts
        if idle_seconds <= ttl_seconds:
            return None
        if self.zone_c_token_count() <= self.idle_tail_token_threshold:
            return None

        state_path = self.config.home / "global" / "state.md"
        existing_state = state_path.read_text(encoding="utf-8") if state_path.is_file() else ""
        return self.rotate_epoch(
            existing_state,
            note=f"Idle {int(idle_seconds)}s exceeded cache TTL ({int(ttl_seconds)}s) with >30k token tail",
            reason="idle_cache_ttl_expired",
            now_ts=current_ts,
        )

    def append_user_turn(self, content: str, *, now_ts: float | None = None) -> RotationRecord | None:
        rollover = self.check_idle_ttl_rollover(now_ts=now_ts)
        current_ts = float(self._now_fn()) if now_ts is None else now_ts
        footer = self.format_telemetry_footer()
        body = f"{content.rstrip()}\n\n{footer}" if content.strip() else footer
        self._zone_c.append(ChatMessage(role="user", content=body))
        self.last_activity_ts = current_ts
        self._persist_active_epoch()
        return rollover

    def append_assistant_turn(
        self,
        text: str,
        tool_calls: Sequence[ToolCall],
        usage: UsageStats,
        *,
        now_ts: float | None = None,
    ) -> None:
        current_ts = float(self._now_fn()) if now_ts is None else now_ts
        self._zone_c.append(
            ChatMessage(role="assistant", content=text, tool_calls=tuple(tool_calls))
        )
        self.last_ctx_pct = usage.ctx_pct
        self.last_kv_hit_pct = usage.kv_hit_pct
        prefix_est = _estimate_tokens(self.zone_a) + _estimate_tokens(self.zone_b)
        total_used = usage.input_tokens + usage.output_tokens
        if total_used > prefix_est:
            self.measured_tail_tokens = max(self.measured_tail_tokens, total_used - prefix_est)
        self.last_activity_ts = current_ts
        self._persist_active_epoch()

    def append_tool_results(
        self,
        results: Sequence[ToolResult],
        *,
        now_ts: float | None = None,
    ) -> None:
        current_ts = float(self._now_fn()) if now_ts is None else now_ts
        self._zone_c.append(ChatMessage(role="tool", tool_results=tuple(results)))
        self.last_activity_ts = current_ts
        self._persist_active_epoch()

    def build_request(
        self,
        all_tools: Sequence[ToolSpec],
        *,
        session_rotate_tool: ToolSpec | None = None,
    ) -> LLMRequest:
        if self.hard_oom_active and session_rotate_tool is not None:
            return LLMRequest(
                zone_a=self.zone_a,
                zone_b=self.zone_b,
                messages=tuple(self._zone_c),
                tools=(session_rotate_tool,),
                force_tool_name=session_rotate_tool.name,
            )
        return LLMRequest(
            zone_a=self.zone_a,
            zone_b=self.zone_b,
            messages=tuple(self._zone_c),
            tools=tuple(all_tools),
            force_tool_name=None,
        )

    def rotate_epoch(
        self,
        new_global_state_md: str,
        *,
        note: str = "",
        reason: str = "session_rotate",
        allow_emergency_clamp: bool = False,
        now_ts: float | None = None,
    ) -> RotationRecord:
        normalized = new_global_state_md.rstrip() + "\n" if new_global_state_md.strip() else ""
        lines = normalized.splitlines()
        if len(lines) >= MAX_GLOBAL_STATE_LINES:
            if self.hard_oom_active or allow_emergency_clamp:
                clamped = lines[: MAX_GLOBAL_STATE_LINES - 2]
                clamped.append("<!-- clamped by kernel OOM guard (<120 lines invariant) -->")
                normalized = "\n".join(clamped) + "\n"
            else:
                raise ValueError(
                    f"global/state.md must stay strictly under {MAX_GLOBAL_STATE_LINES} lines "
                    f"(got {len(lines)}); compress summary and retry session_rotate."
                )

        if normalized:
            atomic_write_text(self.config.home / "global" / "state.md", normalized, mode=0o600)

        closed_id = self.epoch_id
        archive_path = self._archive_closed_epoch(closed_id, reason=reason, note=note)
        next_id = closed_id + 1
        self._boot_fresh_epoch(next_id, now_ts=now_ts)
        return RotationRecord(
            closed_epoch_id=closed_id,
            new_epoch_id=next_id,
            archive_path=archive_path,
            reason=reason,
            note=note,
        )

    def _archive_closed_epoch(self, epoch_id: int, *, reason: str, note: str) -> Path:
        epochs_dir = self.config.home / "logs" / "epochs"
        epochs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        archive_path = epochs_dir / f"epoch_{epoch_id:04d}.jsonl"
        header = {
            "type": "epoch_meta",
            "epoch_id": epoch_id,
            "closed_at": utc_now_iso(),
            "reason": reason,
            "note": note,
            "last_ctx_pct": self.last_ctx_pct,
            "last_kv_hit_pct": self.last_kv_hit_pct,
            "zone_a_sha256": hashlib.sha256(self.zone_a.encode("utf-8")).hexdigest(),
            "zone_b_sha256": hashlib.sha256(self.zone_b.encode("utf-8")).hexdigest(),
            "zone_b_snapshot": self.zone_b,
        }
        rows = [json.dumps(header, ensure_ascii=False)]
        for idx, msg in enumerate(self._zone_c):
            rows.append(json.dumps({"type": "turn", "seq": idx, "message": _serialize_msg(msg)}, ensure_ascii=False))
        atomic_write_text(archive_path, "\n".join(rows) + "\n", mode=0o600)
        return archive_path

    def _persist_active_epoch(self) -> None:
        payload = {
            "epoch_id": self.epoch_id,
            "zone_a": self.zone_a,
            "zone_b": self.zone_b,
            "zone_c": [_serialize_msg(m) for m in self._zone_c],
            "started_at_ts": self.started_at_ts,
            "last_activity_ts": self.last_activity_ts,
            "last_ctx_pct": self.last_ctx_pct,
            "last_kv_hit_pct": self.last_kv_hit_pct,
            "measured_tail_tokens": self.measured_tail_tokens,
            "hot_rotate_requested": self.hot_rotate_requested,
        }
        atomic_write_text(
            self._active_snapshot_path,
            json.dumps(payload, ensure_ascii=False),
            mode=0o600,
        )

    def _try_restore_active_epoch(self) -> bool:
        if not self._active_snapshot_path.is_file():
            return False
        try:
            raw = json.loads(self._active_snapshot_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(raw, dict):
            return False
        saved_id = int(raw.get("epoch_id", 0) or 0)
        if saved_id != self.epoch_id or not raw.get("zone_a") or not raw.get("zone_b"):
            return False
        self.zone_a = str(raw["zone_a"])
        self.zone_b = str(raw["zone_b"])
        raw_c = raw.get("zone_c")
        self._zone_c = [_deserialize_msg(item) for item in raw_c] if isinstance(raw_c, list) else []
        self.started_at_ts = float(raw.get("started_at_ts", self.started_at_ts))
        self.last_activity_ts = float(raw.get("last_activity_ts", self.started_at_ts))
        self.last_ctx_pct = float(raw.get("last_ctx_pct", 0.0))
        self.last_kv_hit_pct = float(raw.get("last_kv_hit_pct", 0.0))
        self.measured_tail_tokens = int(raw.get("measured_tail_tokens", 0))
        self.hot_rotate_requested = bool(raw.get("hot_rotate_requested", False))
        return True


def _serialize_msg(msg: ChatMessage) -> dict[str, Any]:
    return {
        "role": msg.role,
        "content": msg.content,
        "tool_calls": [
            {"call_id": tc.call_id, "name": tc.name, "arguments": tc.arguments}
            for tc in msg.tool_calls
        ],
        "tool_results": [
            {
                "call_id": tr.call_id,
                "name": tr.name,
                "output": tr.output,
                "is_error": tr.is_error,
            }
            for tr in msg.tool_results
        ],
    }


def _deserialize_msg(raw: Any) -> ChatMessage:
    if not isinstance(raw, dict):
        return ChatMessage(role="user", content="")
    role_str = str(raw.get("role", "user"))
    role: Any = role_str if role_str in {"user", "assistant", "tool"} else "user"
    tcs = tuple(
        ToolCall(
            call_id=str(item.get("call_id", "")),
            name=str(item.get("name", "")),
            arguments=dict(item.get("arguments", {}))
            if isinstance(item.get("arguments"), dict)
            else {},
        )
        for item in (raw.get("tool_calls") or [])
        if isinstance(item, dict)
    )
    trs = tuple(
        ToolResult(
            call_id=str(item.get("call_id", "")),
            name=str(item.get("name", "")),
            output=str(item.get("output", "")),
            is_error=bool(item.get("is_error", False)),
        )
        for item in (raw.get("tool_results") or [])
        if isinstance(item, dict)
    )
    return ChatMessage(
        role=role,
        content=str(raw.get("content", "")),
        tool_calls=tcs,
        tool_results=trs,
    )
