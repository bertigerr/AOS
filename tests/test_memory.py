"""Private evidence must remain narrower than a worker's public document search."""
from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from test_continuity import node as node
from test_procmgr import _ScriptedLLM
from test_release import USAGE
from test_vault import store as store
from test_vault import vault as vault

from entity.config import WorkbenchManifest, mount_workbench
from entity.ctl import WorkerSocketBroker, rpc_call, run_ctl
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.llm import LLMResponse, ToolCall
from entity_adapters import memory
from scripts import capsule, continuity
from scripts.vault import Vault
from toolbox.memory import Ledger


@pytest.fixture
def ready(vault: Vault, store: dict[str, bytes], tmp_path: Path) -> Path:
    for name in ("red", "blue"):
        wb = tmp_path / name
        wb.mkdir()
        (wb / "workbench.toml").write_text(f'[workbench]\nid="{name}"')
        (wb / "AGENTS.md").write_text(name + " navigation")
        mount_workbench(vault.home, wb)
    assert Vault(vault.home).scheduled()["targets"]["disk"]["restored"]
    return vault.home


def episode(uid: int, case: str = "first") -> dict[str, Any]:
    return dict(case=case, events=[uid], context="Private navigation telescope", outcome="dark sky")


def test_local_memory_before_recovery_still_needs_explicit_focus(node: Path) -> None:
    with KernelRuntime.open(node) as rt:
        assert not memory.recovered(node)
        # Epoch 1 was rotated in the node fixture, so auto-indexed local memory is ready immediately.
        assert "mem_search" in {t.name for t in rt.active_tools()}
        assert "epoch_0001.jsonl" in memory.search(rt.db, rt.config, {"query": "first"}, record_exposure=False)
        ledger = Ledger(rt.config, rt.db)
        assert not (node / "memory").exists()
        ledger.episode("global", episode(1))
        ledger.reindex()
        assert "mem_search" in {t.name for t in rt.active_tools()}
        assert memory.search(rt.db, rt.config, {"query": "telescope"}) == "[]"
        ledger.focus("global")
        assert "telescope" in memory.search(rt.db, rt.config, {"query": "telescope"})
        active_names = {t.name for t in rt.active_tools()}
        expected_local = {"mem_search", "fs_list", "fs_read", "state_update", "pilot_log_append", "session_rotate"}
        assert expected_local <= active_names
        assert "web_search" not in active_names


def test_canonical_event_query_scope_and_rebuild(ready: Path) -> None:
    with KernelRuntime.open(ready) as rt:
        db, cfg = rt.db, rt.config
        ledger = Ledger(cfg, db)
        ledger.reindex()
        assert "epoch_0001.jsonl" in memory.search(db, cfg, {"query": "first"}, record_exposure=False)
        assert memory.search(db, cfg, {"query": "telescope"}) == "[]"
        with pytest.raises(ValueError, match="scope"):
            ledger.episode("missing", episode(1))
        item = ledger.episode("red", {**episode(1), "events": [2, 1, 1]})
        assert item["events"] == [1, 2] and item["model"] == "unknown"
        assert ledger.episode("red", {**episode(1), "events": [1, 2]}) == item
        with pytest.raises(ValueError, match="already"):
            ledger.episode("blue", episode(1))
        rt.mmu.rotate_epoch("more")
        count = ledger.reindex()
        assert count == ledger.reindex() and count >= 5
        assert db.conn.execute("SELECT COUNT(*) FROM memory_fts WHERE memory_fts MATCH 'telescope'").fetchone()[0] == 1
        query = {"workbench": "red", "query": "navigation"}
        assert "Private" not in memory.search(db, cfg, query)
        ledger.focus("red")
        assert "Private" not in memory.search(db, cfg, {**query, "workbench": "blue"})
        assert memory.search(db, cfg, {**query, "to": "1998-01-01"}) == "[]"
        assert "telescope" in memory.search(db, cfg, {**query, "query": "telescopes"})
        with pytest.raises(ValueError, match="Rotate"):
            memory.search(db, cfg, {**query, "workbench": "blue"})
        with pytest.raises(ValueError):
            memory.search(db, cfg, {**query, "from": "not-a-date"})
        assert memory.search(db, cfg, {**query, "query": 'x" OR * --'})
        with pytest.raises(ValueError):
            ledger.focus("blue")
        db.conn.create_function("vec_distance_cosine", 2, lambda x, y: 1.0)
        assert memory.search(db, cfg, {**query, "query": "telescopes"}) == "[]"


def test_recall_in_zone_c_only_blocks_web_search_and_keeps_local_tools(ready: Path, tmp_path: Path) -> None:
    (tmp_path / "red/workbench.toml").write_text('[workbench]\nid="red"\n[toolbox]\nallow=["web-search"]\n')
    call = ToolCall("recall", "mem_search", {"query": "telescope", "workbench": "red"})
    egress = ToolCall("search", "web_search", {"workbench": "red", "query": "telescope"})
    local_read = ToolCall("read", "fs_read", {"workbench": "red", "path": "AGENTS.md"})
    model = _ScriptedLLM([LLMResponse("", (call, egress, local_read), USAGE), LLMResponse("telescope", (), USAGE)])
    with KernelRuntime.open(ready, llm=model) as rt:
        # The fixture mounted two workbenches after starting its previous epoch.
        rt.mmu.authorize(f"{rt.mmu.epoch_id}:{rt.route}")
        assert "web_search" in {t.name for t in rt.active_tools()}
        ledger = Ledger(rt.config, rt.db)
        ledger.episode("red", episode(1))
        ledger.focus("red")
        ledger.reindex()
        frozen = rt.mmu.zone_a, rt.mmu.zone_b
        assert rt.handle_user_message("recall").reply_text == "telescope"
        assert frozen == (rt.mmu.zone_a, rt.mmu.zone_b)
        results = model.requests[1].messages[-1].tool_results
        assert "telescope" in results[0].output and not results[0].is_error
        assert results[1].is_error and "web_search" in results[1].output
        assert not results[2].is_error and "red navigation" in results[2].output
        assert "web_search" not in {t.name for t in rt.active_tools()}
        assert "fs_read" in {t.name for t in rt.active_tools()}
        uid = rt.db.recent_ui_log(1)[0].id
        with pytest.raises(ValueError, match="transfer"):
            ledger.episode("global", episode(uid))
        assert ledger.episode("red", episode(uid, "second"))["exposed"]
    with KernelRuntime.open(ready) as rt:
        result, _ = rt._execute_syscall(egress, reply_channel="cli", closing_text="")
        assert result.is_error and "web_search" in result.output
        read_res, _ = rt._execute_syscall(local_read, reply_channel="cli", closing_text="")
        assert not read_res.is_error and "red navigation" in read_res.output
        rotate = ToolCall("rotate", "session_rotate", {"new_global_state_md": "telescope"})
        rt._execute_syscall(rotate, reply_channel="cli", closing_text="telescope")
        assert "telescope" not in rt.mmu.zone_b
        assert "telescope" not in (ready / "global/state.md").read_text()
        assert "web_search" in {t.name for t in rt.active_tools()}


def test_broker_cannot_select_another_scope_or_self_memory(ready: Path, tmp_path: Path) -> None:
    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        ledger.episode("red", episode(1))
        ledger.focus("red")
        ledger.reindex()
        sock = tmp_path / "socket"
        with WorkerSocketBroker(
            pid="task_1", auth_token="local-test", sock_path=sock, workbench=WorkbenchManifest.load(tmp_path / "red"),
            work_dir=tmp_path / "work", scratch_home=tmp_path / "scratch",
            recall=lambda req: memory.worker_search(rt.config, "red", req, rt.scrubber),
        ):
            env = {"AGENTOS_SOCKET": str(sock), "AGENTOS_AUTH_TOKEN": "local-test"}
            out = io.StringIO()
            assert run_ctl(["mem-search", "navigation"], environ=env, stdout=out) == 0
            assert "red" in out.getvalue() and "blue" not in out.getvalue() and "Private" not in out.getvalue()
            bounded = io.StringIO()
            assert run_ctl(["mem-search", "navigation", "--from", "1980-01-01", "--to", "1980-01-02"],
                           environ=env, stdout=bounded) == 0
            assert bounded.getvalue().strip() == "[]"
            req = {"auth_token": "local-test", "op": "mem_search", "query": "navigation", "workbench": "blue"}
            assert not rpc_call(sock, req)["ok"]
        err = io.StringIO()
        assert run_ctl(["mem-search", "navigation"], environ=env, stderr=err) == 1
        assert "Error:" in err.getvalue() and "local-test" not in err.getvalue()


def test_capsule_preserves_sources_not_index_or_grant(ready: Path, tmp_path: Path, store: dict[str, bytes]) -> None:
    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        item = ledger.episode("red", episode(1))
        ledger.focus("red")
        ledger.reindex()
        memory.search(rt.db, rt.config, {"query": "telescope", "workbench": "red"})
    vault = Vault(ready)
    receipt = vault.backup()[0]
    capsule.process(tmp_path / "disk" / (receipt["id"] + ".cms"), tmp_path / "open", vault.key,
                    receipt["sha256"], pack=False)
    continuity.restore(tmp_path / "open/snapshot", tmp_path / "restored")
    restored = tmp_path / "restored/home"
    with KernelDB(restored / continuity.DB) as db:
        assert memory.read_history(restored, db.conn) == [item]
        assert not db.get_meta("focus:2") and not db.conn.execute("SELECT 1 FROM memory_chunks").fetchone()
    path = memory.journal_path(ready)
    path.write_text(path.read_text().replace('"events": [1]', '"events": [999]'))
    with pytest.raises(ValueError, match="primary"):
        continuity.snapshot(ready, tmp_path / "broken", ())


def test_document_permission_and_model_drift_fail_closed(ready: Path, tmp_path: Path) -> None:
    from dataclasses import replace

    with KernelRuntime.open(ready) as rt:
        db, cfg = rt.db, rt.config
        ledger = Ledger(cfg, db)
        ledger.episode("red", episode(1))
        ledger.focus("red")
        ledger.reindex()
        args = {"query": "navigation", "workbench": "red"}
        assert "red navigation" in memory.search(db, cfg, args, worker="red")
        (tmp_path / "red/AGENTS.md").write_text("a new document")
        assert memory.search(db, cfg, args, worker="red") == "[]"
        different = replace(cfg, root=replace(cfg.root, model="other"))
        with pytest.raises(ValueError, match="Refresh"):
            memory.search(db, different, args)
        assert not memory.seen(ready, rt.mmu.epoch_id).exists()


def test_recovery_keeps_model_evidence_but_not_authority_or_unbound_metadata(
    ready: Path, tmp_path: Path, store: dict[str, bytes],
) -> None:
    with KernelRuntime.open(ready) as rt:
        db = rt.db
        db.model = "openai_compat/previous/engine:4"
        assistant = db.append_ui_log(sender="assistant", epoch_id=2, channel="cli", content="draft")
        db.set_meta("model:1", "anthropic/not-an-assistant")
        db.set_meta("model:999", "anthropic/no-such-event")
        db.set_meta("model:extra", "not a valid model")
        Ledger(rt.config, db).focus("red")
    vault = Vault(ready)
    receipt = vault.backup()[0]
    capsule.process(tmp_path / "disk" / (receipt["id"] + ".cms"), tmp_path / "open", vault.key,
                    receipt["sha256"], pack=False)
    continuity.restore(tmp_path / "open/snapshot", tmp_path / "recovered")
    with KernelDB(tmp_path / "recovered/home" / continuity.DB) as restored:
        pairs = restored.conn.execute("SELECT key,value FROM kernel_meta WHERE key LIKE 'model:%'").fetchall()
        assert [tuple(p) for p in pairs] == [(f"model:{assistant.id}", "openai_compat/previous/engine:4")]
        assert restored.get_meta("focus:2") is None


def test_search_at_subsecond_boundaries_and_portrait_on_a_date(ready: Path) -> None:
    from toolbox.memory import current

    with KernelRuntime.open(ready) as rt:
        stamp = "2026-01-02T23:59:59.600000+00:00"
        data = {"kind": "version", "scope": "global", "layer": "Relationship", "topic": "sky",
                "status": "active", "at": stamp}
        rows = [data, {**data, "at": "2026-01-03T00:00:00.000000+00:00", "status": "retired"}]
        assert current(rows, "2026-01-02") == [data]
        assert current(rows, "2026-01-03T02:59:59.600+03:00") == [data]
        assert not current(rows, "2026-01-03T03:00:00+03:00")
        with pytest.raises(ValueError):
            current(rows, "unknown")
        entry = rt.db.append_ui_log(sender="user", channel="cli", epoch_id=2, content="sky", ts=stamp)
        ledger = Ledger(rt.config, rt.db)
        ledger.episode("global", episode(entry.id))
        ledger.reindex()
        ledger.focus("global")
        query = {"query": "sky", "to": "2026-01-02"}
        assert "sky" in memory.search(rt.db, rt.config, query)
        assert "sky" in memory.search(rt.db, rt.config, {**query, "from": stamp, "to": stamp})
        assert memory.search(rt.db, rt.config, {**query, "from": "2026-01-02T23:59:59.600001Z"}) == "[]"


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
        Ledger(cfg, db).focus("red")
        for query, answer in (("telescope", "ancient"), ("telescopes", "ancient"),
                              ("телескопы", "заметка"), ("discovery", "fresh")):
            data = memory.search(db, cfg, dict(workbench="red", query=query))
            assert answer in data and "forbidden" not in data
