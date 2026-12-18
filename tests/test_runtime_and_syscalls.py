"""Stage 1.4 tests: ROOT Event Loop, P0 bypass, WAL commit-before-IO, secret scrubber, and Stage 1 syscalls."""

from __future__ import annotations

import base64
import json
from collections import deque
from pathlib import Path
from urllib.parse import quote

import pytest

from entity.config import KernelConfig, atomic_write_text, init_agentos_home
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.model import LLMRequest, LLMResponse, ToolCall, UsageStats
from entity.sandbox import REDACTED, SecretScrubber


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self.responses: deque[LLMResponse] = deque(responses)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return self.responses.popleft()


def _setup_node_with_workbench(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "node-home"
    wb = tmp_path / "work" / "acme-workbench"
    (wb / ".creds").mkdir(parents=True, exist_ok=True, mode=0o700)
    (wb / ".creds" / "api.env").write_text("INTERNAL_TOKEN=super-confidential-998877\n", encoding="utf-8")
    (wb / "README.md").write_text("ACME workbench docs\n", encoding="utf-8")
    init_agentos_home(home)

    # Mount workbench and explicitly opt into host_unsandboxed mode to test bash defense-in-depth
    cfg_path = home / "kernel.toml"
    raw_toml = cfg_path.read_text(encoding="utf-8")
    raw_toml = raw_toml.replace('bash_mode = "disabled"', 'bash_mode = "host_unsandboxed"')
    raw_toml = raw_toml.replace("[mounts]\n", f'[mounts]\n"acme-corp" = "{wb}"\n')
    atomic_write_text(cfg_path, raw_toml, mode=0o600)
    return home, wb


def test_secret_scrubber_redacts_direct_urlencoded_and_base64() -> None:
    secret_val = "s3cr3t/value+with=specials!"
    scrubber = SecretScrubber([secret_val])
    direct = f"token is {secret_val} here"
    url_enc = f"query={quote(secret_val, safe='')}"
    b64_enc = f"hdr={base64.b64encode(secret_val.encode('utf-8')).decode('ascii')}"

    assert scrubber.scrub(direct) == f"token is {REDACTED} here"
    assert scrubber.scrub(url_enc) == f"query={REDACTED}"
    assert scrubber.scrub(b64_enc) == f"hdr={REDACTED}"


def test_multi_step_syscalls_creds_denial_secret_scrubbing_and_wal_discipline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, wb = _setup_node_with_workbench(tmp_path)
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "root-provider-key-xyz987")

    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    usage = UsageStats.compute(
        input_tokens=4_000,
        cached_tokens=3_600,
        output_tokens=100,
        context_window_tokens=200_000,
    )
    llm = ScriptedLLM(
        [
            # Step 1: Model attempts forbidden .creds read AND allowed README read + env dump + state_update
            LLMResponse(
                text="Running workbench diagnostics.",
                tool_calls=(
                    ToolCall("c1", "bash", {"cmd": "cat .creds/api.env", "workbench": "acme-corp"}),
                    ToolCall(
                        "c2",
                        "bash",
                        {
                            "cmd": "cat README.md && env && echo super-confidential-998877",
                            "workbench": "acme-corp",
                        },
                    ),
                    ToolCall(
                        "c3",
                        "state_update",
                        {"workbench": "acme-corp", "new_state_md": "# ACME State\n- Checked README."},
                    ),
                ),
                usage=usage,
            ),
            # Step 2: Final response after receiving tool results
            LLMResponse(
                text="Diagnostics complete; workbench state updated.",
                tool_calls=(),
                usage=usage,
            ),
        ]
    )

    wal_in_tx_snapshots: list[bool] = []
    rt = KernelRuntime(
        cfg,
        db,
        llm,
        before_io_hook=lambda: wal_in_tx_snapshots.append(db.conn.in_transaction),
    )
    try:
        zone_a_before = rt.mmu.zone_a
        zone_b_before = rt.mmu.zone_b

        turn = rt.handle_user_message("Check acme-corp workbench", channel="cli")
        assert turn.reply_text == "Diagnostics complete; workbench state updated."
        assert turn.tool_calls_executed == 3
        assert turn.epoch_id == 1

        # Verify SQLite write lock was NEVER open during any HTTP or subprocess I/O
        assert wal_in_tx_snapshots
        assert all(in_tx is False for in_tx in wal_in_tx_snapshots)

        # Verify tool results sent back to LLM on Step 2
        step2_req = llm.requests[1]
        tool_msg = step2_req.messages[-1]
        assert tool_msg.role == "tool"
        r1, r2, r3 = tool_msg.tool_results

        # r1 (.creds access) must be denied by sandbox
        assert r1.is_error is True
        assert "forbidden" in r1.output

        # r2 must contain README, must NOT leak AGENTOS_ROOT_API_KEY in child env, and must redact .creds secret
        assert r2.is_error is False
        assert "ACME workbench docs" in r2.output
        assert "root-provider-key-xyz987" not in r2.output
        assert "super-confidential-998877" not in r2.output
        assert REDACTED in r2.output

        # r3 atomically updated <workbench>/state.md WITHOUT mutating Zone A or Zone B!
        assert r3.is_error is False
        assert (wb / "state.md").read_text(encoding="utf-8") == "# ACME State\n- Checked README.\n"
        assert rt.mmu.zone_a == zone_a_before
        assert rt.mmu.zone_b == zone_b_before

        # Verify ui_log persisted both user and assistant messages
        entries = db.recent_ui_log(limit=10)
        assert [(e.sender, e.content) for e in entries] == [
            ("user", "Check acme-corp workbench"),
            ("assistant", "Diagnostics complete; workbench state updated."),
        ]
    finally:
        rt.close()


def test_p0_interrupts_preempt_queue_and_session_rotate_leaves_clean_next_epoch(tmp_path: Path) -> None:
    home, _ = _setup_node_with_workbench(tmp_path)
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    usage = UsageStats.compute(input_tokens=2_000, cached_tokens=1_800, output_tokens=80, context_window_tokens=200_000)

    llm = ScriptedLLM(
        [
            LLMResponse(
                text="Milestone saved; rotating epoch.",
                tool_calls=(
                    ToolCall(
                        "rot_1",
                        "session_rotate",
                        {"new_global_state_md": "# Global Epoch 2\n- Task 42 stopped.\n", "note": "wrap-up"},
                    ),
                ),
                usage=usage,
            )
        ]
    )

    rt = KernelRuntime(cfg, db, llm)
    # Seed a RUNNING process in proc_table to verify P0 kill interrupt
    db.conn.execute(
        "INSERT INTO proc_table(pid, auth_token, parent_epoch, workbench, profile, harness, state, "
        "sandbox_path, brief_path, max_tokens, max_cost_usd, deadline_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "task_0042",
            "tok_once",
            1,
            "acme-corp",
            "heavy_arch",
            "claude_code",
            "RUNNING",
            str(tmp_path / "sb"),
            str(tmp_path / "brief.md"),
            100_000,
            4.0,
            "2026-12-12T00:00:00+00:00",
        ),
    )
    db.conn.commit()

    try:
        # Enqueue P2 worker event, P1 user message, AND P0 kill interrupt
        db.enqueue_inbox(
            priority=2,
            source="task_0041",
            event_type="task_done",
            payload=json.dumps({"summary": "Tests passed", "result_path": "runtime/tasks/task_0041/result.md"}),
        )
        rt.enqueue_user_message("Summarize and rotate", channel="cli")
        db.enqueue_inbox(
            priority=0,
            source="cli",
            event_type="kill",
            payload=json.dumps({"pid": "task_0042"}),
        )

        # process_next_turn must execute P0 kill FIRST (so running=none in telemetry!), isolate P1 from P2, and rotate
        turn = rt.process_next_turn()
        assert turn is not None
        assert turn.rotated_to_epoch == 2
        assert rt.mmu.epoch_id == 2
        assert len(list(rt.mmu.zone_c)) == 0

        # Verify P0 killed task_0042 before LLM turn assembled its telemetry footer
        row = db.conn.execute("SELECT state FROM proc_table WHERE pid = ?", ("task_0042",)).fetchone()
        assert row["state"] == "KILLED"
        first_prompt = llm.requests[0].messages[0].content
        assert "running=none" in first_prompt
        assert "<inbox_events>" not in first_prompt
        assert "task_0041" not in first_prompt
        rt.pump()
        assert "Tests passed" in db.conn.execute("SELECT body FROM deliveries").fetchone()[0]
    finally:
        rt.close()


def test_empty_model_response_retries_once_and_session_rotate_keeps_substantive_reply(tmp_path: Path) -> None:
    home, _ = _setup_node_with_workbench(tmp_path)
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    usage = UsageStats.compute(input_tokens=1_000, cached_tokens=500, output_tokens=40, context_window_tokens=200_000)

    llm = ScriptedLLM(
        [
            LLMResponse(text="", tool_calls=(), usage=usage),
            LLMResponse(
                text="Checked workspace and prepared final summary.",
                tool_calls=(ToolCall("ls_1", "fs_list", {"workbench": "acme-corp"}),),
                usage=usage,
            ),
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        "rot_2",
                        "session_rotate",
                        {"new_global_state_md": "# Global State\n- Summary captured.\n", "note": "clean handoff"},
                    ),
                ),
                usage=usage,
            ),
        ]
    )
    rt = KernelRuntime(cfg, db, llm)
    try:
        turn = rt.handle_user_message("Check workspace and rotate")
        assert turn.rotated_to_epoch == 2
        assert turn.reply_text == "Checked workspace and prepared final summary."
        assert len(llm.requests) == 3
    finally:
        rt.close()


def test_thinking_max_tokens_empty_response_surfaces_clear_diagnostic(tmp_path: Path) -> None:
    home, _ = _setup_node_with_workbench(tmp_path)
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    usage = UsageStats.compute(
        input_tokens=2_000,
        cached_tokens=1_000,
        output_tokens=0,
        reasoning_tokens=16_384,
        context_window_tokens=200_000,
    )
    llm = ScriptedLLM(
        [
            LLMResponse(text="", tool_calls=(), usage=usage, stop_reason="MAX_TOKENS"),
            LLMResponse(text="", tool_calls=(), usage=usage, stop_reason="MAX_TOKENS"),
        ]
    )
    rt = KernelRuntime(cfg, db, llm)
    try:
        from entity.model import LLMError

        with pytest.raises(LLMError, match="Model hit max_output_tokens"):
            rt.handle_user_message("Generate 600-line module")
        assert len(llm.requests) == 2
    finally:
        rt.close()
