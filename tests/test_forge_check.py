"""No live clients: one subscription has an exhausted week but a full short window."""
from __future__ import annotations

import json
from typing import Any

import pytest
from test_forge_codex import catalog, reading

from scripts.forge import check


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("scripts.forge.check.time.time", lambda: 120)
    monkeypatch.setattr("scripts.forge.check.shutil.which", lambda name: name)
    calls = []

    def observe(source: str) -> tuple[object, dict[str, Any]]:
        assert source not in calls
        calls.append(source)
        if source == "codex":
            return json.loads(catalog()), json.loads(reading())
        assert source == "agy"

        def window(key: str, left: float) -> dict[str, Any]:
            return dict(id=key, window="hour", remaining_fraction=left, reset_time="2030-01-01T00:00:00Z")

        groups = [{"buckets": [window("short", 1), window("weekly", 0.001)]},
                  {"buckets": [window("alternate", 0.17)]}]
        return "first  First\nsecond  Second", {"status": "SUCCESS", "command": {
            "name": "usage", "data": {"groups": groups}}}

    monkeypatch.setattr(check, "observe", observe)
    budget = dict(unit="percent", development=4, review=2, review_headroom=1, operator_reserve=5)
    common = dict(authorized=True, verified=True)
    return {
        "pools": {key: dict(source="codex" if key == "normal" else "agy", bucket=key, budget=budget)
                  for key in ("normal", "short", "alternate")},
        "routes": [
            dict(common, runner="codex", role="developer", model="test-v1", pool="normal", family="a"),
            dict(common, runner="agy", role="reviewer", model="first", pool="short", family="b"),
            dict(common, runner="agy", role="reviewer", model="second", pool="alternate", family="c"),
        ],
    }


def test_suggest_funded_fallback(policy: dict[str, Any]) -> None:
    state, decision = check.check(policy)
    assert decision.pair and decision.pair.reviewer.model == "second"
    assert state.state["short"] == "insufficient budget"
    assert "private" not in json.dumps(state.report())


@pytest.mark.parametrize("change", [{"family": "a"}, {"verified": False}, {"authorized": False}, {"pool": "normal"}])
def test_no_unsafe_fallback(policy: dict[str, Any], change: dict[str, Any]) -> None:
    policy["routes"][-1].update(change)
    assert not check.check(policy)[1].pair


def test_missing_cli_never_uses_saved_capacity(policy: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(source: str) -> None:
        raise TimeoutError

    monkeypatch.setattr(check, "observe", unavailable)
    state, decision = check.check(policy)
    assert not decision.pair and not state.capacity
