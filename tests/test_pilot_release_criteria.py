"""Pilot release-gate tests: multi-session resume, single-owner lock, zero SQLite secrets, and FS/bash boundaries."""

from __future__ import annotations

import base64
import io
from collections import deque
from pathlib import Path
from urllib.parse import quote

import pytest

from agentos.cli import run_chat_cli
from agentos.config import KernelConfig, atomic_write_text, init_agentos_home
from agentos.daemon import KernelRuntime, RuntimeBusyError
from agentos.llm import LLMRequest, LLMResponse, ToolCall, UsageStats
from agentos.sandbox import SandboxViolationError, SecretScrubber, _build_bwrap_argv, run_configured_bash


class _ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses: deque[LLMResponse] = deque(responses)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return self._responses.popleft()


def _init_clean_pilot_home(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "pilot-home"
    wb = tmp_path / "repos" / "payments-service"
    (wb / "src").mkdir(parents=True, mode=0o700)
    (wb / ".creds").mkdir(parents=True, mode=0o700)
    (wb / "src" / "auth.py").write_text(
        "def verify_header(h: str) -> bool:\n    return h.startswith('Bearer v1_')\n",
        encoding="utf-8",
    )
    (wb / ".creds" / "prod.env").write_text("PROD_SIGNING_KEY=priv_signing_secret_909090\n", encoding="utf-8")
    (wb / "leak_link.txt").symlink_to(wb / ".creds" / "prod.env")

    init_agentos_home(home)
    cfg_path = home / "kernel.toml"
    raw = cfg_path.read_text(encoding="utf-8").replace("[mounts]\n", f'[mounts]\n"payments" = "{wb}"\n')
    atomic_write_text(cfg_path, raw, mode=0o600)
    return home, wb


def test_clean_install_multi_turn_restart_continuation_and_second_interface_refusal(tmp_path: Path) -> None:
    home, wb = _init_clean_pilot_home(tmp_path)
    cfg = KernelConfig.load(home)
    assert cfg.security.bash_mode == "disabled"

    usage = UsageStats.compute(
        input_tokens=3_000, cached_tokens=2_700, output_tokens=120, context_window_tokens=200_000
    )

    # Session 1: Pilot starts migration task, inspects repo via read-only fs_list/fs_read, saves state.md
    llm_session_1 = _ScriptedLLM(
        [
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall("t1", "fs_list", {"workbench": "payments", "path": "."}),
                    ToolCall("t2", "fs_read", {"workbench": "payments", "path": "src/auth.py"}),
                ),
                usage=usage,
            ),
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        "t3",
                        "state_update",
                        {
                            "workbench": "payments",
                            "new_state_md": (
                                "# Payments Migration\n- Decision: migrate v1_ to v2_ tokens\n"
                                "- Next: add dual-accept parser"
                            ),
                        },
                    ),
                ),
                usage=usage,
            ),
            LLMResponse(text="Inspected src/auth.py and recorded v2 token migration plan.", tool_calls=(), usage=usage),
            LLMResponse(text="Noted: dual-accept window set to 7 days.", tool_calls=(), usage=usage),
        ]
    )

    with KernelRuntime.open(home, llm=llm_session_1, owner="daemon:telegram") as rt1:
        r1 = rt1.handle_user_message("Start payments auth migration and inspect repo", channel="telegram")
        assert "v2 token migration plan" in r1.reply_text
        # Default bash_mode='disabled' must NOT expose bash tool to the model
        exposed_names = {t.name for t in llm_session_1.requests[0].tools}
        assert "bash" not in exposed_names
        assert {"fs_list", "fs_read", "proc_spawn", "proc_ctl", "state_update", "session_rotate"} <= exposed_names
        # fs_list output must hide .creds and symlinks into .creds
        fs_list_out = llm_session_1.requests[1].messages[-1].tool_results[0].output
        assert ".creds" not in fs_list_out
        assert "leak_link.txt" not in fs_list_out
        assert "src/" in fs_list_out

        r2 = rt1.handle_user_message("Use a 7-day dual-accept rollout window", channel="telegram")
        assert "7 days" in r2.reply_text
        zone_a_frozen = rt1.mmu.zone_a
        zone_b_frozen = rt1.mmu.zone_b
        zone_c_len_before = len(rt1.mmu.zone_c)

        # While Session 1 (Telegram) owns home, a second runtime OR CLI chat MUST explicitly refuse without damage
        with pytest.raises(RuntimeBusyError, match="already owned by an active runtime"):
            KernelRuntime.open(home, llm=_ScriptedLLM([]), owner="cli:chat")

        cli_out, cli_err = io.StringIO(), io.StringIO()
        rc_busy = run_chat_cli(
            home=str(home),
            prompt_parts=["Concurrent CLI turn"],
            stdin=io.StringIO(""),
            stdout=cli_out,
            stderr=cli_err,
            llm=_ScriptedLLM([]),
        )
        assert rc_busy == 1
        assert "already owned by an active runtime" in cli_err.getvalue()
        assert len(rt1.mmu.zone_c) == zone_c_len_before

    # Session 2 (full process restart next day, within epoch): CLI resumes exact history without re-briefing
    llm_session_2 = _ScriptedLLM(
        [
            LLMResponse(
                text=(
                    "Resuming payments migration: 7-day dual-accept decided; "
                    "next action is dual-accept parser in src/auth.py."
                ),
                tool_calls=(),
                usage=usage,
            )
        ]
    )
    cli_out2, cli_err2 = io.StringIO(), io.StringIO()
    rc_ok = run_chat_cli(
        home=str(home),
        prompt_parts=["Continue where we left off"],
        stdin=io.StringIO(""),
        stdout=cli_out2,
        stderr=cli_err2,
        llm=llm_session_2,
    )
    assert rc_ok == 0
    assert "dual-accept parser in src/auth.py" in cli_out2.getvalue()

    resumed_req = llm_session_2.requests[0]
    assert resumed_req.zone_a == zone_a_frozen
    assert resumed_req.zone_b == zone_b_frozen
    all_user_contents = "\n".join(m.content for m in resumed_req.messages if m.role == "user")
    assert "Start payments auth migration" in all_user_contents
    assert "7-day dual-accept rollout window" in all_user_contents
    assert "Continue where we left off" in all_user_contents
    assert "Next: add dual-accept parser" in (wb / "state.md").read_text(encoding="utf-8")


def test_zero_secret_persistence_in_sqlite_inbox_queue_and_raw_database_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _wb = _init_clean_pilot_home(tmp_path)
    fake_api_key = "sk_fake_root_credential_77889900"
    wb_secret = "priv_signing_secret_909090"
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", fake_api_key)

    usage = UsageStats.compute(input_tokens=500, cached_tokens=0, output_tokens=40, context_window_tokens=100_000)
    llm = _ScriptedLLM([LLMResponse(text="Scrubbed diagnostic reviewed.", tool_calls=(), usage=usage)])

    url_secret = quote(fake_api_key, safe="")
    b64_unaligned = base64.b64encode(f"KEY={wb_secret}\n".encode()).decode("ascii")
    piped_dump = f"Authorization: Bearer {fake_api_key}\nurl={url_secret}\nb64={b64_unaligned}\n"

    out, err = io.StringIO(), io.StringIO()
    rc = run_chat_cli(
        home=str(home),
        prompt_parts=["Analyze failing trace"],
        stdin=io.StringIO(piped_dump),
        stdout=out,
        stderr=err,
        llm=llm,
    )
    assert rc == 0

    # Also test pre-turn PENDING queue state + direct enqueue_inbox before completion
    with KernelRuntime.open(home, llm=_ScriptedLLM([])) as rt:
        eid = rt.db.enqueue_inbox(
            priority=2,
            source="worker",
            event_type="task_done",
            payload=f'{{"leak": "{fake_api_key}", "wb": "{wb_secret}"}}',
        )
        pending_row = rt.db.conn.execute("SELECT payload FROM inbox_queue WHERE id = ?", (eid,)).fetchone()
        assert fake_api_key not in str(pending_row["payload"])
        assert wb_secret not in str(pending_row["payload"])
        rt.db.complete_inbox([eid])

        done_rows = rt.db.conn.execute("SELECT payload, status FROM inbox_queue").fetchall()
        assert done_rows
        assert all(r["status"] == "DONE" and r["payload"] == "" for r in done_rows)

    # Forensic binary scan across EVERY persisted file in AGENTOS_HOME (including kernel.sqlite pages & WAL!)
    forbidden_byte_needles = (
        fake_api_key.encode("utf-8"),
        wb_secret.encode("utf-8"),
        b64_unaligned[6:26].encode("utf-8"),
    )
    for persisted in home.rglob("*"):
        if not persisted.is_file():
            continue
        raw_bytes = persisted.read_bytes()
        for needle in forbidden_byte_needles:
            assert needle not in raw_bytes, f"Secret bytes leaked into persisted file {persisted.relative_to(home)}"


def test_fs_read_denies_creds_and_symlinks_and_bwrap_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, wb = _init_clean_pilot_home(tmp_path)
    usage = UsageStats.compute(input_tokens=500, cached_tokens=0, output_tokens=40, context_window_tokens=100_000)
    llm = _ScriptedLLM(
        [
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall("r1", "fs_read", {"workbench": "payments", "path": ".creds/prod.env"}),
                    ToolCall("r2", "fs_read", {"workbench": "payments", "path": "leak_link.txt"}),
                    ToolCall("r3", "bash", {"cmd": "id", "workbench": "payments"}),
                ),
                usage=usage,
            ),
            LLMResponse(text="All forbidden probes blocked.", tool_calls=(), usage=usage),
        ]
    )
    with KernelRuntime.open(home, llm=llm) as rt:
        turn = rt.handle_user_message("Run boundary probes")
        assert turn.reply_text == "All forbidden probes blocked."
        results = llm.requests[1].messages[-1].tool_results
        assert all(tr.is_error is True for tr in results)
        assert "priv_signing_secret_909090" not in "\n".join(tr.output for tr in results)

    # Verify bwrap argv masks AGENTOS_HOME and workbench .creds with empty tmpfs on read-only root
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else "/bin/bash")
    bwrap_argv = _build_bwrap_argv(
        "ls -la",
        bash_bin="/bin/bash",
        cwd=wb,
        scratch_home=home / "runtime" / "scratch",
        agentos_home=home,
        hidden_dirs=[wb / ".creds"],
    )
    joined = " ".join(bwrap_argv)
    assert "--ro-bind / /" in joined
    assert f"--tmpfs {home.resolve()}" in joined
    assert f"--tmpfs {(wb / '.creds').resolve()}" in joined
    assert "--unshare-all" in joined

    # bwrap mode must fail closed (never fall back to host shell) when bwrap is missing or userns unavailable
    scrubber = SecretScrubber()
    monkeypatch.setattr("shutil.which", lambda name: None if name == "bwrap" else "/bin/bash")
    with pytest.raises(SandboxViolationError, match="refusing to fall back"):
        run_configured_bash(
            "echo unsafe",
            mode="bwrap",
            cwd=wb,
            scratch_home=tmp_path / "scratch",
            agentos_home=home,
            scrubber=scrubber,
        )
