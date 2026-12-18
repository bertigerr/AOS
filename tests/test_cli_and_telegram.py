"""Stage 1.5 tests: Console REPL/pipe CLI (`entity chat`) and stdlib Telegram Long-Polling adapter."""

from __future__ import annotations

import io
import json
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from entity.config import TelegramConfig, init_agentos_home
from entity.daemon import KernelRuntime
from entity.model import LLMRequest, LLMResponse, UsageStats
from entity_adapters.cli import run_chat_cli
from entity_adapters.telegram import TelegramError, TelegramPoller, split_telegram_chunks


class EchoLLM:
    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        last_user = request.messages[-1].content.splitlines()[0]
        return LLMResponse(
            text=f"ack: {last_user}",
            tool_calls=(),
            usage=UsageStats.compute(
                input_tokens=2_000,
                cached_tokens=1_800,
                output_tokens=50,
                context_window_tokens=200_000,
            ),
        )


def test_cli_chat_pipe_mode_combines_prompt_and_stdin(tmp_path: Path) -> None:
    home = tmp_path / "cli-home"
    init_agentos_home(home)
    llm = EchoLLM()

    fake_stdin = io.StringIO("diff --git a/foo.py b/foo.py\n+clean line\n")
    stdout = io.StringIO()
    stderr = io.StringIO()

    rc = run_chat_cli(
        home=str(home),
        prompt_parts=["Review", "migration"],
        stdin=fake_stdin,
        stdout=stdout,
        stderr=stderr,
        llm=llm,
    )
    assert rc == 0
    assert stdout.getvalue().strip() == "ack: Review migration"
    assert ("[kernel: epoch=1 | ctx=1% | kv_hit=90% | running=none | provider=anthropic | "
            "model=claude-sonnet-4-5 | auth=api_key | effort=provider_default | date=") in stderr.getvalue()
    sent_body = llm.requests[0].messages[0].content
    assert "<stdin>\ndiff --git a/foo.py b/foo.py" in sent_body


def test_cli_chat_interactive_repl_status_rotate_and_quit(tmp_path: Path) -> None:
    home = tmp_path / "repl-home"
    init_agentos_home(home)
    llm = EchoLLM()

    inputs = deque(["/status", "First interactive turn", "/rotate end of topic", "/status", "/quit"])
    stdout = io.StringIO()
    stderr = io.StringIO()

    rc = run_chat_cli(
        home=str(home),
        prompt_parts=(),
        stdin=io.StringIO(""),
        stdout=stdout,
        stderr=stderr,
        llm=llm,
        input_fn=lambda _prompt: inputs.popleft(),
    )
    assert rc == 0
    rendered = stdout.getvalue()
    assert "ack: First interactive turn" in rendered
    assert "[P0 interrupt] Hot-rotated epoch 1 -> 2" in rendered
    assert "epoch=2" in rendered


@pytest.mark.parametrize("attached", [False, True])
def test_paste_is_one_message_not_commands(tmp_path: Path, attached: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / "node").home
    llm = EchoLLM()
    paste = "/rotate not a command\n\n/quit\nlast line\n"
    inputs = deque([paste])
    sent: list[tuple[str, dict[str, str]]] = []

    def read(prompt: str) -> str:
        if not inputs:
            raise KeyboardInterrupt
        return inputs.popleft()

    def chat() -> int:
        return run_chat_cli(home=str(home), prompt_parts=(), stdin=io.StringIO(), stdout=io.StringIO(),
                            stderr=io.StringIO(), llm=llm, input_fn=read)

    if attached:
        monkeypatch.setattr("entity_adapters.cli.request", lambda cfg, cmd, data, out, **kw: sent.append((cmd, data)))
        with KernelRuntime.open(home, llm=llm, owner="service"):
            assert chat() == 0
        assert sent == [("message", {"text": paste.strip()})] and not llm.requests
    else:
        assert chat() == 0 and len(llm.requests) == 1
        assert llm.requests[0].messages[-1].content.startswith(paste.strip() + "\n\n[kernel: epoch=1")


def test_telegram_poller_enforces_allowed_user_id_offsets_and_redacts_errors(tmp_path: Path) -> None:
    home = tmp_path / "tg-home"
    init_agentos_home(home)
    llm = EchoLLM()

    with pytest.raises(ValueError, match="allowed_user_id"):
        TelegramPoller(TelegramConfig(enabled=True, allowed_user_id=0), bot_credential="secret-tg-cred")

    sent_messages: list[dict[str, Any]] = []
    get_updates_calls: list[dict[str, Any]] = []

    def fake_tg_transport(
        _method: str,
        url: str,
        _headers: Mapping[str, str],
        body: bytes,
        _timeout: float,
    ) -> tuple[int, bytes]:
        payload = json.loads(body.decode("utf-8"))
        if url.endswith("/getUpdates"):
            get_updates_calls.append(payload)
            updates = [
                # 1. Unauthorized intruder -> MUST be dropped fail-closed!
                {
                    "update_id": 100,
                    "message": {
                        "from": {"id": 999999},
                        "chat": {"id": 999999},
                        "text": "intruder message",
                    },
                },
                # 2. Authorized Pilot (allowed_user_id = 424242) -> MUST be answered!
                {
                    "update_id": 101,
                    "message": {
                        "from": {"id": 424242},
                        "chat": {"id": 424242},
                        "text": "Status check from smartphone",
                    },
                },
            ]
            return 200, json.dumps({"ok": True, "result": updates}).encode("utf-8")
        if url.endswith("/sendMessage"):
            sent_messages.append(payload)
            return 200, json.dumps({"ok": True, "result": {"message_id": 1}}).encode("utf-8")
        return 500, b"unexpected"

    poller = TelegramPoller(
        TelegramConfig(enabled=True, allowed_user_id=424242),
        bot_credential="tg-secret-credential-777",
        poll_timeout_sec=0,
        transport=fake_tg_transport,
    )
    with KernelRuntime.open(home, llm=llm) as rt:
        count = poller.poll_once(rt)
        assert count == 1
        assert len(llm.requests) == 1
        assert len(sent_messages) == 1
        assert sent_messages[0] == {
            "chat_id": 424242,
            "text": "ack: Status check from smartphone",
        }
        # Verify offset persisted past update_id 101 -> 102
        assert rt.db.get_meta("telegram_update_offset") == "102"

        # Verify HTTP error never leaks bot credential in exception text
        def failing_transport(
            _m: str,
            url: str,
            _h: Mapping[str, str],
            _b: bytes,
            _t: float,
        ) -> tuple[int, bytes]:
            return 401, f"Unauthorized for {url}".encode()

        bad_poller = TelegramPoller(
            TelegramConfig(enabled=True, allowed_user_id=424242),
            bot_credential="tg-secret-credential-777",
            transport=failing_transport,
        )
        with pytest.raises(TelegramError) as exc_info:
            bad_poller.poll_once(rt)
        assert "tg-secret-credential-777" not in str(exc_info.value)


def test_telegram_message_chunking() -> None:
    text = ("line-block\n" * 600).strip()
    chunks = split_telegram_chunks(text, max_len=1000)
    assert len(chunks) > 5
    assert all(len(c) <= 1000 for c in chunks)


def test_telegram_held_output_retries_only_unsent_chunks(tmp_path: Path) -> None:
    home = tmp_path / "tg-retry-home"
    init_agentos_home(home)

    class TwoChunkLLM:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, _request: LLMRequest) -> LLMResponse:
            self.calls += 1
            part1 = "A" * 3900
            part2 = "B" * 500
            return LLMResponse(
                text=f"{part1}\n{part2}",
                tool_calls=(),
                usage=UsageStats.compute(
                    input_tokens=1_000, cached_tokens=800, output_tokens=120, context_window_tokens=200_000
                ),
            )

    llm = TwoChunkLLM()
    delivered_chunks: list[str] = []
    send_attempt = [0]

    def flaky_tg_transport(_m: str, url: str, _h: Mapping[str, str], body: bytes, _t: float) -> tuple[int, bytes]:
        payload = json.loads(body.decode("utf-8"))
        if url.endswith("/getUpdates"):
            if int(payload.get("offset", 0)) <= 200:
                upd = [{"update_id": 200, "message": {"from": {"id": 55}, "chat": {"id": 55}, "text": "report"}}]
                return 200, json.dumps({"ok": True, "result": upd}).encode("utf-8")
            return 200, b'{"ok":true,"result":[]}'
        if url.endswith("/sendMessage"):
            send_attempt[0] += 1
            # Fail on 1st attempt (before any chunk) and on 3rd attempt (after chunk 1, before chunk 2!)
            if send_attempt[0] in {1, 3}:
                return 502, b'{"ok":false,"description":"Bad Gateway"}'
            delivered_chunks.append(str(payload["text"]))
            return 200, b'{"ok":true,"result":{"message_id":1}}'
        return 500, b"unexpected"

    poller = TelegramPoller(
        TelegramConfig(enabled=True, allowed_user_id=55),
        bot_credential="tg-retry-cred",
        poll_timeout_sec=0,
        transport=flaky_tg_transport,
    )

    with KernelRuntime.open(home, llm=llm) as rt:
        # Poll 1: LLM runs once, sendMessage #1 fails (502) -> offset MUST NOT advance yet!
        with pytest.raises(TelegramError, match="HTTP 502"):
            poller.poll_once(rt)
        assert llm.calls == 1
        assert delivered_chunks == []
        assert rt.db.get_meta("telegram_update_offset", "0") == "0"

        from entity_adapters.telegram import decide, held

        assert poller.poll_once(rt) == 0  # Held output does not block or replay the input.
        assert rt.db.get_meta("telegram_update_offset") == "201"
        first = held(rt.db)[0]
        decide(rt.db, 55, first["event"], first["proof"], "retry", risk=True)
        # Explicit retry sends chunk 1, then holds chunk 2 independently of the input offset.
        with pytest.raises(TelegramError, match="HTTP 502"):
            poller.poll_once(rt)
        assert llm.calls == 1
        assert len(delivered_chunks) == 1
        assert rt.db.get_meta("telegram_update_offset") == "201"

    # Restart KernelRuntime completely to prove crash-safe outbox persistence
    with KernelRuntime.open(home, llm=llm) as rt2:
        second = held(rt2.db)[0]
        assert second["sent_chunks"] == 1
        with pytest.raises(ValueError, match="Stale"):
            decide(rt2.db, 55, first["event"], first["proof"], "retry", risk=True)
        decide(rt2.db, 55, second["event"], second["proof"], "retry", risk=True)
        # Poll 3: Delivers remaining chunk 2 ONLY (no duplicate chunk 1 or LLM call) and commits offset 201!
        handled = poller.poll_once(rt2)
        assert handled == 1
        assert llm.calls == 1
        assert delivered_chunks == ["A" * 3900, "B" * 500]
        assert rt2.db.get_meta("telegram_update_offset") == "201"
        assert rt2.db.get_meta("telegram_pending_reply") == ""


def test_cli_repl_diff_review_and_soul_guard_on_approve_all(tmp_path: Path) -> None:
    from entity.config import KernelConfig
    from entity_adapters import reflect

    home = tmp_path / "repl-diffs-home"
    init_agentos_home(home)
    cfg = KernelConfig.load(home)
    # Seed a closed epoch so /reflect can run and stage diffs
    (home / "logs/epochs/epoch_0001.jsonl").write_text(
        json.dumps({"type": "epoch_meta", "epoch_id": 1, "reason": "session_rotate", "note": "done"}) + "\n"
        + json.dumps({"type": "turn", "seq": 0, "message": {"role": "user", "content": "No work on Sundays"}}) + "\n",
        encoding="utf-8",
    )
    (home / "eval-inbox.md").write_text("Allow concise SOUL wording update.\n", encoding="utf-8")

    class ReflectScriptedLLM:
        def complete(self, request: LLMRequest) -> LLMResponse:
            payload = {
                "summary": "Captured Sunday rule and SOUL tweak.",
                "proposals": [
                    {
                        "target": "identity/USER.md",
                        "category": "pilot_contract",
                        "rationale": "Pilot requested no work on Sundays.",
                        "evidence": ["epoch:1"],
                        "new_content": "# Pilot\n- Never schedule work on Sundays.\n",
                    },
                    {
                        "target": "identity/SOUL.md",
                        "category": "pilot_contract",
                        "rationale": "Pilot eval-inbox wording tweak.",
                        "evidence": ["eval-inbox"],
                        "new_content": "# SOUL\n- Concise and calm.\n",
                    },
                ],
                "skill_candidates": [],
            }
            return LLMResponse(
                json.dumps(payload),
                (),
                UsageStats.compute(input_tokens=100, cached_tokens=0, output_tokens=50, context_window_tokens=200_000),
            )

    inputs = deque(["/reflect", "/diffs", "/approve all", "/diffs", "/reject all", "/quit"])
    stdout = io.StringIO()
    stderr = io.StringIO()
    rc = run_chat_cli(
        home=str(home),
        prompt_parts=[],
        stdin=io.StringIO(""),
        stdout=stdout,
        stderr=stderr,
        llm=ReflectScriptedLLM(),
        input_fn=lambda _p: inputs.popleft(),
    )
    assert rc == 0
    out = stdout.getvalue()
    assert "Reflection summary: Captured Sunday rule" in out
    assert "identity/USER.md" in out
    assert "requires explicit /approve" in out
    assert "Never schedule work on Sundays." in (home / "identity/USER.md").read_text(encoding="utf-8")
    # SOUL.md must NOT have been applied by /approve all and was rejected afterwards.
    assert "Concise and calm." not in (home / "identity/SOUL.md").read_text(encoding="utf-8")
    assert reflect.list_diffs(cfg) == []
