"""Tests for Contour 2: cross-epoch auto-indexed memory and cold LLM reflection with pending diffs."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from entity.config import KernelConfig, init_agentos_home, mount_workbench
from entity.model import LLMResponse, ToolCall
from entity.sandbox import SecretScrubber
from entity_adapters import cli, pilot_log, reflect
from entity_adapters.runtime import open_runtime


def _setup_node_with_wb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "test-root-secret-key-99999")
    home = init_agentos_home(tmp_path / "node").home
    wb = tmp_path / "proj"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid = "proj"\n[toolbox]\nallow = ["web-search"]\n')
    (wb / "AGENTS.md").write_text("# Project Rules\n- Always run pytest.\n")
    (wb / "state.md").write_text("# Project State\n- Draft phase.\n")
    mount_workbench(home, wb)
    return home, wb


def test_auto_reindex_on_rotate_and_cross_epoch_mem_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, wb = _setup_node_with_wb(tmp_path, monkeypatch)
    pilot_log.append_entry(
        home,
        kind="decision",
        title="Cache architecture choice",
        body="Keep Zones A and B frozen until explicit rotation.",
        scope="AOS",
    )

    # Turn 1 in epoch 1 records a decision and rotates epoch; auto-reindex runs on rotate.
    rotate_call = ToolCall(
        "rot-1",
        "session_rotate",
        {"new_global_state_md": "# Global Node State\n- Decided to ship Contour 2 first.\n", "note": "day-1"},
    )
    model1 = _ScriptedLLM([LLMResponse("Rotating after day-1.", (rotate_call,), USAGE)])
    with open_runtime(home, llm=model1) as rt:
        res = rt.handle_user_message("Remember: we chose mercury-protocol for sync.")
        assert res.rotated_to_epoch == 2
        assert rt.db.get_meta("memory_build") is not None

    # Epoch 2: ROOT calls mem_search -> finds closed epoch 1 + PILOT LOG + global/state,
    # then still executes local fs_read while web_search is blocked until next rotation!
    recall_call = ToolCall("mem-1", "mem_search", {"query": "mercury protocol"})
    read_call = ToolCall("rd-1", "fs_read", {"workbench": "proj", "path": "state.md"})
    web_call = ToolCall("web-1", "web_search", {"workbench": "proj", "query": "mercury"})
    model2 = _ScriptedLLM([
        LLMResponse("", (recall_call, read_call, web_call), USAGE),
        LLMResponse("Found mercury-protocol and read proj/state.md.", (), USAGE),
    ])
    with open_runtime(home, llm=model2) as rt:
        assert "mem_search" in {t.name for t in rt.active_tools()}
        assert "web_search" in {t.name for t in rt.active_tools()}
        frozen = rt.mmu.zone_a, rt.mmu.zone_b
        turn = rt.handle_user_message("What sync protocol did we pick yesterday?")
        assert turn.status == "completed"
        assert frozen == (rt.mmu.zone_a, rt.mmu.zone_b)
        tool_results = model2.requests[1].messages[-1].tool_results
        assert not tool_results[0].is_error and "mercury-protocol" in tool_results[0].output
        assert "logs/epochs/epoch_0001.jsonl" in tool_results[0].output
        assert not tool_results[1].is_error and "Draft phase." in tool_results[1].output
        assert tool_results[2].is_error and "Private recall" in tool_results[2].output
        assert "web_search" not in {t.name for t in rt.active_tools()}
        assert {"fs_read", "fs_list", "state_update", "pilot_log_search"} <= {t.name for t in rt.active_tools()}

    # CLI entity memory reindex and search work without triggering recall exposure lock
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert cli.main(["memory", "--home", str(home), "reindex"]) == 0
    assert json.loads(out.getvalue())["reindexed_chunks"] >= 4

    out2 = io.StringIO()
    monkeypatch.setattr("sys.stdout", out2)
    assert cli.main(["memory", "search", "Zones frozen", "--home", str(home)]) == 0
    hits = json.loads(out2.getvalue())
    assert any(h["source"].startswith("pilot-log/") for h in hits)

    out3 = io.StringIO()
    monkeypatch.setattr("sys.stdout", out3)
    assert cli.main(["memory", "search", "pytest", "--workbench", "proj", "--home", str(home)]) == 0
    wb_hits = json.loads(out3.getvalue())
    assert any(h["source"] == "AGENTS.md" for h in wb_hits)


def test_cold_reflection_stages_diffs_and_approve_enforces_sha_and_scrubbing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, wb = _setup_node_with_wb(tmp_path, monkeypatch)
    # Run one traced turn so recipient is granted and verbose.jsonl + epoch_0001.jsonl exist.
    rotate = ToolCall("r1", "session_rotate", {"new_global_state_md": "# Global State\n- Old item.\n", "note": "e1"})
    with open_runtime(home, llm=_ScriptedLLM([LLMResponse("done", (rotate,), USAGE)]), verbose=True) as rt:
        rt.handle_user_message("Finish rollout milestone alpha")

    (home / "eval-inbox.md").write_text("1 | expected: update proj/state.md -> actual: forgot milestone alpha\n")
    active_before = (home / "runtime/active_epoch.json").read_bytes()
    user_before = (home / "identity/USER.md").read_text(encoding="utf-8")
    state_before = (wb / "state.md").read_text(encoding="utf-8")

    llm_payload = {
        "summary": "Detected forgotten project state update and a concise style preference.",
        "proposals": [
            {
                "target": "workbench/proj/state.md",
                "category": "forgotten_state",
                "rationale": "Event 1 finished milestone alpha but proj/state.md still says Draft phase.",
                "evidence": ["event:1", "epoch:1"],
                "new_content": "# Project State\n- Milestone alpha completed.\n",
            },
            {
                "target": "identity/USER.md",
                "category": "pilot_contract",
                "rationale": "Pilot prefers explicit state updates after milestone completion.",
                "evidence": ["event:1"],
                "new_content": user_before.rstrip() + "\n- Always update workbench state.md after milestones.\n",
            },
            {
                "target": "global/state.md",
                "category": "forgotten_state",
                "rationale": "Attempted secret leak must be rejected.",
                "evidence": ["event:1"],
                "new_content": "# Global State\n- Leaked test-root-secret-key-99999\n",
            },
            {
                "target": "kernel.toml",
                "category": "anti_pattern",
                "rationale": "Disallowed target must be skipped.",
                "evidence": ["event:1"],
                "new_content": "hacked = true\n",
            },
        ],
        "skill_candidates": [
            {
                "workbench": "proj",
                "name": "release-check",
                "summary": "Repeated release verification steps seen twice.",
                "evidence": ["event:1"],
            }
        ],
    }
    scripted = _ScriptedLLM([LLMResponse(json.dumps(llm_payload), (), USAGE)])
    cfg = KernelConfig.load(home)
    report = reflect.run_reflection(cfg, epochs=2, llm=scripted)

    # Active MMU and target files MUST NOT be mutated by reflection!
    assert (home / "runtime/active_epoch.json").read_bytes() == active_before
    assert (wb / "state.md").read_text(encoding="utf-8") == state_before
    assert (home / "identity/USER.md").read_text(encoding="utf-8") == user_before
    assert len(scripted.requests) == 1
    assert "test-root-secret-key-99999" not in scripted.requests[0].messages[0].content

    assert len(report["staged_diffs"]) == 2
    assert len(report["skipped"]) == 2
    expected_cmd = "entity skill distill --workbench proj --name release-check"
    assert report["skill_candidates"][0]["suggested_cmd"] == expected_cmd

    diffs = reflect.list_diffs(cfg)
    assert len(diffs) == 2
    by_target = {d["target"]: d["id"] for d in diffs}
    wb_diff_id = by_target["workbench/proj/state.md"]
    user_diff_id = by_target["identity/USER.md"]

    # Show diff includes unified patch
    shown = reflect.show_diff(cfg, wb_diff_id)
    assert "+- Milestone alpha completed." in shown["unified_diff"]
    assert shown["stale"] is False

    # Approve USER.md diff -> applies atomically and records identity history
    approved = reflect.approve_diff(cfg, user_diff_id)
    assert approved["approved"] is True
    assert "Always update workbench state.md" in (home / "identity/USER.md").read_text(encoding="utf-8")
    assert list((home / "identity/history").glob("*-PILOT.md"))

    # Mutate proj/state.md concurrently -> stale base_sha256 MUST fail closed!
    (wb / "state.md").write_text("# Project State\n- Edited manually by Pilot.\n")
    assert reflect.show_diff(cfg, wb_diff_id)["stale"] is True
    with pytest.raises(ValueError, match="base sha256"):
        reflect.approve_diff(cfg, wb_diff_id)
    assert "Edited manually by Pilot." in (wb / "state.md").read_text(encoding="utf-8")

    # Reject stale diff via CLI
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert cli.main(["diff", "reject", wb_diff_id, "--home", str(home)]) == 0
    assert json.loads(out.getvalue())["rejected"] is True
    assert reflect.list_diffs(cfg) == []


def test_approve_rejects_secret_in_staged_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, wb = _setup_node_with_wb(tmp_path, monkeypatch)
    cfg = KernelConfig.load(home)
    scrubber = SecretScrubber(["super-secret-value-12345"])
    base_sha = reflect._sha256_text((wb / "state.md").read_text(encoding="utf-8"))
    diff_file = reflect.staging_diffs_dir(home) / "diff-manual.json"
    diff_file.write_text(
        json.dumps(
            {
                "id": "diff-manual",
                "target": "workbench/proj/state.md",
                "base_sha256": base_sha,
                "new_content": "# State\nsuper-secret-value-12345\n",
            }
        )
    )
    with pytest.raises(ValueError, match="secret"):
        reflect.approve_diff(cfg, "diff-manual", scrubber=scrubber)


def test_reflection_repairs_malformed_json_with_single_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _setup_node_with_wb(tmp_path, monkeypatch)
    rotate = ToolCall("r1", "session_rotate", {"new_global_state_md": "# Global State\n- Init.\n", "note": "e1"})
    with open_runtime(home, llm=_ScriptedLLM([LLMResponse("done", (rotate,), USAGE)]), verbose=True) as rt:
        rt.handle_user_message("Log milestone beta")

    cfg = KernelConfig.load(home)
    repaired = {
        "summary": "Recovered after malformed JSON.",
        "proposals": [],
        "skill_candidates": [],
    }
    model = _ScriptedLLM([LLMResponse("{broken json", (), USAGE), LLMResponse(json.dumps(repaired), (), USAGE)])
    report = reflect.run_reflection(cfg, epochs=1, llm=model)
    assert report["summary"] == "Recovered after malformed JSON."
    assert len(model.requests) == 2


def test_auto_reflect_triggers_on_epoch_cadence_and_exposes_read_only_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _ = _setup_node_with_wb(tmp_path, monkeypatch)
    kpath = home / "kernel.toml"
    kpath.write_text(
        kpath.read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )
    # Configure auto_reflect_every_epochs = 2 for fast cadence testing
    kpath.write_text(
        kpath.read_text(encoding="utf-8").replace(
            "# auto_reflect_every_epochs = 3",
            "auto_reflect_every_epochs = 2",
        ),
        encoding="utf-8",
    )
    rot1 = ToolCall("r1", "session_rotate", {"new_global_state_md": "# Global State\n- E1.\n", "note": "e1"})
    rot2 = ToolCall("r2", "session_rotate", {"new_global_state_md": "# Global State\n- E2.\n", "note": "e2"})
    reflect_json = json.dumps(
        {
            "summary": "Auto-reflect caught Pilot preference.",
            "proposals": [
                {
                    "target": "identity/USER.md",
                    "category": "pilot_contract",
                    "rationale": "Always reply in concise bullets.",
                    "evidence": ["epoch:1", "epoch:2"],
                    "new_content": "# Pilot\n- Prefer concise bullets.\n",
                }
            ],
            "skill_candidates": [],
        }
    )
    inspect_call = ToolCall("d1", "reflect_diffs", {"action": "list"})
    llm = _ScriptedLLM(
        [
            LLMResponse("Epoch 1 closed.", (rot1,), USAGE),
            LLMResponse("Epoch 2 closed.", (rot2,), USAGE),
            LLMResponse(reflect_json, (), USAGE),  # automatic cold reflection after epoch 2!
            LLMResponse("", (inspect_call,), USAGE),
            LLMResponse("I staged 1 rule update for your review.", (), USAGE),
        ]
    )
    with open_runtime(home, llm=llm) as rt:
        rt.handle_user_message("Finish topic 1")
        assert reflect.list_diffs(rt.config) == []
        assert "pending_diffs=" not in rt.mmu.format_telemetry_footer()

        rt.handle_user_message("Finish topic 2")
        diffs = reflect.list_diffs(rt.config)
        assert len(diffs) == 1 and diffs[0]["target"] == "identity/USER.md"
        # USER.md must remain unchanged until explicit Pilot approval
        assert "Prefer concise bullets." not in (home / "identity/USER.md").read_text(encoding="utf-8")
        # Zone C footer now advertises pending_diffs=1
        assert "pending_diffs=1" in rt.mmu.format_telemetry_footer()
        assert rt.db.get_meta("last_auto_reflect_epoch") == "2"

        # ROOT can read pending diffs in-dialogue via reflect_diffs
        turn3 = rt.handle_user_message("What updates do you suggest?")
        assert "1 rule update" in turn3.reply_text
        # Verify tool output included the staged diff and approval note
        assert any(
            tr.name == "reflect_diffs" and diffs[0]["id"] in tr.output and "Only the Pilot can approve" in tr.output
            for msg in rt.mmu.zone_c
            for tr in msg.tool_results
        )
