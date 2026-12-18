"""Scoped local memory: recall isolation, egress locking, worker broker boundaries, and drift checks."""
from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from entity import memory
from entity.config import WorkbenchManifest, init_agentos_home, mount_workbench
from entity.ctl import WorkerSocketBroker, rpc_call, run_ctl
from entity.daemon import KernelRuntime
from entity.model import LLMResponse, ToolCall
from entity_adapters import pilot_log
from entity_adapters.runtime import open_runtime


@pytest.fixture
def ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "test-memory-secret-key-99999")
    home = init_agentos_home(tmp_path / "node").home
    for name in ("red", "blue"):
        wb = tmp_path / name
        wb.mkdir()
        (wb / "workbench.toml").write_text(f'[workbench]\nid="{name}"\n')
        (wb / "AGENTS.md").write_text(name + " navigation\n")
        mount_workbench(home, wb)
    with open_runtime(home, llm=_ScriptedLLM([LLMResponse("first reply", (), USAGE)])) as rt:
        rt.handle_user_message("first telescope prompt")
        rt.mmu.rotate_epoch("# Global State\n- baseline\n", note="seed")
    return home


def test_local_memory_auto_indexes_closed_epochs_and_pilot_log(ready: Path) -> None:
    pilot_log.append_entry(ready, kind="note", title="Sky note", body="Private navigation telescope", scope="global")
    with open_runtime(ready) as rt:
        memory.reindex(rt.config, rt.db, rt.scrubber)
        assert "mem_search" in {t.name for t in rt.active_tools()}
        assert "epoch_0001.jsonl" in memory.search(rt.db, rt.config, {"query": "first"}, record_exposure=False)
        assert "telescope" in memory.search(rt.db, rt.config, {"query": "telescope"})
        active_names = {t.name for t in rt.active_tools()}
        expected = {"mem_search", "fs_list", "fs_read", "state_update", "pilot_log_append", "session_rotate"}
        assert expected <= active_names
        assert "web_search" not in active_names


def test_recall_in_zone_c_only_blocks_web_search_and_keeps_local_tools(ready: Path, tmp_path: Path) -> None:
    (tmp_path / "red/workbench.toml").write_text('[workbench]\nid="red"\n[toolbox]\nallow=["web-search"]\n')
    call = ToolCall("recall", "mem_search", {"query": "telescope"})
    egress = ToolCall("search", "web_search", {"workbench": "red", "query": "telescope"})
    local_read = ToolCall("read", "fs_read", {"workbench": "red", "path": "AGENTS.md"})
    model = _ScriptedLLM([LLMResponse("", (call, egress, local_read), USAGE), LLMResponse("telescope", (), USAGE)])
    with open_runtime(ready, llm=model) as rt:
        assert "web_search" in {t.name for t in rt.active_tools()}
        frozen = rt.mmu.zone_a, rt.mmu.zone_b
        assert rt.handle_user_message("recall").reply_text == "telescope"
        assert frozen == (rt.mmu.zone_a, rt.mmu.zone_b)
        results = model.requests[1].messages[-1].tool_results
        assert "telescope" in results[0].output and not results[0].is_error
        assert results[1].is_error and "web_search" in results[1].output
        assert not results[2].is_error and "red navigation" in results[2].output
        assert "web_search" not in {t.name for t in rt.active_tools()}
        assert "fs_read" in {t.name for t in rt.active_tools()}
    rotate = ToolCall("rotate", "session_rotate", {"new_global_state_md": "# State\n- clean\n"})
    with open_runtime(ready, llm=_ScriptedLLM([LLMResponse("rotated", (rotate,), USAGE)])) as rt:
        result, _ = rt._execute_syscall(egress, reply_channel="cli", closing_text="")
        assert result.is_error and "web_search" in result.output
        read_res, _ = rt._execute_syscall(local_read, reply_channel="cli", closing_text="")
        assert not read_res.is_error and "red navigation" in read_res.output
        turn_rot = rt.handle_user_message("rotate")
        assert turn_rot.rotated_to_epoch == 3
        assert "web_search" in {t.name for t in rt.active_tools()}


def test_broker_cannot_select_another_scope_or_self_memory(ready: Path, tmp_path: Path) -> None:
    with KernelRuntime.open(ready) as rt:
        memory.reindex(rt.config, rt.db, rt.scrubber)
        sock = tmp_path / "socket"
        with WorkerSocketBroker(
            pid="task_1", auth_token="local-test", sock_path=sock, workbench=WorkbenchManifest.load(tmp_path / "red"),
            work_dir=tmp_path / "work", scratch_home=tmp_path / "scratch",
            recall=lambda req: memory.worker_search(rt.config, "red", req, rt.scrubber),
        ):
            env = {"AGENTOS_SOCKET": str(sock), "AGENTOS_AUTH_TOKEN": "local-test"}
            out = io.StringIO()
            assert run_ctl(["mem-search", "navigation"], environ=env, stdout=out) == 0
            assert "red" in out.getvalue() and "blue" not in out.getvalue() and "telescope" not in out.getvalue()
            bounded = io.StringIO()
            assert run_ctl(["mem-search", "navigation", "--from", "1980-01-01", "--to", "1980-01-02"],
                           environ=env, stdout=bounded) == 0
            assert bounded.getvalue().strip() == "[]"
            req = {"auth_token": "local-test", "op": "mem_search", "query": "navigation", "workbench": "blue"}
            assert not rpc_call(sock, req)["ok"]
        err = io.StringIO()
        assert run_ctl(["mem-search", "navigation"], environ=env, stderr=err) == 1
        assert "Error:" in err.getvalue() and "local-test" not in err.getvalue()


def test_document_permission_and_model_drift_fail_closed(ready: Path, tmp_path: Path) -> None:
    with KernelRuntime.open(ready) as rt:
        db, cfg = rt.db, rt.config
        memory.reindex(cfg, db, rt.scrubber)
        args = {"query": "navigation", "workbench": "red"}
        assert "red navigation" in memory.search(db, cfg, args, worker="red")
        (tmp_path / "red/AGENTS.md").write_text("a new document\n")
        assert memory.search(db, cfg, args, worker="red") == "[]"
        # Focused private record fails closed with "Refresh" when the model changes
        binding = memory.scope(cfg, "red")
        db.set_meta(f"focus:{rt.mmu.epoch_id}", binding)
        chunks = memory.chunks(binding, "rec-1", "private telescope note", "2026-01-01")
        memory.rebuild(db, chunks, memory.build_key(cfg))
        different = replace(cfg, root=replace(cfg.root, model="other"))
        with pytest.raises(ValueError, match="Refresh"):
            memory.search(db, different, {"query": "telescope", "workbench": "red"})
        assert not memory.seen(ready, rt.mmu.epoch_id).exists()


@pytest.mark.parametrize("size", [512, 513])
def test_old_scoped_facts_across_candidate_boundary(ready: Path, size: int) -> None:
    with KernelRuntime.open(ready) as rt:
        db, cfg = rt.db, rt.config
        binding = memory.scope(cfg, "red")
        allowed = ["ancient telescope", "заметка телескопа", *(["neutral"] * (size - 3)), "fresh discovery"]
        chunks = [c for i, body in enumerate(allowed) for c in memory.chunks(
            binding, f"record-{i}", body, "2024-01-01")]
        chunks.extend(memory.chunks(memory.scope(cfg, "blue"), "hidden", "forbidden telescopes", "2024-01-01"))
        memory.rebuild(db, chunks, memory.build_key(cfg))
        assert memory.search(db, cfg, dict(workbench="red", query="telescope")) == "[]"
