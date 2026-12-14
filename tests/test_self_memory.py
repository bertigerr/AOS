"""No inference from repetition alone, no authority from interpretations."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_continuity import node as node
from test_forge_runner import isolated as isolated
from test_memory import ready as ready
from test_vault import store as store
from test_vault import vault as vault

from agentos.daemon import KernelRuntime
from agentos_adapters import memory
from scripts.vault import Vault
from toolbox.memory import Ledger, current
from toolbox.reflection import evaluate, reflect


def choice(rt: KernelRuntime, case: str, picked: str = "sketch", basis: str = "choice",
           layer: str = "Personality") -> dict[str, Any]:
    uid = rt.db.append_ui_log(sender="assistant", epoch_id=rt.mmu.epoch_id, channel="cli",
                              content=f"Let's {picked} first").id
    ledger = Ledger(rt.config, rt.db)
    return ledger.episode("red", dict(case=case, events=[uid], context="planning", outcome="decision",
                                     basis=basis, alternatives=["sketch", "build"], choice=picked,
                                     topic="prototyping", layer=layer))


@pytest.mark.usefixtures("isolated")
def test_reflection_fails_closed_and_only_projects_choices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    with pytest.raises(ValueError, match="bubblewrap"):
        evaluate([])
    monkeypatch.undo()
    original = subprocess.run

    def inspect(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert "--unshare-all" in args and kwargs["env"] == {"LC_ALL": "C.UTF-8"}
        assert b"private" not in kwargs["input"] and not kwargs["shell"]
        return original(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", inspect)
    row = dict(id="x", choice="", basis="assignment", model="m", exposed=[], alternatives=[], context="private")
    assert evaluate([row]) is None


@pytest.mark.usefixtures("isolated")
def test_independent_evidence_and_retirement(ready: Path, store: dict[str, bytes]) -> None:
    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        frozen = rt.mmu.zone_a, rt.mmu.zone_b
        for basis in ("mandatory", "assignment", "pilot", "experience", "state", "self"):
            choice(rt, basis, basis=basis)
        assert not reflect(ledger)
        a = choice(rt, "one")
        first = reflect(ledger)[0]
        assert first["status"] == "open" and first["falsifier"]
        with pytest.raises(ValueError, match="already"):
            choice(rt, "one")
        b = choice(rt, "two")
        active = reflect(ledger)[0]
        assert active["status"] == "active" and not reflect(ledger)
        assert active["support"] == [a["id"], b["id"]] and active["previous"] == first["id"]
        ledger.focus("red")
        ledger.reindex()
        args = {"workbench": "red", "query": "prototyping"}
        assert "Personality" in memory.search(rt.db, rt.config, args)
        influenced = choice(rt, "three")
        assert active["id"] in influenced["exposed"]
        assert reflect(ledger)[0]["support"] == active["support"]
        assert frozen == (rt.mmu.zone_a, rt.mmu.zone_b)
        rt.mmu.rotate_epoch("after reflection")
        ledger.focus("red")
        c = choice(rt, "four", "build")
        weaker = reflect(ledger)[0]
        assert weaker["status"] == "weakened" and weaker["contrary"] == [c["id"]]
        choice(rt, "five", "build")
        retired = reflect(ledger)[0]
        assert retired["status"] == "retired" and retired["previous"] == weaker["id"]
        with pytest.raises(ValueError, match="Refresh"):
            memory.search(rt.db, rt.config, args)
        ledger.reindex()
        assert "Personality" not in memory.search(rt.db, rt.config, args)
        rows = memory.read_history(ready, rt.db.conn)
        assert not current(rows)
        assert current(rows, active["at"]) == [active]
        assert rt.db.conn.execute("SELECT COUNT(*) FROM proc_table").fetchone()[0] == 0
    vault = Vault(ready)
    assert vault.backup()[0]["integrity"] and vault.drill("disk")["restored"]


@pytest.mark.usefixtures("isolated")
def test_model_change_and_relationship_are_not_personality(ready: Path) -> None:
    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        choice(rt, "one")
        choice(rt, "two", layer="Relationship")
        versions = reflect(ledger)
        assert len(versions) == 2 and all(r["status"] == "open" for r in versions)
        rt.db.model = "different/engine"
        choice(rt, "three")
        fresh = reflect(ledger)[0]
        assert fresh["status"] == "open" and "New model" in fresh["reason"]
        choice(rt, "four")
        assert reflect(ledger)[0]["status"] == "active"
        text = ledger.path.read_text().splitlines()
        item = json.loads(text[-1])
        item["links"] = ["missing"]
        ledger.path.write_text("\n".join([*text[:-1], json.dumps(item)]))
        with pytest.raises(ValueError, match="link"):
            memory.read_history(ready, rt.db.conn)


@pytest.mark.usefixtures("isolated")
def test_joint_reflection_is_not_approval_or_execution(
    ready: Path, tmp_path: Path, store: dict[str, bytes],
) -> None:
    from scripts import capsule, continuity
    from toolbox.reflection import questions, respond

    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        fixed = {name: (ready / name).read_bytes() for name in (
            "kernel.toml", "identity/SOUL.md", "identity/USER.md", "global/state.md", "runtime/active_epoch.json")}
        choice(rt, "one")
        version = reflect(ledger)[0]
        thread = questions(memory.read_history(ready, rt.db.conn))[0]
        assert thread["messages"][0]["links"] == [version["id"]]
        key = thread["id"]
        with pytest.raises(ValueError, match="approval"):
            respond(ledger, key, "approve")
        respond(ledger, key, "talk")
        view = respond(ledger, key, "view", "I disagree; the deadline explains that choice.")
        respond(ledger, key, "defer")
        assert not current(memory.read_history(ready, rt.db.conn))
        assert not reflect(ledger)
        choice(rt, "two")
        assert reflect(ledger)[0]["status"] == "active"
        active = questions(memory.read_history(ready, rt.db.conn))[0]
        assert active["status"] == "revisit" and view in active["messages"]
        assert not rt.db.claim_pending_inbox() and not rt.db.running_process_summaries()
        assert fixed == {name: (ready / name).read_bytes() for name in fixed}
    vault = Vault(ready)
    receipt = vault.backup()[0]
    capsule.process(tmp_path / "disk" / (receipt["id"] + ".cms"), tmp_path / "open", vault.key,
                    receipt["sha256"], pack=False)
    continuity.restore(tmp_path / "open/snapshot", tmp_path / "roundtrip")
    restored = tmp_path / "roundtrip/home"
    from agentos.db import KernelDB
    with KernelDB(restored / continuity.DB) as db:
        assert questions(memory.read_history(restored, db.conn)) == [active]


def test_pure_evaluation_excludes_tainted_sources_without_a_subprocess() -> None:
    from toolbox.reflect import evaluate as assess

    valid = dict(id="one", choice="A", basis="choice", alternatives=["A", "B"], model="m", exposed=[])
    neutral = [dict(valid, id=b, basis=b) for b in ("assignment", "state", "pilot", "mandatory", "self")]
    assert assess(neutral) is None
    single = assess([valid, *neutral, dict(valid, id="shown", exposed=["prior"])])
    assert single and single["status"] == "open" and single["support"] == ["one"]
    active = assess([valid, dict(valid, id="second")])
    assert active and active["status"] == "active"


def test_cannot_restore_an_observation_with_missing_support(ready: Path, tmp_path: Path) -> None:
    from scripts.continuity import snapshot

    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        item = choice(rt, "one")
        version = dict(kind="version", id="a"*24, scope=item["scope"], topic=item["topic"], at=item["at"],
                       layer=item["layer"], model=item["model"], previous=None, links=[item["id"]],
                       support=["lost"], contrary=[])
        with ledger.path.open("a") as out:
            out.write(json.dumps(version) + "\n")
    with pytest.raises(ValueError, match="version links"):
        snapshot(ready, tmp_path / "broken", ())
    assert not (tmp_path / "broken").exists()


def test_stronger_independent_alternative_can_replace_a_retired_hypothesis(
    ready: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from toolbox.reflect import evaluate as assess
    from toolbox.reflection import questions

    monkeypatch.setattr("toolbox.reflection.evaluate", assess)
    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        initial = [choice(rt, str(i))["id"] for i in range(2)]
        first = reflect(ledger)[0]
        opposing = [choice(rt, str(i), "build")["id"] for i in range(2, 4)]
        retired = reflect(ledger)[0]
        assert retired["status"] == "retired" and retired["previous"] == first["id"]
        choice(rt, "ordered", "build", basis="mandatory")
        assert reflect(ledger)[0]["status"] == "retired"
        opposing.append(choice(rt, "another", "build")["id"])
        revised = reflect(ledger)[0]
        assert revised["choice"] == "build" and revised["support"] == opposing
        assert revised["contrary"] == initial and "Replaced" in revised["reason"]
        assert revised["status"] == "weakened"
        rows = memory.read_history(ready, rt.db.conn)
        assert current(rows) == [revised] and current(rows, first["at"]) == [first]
        assert not current(rows, retired["at"])
        assert questions(rows)[0]["status"] == "revisit"
        ledger.reindex()
        ledger.focus("red")
        text = memory.search(rt.db, rt.config, {"query": "prototyping", "workbench": "red"})
        assert revised["claim"] in text and first["claim"] not in text
