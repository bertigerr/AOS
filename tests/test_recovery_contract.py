"""Crashes at durable boundaries; injected transports only."""
from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from agentos.config import KernelConfig, TelegramConfig, init_agentos_home
from agentos.daemon import ContextDenied, KernelRuntime
from agentos.llm import LLMError, LLMRequest, LLMResponse, ToolCall
from agentos_adapters.telegram import TelegramError, TelegramPoller, decide, held
from scripts import continuity

OK = LLMResponse("ok", (), USAGE)


def authorize(rt: KernelRuntime) -> None:
    rt.mmu.authorize(f"{rt.mmu.epoch_id}:{rt.config.recipient()}")


def test_local_policy_and_mount_changes_keep_the_same_recipient(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    llm = _ScriptedLLM([OK, OK])
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.handle_user_message("remember-orchid")
        prefix = rt.mmu.zone_a, rt.mmu.zone_b
    path = home / "kernel.toml"
    wb = tmp_path / "demo"
    wb.mkdir()
    path.write_text(path.read_text().replace('bash_mode = "disabled"', 'bash_mode = "bwrap"')
                    .replace("[mounts]", f'[mounts]\ndemo = "{wb}"'))
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.handle_user_message("continue")
        assert (rt.mmu.zone_a, rt.mmu.zone_b) == prefix
        assert "remember-orchid" in repr(llm.requests[-1])


@pytest.mark.parametrize("drift", ["url", "model", "credential", "legacy"])
def test_full_request_recipient_and_rotation(tmp_path: Path, drift: str, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / "home").home
    llm = _ScriptedLLM([OK, OK, OK])
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.handle_user_message("private-orchid")
        rt.handle_user_message("unchanged")
        assert "private-orchid" in repr(llm.requests[-1])
        prefix = (rt.mmu.zone_a, rt.mmu.zone_b)
        path = home / "kernel.toml"
        if drift == "credential":
            monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "synthetic-rotation-value")
        elif drift == "legacy":
            snap = home / "runtime/active_epoch.json"
            doc = json.loads(snap.read_bytes())
            del doc["recipient"]
            snap.write_text(json.dumps(doc))
        else:
            old, new = {"url": ('base_url = ""', 'base_url = "https://local.invalid"'),
                        "model": ("claude-sonnet-4-5", "new-model")}[drift]
            path.write_text(path.read_text().replace(old, new))
        if drift != "legacy":
            with pytest.raises(ContextDenied):
                rt.handle_user_message("must not leave")
            assert (rt.mmu.zone_a, rt.mmu.zone_b) == prefix
    with KernelRuntime.open(home, llm=llm) as rt:
        with pytest.raises(ContextDenied):
            rt.handle_user_message("still held")
        assert len(llm.requests) == 2
        assert (rt.mmu.zone_a, rt.mmu.zone_b) == prefix
        authorize(rt)
        rt.handle_user_message("fresh")
        assert "private-orchid" not in json.dumps(asdict(llm.requests[-1]))


@pytest.mark.parametrize("second_rejection", [False, True])
def test_overflow_rebuild_once_preserves_pairs_after_restart(tmp_path: Path, second_rejection: bool) -> None:
    home = init_agentos_home(tmp_path / "home").home
    requests: list[LLMRequest] = []

    class Limit:
        def complete(self, request: LLMRequest) -> LLMResponse:
            requests.append(request)
            if len(requests) == 1:
                return LLMResponse("waiting", (ToolCall("read", "fs_read", {"path": "large"}),), USAGE)
            if len(requests) == 2 or (second_rejection and len(requests) == 3):
                raise LLMError("context_length_exceeded")
            return OK

    with KernelRuntime.open(home, llm=Limit()) as rt:
        scratch = home / "runtime/scratch"
        scratch.mkdir(exist_ok=True)
        (scratch / "large").write_text("a" * 15000)
        turn = rt.handle_user_message("inspect")
        assert turn.status == ("stopped" if second_rejection else "completed")
        assert turn.tool_calls_executed == 1 and len(requests) == 3
        assert len(repr(requests[1])) > len(repr(requests[2])) + 9000
        assert len({(r.zone_a, r.zone_b) for r in requests}) == 1
        assert requests[2].messages[-2].tool_calls[0].call_id == requests[2].messages[-1].tool_results[0].call_id
        assert "sha256" in requests[2].messages[-1].tool_results[0].output
    with KernelRuntime.open(home, llm=Limit()) as rt:
        assert rt.handle_user_message("continue").reply_text == "ok"
        assert rt.db.conn.execute("SELECT COUNT(*) FROM operations WHERE kind='fs_read'").fetchone()[0] == 1
        assert len(repr(requests[3])) < len(repr(requests[1]))


def test_generic_400_is_not_overflow(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    hits = []

    class Reject:
        def complete(self, request: LLMRequest) -> LLMResponse:
            hits.append(request)
            raise LLMError("LLM HTTP 400")

    with KernelRuntime.open(home, llm=Reject()) as rt:
        rt.mmu.append_user_turn("prior")
        with pytest.raises(LLMError, match="400"):
            rt.handle_user_message("new")
        assert len(hits) == 1


@pytest.mark.parametrize("cut", [0, 7, 45])
def test_prefix_recovery_on_stopped_copy(tmp_path: Path, cut: int) -> None:
    home = init_agentos_home(tmp_path / "original").home
    with KernelRuntime.open(home, llm=_ScriptedLLM([OK])) as rt:
        rt.handle_user_message("document")
    mirror = home / continuity.MIRROR
    expected = mirror.read_bytes()
    prefix = expected.splitlines(keepends=True)[0] + expected.splitlines(keepends=True)[1][:cut]
    mirror.write_bytes(prefix)
    (home / "runtime/kernel.lock").unlink()
    cold = tmp_path / "cold"
    shutil.copytree(home, cold)
    continuity.prepare_copy(cold)
    continuity.prepare_copy(cold)
    saved, restored = tmp_path / "saved", tmp_path / "restored"
    continuity.snapshot(cold, saved, [])
    continuity.restore(saved, restored)
    assert (restored / "home" / continuity.MIRROR).read_bytes() == expected
    assert mirror.read_bytes() == prefix and not (home / "runtime/kernel.lock").exists()
    assert [p.read_bytes() for p in (cold / "logs").glob("ui_log.original-*")] == [prefix]


@pytest.mark.parametrize("problem", ["extra", "gap", "partial", "divergent"])
def test_history_conflict_stops_without_content(tmp_path: Path, problem: str) -> None:
    home = init_agentos_home(tmp_path / "home").home
    with KernelRuntime.open(home, llm=_ScriptedLLM([OK])) as rt:
        rt.handle_user_message("private-orchid")
    path = home / continuity.MIRROR
    first, last = path.read_bytes().splitlines(keepends=True)
    data = {"extra": first + last + last, "gap": last, "partial": first + b"oops",
            "divergent": first.replace(b"private", b"changed") + last}[problem]
    path.write_bytes(data)
    with pytest.raises(ValueError, match="position") as failure:
        continuity.prepare_copy(home)
    assert "orchid" not in str(failure.value) and path.read_bytes() == data


@pytest.mark.parametrize("phase", ["claimed", "logged", "tail", "reply"])
def test_input_after_crash_is_idempotent_by_event(tmp_path: Path, phase: str) -> None:
    home = init_agentos_home(tmp_path / "home").home
    llm = _ScriptedLLM([OK, OK])
    text = "same-unique-request"
    with KernelRuntime.open(home, llm=llm) as rt:
        db = rt.db
        eid = rt.enqueue_user_message(text)
        db.claim_pending_inbox(event_id=eid)
        first = db.start_run(f"input-{eid}", eid)
        if phase != "claimed":
            db.append_ui_log(sender="user", channel="cli", epoch_id=1, content=text, event_id=eid)
        if phase in ("tail", "reply"):
            rt.mmu.append_user_turn(text, event_id=eid)
        if phase == "reply":
            rt.mmu.append_assistant_turn("ok", (), USAGE)
            db.append_ui_log(sender="assistant", channel="cli", epoch_id=1, content="ok", event_id=eid)
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.process_next_turn(event_id=eid, publish=True)
        if phase == "reply":
            assert not llm.requests
        else:
            assert repr(llm.requests[0]).count(text) == 1
            assert rt.run_id != first
        assert rt.db.conn.execute("SELECT body FROM deliveries WHERE event_id=?", (eid,)).fetchone()[0] == "ok"
        rt.handle_user_message(text)
        assert repr(llm.requests[-1]).count(text) == 2
        assert [e.content for e in rt.db.recent_ui_log()].count(text) == 2
        assert rt.db.conn.execute("SELECT COUNT(DISTINCT task_id) FROM runs").fetchone()[0] == 2


def test_partial_effects_never_replay(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    with KernelRuntime.open(home) as rt:
        eid = rt.enqueue_user_message("work")
        rt._mark_dispatch(eid)
        run = rt.db.start_run(f"input-{eid}", eid)
        rt.db.outcome(rt.db.intent(run, "local", "x", "local", "read"), "confirmed", "yes")
        rt.db.intent(run, "local", "y", "local", "write")
    with KernelRuntime.open(home, llm=_ScriptedLLM([])) as rt:
        assert not rt.process_next_turn(event_id=eid)
        assert [r[0] for r in rt.db.conn.execute("SELECT status FROM operations ORDER BY id")] == [
            "confirmed", "unknown"]


@pytest.mark.parametrize("interrupt", [False, True])
def test_restore_telegram_held_then_next_once(tmp_path: Path, interrupt: bool) -> None:
    home = init_agentos_home(tmp_path / "home").home
    llm = _ScriptedLLM([LLMResponse(str(n), (), USAGE) for n in (41, 42)])
    sent: list[str] = []
    polls: list[int] = []

    def transport(method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        data = json.loads(body)
        if url.endswith("/getUpdates"):
            polls.append(data["offset"])
            updates = [{"update_id": n, "message": {"chat": {"id": 55}, "from": {"id": 55}, "text": str(n)}}
                       for n in (41, 42)]
            return 200, json.dumps({"ok": True, "result": updates}).encode()
        sent.append(data["text"])
        if interrupt and len(sent) == 1:
            return 503, b'{"ok":false}'
        return 200, b'{"ok":true,"result":{}}'

    poller = TelegramPoller(TelegramConfig(True, allowed_user_id=55), bot_credential="simulation", transport=transport)
    with KernelRuntime.open(home, llm=llm) as rt:
        if not interrupt:
            assert poller.poll_once(rt) == 2 and poller.poll_once(rt) == 0
            assert sent == ["41", "42"] and len(llm.requests) == 2
            return
        with pytest.raises(TelegramError, match="503"):
            poller.poll_once(rt)
        before = held(rt.db)[0]
    snapshot, copy = tmp_path / "bundle", tmp_path / "copy"
    continuity.snapshot(home, snapshot, [])
    continuity.restore(snapshot, copy)
    assert not KernelConfig.load(copy / "home").telegram.enabled
    with KernelRuntime.open(copy / "home", llm=llm) as rt:
        authorize(rt)
        item = held(rt.db)[0]
        assert item["update"] == "41" and item["status"] == "unknown"
        assert before["proof"] != item["proof"]
        assert poller.poll_once(rt) == 1
        assert sent == ["41", "42"] and len(polls) == 2
        assert held(rt.db) == [item]
        for owner, proof, decision in [(56, item["proof"], "cancel"), (55, before["proof"], "confirm"),
                                       (55, item["proof"], "retry")]:
            with pytest.raises(ValueError):
                decide(rt.db, owner, item["event"], proof, decision)
        decide(rt.db, 55, item["event"], item["proof"], "confirm")
        with pytest.raises(ValueError):
            decide(rt.db, 55, item["event"], item["proof"], "confirm")
        assert poller.poll_once(rt) == 0
        assert sent == ["41", "42"] and len(llm.requests) == 2
        assert rt.db.get_meta("telegram_update_offset") == "43"
