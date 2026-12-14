"""One more independent assessment is not permission to integrate."""
from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_forge_evidence import SCOPE, freeze
from test_forge_evidence import work as work
from test_forge_pairing import DEV, REV, decide

from scripts.forge import runner
from scripts.forge.arbitration import Challenge, Opinion, arbitrate
from scripts.forge.pairing import Budget, Route
from scripts.forge.protocol import Turn, Window
from scripts.forge.reservations import Ledger
from scripts.forge.review import REQUEST, Attempt, Client, Outcome
from scripts.forge.workspace import Workspace

THIRD = Route("third", "gamma", "other", "third", True)
WINDOW = Window("daily", "day", "fixture", 100, 200, 4, "count")
CLAIMS = Challenge("src/main.py", "Return 42", "Value differs", "Check the new assignment")


@pytest.mark.parametrize("decision", ["upheld", "dismissed", "inconclusive", "stale", "timeout", "wrong-model"])
def test_one_fresh_blind_opinion_or_operator_stop(
    tmp_path: Path, work: Workspace, monkeypatch: pytest.MonkeyPatch, decision: str,
) -> None:
    seen: list[dict[str, Any]] = []

    def fake(argv: list[str], *, role: str, workspace: runner.Tree, deadline: float) -> runner.Result:
        if role == "check":
            return runner.Result(0, b"1 passed in 0.02s", b"")
        assert role == "reviewer" and set(workspace) == {REQUEST}
        payload = json.loads(workspace[REQUEST].data)
        assert payload["challenge"]["counterclaim"] and payload["packet"]["changes"]
        assert "unseen-" not in str(payload)
        seen.append(payload)
        if decision == "timeout":
            raise runner.RunError("deadline")
        return runner.Result(0, json.dumps({"decision": "upheld" if decision in ("stale", "wrong-model") else decision,
                                            "digest": "old" if decision == "stale" else payload["digest"],
                                            "summary": "The assignment is decisive."}).encode(), b"")

    monkeypatch.setattr(runner, "run", fake)
    digest = freeze(work).digest
    result = Outcome("operator", "disputed", (
        Attempt.bound(1, "developer", DEV, digest, "checked", 10),
        Attempt.bound(1, "reviewer", REV, digest, "dispute", 5),
    ), run=work.run_id)
    model = "unexpected" if decision == "wrong-model" else THIRD.model
    client = Client(lambda _: ["fake"], lambda raw: Turn("third", "new", raw.decode(), None, model, None, 2))

    def resolve(route: Route | None = THIRD, window: Window = WINDOW, *, dispute: Outcome = result) -> Opinion:
        original = decide(REV).pair
        assert original
        return arbitrate(work, SCOPE, dispute, CLAIMS, original=original, arbiter=route, client=client,
                         ledger=Ledger(tmp_path / ("ledger" if window == WINDOW else "low"), slots=1),
                         pools={"third": (window,)},
                         budgets={("third", "daily"): Budget("count", 0, 2, 1, 1)}, max_age=5,
                         clock=lambda: 101, deadline=time.monotonic() + 15)

    for i in range(2):
        attempts = list(result.attempts)
        attempts[i] = replace(attempts[i], pool="other")
        assert resolve(dispute=replace(result, attempts=tuple(attempts))).status == "operator"
    assert resolve(None).status == "operator"
    assert resolve(dispute=replace(result, run="other")).status == "operator"
    assert resolve(replace(THIRD, family="alpha")).status == "operator"
    assert resolve(replace(THIRD, family=" BETA ")).status == "operator"
    assert resolve(replace(THIRD, runner=" Pi ")).status == "operator"
    assert resolve(replace(THIRD, pool="shared")).status == "operator"
    assert resolve(window=replace(WINDOW, remaining=3)).status == "operator"
    assert not seen
    opinion = resolve()
    if decision in ("upheld", "dismissed"):
        assert opinion == Opinion(decision, CLAIMS.criterion, "The assignment is decisive.", digest)
    else:
        assert opinion.status == "operator"
    assert resolve().status == "operator" and len(seen) == 1
    assert result.status == "operator" and not result.digest
    assert not Ledger(tmp_path / "ledger", slots=1).pending()
