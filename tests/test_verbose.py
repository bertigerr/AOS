"""Opt-in cold ROOT traces on disposable nodes, without provider calls."""
from __future__ import annotations

import io
import json
import os
import select
import stat
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from agentos import daemon
from agentos.cli import run_chat_cli
from agentos.config import init_agentos_home
from agentos.daemon import KernelRuntime
from agentos.llm import LLMError, LLMRequest, LLMResponse, ToolCall
from agentos.sandbox import REDACTED
from agentos_adapters import memory
from toolbox.memory import Ledger


def records(home: Path) -> list[dict[str, Any]]:
    path = home / "logs/verbose.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_trace_is_opt_in_and_captures_frozen_request_and_tool_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = init_agentos_home(tmp_path / "node").home
    secret = 'fixture-"quoted"-key'
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", secret)
    (home / "identity/USER.md").write_text("original profile")
    model = _ScriptedLLM([LLMResponse("first", (), USAGE), LLMResponse("looking", (
        ToolCall("c1", "fs_read", {"path": "missing"}, "opaque-signature"),), USAGE),
        LLMResponse("not found " + secret, (), USAGE), LLMResponse("later", (), USAGE)])
    with KernelRuntime.open(home, llm=model) as rt:
        rt.handle_user_message("no trace")
    path = home / "logs/verbose.jsonl"
    assert not path.exists()
    (home / "identity/USER.md").write_text("next epoch only")
    out, err = io.StringIO(), io.StringIO()
    assert run_chat_cli(home=str(home), prompt_parts=["read"], stdin=io.StringIO(), stdout=out, stderr=err,
                        llm=model, verbose=True) == 0
    rows = records(home)
    assert [r["kind"] for r in rows] == ["start", "request", "response", "tool", "request_delta", "response", "finish"]
    assert len({(r["event_id"], r["run_id"]) for r in rows}) == 1
    assert f"event_id={rows[0]['event_id']}" in err.getvalue()
    assert out.getvalue() == f"not found {REDACTED}\n"
    request = rows[1]["request"]
    assert request["zone_a"] == model.requests[1].zone_a and "original profile" in request["zone_a"]
    assert request["zone_b"] == model.requests[1].zone_b
    assert request["messages"][-1]["content"].startswith("read")
    assert rows[2]["response"]["usage"] == asdict(USAGE)
    assert rows[2]["response"]["tool_calls"][0]["arguments"] == {"path": "missing"}
    assert rows[3]["result"]["call_id"] == "c1" and rows[3]["result"]["is_error"]
    assert rows[4]["offset"] == len(request["messages"])
    assert rows[4]["messages"][-1]["tool_results"] == [rows[3]["result"]]
    assert rows[-1]["turn"]["status"] == "completed"
    assert 'quoted' not in path.read_text() and "opaque-signature" not in path.read_text()
    with path.open("a") as f:
        f.write('{"cold":"never-in-context"}\n')
    with KernelRuntime.open(home, llm=model) as rt:
        rt.mmu.rotate_epoch("", note="refresh", reason="test")
        ledger = Ledger(rt.config, rt.db)
        ledger.reindex()
        ledger.focus("global")
        assert memory.search(rt.db, rt.config, {"query": "never-in-context"}) == "[]"
        blocked, _ = rt._execute_syscall(ToolCall("r", "fs_read", {"path": str(path)}),
                                         reply_channel="cli", closing_text="")
        assert blocked.is_error and "never-in-context" not in blocked.output
        rt.handle_user_message("next")
    assert "next epoch only" in model.requests[-1].zone_a
    assert "never-in-context" not in repr(model.requests[-1])
    assert len(records(home)) == len(rows) + 1


def test_trace_rotates_only_between_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / "node").home
    path = home / "logs/verbose.jsonl"
    path.touch()
    path.chmod(0o644)
    monkeypatch.setattr(daemon, "TRACE_ROTATE_BYTES", 1)
    model = _ScriptedLLM([LLMResponse("answer", (), USAGE)] * 3)
    with KernelRuntime.open(home, llm=model, verbose=True) as rt:
        for i in range(3):
            rt.handle_user_message(str(i))
            assert [r["kind"] for r in records(home)] == ["start", "request", "response", "finish"]
    previous = [json.loads(line) for line in (home / "logs/verbose.jsonl.1").read_text().splitlines()]
    assert {r["event_id"] for r in previous} == {2}
    assert {r["event_id"] for r in records(home)} == {3}


def test_trace_distinguishes_paused_and_skipped_calls(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home
    model = _ScriptedLLM([LLMResponse("", (ToolCall("a", "fs_list", {}),
                                           ToolCall("b", "escalate", {"message": "Review?"})), USAGE)])
    with KernelRuntime.open(home, llm=model, verbose=True) as rt:
        turn = rt.handle_user_message("ask")
    rows = records(home)
    assert [(r["result"]["call_id"], r["executed"]) for r in rows if r["kind"] == "tool"] == [("a", False), ("b", True)]
    assert rows[-1]["turn"]["status"] == turn.status == "paused"


def test_compaction_replaces_snapshot_instead_of_appending_a_delta(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home

    class Model:
        def complete(self, request: LLMRequest) -> LLMResponse:
            if len(request.messages) > 1:
                raise LLMError("context_length_exceeded")
            return LLMResponse("ok", (), USAGE)

    with KernelRuntime.open(home, llm=Model(), verbose=True) as rt:
        rt.handle_user_message("old input")
        rt.handle_user_message("new input")
    rows = [r for r in records(home) if r["event_id"] == 2]
    assert [r["kind"] for r in rows] == ["start", "request", "context_length_exceeded", "request", "response", "finish"]
    assert rows[3]["compacted"] and rows[3]["request"]["messages"] == rows[1]["request"]["messages"][-1:]


def test_trace_failure_does_not_change_outcome(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    home = init_agentos_home(tmp_path / "node").home

    class Model:
        def complete(self, request: LLMRequest) -> LLMResponse:
            (home / "logs/verbose.jsonl").unlink()
            (home / "logs/verbose.jsonl").mkdir()
            return LLMResponse("confirmed", (), USAGE)

    with KernelRuntime.open(home, llm=Model(), verbose=True) as rt:
        assert rt.handle_user_message("do once").reply_text == "confirmed"
    assert caplog.text.count("Verbose trace unavailable") == 1


def test_model_error_logged_and_not_swallowed(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home

    class Model:
        def complete(self, request: LLMRequest) -> LLMResponse:
            raise LLMError("LLM HTTP 503")

    err = io.StringIO()
    assert run_chat_cli(home=str(home), prompt_parts=["offline"], stdin=io.StringIO(), stdout=io.StringIO(),
                        stderr=err, llm=Model(), verbose=True) == 1
    last = records(home)[-1]
    assert f"event_id={last['event_id']}" in err.getvalue() and "503" in err.getvalue()
    assert last["kind"] == "error" and last["error"] == "LLMError" and "503" in last["detail"]


@pytest.mark.parametrize("service_verbose", [False, True])
def test_service_and_attached_chat_trace_scope(tmp_path: Path, service_verbose: bool) -> None:
    home = init_agentos_home(tmp_path / "node").home
    # Missing key fails before transport. Exercise both sides of the actual local queue.
    env = {**os.environ, "AGENTOS_HOME": str(home), "AGENTOS_ROOT_API_KEY": ""}
    cli = [sys.executable, "-m", "agentos"]
    flags = ["--verbose"] if service_verbose else []
    with subprocess.Popen([*cli, "up", *flags], env=env, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout and select.select([proc.stdout], [], [], 10)[0]
            assert "AgentOS up" in proc.stdout.readline()
            for opts in (["--verbose"], []):
                result = subprocess.run([*cli, "chat", *opts, "hello"], env=env, text=True, capture_output=True,
                                        stdin=subprocess.DEVNULL, timeout=10)
                assert result.returncode == 1 and "diagnose" in result.stdout
                if opts:
                    assert f"event_id={records(home)[0]['event_id']}" in result.stderr
        finally:
            proc.terminate()
            proc.wait(timeout=5)
    assert len({r["event_id"] for r in records(home)}) == (2 if service_verbose else 1)
