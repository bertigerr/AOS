"""One honest ROOT outcome per input, never a tool preamble as the final result."""
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from agentos.config import init_agentos_home
from agentos.daemon import KernelRuntime
from agentos.llm import LLMRequest, LLMResponse, ToolCall


def read(index: int, path: str = "absent") -> ToolCall:
    return ToolCall(str(index), "fs_read", {"path": path})


@pytest.mark.parametrize("repeat", [True, False])
def test_stop_publishes_only_confirmed_actions(tmp_path: Path, repeat: bool) -> None:
    home = init_agentos_home(tmp_path / "home").home
    calls = [read(i, "absent" if repeat else str(i)) for i in range(12)]
    llm = _ScriptedLLM([LLMResponse("Finished", (c,), USAGE) for c in calls])
    with KernelRuntime.open(home, llm=llm) as rt:
        event = rt.enqueue_user_message("read")
        result = rt.process_next_turn(event_id=event, publish=True)
        assert result and "Finished" not in result.reply_text
        assert result.status == "stopped" and result.tool_calls_executed == (2 if repeat else 12)
        assert ("repeated" if repeat else "limit") in result.reply_text
        assert "Last confirmed: none" in result.reply_text and "Next:" in result.reply_text
        assert rt.db.recent_ui_log(1)[0].content == result.reply_text
        delivery = rt.db.conn.execute("SELECT body FROM deliveries WHERE event_id=?", (event,)).fetchone()
        assert delivery[0] == result.reply_text == rt.mmu.zone_c[-1].content
        assert len(llm.requests) == (3 if repeat else 12)


def test_same_batch_blocked_calls_are_paired_and_no_later_effect_runs(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    calls = (ToolCall("ok", "fs_list", {}), read(1),
             ToolCall("2", "fs_read", {"max_lines": 200, "path": "absent", "start_line": 1}),
             read(3), ToolCall("4", "escalate_later", {}))
    llm = _ScriptedLLM([LLMResponse("Finished", calls, USAGE)])
    with KernelRuntime.open(home, llm=llm) as rt:
        result = rt.handle_user_message("a batch")
        assert result.status == "stopped" and result.tool_calls_executed == 3
        assert "Last confirmed: fs_list" in result.reply_text
        results = rt.mmu.zone_c[-2].tool_results
        assert [r.call_id for r in results] == [c.call_id for c in calls]
        assert all(r.is_error and "not run" in r.output for r in results[-2:])


@pytest.mark.parametrize("change_file", [True, False])
def test_change_of_source_or_strategy_and_normal_final(tmp_path: Path, change_file: bool) -> None:
    home = init_agentos_home(tmp_path / "home").home

    class Model:
        def complete(self, request: LLMRequest) -> LLMResponse:
            step = sum(bool(m.tool_calls) for m in request.messages)
            if step == 2:
                (home / "runtime/scratch" / ("absent" if change_file else "other")).write_text("found")
            if step == 3:
                assert "found" in request.messages[-1].tool_results[0].output
                return LLMResponse("confirmed", (), USAGE)
            call = read(step, "absent" if change_file or step < 2 else "other")
            return LLMResponse("pending", (call,), USAGE)

    with KernelRuntime.open(home, llm=Model()) as rt:
        result = rt.handle_user_message("test")
        assert result.reply_text == "confirmed" and result.status == "completed"


def test_changed_range_and_successful_polling_are_not_repeated_failures(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    calls = (read(1), read(2), ToolCall("3", "fs_read", {"path": "absent", "start_line": 2}),
             *(ToolCall(str(i), "fs_list", {}) for i in range(4, 8)))
    llm = _ScriptedLLM([LLMResponse("", calls, USAGE), LLMResponse("done", (), USAGE)])
    with KernelRuntime.open(home, llm=llm) as rt:
        result = rt.handle_user_message("retry")
        assert result.status == "completed" and result.tool_calls_executed == 7
        assert result.reply_text == "done"
