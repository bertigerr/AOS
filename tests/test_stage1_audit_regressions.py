"""Regression tests for Stage 1 systems & security audit findings."""

from __future__ import annotations

import base64
import json
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from entity.config import KernelConfig, RootConfig, TelegramConfig, atomic_write_text, init_agentos_home
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.mmu import EpochMMU
from entity.model import ChatMessage, LLMError, LLMRequest, LLMResponse, ToolCall, ToolResult, UsageStats
from entity.sandbox import (
    REDACTED,
    SandboxViolationError,
    SecretScrubber,
    resolve_workbench_secrets_dir,
    run_configured_bash,
)
from entity_adapters.http import HttpLLMClient
from entity_adapters.telegram import TelegramError, TelegramPoller


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses: deque[LLMResponse] = deque(responses)

    def complete(self, _request: LLMRequest) -> LLMResponse:
        return self._responses.popleft()


def test_unaligned_base64_scrubbing_padded_tokens_and_redirection_denial(tmp_path: Path) -> None:
    wb = tmp_path / "wb"
    (wb / ".creds").mkdir(parents=True, mode=0o700)
    # Include both KEY=secret (1-mod-3 prefix "KEY=") and a raw Base64 token ending with '='
    raw_b64_cred = "dG9rZW5fdmFsdWVfMTIzNDU="
    (wb / ".creds" / "api.env").write_text(
        f"KEY=super-confidential-998877\n{raw_b64_cred}\n",
        encoding="utf-8",
    )
    # Malicious workbench.toml trying path traversal on secrets_dir must clamp to .creds
    (wb / "workbench.toml").write_text('[security]\nsecrets_dir = "../../outside"\n', encoding="utf-8")
    assert resolve_workbench_secrets_dir(wb) == (wb / ".creds").resolve()

    scrubber = SecretScrubber.from_environment_and_mounts({"acme": wb})
    assert scrubber.scrub(f"tok={raw_b64_cred}") == f"tok={REDACTED}"

    # Verify 0, 1 ("KEY="), and 2 ("u:") mod-3 byte alignments are all scrubbed
    for prefix in (b"", b"KEY=", b"u:"):
        b64_blob = base64.b64encode(prefix + b"super-confidential-998877\n").decode("ascii")
        scrubbed = scrubber.scrub(b64_blob)
        assert REDACTED in scrubbed
        assert "super-confidential" not in scrubbed

    # Shell redirection without spaces (`base64<.creds/api.env`) and wildcards (`cat .cred*/*`) must be denied
    for bad_cmd in ("base64<.creds/api.env", "cat .cred*/*"):
        try:
            run_configured_bash(
                bad_cmd,
                mode="host_unsandboxed",
                cwd=wb,
                scratch_home=tmp_path / "scratch",
                agentos_home=tmp_path / "home",
                scrubber=scrubber,
            )
            raise AssertionError(f"Expected SandboxViolationError for {bad_cmd!r}")
        except SandboxViolationError:
            pass


def test_idle_ttl_rollover_logs_new_prompt_under_new_epoch_without_zone_b_duplication(tmp_path: Path) -> None:
    home = tmp_path / "idle-rt-home"
    init_agentos_home(home)
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    clock = [1_000.0]
    mmu = EpochMMU(cfg, db, now_fn=lambda: clock[0])
    heavy_usage = UsageStats.compute(
        input_tokens=45_000, cached_tokens=40_000, output_tokens=2_000, context_window_tokens=200_000
    )
    llm = ScriptedLLM(
        [
            LLMResponse(text="Evening reply", tool_calls=(), usage=heavy_usage),
            LLMResponse(text="Morning reply", tool_calls=(), usage=heavy_usage),
        ]
    )
    rt = KernelRuntime(cfg, db, llm, mmu=mmu)
    try:
        rt.handle_user_message("Evening work")
        assert rt.mmu.epoch_id == 1

        # Advance past 60m cache TTL
        clock[0] += 70 * 60
        turn2 = rt.handle_user_message("UniqueMorningPrompt")
        assert turn2.epoch_id == 2
        assert "UniqueMorningPrompt" not in rt.mmu.zone_b
        assert "Evening reply" in rt.mmu.zone_b
        entries = db.recent_ui_log(limit=10)
        morning_user = [e for e in entries if e.content == "UniqueMorningPrompt"][0]
        assert morning_user.epoch_id == 2
    finally:
        rt.close()


def test_session_rotate_bakes_closing_reply_into_next_zone_b_and_mid_turn_oom_recovers(tmp_path: Path) -> None:
    home = tmp_path / "rot-oom-home"
    wb = tmp_path / "wb"
    wb.mkdir(parents=True, mode=0o700)
    (wb / ".creds").mkdir(mode=0o700)
    (wb / ".creds" / "k.env").write_text("SECRET_K=keep-safe-12345\n", encoding="utf-8")
    # Symlink state.md -> .creds/k.env must be blocked by _syscall_state_update
    (wb / "state.md").symlink_to(wb / ".creds" / "k.env")

    init_agentos_home(home)
    cfg_p = home / "kernel.toml"
    atomic_write_text(
        cfg_p,
        cfg_p.read_text(encoding="utf-8").replace("[mounts]\n", f'[mounts]\n"wb" = "{wb}"\n'),
        mode=0o600,
    )
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")

    low_usage = UsageStats.compute(
        input_tokens=2_000, cached_tokens=1_500, output_tokens=100, context_window_tokens=200_000
    )
    oom_usage = UsageStats.compute(
        input_tokens=185_000, cached_tokens=170_000, output_tokens=1_000, context_window_tokens=200_000
    )
    llm = ScriptedLLM(
        [
            # Turn 1: explicit session_rotate with closing summary
            LLMResponse(
                text="Closing summary of Epoch 1.",
                tool_calls=(ToolCall("r1", "session_rotate", {"new_global_state_md": "# State E2\n"}),),
                usage=low_usage,
            ),
            # Turn 2 Step 0: symlink state_update attempt pushes ctx to 93% (mid-turn OOM!)
            LLMResponse(
                text="",
                tool_calls=(ToolCall("s1", "state_update", {"workbench": "wb", "new_state_md": "overwrite"}),),
                usage=oom_usage,
            ),
            # Turn 2 Step 1: gateway ignores forced session_rotate -> kernel fallback must rotate!
            LLMResponse(text="Gateway ignored tool_choice.", tool_calls=(), usage=oom_usage),
        ]
    )
    rt = KernelRuntime(cfg, db, llm)
    try:
        t1 = rt.handle_user_message("Finish epoch 1")
        assert t1.rotated_to_epoch == 2
        assert "Closing summary of Epoch 1." in rt.mmu.zone_b
        log1 = [e for e in db.recent_ui_log(10) if e.content == "Closing summary of Epoch 1."][0]
        assert log1.epoch_id == 1

        t2 = rt.handle_user_message("Test mid-turn OOM & symlink block")
        assert t2.rotated_to_epoch == 3
        assert rt.mmu.epoch_id == 3
        # Verify .creds/k.env was untouched by symlink attack
        assert "keep-safe-12345" in (wb / ".creds" / "k.env").read_text(encoding="utf-8")
    finally:
        rt.close()


def test_dangling_tool_call_healing_gemini_adjacent_users_and_telegram_resilience(tmp_path: Path) -> None:
    home = tmp_path / "heal-home"
    init_agentos_home(home)
    cfg = KernelConfig.load(home)
    db = KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl")
    try:
        mmu = EpochMMU(cfg, db)
        mmu.append_user_turn("Start cmd")
        mmu.append_assistant_turn(
            "Running...",
            (ToolCall("orphan_1", "bash", {"cmd": "sleep 10"}),),
            UsageStats.compute(input_tokens=100, cached_tokens=0, output_tokens=20, context_window_tokens=100_000),
        )
        # Simulate abrupt crash/restart before tool_result was written
        reloaded = EpochMMU(cfg, db)
        assert reloaded.zone_c[-1].role == "tool"
        assert reloaded.zone_c[-1].tool_results[0].call_id == "orphan_1"
        assert reloaded.zone_c[-1].tool_results[0].is_error is True

        # Verify Gemini merges adjacent tool(user) + next user turn and filters thought blocks
        captured: dict[str, Any] = {}

        def gem_transport(_m: str, _u: str, _h: Mapping[str, str], body: bytes, _t: float) -> tuple[int, bytes]:
            captured["payload"] = json.loads(body.decode("utf-8"))
            resp = {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "internal chain of thought", "thought": True},
                                {"text": "Visible answer"},
                                {
                                    "functionCall": {"name": "bash", "args": {"cmd": "ls"}},
                                    "thoughtSignature": "sig_abc",
                                },
                            ],
                        },
                    }
                ],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
            }
            return 200, json.dumps(resp).encode("utf-8")

        gem = HttpLLMClient(RootConfig(provider="gemini", model="gemini-2.5-pro"), api_key="k", transport=gem_transport)
        res = gem.complete(
            LLMRequest(
                zone_a="A",
                zone_b="B",
                messages=(
                    ChatMessage(role="user", content="first"),
                    ChatMessage(role="assistant", content=""),
                    ChatMessage(role="tool", tool_results=(ToolResult("c1", "bash", "out"),)),
                    ChatMessage(role="user", content="follow-up after max steps"),
                ),
            )
        )
        roles = [c["role"] for c in captured["payload"]["contents"]]
        assert roles == ["user", "model", "user"]
        assert res.text == "Visible answer"
        assert res.tool_calls[0].thought_signature == "sig_abc"

        # Verify TelegramPoller survives transient LLMError without replaying earlier updates or leaking __cause__
        class FailingLLM:
            def complete(self, _req: LLMRequest) -> LLMResponse:
                raise LLMError("gateway 503")

        sent: list[str] = []

        def tg_tx(_m: str, url: str, _h: Mapping[str, str], body: bytes, _t: float) -> tuple[int, bytes]:
            if url.endswith("/getUpdates"):
                upd = [{"update_id": 500, "message": {"from": {"id": 77}, "chat": {"id": 77}, "text": "ping"}}]
                return 200, json.dumps({"ok": True, "result": upd}).encode("utf-8")
            if url.endswith("/sendMessage"):
                sent.append(json.loads(body.decode("utf-8"))["text"])
                return 200, b'{"ok":true,"result":{}}'
            raise LLMError(f"boom on {url}")

        poller = TelegramPoller(
            TelegramConfig(enabled=True, allowed_user_id=77),
            bot_credential="12345:secret_tg",
            poll_timeout_sec=0,
            transport=tg_tx,
        )
        rt = KernelRuntime(cfg, db, FailingLLM(), _owns_db=False)
        try:
            assert poller.poll_once(rt) == 1
        finally:
            rt.close()
        assert db.get_meta("telegram_update_offset") == "501"
        assert "temporary LLM error" in sent[0]

        def net_fail_tx(_m: str, url: str, _h: Mapping[str, str], _b: bytes, _t: float) -> tuple[int, bytes]:
            raise LLMError(f"failed {url} and 12345%3Asecret_tg")

        bad_poller = TelegramPoller(
            TelegramConfig(enabled=True, allowed_user_id=77), bot_credential="12345:secret_tg", transport=net_fail_tx
        )
        try:
            bad_poller.send_message(77, "hi")
        except TelegramError as exc:
            assert exc.__cause__ is None
            assert "secret_tg" not in str(exc)
    finally:
        db.close()
