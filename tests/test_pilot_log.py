"""Userland PILOT LOG storage, FTS5/Cyrillic search, ROOT tool delegation and CLI."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM

from entity import memory
from entity.config import init_agentos_home
from entity.model import ToolCall
from entity.sandbox import SecretScrubber
from entity_adapters import cli, pilot_log
from entity_adapters.runtime import open_runtime


def test_pilot_log_markdown_fts_cyrillic_and_external_edit(tmp_path: Path) -> None:
    home = tmp_path / "home"
    scrubber = SecretScrubber(["super-secret-token"])

    t1 = datetime(2026, 12, 17, 10, 15, tzinfo=UTC)
    t2 = datetime(2026, 12, 18, 9, 30, tzinfo=UTC)
    e1 = pilot_log.append_entry(
        home,
        kind="problem",
        title="Разобрали блокировку Tauri IPC",
        body="Пока модель отвечает в основном канале, задачи и журнал не должны зависать.",
        scope="AOS",
        tags=["desktop", "ipc"],
        by="entity",
        event_id=7,
        scrubber=scrubber,
        now=t1,
    )
    e2 = pilot_log.append_entry(
        home,
        kind="idea",
        title="Голосовая диктовка идей на ходу",
        body="Добавить быструю запись голосом для заметок C++ и Python.",
        scope="personal",
        tags="voice,desktop",
        by="pilot",
        scrubber=scrubber,
        now=t2,
    )

    md_path = home / "pilot-log" / "2026-12-17.md"
    assert md_path.is_file()
    raw = md_path.read_text(encoding="utf-8")
    assert "## 10:15 · [PROBLEM] · AOS · #" in raw
    assert "Разобрали блокировку Tauri IPC" in raw

    # Cyrillic prefix search + uppercase/lowercase substring fallback + punctuation query
    hits = pilot_log.search_entries(home, "блокиров")
    assert [h.id for h in hits] == [e1.id]

    case_hits = pilot_log.search_entries(home, "ДИКТОВКА")
    assert [h.id for h in case_hits] == [e2.id]

    punct_hits = pilot_log.search_entries(home, "C++")
    assert [h.id for h in punct_hits] == [e2.id]

    idea_only = pilot_log.list_entries(home, kind="idea")
    assert [h.id for h in idea_only] == [e2.id]

    # Secret must be rejected and never written to disk
    with pytest.raises(ValueError, match="secrets"):
        pilot_log.append_entry(
            home,
            kind="note",
            title="Leaked",
            body="token is super-secret-token",
            scrubber=scrubber,
        )

    # Manual external edit to the open Markdown file automatically refreshes SQLite FTS index
    md_path.write_text(raw.replace("зависать.", "тормозить — выносим в отдельный мост."), encoding="utf-8")
    refreshed = pilot_log.search_entries(home, "отдельный мост")
    assert [h.id for h in refreshed] == [e1.id]

    # Operator update and delete
    updated = pilot_log.update_entry(home, e2.id, title="Голосовой ввод в PILOT LOG", task_id="t-1234abcd")
    assert updated.title == "Голосовой ввод в PILOT LOG"
    assert updated.task_id == "t-1234abcd"
    assert pilot_log.delete_entry(home, e2.id) is True
    assert not (home / "pilot-log" / "2026-12-18.md").exists()
    assert pilot_log.get_entry(home, e2.id) is None


def test_pilot_log_root_tools_kv_immutability_and_private_recall_lock(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    with open_runtime(home, llm=_ScriptedLLM([])) as rt:
        rt.scrubber = SecretScrubber(["secret-api-key"])
        zone_a_before = rt.mmu.zone_a
        zone_b_before = rt.mmu.zone_b

        tool_names = {t.name for t in rt.active_tools()}
        assert {"pilot_log_append", "pilot_log_search"} <= tool_names

        append_call = ToolCall(
            "pl-1",
            "pilot_log_append",
            {
                "kind": "idea",
                "title": "Разделять задачу с коллегой",
                "body": "Хранить события в ветке aos/tasks без конфликтов.",
                "scope": "AOS",
                "tags": "team,tasks",
            },
        )
        res, rot = rt._execute_syscall(append_call, reply_channel="cli", closing_text="")
        assert rot is None and not res.is_error
        saved = json.loads(res.output)
        assert saved["saved"] is True and saved["kind"] == "idea"

        # Secret rejection via ROOT syscall
        bad_call = ToolCall(
            "pl-bad",
            "pilot_log_append",
            {"kind": "note", "title": "Oops", "body": "key=secret-api-key"},
        )
        bad_res, _ = rt._execute_syscall(bad_call, reply_channel="cli", closing_text="")
        assert bad_res.is_error and "secrets" in bad_res.output

        search_call = ToolCall("pl-2", "pilot_log_search", {"query": "коллегой", "kind": "idea"})
        s_res, _ = rt._execute_syscall(search_call, reply_channel="cli", closing_text="")
        assert not s_res.is_error
        entries = json.loads(s_res.output)["pilot_log_entries"]
        assert len(entries) == 1
        assert entries[0]["id"] == saved["id"]
        assert entries[0]["by"] == "entity"

        # KV-cache invariant: Zones A and B remain byte-for-byte immutable
        assert rt.mmu.zone_a == zone_a_before
        assert rt.mmu.zone_b == zone_b_before

        # Private recall blocks only public web_search egress, keeping local PILOT LOG tools available.
        seen_file = memory.seen(home, rt.mmu.epoch_id)
        seen_file.parent.mkdir(parents=True, exist_ok=True)
        seen_file.write_text('{"scope": "global", "reads": []}', encoding="utf-8")
        locked_tools = {t.name for t in rt.active_tools()}
        assert "pilot_log_append" in locked_tools
        assert "pilot_log_search" in locked_tools
        assert "web_search" not in locked_tools
        still_ok, _ = rt._execute_syscall(search_call, reply_channel="cli", closing_text="")
        assert not still_ok.is_error
        web_blocked, _ = rt._execute_syscall(
            ToolCall("ws-1", "web_search", {"workbench": "demo", "query": "public"}),
            reply_channel="cli",
            closing_text="",
        )
        assert web_blocked.is_error and "Private recall" in web_blocked.output


def test_pilot_log_cli_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)

    rc = cli.main(
        [
            "log",
            "--home",
            str(home),
            "add",
            "--kind",
            "decision",
            "--title",
            "Делаем только Desktop",
            "--body",
            "Отказались от браузерного чата.",
            "--scope",
            "AOS",
        ]
    )
    assert rc == 0
    created = json.loads(out.getvalue())["entry"]

    out.seek(0)
    out.truncate(0)
    assert cli.main(["log", "--home", str(home), "search", "браузерного"]) == 0
    found = json.loads(out.getvalue())["entries"]
    assert [e["id"] for e in found] == [created["id"]]

    out.seek(0)
    out.truncate(0)
    assert cli.main(["log", "--home", str(home), "delete", created["id"]]) == 0
    assert json.loads(out.getvalue())["deleted"] is True


def test_pilot_log_tool_search_paginates_and_reports_truncation(tmp_path: Path) -> None:
    home = tmp_path / "pl-page-home"
    init_agentos_home(home)
    for idx in range(6):
        pilot_log.append_entry(
            home,
            kind="note",
            title=f"Entry {idx}",
            body=("x" * 2400) + f" marker-{idx}",
            scope="studio",
        )
    page1 = json.loads(pilot_log.tool_search(home, {"scope": "studio", "limit": 10}))
    assert page1["truncated"] is True
    assert page1["has_more"] is True
    assert page1["next_offset"] == page1["returned"]
    assert 1 <= page1["returned"] < 6
    assert "hint" in page1

    page2 = json.loads(pilot_log.tool_search(home, {"scope": "studio", "limit": 10, "offset": page1["next_offset"]}))
    assert page2["offset"] == page1["next_offset"]
    assert page2["returned"] >= 1
    ids1 = {e["id"] for e in page1["pilot_log_entries"]}
    ids2 = {e["id"] for e in page2["pilot_log_entries"]}
    assert ids1.isdisjoint(ids2)
