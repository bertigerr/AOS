"""Independent decision audit handoffs, including a complete offline CLI round trip."""
from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from scripts.forge import __main__ as cli
from scripts.forge import audit, protocol, runner


def start(root: Path) -> audit.Row:
    audit.initialize(root)
    audit.publish(root / "brief.json", json.dumps(dict.fromkeys(audit.BRIEF, "fixture")))
    for name in ("log.txt", "copy.txt"):
        audit.publish(root / "sources" / name, "identical evidence")
    return audit.begin(root)


def answer(state: audit.Row, role: str) -> audit.Row:
    _, row = audit.packet(state, role)
    if audit.phase(state) == "initial":
        row.update(summary="first " + role, limitations="synthetic")
        card = row["findings"][0]
        card.update(dict.fromkeys(audit.CARD, "check"))
        card.update(kind="defect", basis="code", sources=["log.txt" if role == "engineer" else "copy.txt"])
    elif audit.phase(state) == "cross":
        row.update(challenge="other cause", check="compare", revision="unknown")
    else:
        row.update(decision="defer", deferred="pilot", unknown="deployment", shared_assumption="same file")
        row["groups"][0].update(ids=sorted(audit.cards(state)), verdict="disputed", reason="one log", next="verify")
    return row


def test_blind_packets_cannot_observe_prior_responses_or_aliases(tmp_path: Path) -> None:
    state = start(tmp_path / "case")
    before = audit.packet(state, "architect")
    first = answer(state, "engineer")
    with pytest.raises(audit.AuditError, match="packet"):
        audit.submit(state, "operator", first, "first")
    audit.submit(state, "engineer", first, "private-alias")
    assert before == audit.packet(state, "architect")
    assert "private-alias" not in before[0] and "first engineer" not in before[0]
    with pytest.raises(audit.AuditError, match="pending"):
        audit.submit(state, "engineer", first, "other")
    with pytest.raises(audit.AuditError, match="pending"):
        audit.packet(state, "editor")
    other = start(tmp_path / "copy")
    with pytest.raises(audit.AuditError, match="packet"):
        audit.submit(other, "engineer", first, "private-alias")
    for role in audit.pending(state):
        audit.submit(state, role, answer(state, role), role)
    cross, _ = audit.packet(state, "operator")
    assert "first engineer" in cross and "private-alias" not in cross
    with pytest.raises(audit.AuditError, match="same"):
        audit.submit(state, "engineer", answer(state, "engineer"), "other")
    with pytest.raises(audit.AuditError, match="packet"):
        audit.submit(state, "engineer", first, "private-alias")


@pytest.mark.parametrize("bad", [{"sources": ["missing"]}, {"sources": []}, {"sources": ["log.txt", "log.txt"]},
                                 {"false_success": ""}, {"false_failure": 1}, {"basis": "guess"}, {"extra": "x"}])
def test_bad_finding_is_not_recorded(tmp_path: Path, bad: dict[str, Any]) -> None:
    state = start(tmp_path / "case")
    row = answer(state, "engineer")
    row["findings"][0].update(bad)
    with pytest.raises(audit.AuditError):
        audit.submit(state, "engineer", row, "a")
    assert not state["authors"] and not state["initial"]


def test_synthesis_covers_exactly_the_accepted_ids(tmp_path: Path) -> None:
    state = start(tmp_path / "case")
    for role in audit.ROLES:
        row = answer(state, role)
        row["findings"][0].update(basis="hypothesis", sources=[])
        if role == "engineer":
            row["findings"] = []
        audit.submit(state, role, row, role)
    for role in audit.ROLES:
        audit.submit(state, role, answer(state, role), role)
    editor = answer(state, "editor")
    for change in ({"ids": ["operator-1"]}, {"ids": ["operator-1", "operator-1"]}, {"ids": ["unknown"]},
                   {"verdict": "supported"}, {"verdict": "approved"}):
        bad = deepcopy(editor)
        bad["groups"][0].update(change)
        with pytest.raises(audit.AuditError):
            audit.submit(state, "editor", bad, None)
    with pytest.raises(audit.AuditError):
        audit.submit(state, "editor", dict(editor, actions=["x"] * 4), None)
    audit.submit(state, "editor", editor, None)
    assert "disputed" in audit.report(state)


def test_secrets_and_unsafe_sources_rejected(tmp_path: Path) -> None:
    root = tmp_path / "case"
    start(root)
    (root / "sources/.env").write_text("do not display")
    with pytest.raises(runner.RunError):
        audit.capture(root)
    (root / "sources/.env").unlink()
    (root / "sources/link").symlink_to(root / "brief.json")
    with pytest.raises(runner.RunError):
        audit.capture(root)
    with pytest.raises(protocol.ProtocolError):
        protocol.parse(b'{"packet":"abc","packet":"abc"}')


def test_cli_resume_synthesis_and_operator_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "case"
    source = root / "sources/log.txt"
    reply = root / "reply.json"

    def run(action: str, *args: str, code: int = 0) -> audit.Row:
        monkeypatch.setattr(sys, "argv", ["forge", "audit", action, str(root), *args])
        assert cli.main() == code
        return protocol.parse(capsys.readouterr().out.encode())

    assert run("init")["phase"] == "draft"
    audit.publish(root / "brief.json", json.dumps(dict.fromkeys(audit.BRIEF, "case")))
    audit.publish(source, "same")
    audit.publish(root / "sources/copy.txt", "same")
    assert run("start")["phase"] == "initial"
    run("start", code=2)
    assert (root / "state.json").stat().st_mode & 0o777 == 0o600
    initial = (root / "initial-engineer.txt").read_bytes()
    (root / "initial-engineer.txt").unlink()
    run("status")
    assert (root / "initial-engineer.txt").read_bytes() == initial
    audit.publish(reply, json.dumps(answer(audit.load(root), "engineer")))
    audit.publish(source, "changed")
    assert "changed" in run("submit", "engineer", str(reply), "--by", "a", code=2)["reason"]
    audit.publish(source, "same")
    run("stats", code=2)
    for phase in ("initial", "cross", "synthesis"):
        for role in audit.pending(audit.load(root)):
            state = audit.load(root)
            assert audit.phase(state) == phase
            row = answer(state, role)
            audit.publish(reply, json.dumps(row))
            extra = [] if role == "editor" else ["--by", "auditor-" + role]
            run("submit", role, str(reply), *extra)
    report = (root / "report.md").read_text()
    assert "disputed" in report and "хешей источников в группе — 1" in report
    for _ in range(2):
        run("feedback", "operator-1", "refuted", "--reason", "overclaim", "--note", "wrong")
    run("feedback", "operator-1", "confirmed", "--reason", "verified", "--note", "different", code=2)
    run("feedback", "miss-a", "missed", "--reason", "scope", "--note", "omission")
    totals = run("stats")
    assert totals["reported_misses"] == 1
    assert totals["by_reviewer_and_role"]["auditor-engineer"]["engineer"]["pending"] == 1
    assert totals["by_reviewer_and_role"]["auditor-operator"]["operator"]["reason.overclaim"] == 1
    run("stats", str(root), code=2)
    audit.publish(root / "state.json", '{"data":{"version":1}}')
    run("status", code=2)


def test_demo_separate_from_real_measurements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "demo"
    monkeypatch.setattr(sys, "argv", ["forge", "audit", "demo", str(root)])
    assert cli.main() == 0
    assert "Учебный пример" in (root / "report.md").read_text()
    state = audit.load(root)
    assert audit.stats([state])["demo"]
    with pytest.raises(audit.AuditError, match="fixtures"):
        audit.stats([state, dict(state, id="other", demo=False)])
    assert cli.main() == 2


def test_case_can_live_under_home_but_never_in_git_or_beads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".beads").mkdir()
    (tmp_path / "project").mkdir()
    (tmp_path / "project/.git").write_text("gitdir: elsewhere")
    (tmp_path / "tracker/.beads").mkdir(parents=True)
    for name in (".beads/x", "project/x", "tracker/x", "project/.git/x", "private"):
        root = tmp_path / name
        monkeypatch.setattr(sys, "argv", ["forge", "audit", "init", str(root)])
        assert cli.main() == (0 if name == "private" else 2)
        assert root.exists() == (name == "private")


def test_no_findings_does_not_force_a_defect_or_automatically_approve(tmp_path: Path) -> None:
    state = start(tmp_path / "case")
    for role in audit.ROLES:
        row = dict(answer(state, role), findings=[])
        audit.submit(state, role, row, role)
    for role in audit.ROLES:
        audit.submit(state, role, answer(state, role), role)
    audit.submit(state, "editor", dict(answer(state, "editor"), groups=[]), None)
    assert "Карточек 0, групп 0" in audit.report(state)
    assert "defer" in audit.report(state)
    assert audit.stats([state])["by_reviewer_and_role"]["engineer"]["engineer"] == {"audits": 1}
