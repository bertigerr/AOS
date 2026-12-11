"""Epoch & Prefix KV-Cache Memory Management Unit (Zones A/B/C and 3 rotation triggers)."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agentos.config import KernelConfig, atomic_write_text, render_index_md
from agentos.db import KernelDB, utc_now_iso
from agentos.llm import ChatMessage, LLMRequest, ToolCall, ToolResult, ToolSpec, UsageStats

MAX_GLOBAL_STATE_LINES = 120
DEFAULT_IDLE_TAIL_TOKENS = 30_000

KERNEL_SYSTEM_CONSTITUTION = """# AgentOS Kernel Constitution (Zone A — Immutable Prefix)
You are ROOT, the supervisor process of an AgentOS node. Operate under these system laws:
1. Prefix Immutability: Zone A (constitution, SOUL, PILOT, index) and Zone B (epoch-start global/state.md +
   recent ui_log tail) are frozen byte-for-byte for the entire epoch.
2. Two-Tier State: global/state.md (< 120 lines) updates ONLY via session_rotate. Local <workbench>/state.md
   never enters Zone A/B; read on demand in Zone C and write via state_update(workbench, new_state_md).
3. Syscalls: fs_list(workbench?, path?), fs_read(path, workbench?, start_line?, max_lines?),
   state_update(workbench, new_state_md), session_rotate(new_global_state_md, note?), plus bash only when
   explicitly enabled in security.bash_mode ('bwrap' OS read-only namespace or 'host_unsandboxed' opt-in).
4. Rotation: Watch [kernel: epoch=N | ctx=X% | kv_hit=Y% | running=...]. Rotate at logical pause when
   ctx >= 65%, and immediately when ctx >= 90% (hard OOM)."""


def _est_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def _est_msg_tokens(msg: ChatMessage) -> int:
    t = _est_tokens(msg.content)
    t += sum(_est_tokens(tc.name) + _est_tokens(json.dumps(tc.arguments, ensure_ascii=False)) for tc in msg.tool_calls)
    t += sum(_est_tokens(tr.name) + _est_tokens(tr.output) for tr in msg.tool_results)
    return t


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
        self.config, self.db = config, db
        self.idle_tail_token_threshold = idle_tail_token_threshold
        self._now_fn = now_fn
        self._active_snapshot_path = self.config.home / "runtime" / "active_epoch.json"
        self.epoch_id: int = self.db.current_epoch_id()
        self.zone_a = ""
        self.zone_b = ""
        self._zone_c: list[ChatMessage] = []
        self.started_at_ts = float(self._now_fn())
        self.last_activity_ts = self.started_at_ts
        self.last_ctx_pct = 0.0
        self.last_kv_hit_pct = 0.0
        self.measured_tail_tokens = 0
        self.hot_rotate_requested = False
        if self._try_restore_active_epoch():
            self.heal_dangling_tool_calls()
        else:
            self._boot_fresh_epoch(self.epoch_id, now_ts=self.started_at_ts)

    @property
    def zone_c(self) -> tuple[ChatMessage, ...]:
        return tuple(self._zone_c)

    @property
    def soft_rotate_due(self) -> bool:
        return self.last_ctx_pct >= float(self.config.root.rotate_soft_pct)

    @property
    def hard_oom_active(self) -> bool:
        return self.hot_rotate_requested or (self.last_ctx_pct >= float(self.config.root.rotate_hard_oom_pct))

    def zone_c_token_count(self) -> int:
        return max(sum(_est_msg_tokens(m) for m in self._zone_c), self.measured_tail_tokens)

    def request_hot_rotate(self) -> None:
        self.hot_rotate_requested = True
        self._persist_active_epoch()

    def heal_dangling_tool_calls(self) -> bool:
        if not self._zone_c:
            return False
        last = self._zone_c[-1]
        if last.role != "assistant" or not last.tool_calls:
            return False
        synthetic = tuple(
            ToolResult(tc.call_id, tc.name, "[interrupted before tool completion]", True) for tc in last.tool_calls
        )
        self._zone_c.append(ChatMessage(role="tool", tool_results=synthetic))
        self._persist_active_epoch()
        return True

    def rollback_unanswered_user_turn(self, checkpoint_len: int) -> None:
        if len(self._zone_c) == checkpoint_len + 1 and self._zone_c[-1].role == "user":
            self._zone_c.pop()
            self._persist_active_epoch()

    def _assemble_zone_a(self) -> str:
        soul_p = self.config.home / "identity" / "SOUL.md"
        pilot_p = self.config.home / "identity" / "USER.md"
        idx_p = self.config.home / "index.md"
        soul = soul_p.read_text(encoding="utf-8").strip() if soul_p.is_file() else ""
        pilot = pilot_p.read_text(encoding="utf-8").strip() if pilot_p.is_file() else ""
        idx = (
            idx_p.read_text(encoding="utf-8").strip()
            if idx_p.is_file()
            else render_index_md(self.config.mounts).strip()
        )
        return "\n\n".join(
            (
                KERNEL_SYSTEM_CONSTITUTION.strip(),
                f"<soul>\n{soul}\n</soul>",
                f"<pilot>\n{pilot}\n</pilot>",
                f"<node_index>\n{idx}\n</node_index>",
            )
        )

    def _assemble_zone_b(self, epoch_id: int) -> str:
        state_p = self.config.home / "global" / "state.md"
        g_state = state_p.read_text(encoding="utf-8").strip() if state_p.is_file() else ""
        entries = self.db.recent_ui_log(limit=self.config.root.ui_tail_messages)
        tail = (
            "\n".join(f"[{e.ts}] {e.sender}({e.channel}): {e.content}" for e in entries) or "(no prior ui_log entries)"
        )
        return (
            f'<epoch_snapshot epoch="{epoch_id}">\n{g_state}\n</epoch_snapshot>\n\n'
            f"<recent_ui_log_tail>\n{tail}\n</recent_ui_log_tail>"
        )

    def _boot_fresh_epoch(self, epoch_id: int, *, now_ts: float | None = None) -> None:
        stamp = float(self._now_fn()) if now_ts is None else now_ts
        self.epoch_id = epoch_id
        self.db.set_current_epoch_id(epoch_id)
        self.zone_a, self.zone_b = self._assemble_zone_a(), self._assemble_zone_b(epoch_id)
        self._zone_c = []
        self.started_at_ts = self.last_activity_ts = stamp
        self.last_ctx_pct = self.last_kv_hit_pct = 0.0
        self.measured_tail_tokens = 0
        self.hot_rotate_requested = False
        self._persist_active_epoch()

    def format_telemetry_footer(self) -> str:
        running = ",".join(self.db.running_process_summaries()) or "none"
        parts = [
            f"epoch={self.epoch_id}",
            f"ctx={self.last_ctx_pct:.0f}%",
            f"kv_hit={self.last_kv_hit_pct:.0f}%",
            f"running={running}",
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
        ttl_sec = max(1, self.config.root.cache_ttl_minutes) * 60.0
        idle_sec = current_ts - self.last_activity_ts
        if idle_sec <= ttl_sec or self.zone_c_token_count() <= self.idle_tail_token_threshold:
            return None
        state_p = self.config.home / "global" / "state.md"
        existing = state_p.read_text(encoding="utf-8") if state_p.is_file() else ""
        return self.rotate_epoch(
            existing,
            note=f"Idle {int(idle_sec)}s > TTL {int(ttl_sec)}s with >30k tail",
            reason="idle_cache_ttl_expired",
            allow_emergency_clamp=True,
            now_ts=current_ts,
        )

    def append_user_turn(self, content: str, *, now_ts: float | None = None) -> RotationRecord | None:
        rollover = self.check_idle_ttl_rollover(now_ts=now_ts)
        self.heal_dangling_tool_calls()
        footer = self.format_telemetry_footer()
        body = f"{content.rstrip()}\n\n{footer}" if content.strip() else footer
        self._zone_c.append(ChatMessage(role="user", content=body))
        self.last_activity_ts = float(self._now_fn()) if now_ts is None else now_ts
        self._persist_active_epoch()
        return rollover

    def append_assistant_turn(
        self, text: str, tool_calls: Sequence[ToolCall], usage: UsageStats, *, now_ts: float | None = None
    ) -> None:
        self._zone_c.append(ChatMessage(role="assistant", content=text, tool_calls=tuple(tool_calls)))
        self.last_ctx_pct, self.last_kv_hit_pct = usage.ctx_pct, usage.kv_hit_pct
        prefix_est = _est_tokens(self.zone_a) + _est_tokens(self.zone_b)
        total_used = usage.input_tokens + usage.output_tokens
        if total_used > prefix_est:
            self.measured_tail_tokens = max(self.measured_tail_tokens, total_used - prefix_est)
        self.last_activity_ts = float(self._now_fn()) if now_ts is None else now_ts
        self._persist_active_epoch()

    def append_tool_results(self, results: Sequence[ToolResult], *, now_ts: float | None = None) -> None:
        self._zone_c.append(ChatMessage(role="tool", tool_results=tuple(results)))
        self.last_activity_ts = float(self._now_fn()) if now_ts is None else now_ts
        self._persist_active_epoch()

    def build_request(
        self, all_tools: Sequence[ToolSpec], *, session_rotate_tool: ToolSpec | None = None
    ) -> LLMRequest:
        if self.hard_oom_active and session_rotate_tool is not None:
            return LLMRequest(
                self.zone_a, self.zone_b, tuple(self._zone_c), (session_rotate_tool,), session_rotate_tool.name
            )
        return LLMRequest(self.zone_a, self.zone_b, tuple(self._zone_c), tuple(all_tools), None)

    def normalize_global_state(self, new_global_state_md: str, *, allow_emergency_clamp: bool = False) -> str:
        normalized = new_global_state_md.rstrip() + "\n" if new_global_state_md.strip() else ""
        lines = normalized.splitlines()
        if len(lines) >= MAX_GLOBAL_STATE_LINES:
            if self.hard_oom_active or allow_emergency_clamp:
                clamped = lines[: MAX_GLOBAL_STATE_LINES - 2] + [
                    "<!-- clamped by kernel OOM guard (<120 lines invariant) -->"
                ]
                return "\n".join(clamped) + "\n"
            raise ValueError(f"global/state.md must stay under {MAX_GLOBAL_STATE_LINES} lines (got {len(lines)}).")
        return normalized

    def rotate_epoch(
        self,
        new_global_state_md: str,
        *,
        note: str = "",
        reason: str = "session_rotate",
        allow_emergency_clamp: bool = False,
        now_ts: float | None = None,
    ) -> RotationRecord:
        normalized = self.normalize_global_state(new_global_state_md, allow_emergency_clamp=allow_emergency_clamp)
        if normalized:
            atomic_write_text(self.config.home / "global" / "state.md", normalized, mode=0o600)
        closed_id = self.epoch_id
        archive_path = self._archive_closed_epoch(closed_id, reason=reason, note=note)
        self._boot_fresh_epoch(closed_id + 1, now_ts=now_ts)
        return RotationRecord(closed_id, closed_id + 1, archive_path, reason, note)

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
        rows.extend(
            json.dumps({"type": "turn", "seq": i, "message": asdict(m)}, ensure_ascii=False)
            for i, m in enumerate(self._zone_c)
        )
        atomic_write_text(archive_path, "\n".join(rows) + "\n", mode=0o600)
        return archive_path

    def _persist_active_epoch(self) -> None:
        payload = {
            "epoch_id": self.epoch_id,
            "zone_a": self.zone_a,
            "zone_b": self.zone_b,
            "zone_c": [asdict(m) for m in self._zone_c],
            "started_at_ts": self.started_at_ts,
            "last_activity_ts": self.last_activity_ts,
            "last_ctx_pct": self.last_ctx_pct,
            "last_kv_hit_pct": self.last_kv_hit_pct,
            "measured_tail_tokens": self.measured_tail_tokens,
            "hot_rotate_requested": self.hot_rotate_requested,
        }
        atomic_write_text(self._active_snapshot_path, json.dumps(payload, ensure_ascii=False), mode=0o600)

    def _try_restore_active_epoch(self) -> bool:
        if not self._active_snapshot_path.is_file():
            return False
        try:
            raw = json.loads(self._active_snapshot_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(raw, dict) or int(raw.get("epoch_id", 0) or 0) != self.epoch_id:
            return False
        if not raw.get("zone_a") or not raw.get("zone_b"):
            return False
        self.zone_a, self.zone_b = str(raw["zone_a"]), str(raw["zone_b"])
        raw_c = raw.get("zone_c")
        self._zone_c = [_deserialize_msg(item) for item in raw_c] if isinstance(raw_c, list) else []
        self.started_at_ts = float(raw.get("started_at_ts", self.started_at_ts))
        self.last_activity_ts = float(raw.get("last_activity_ts", self.started_at_ts))
        self.last_ctx_pct = float(raw.get("last_ctx_pct", 0.0))
        self.last_kv_hit_pct = float(raw.get("last_kv_hit_pct", 0.0))
        self.measured_tail_tokens = int(raw.get("measured_tail_tokens", 0))
        self.hot_rotate_requested = bool(raw.get("hot_rotate_requested", False))
        return True


def _deserialize_msg(raw: Any) -> ChatMessage:
    if not isinstance(raw, dict):
        return ChatMessage(role="user", content="")
    r_str = str(raw.get("role", "user"))
    role: Any = r_str if r_str in {"user", "assistant", "tool"} else "user"
    tcs = tuple(
        ToolCall(
            str(x.get("call_id", "")),
            str(x.get("name", "")),
            dict(x["arguments"]) if isinstance(x.get("arguments"), dict) else {},
            str(x.get("thought_signature", "")),
        )
        for x in (raw.get("tool_calls") or [])
        if isinstance(x, dict)
    )
    trs = tuple(
        ToolResult(
            str(x.get("call_id", "")),
            str(x.get("name", "")),
            str(x.get("output", "")),
            bool(x.get("is_error", False)),
        )
        for x in (raw.get("tool_results") or [])
        if isinstance(x, dict)
    )
    return ChatMessage(role=role, content=str(raw.get("content", "")), tool_calls=tcs, tool_results=trs)
