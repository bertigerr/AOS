"""Stage 1.3 tests: Epoch & Prefix KV-Cache MMU (byte-immutable Zones A/B, idle TTL, 90% OOM guard)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from entity.config import KernelConfig, init_agentos_home
from entity.db import KernelDB
from entity.mmu import EpochMMU
from entity.model import ToolSpec, UsageStats

ROTATE_SPEC = ToolSpec(
    name="session_rotate",
    description="Rotate epoch",
    input_schema={"type": "object", "properties": {"new_global_state_md": {"type": "string"}}},
)
BASH_SPEC = ToolSpec(
    name="bash",
    description="Run bash command",
    input_schema={"type": "object", "properties": {"cmd": {"type": "string"}}},
)


def _boot_mmu(tmp_path: Path, *, now: list[float] | None = None) -> tuple[KernelConfig, KernelDB, EpochMMU]:
    home = tmp_path / "node-home"
    init_agentos_home(home)
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    clock = now if now is not None else [1_000_000.0]
    mmu = EpochMMU(cfg, db, now_fn=lambda: clock[0])
    return cfg, db, mmu


def test_zones_a_and_b_are_byte_for_byte_immutable_across_turns_and_reloads(tmp_path: Path) -> None:
    cfg, db, mmu = _boot_mmu(tmp_path)
    try:
        zone_a_initial = mmu.zone_a.encode("utf-8")
        zone_b_initial = mmu.zone_b.encode("utf-8")

        # Turn 1
        mmu.append_user_turn("Inspect node status")
        engine = "provider=anthropic | model=claude-sonnet-4-5 | auth=api_key | effort=provider_default"
        assert f"[kernel: epoch=1 | ctx=0% | kv_hit=N/A | running=none | {engine} | date=" in mmu.zone_c[-1].content
        mmu.append_assistant_turn(
            "Node healthy.",
            (),
            UsageStats.compute(
                input_tokens=10_000,
                cached_tokens=9_400,
                output_tokens=200,
                context_window_tokens=cfg.root.context_window_tokens,
            ),
        )

        # Mutate SOUL.md, global/state.md on disk, and append ui_log mid-epoch:
        # Zones A & B of the active epoch MUST NOT change byte-for-byte!
        (cfg.home / "identity" / "SOUL.md").write_text("# Edited mid-epoch\nNext epoch only!\n", encoding="utf-8")
        db.append_ui_log(sender="user", channel="cli", epoch_id=1, content="Inspect node status")
        db.append_ui_log(sender="assistant", channel="cli", epoch_id=1, content="Node healthy.")

        # Turn 2
        mmu.append_user_turn("Second turn")
        req = mmu.build_request((BASH_SPEC, ROTATE_SPEC), session_rotate_tool=ROTATE_SPEC)
        assert req.zone_a.encode("utf-8") == zone_a_initial
        assert req.zone_b.encode("utf-8") == zone_b_initial
        assert f"[kernel: epoch=1 | ctx=5% | kv_hit=94% | running=none | {engine} | date=" in req.messages[-1].content

        # Reloading EpochMMU in a new CLI invocation restores the exact frozen prefix
        mmu_reloaded = EpochMMU(cfg, db)
        assert mmu_reloaded.zone_a.encode("utf-8") == zone_a_initial
        assert mmu_reloaded.zone_b.encode("utf-8") == zone_b_initial
        assert len(mmu_reloaded.zone_c) == 3

        # Rotating epoch picks up the updated SOUL.md and new global/state.md
        rec = mmu_reloaded.rotate_epoch("# Global State v2\n- Clean epoch 2.\n", note="milestone")
        assert rec.closed_epoch_id == 1
        assert rec.new_epoch_id == 2
        assert rec.archive_path.is_file()
        assert "Edited mid-epoch" in mmu_reloaded.zone_a
        assert "Global State v2" in mmu_reloaded.zone_b
        assert len(list(mmu_reloaded.zone_c)) == 0
        assert "kv_hit=N/A" in mmu_reloaded.format_telemetry_footer()
        assert json.loads(rec.archive_path.read_text().splitlines()[0])["last_kv_hit_pct"] == 94
    finally:
        db.close()


@pytest.mark.parametrize(("legacy_hit", "expected"), [(0.0, "N/A"), (74.4, "74.4%")])
def test_legacy_snapshot_only_trusts_nonzero_hit(tmp_path: Path, legacy_hit: float, expected: str) -> None:
    cfg, db, mmu = _boot_mmu(tmp_path)
    try:
        mmu.append_user_turn("original")
        path = cfg.home / "runtime/active_epoch.json"
        old = json.loads(path.read_bytes())
        old.pop("last_cached_tokens")
        old.pop("last_reasoning_tokens")
        old["last_kv_hit_pct"] = legacy_hit
        path.write_text(json.dumps(old))
        before = path.read_bytes()
        restored = EpochMMU(cfg, db)
        assert f"kv_hit={expected}" in restored.format_telemetry_footer()
        assert (restored.zone_a, restored.zone_b, restored.zone_c) == (mmu.zone_a, mmu.zone_b, mmu.zone_c)
        assert path.read_bytes() == before
    finally:
        db.close()


def test_idle_cache_ttl_rollover_triggers_only_after_ttl_and_30k_tail(tmp_path: Path) -> None:
    clock = [10_000.0]
    cfg, db, mmu = _boot_mmu(tmp_path, now=clock)
    try:
        mmu.append_user_turn("Heavy session turn")
        mmu.append_assistant_turn(
            "Processed.",
            (),
            UsageStats.compute(
                input_tokens=45_000,
                cached_tokens=10_000,
                output_tokens=2_000,
                context_window_tokens=cfg.root.context_window_tokens,
            ),
        )
        assert mmu.zone_c_token_count() > 30_000

        # Within 60-minute cache TTL (30 min elapsed): keep active epoch
        clock[0] += 30 * 60
        assert mmu.append_user_turn("Still warm cache") is None
        assert mmu.epoch_id == 1

        # Beyond 60-minute cache TTL (65 min idle): silently archive epoch 1 and boot epoch 2
        clock[0] += 65 * 60
        rollover = mmu.append_user_turn("Good morning request")
        assert rollover is not None
        assert rollover.closed_epoch_id == 1
        assert rollover.new_epoch_id == 2
        assert rollover.reason == "idle_cache_ttl_expired"
        assert mmu.epoch_id == 2
        assert len(mmu.zone_c) == 1
        assert "epoch=2" in mmu.zone_c[0].content
    finally:
        db.close()


def test_soft_65pct_notice_global_state_line_limit_and_90pct_hard_oom_guard(tmp_path: Path) -> None:
    cfg, db, mmu = _boot_mmu(tmp_path)
    try:
        # 1. Soft threshold (66% >= 65%): sets soft_rotate_due notice, still exposes all tools
        mmu.append_user_turn("Turn approaching soft limit")
        mmu.append_assistant_turn(
            "Working.",
            (),
            UsageStats.compute(
                input_tokens=130_000,
                cached_tokens=120_000,
                output_tokens=2_000,
                context_window_tokens=200_000,
            ),
        )
        oom_before = mmu.hard_oom_active
        assert mmu.soft_rotate_due
        assert not oom_before
        assert "notice=soft_rotate_due" in mmu.format_telemetry_footer()
        req_soft = mmu.build_request((BASH_SPEC, ROTATE_SPEC), session_rotate_tool=ROTATE_SPEC)
        assert len(req_soft.tools) == 2
        assert req_soft.force_tool_name is None

        # Normal (< 90%) session_rotate rejects >= 120 lines so model compresses cleanly
        too_long = "\n".join(f"- line {i}" for i in range(125))
        with pytest.raises(ValueError, match="120 lines"):
            mmu.rotate_epoch(too_long)

        # 2. Hard OOM threshold (91% >= 90%): locks tools strictly to session_rotate
        mmu.append_assistant_turn(
            "Near context ceiling.",
            (),
            UsageStats.compute(
                input_tokens=180_000,
                cached_tokens=170_000,
                output_tokens=2_000,
                context_window_tokens=200_000,
            ),
        )
        oom_after = mmu.hard_oom_active
        assert oom_after
        assert "notice=HARD_OOM_ROTATE_NOW" in mmu.format_telemetry_footer()
        req_oom = mmu.build_request((BASH_SPEC, ROTATE_SPEC), session_rotate_tool=ROTATE_SPEC)
        assert [t.name for t in req_oom.tools] == ["session_rotate"]
        assert req_oom.force_tool_name == "session_rotate"

        # Under OOM, even an overlong summary is deterministically clamped < 120 lines without deadlock
        rec = mmu.rotate_epoch(too_long, note="oom emergency flush", reason="hard_oom")
        assert rec.new_epoch_id == 2
        saved_lines = (cfg.home / "global" / "state.md").read_text(encoding="utf-8").splitlines()
        assert len(saved_lines) < 120
        archive_lines = rec.archive_path.read_text(encoding="utf-8").splitlines()
        meta = json.loads(archive_lines[0])
        assert meta["reason"] == "hard_oom"
        assert meta["epoch_id"] == 1
    finally:
        db.close()


def test_adaptive_token_cap_on_large_window_and_daily_idle_state_refresh(tmp_path: Path) -> None:
    clock = [10_000.0]
    home = tmp_path / "large-window-home"
    init_agentos_home(home)
    kpath = home / "kernel.toml"
    kpath.write_text(
        kpath.read_text(encoding="utf-8").replace(
            "context_window_tokens = 200000",
            "context_window_tokens = 1000000\nrotate_soft_tokens = 80000",
        ),
        encoding="utf-8",
    )
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    mmu = EpochMMU(cfg, db, now_fn=lambda: clock[0])
    try:
        mmu.append_user_turn("Draft candle shop inventory plan")
        mmu.append_assistant_turn(
            "Saved soy wax inventory and supplier schedule.",
            (),
            UsageStats.compute(
                input_tokens=90_000,
                cached_tokens=80_000,
                output_tokens=1_000,
                context_window_tokens=1_000_000,
            ),
        )
        assert mmu.last_ctx_pct < 15.0
        assert mmu.soft_rotate_due
        assert "notice=soft_rotate_due" in mmu.format_telemetry_footer()

        mmu.measured_tail_tokens = 1_000
        clock[0] += 13 * 3600
        rollover = mmu.append_user_turn("Good morning, what is on today?")
        assert rollover is not None
        assert rollover.reason == "idle_day_rollover"
        state_md = (home / "global" / "state.md").read_text(encoding="utf-8")
        assert "- Node initialized." not in state_md
        assert "soy wax inventory" in state_md
    finally:
        db.close()


def test_footer_injects_timezone_date_without_mutating_zones_a_or_b(tmp_path: Path) -> None:
    home = tmp_path / "tz-home"
    init_agentos_home(home)
    kpath = home / "kernel.toml"
    kpath.write_text(
        kpath.read_text(encoding="utf-8").replace('timezone = "UTC"', 'timezone = "Europe/Madrid"'),
        encoding="utf-8",
    )
    # 2026-12-18 12:00:00 UTC is Friday in Europe/Madrid.
    clock = [1797595200.0]
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    mmu = EpochMMU(cfg, db, now_fn=lambda: clock[0], extra_footer_fn=lambda: ("pending_diffs=2",))
    try:
        za_before, zb_before = mmu.zone_a, mmu.zone_b
        mmu.append_user_turn("What day is today?")
        footer = mmu.format_telemetry_footer()
        assert "date=2026-12-18(Fri)" in footer
        assert "pending_diffs=2" in footer
        assert mmu.zone_a == za_before and mmu.zone_b == zb_before
    finally:
        db.close()
