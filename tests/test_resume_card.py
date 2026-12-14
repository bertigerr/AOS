"""One local, interrupted review: source, evidence, output, receipt and acceptance stay distinct."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_recovery_contract import OK, authorize
from test_service import service_home

from agentos import artifacts, meter
from agentos.config import KernelConfig
from agentos.daemon import ContextDenied, KernelRuntime
from agentos.db import KernelDB
from agentos_adapters import tasks
from scripts import continuity

DRAFT = """import hashlib
from pathlib import Path
lines = []
for name in ("before.txt", "after.txt"):
    raw = Path(name).read_bytes()
    lines.append(f"{name}|{hashlib.sha256(raw).hexdigest()}|1|1|{raw.decode().splitlines()[0]}")
Path("draft.md").write_text("\\n".join(lines)+"\\n")
Path("notes.txt").write_text("local-only annotation")
Path("neighbor.txt").write_text("not approved")
print("Draft: draft.md. Open: who reviews?")
"""
VERIFY = """import hashlib
from pathlib import Path
evidence = Path("draft.md").read_text().splitlines()
assert len(evidence) == 2
for name, row in zip(("before.txt", "after.txt"), evidence, strict=True):
    label, sha, start, end, quote = row.split("|")
    data = Path(name).read_bytes()
    assert label == name and sha == hashlib.sha256(data).hexdigest()
    assert start == end == "1" and quote == data.decode().splitlines()[0]
assert [s.split("|")[-1] for s in evidence] == ["limit=12", "limit=15"]
print("Changed limit: 12 -> 15")
"""


def test_resume_local_review(tmp_path: Path) -> None:
    home = service_home(tmp_path)
    wb, config = tmp_path / "wb", home / "kernel.toml"
    (tmp_path / "harness.py").write_text(DRAFT)
    (wb / "verify.py").write_text(VERIFY)
    with (wb / "workbench.toml").open("a") as f:
        f.write(f'\n[verification]\nverifier_cmd="{sys.executable} verify.py"\n')
    with config.open("a") as f:
        f.write('\n[outputs.local]\nportable=["draft.md"]\nlocal=["notes.txt"]\n')
    before, after = wb / "before.txt", wb / "after.txt"
    before.write_text("limit=10\nreviewer=unknown\n")
    goal = "Compare both documents, leave reviewer open. Do not send."
    model = _ScriptedLLM([OK, OK])
    with KernelRuntime.open(home, llm=model) as rt:
        db, cfg = rt.db, rt.config
        eid = rt.enqueue_user_message(goal)
        db.claim_pending_inbox(event_id=eid)
        task = f"input-{eid}"
        first_run = db.start_run(task, eid)
        db.append_ui_log(sender="user", channel="cli", epoch_id=1, content=goal, event_id=eid)
        rt.mmu.append_user_turn(goal, event_id=eid)
        tasks.record(db, cfg, task, dict(kind="card", scope="local", goal=goal, criterion="verified line ranges",
                                         status="blocked", blocker="after.txt unavailable", resume_when="file provided",
                                         question="who reviews?", next_step="wait for the missing version"))
        obs = dict(kind="observation", source="before.txt", first=1, last=1)
        tasks.record(db, cfg, task, obs)
        with pytest.raises(ValueError, match="not found"):
            tasks.record(db, cfg, task, {**obs, "source": "after.txt"})
        tasks.record(db, cfg, task, dict(kind="decision", body="local only", source="instruction", version=str(eid)))
        card = tasks.view(db, cfg, task)
        assert card["card"]["status"] == "blocked" and not model.requests
        old, decision = card["current"]
        assert old["body"] == "limit=10" and old["version"] == hashlib.sha256(before.read_bytes()).hexdigest()
        with pytest.raises(ValueError, match="authorized"):
            tasks.record(db, cfg, task, dict(kind="external", source="instruction", version="2", body="send",
                                             replaces=decision["id"]))
    with KernelRuntime.open(home, llm=model) as rt:
        db, cfg = rt.db, rt.config
        assert tasks.view(db, cfg, None)["open"][0]["task"] == task
        assert rt.process_next_turn(event_id=eid)
        assert repr(model.requests[0]).count(goal) == 1
        assert len(db.recent_ui_log()) == 2 and rt.run_id != first_run
        resumed = tasks.view(db, cfg, task)
        assert resumed["current"] == [old, decision] and len(resumed["runs"]) == 2
        rt.handle_user_message(goal)
        assert db.conn.execute("SELECT COUNT(DISTINCT task_id) FROM runs").fetchone()[0] == 2
        after.write_text("limit=15\nreviewer=unknown\n")
        before.write_text("limit=12\nreviewer=unknown\n")
        tasks.record(db, cfg, task, {**obs, "replaces": old["id"]})
        tasks.record(db, cfg, task, {**obs, "source": "after.txt"})
        rt.mmu.rotate_epoch("Local comparison pending")
    config.write_text(config.read_text().replace("claude-sonnet-4-5", "replacement"))
    with KernelRuntime.open(home, llm=model) as rt:
        db, cfg = rt.db, rt.config
        with pytest.raises(ContextDenied):
            rt.handle_user_message("must not reach replacement")
        assert len(model.requests) == 2
        authorize(rt)
        rt.check_recipient()
        assert tasks.view(db, cfg, task)["card"]["question"] == "who reviews?"
        worker = rt.procmgr.spawn(workbench_id="local", brief_text=goal, parent_epoch=rt.mmu.epoch_id,
                                   parent_run=resumed["runs"][-1]["id"])
        assert rt.procmgr.wait(worker)
        assert db.conn.execute("SELECT state FROM proc_table WHERE pid=?", (worker,)).fetchone()[0] == "DONE"
        tasks.record(db, cfg, task, dict(kind="card", status="review", blocker="", resume_when="",
                                         next_step="review draft locally; resolve reviewer"))
        result = tasks.view(db, cfg, task)
        assert result["current"][0] == decision
        assert [x["body"] for x in result["current"][1:]] == ["limit=12", "limit=15"]
        assert result["current"][1]["version"] != old["version"]
        model_op = next(r["id"] for r in result["operations"] if r["kind"] == "model")
        meter.settle(db, model_op, actual=9, receipt="local-simulation")
        assert not db.conn.execute("SELECT 1 FROM deliveries WHERE target LIKE '%telegram%'").fetchone()
        path = home / "runtime/tasks" / worker
        assert "Changed limit: 12 -> 15" in (path / "result.md").read_text()
        shutil.rmtree(path / "work")
        original = (home / result["artifacts"][0]["path"]).read_bytes()
        assert len(result["artifacts"]) == 2 and all(r["verification"] == "verified" for r in result["artifacts"])
    saved, recovered = tmp_path / "snapshot", tmp_path / "copy"
    continuity.snapshot(home, saved, [])
    assert not list(saved.rglob("neighbor.txt")) and not list(saved.rglob("notes.txt"))
    continuity.restore(saved, recovered)
    new = recovered / "home"
    with KernelDB(new / continuity.DB, initialize=False) as db:
        result = tasks.view(db, KernelConfig.load(new), task)
        assert result["card"]["accepted_hash"] is None and result["card"]["question"] == "who reviews?"
        assert result["card"]["goal"] == goal and result["delivery"] == []
        assert result["confirmed_micros"] == 9 and result["unknown"] >= 1
        files = {f["name"]: f for f in result["artifacts"]}
        assert files["notes.txt"]["path"] is None and "Source only" in files["notes.txt"]["restore"]
        restored = new / files["draft.md"]["path"]
        assert restored.read_bytes() == original
        assert files["draft.md"]["sha"] == hashlib.sha256(original).hexdigest()
        for row, ground in zip(original.decode().splitlines(), result["current"][1:], strict=True):
            source, sha, start, end, fact = row.split("|")
            assert (source, sha, int(start), int(end), fact) == (
                ground["source"], ground["version"], ground["first_line"], ground["last_line"], ground["body"])
            assert (wb / source).read_text().splitlines()[int(start)-1:int(end)] == [fact]
        print("local-review", json.dumps(result, sort_keys=True))
    next(saved.rglob("draft.md")).write_text("corrupted")
    with pytest.raises(ValueError):
        continuity.restore(saved, tmp_path / "bad")


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "binary", "executable", "oversize"])
def test_output_boundary(tmp_path: Path, kind: str) -> None:
    source, output = tmp_path / "original", tmp_path / "draft.md"
    source.write_text("outside")
    if kind == "symlink":
        output.symlink_to(source)
    elif kind == "hardlink":
        output.hardlink_to(source)
    else:
        output.write_bytes({"executable": b"data", "binary": b"x\0y", "oversize": b"x" * 1048577}[kind])
        if kind == "executable":
            output.chmod(0o700)
    with pytest.raises(ValueError):
        artifacts.read(output)
