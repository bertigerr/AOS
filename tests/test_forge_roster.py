"""Model discovery and quota status are local observations, not live calls."""
from __future__ import annotations

import json
import sys
from typing import Any

import pytest
from test_forge_codex import catalog, reading

from scripts.forge import roster
from scripts.forge.pairing import Budget, plan


def snapshot() -> dict[str, Any]:
    common = {"pool": "shared", "authorized": True, "verified": True}
    return {
        "catalogs": {
            "pi": "provider model context max-out thinking images\nlocal sample 90K 8K yes no",
            "agy": "test-beta    Display name",
            "codex": json.loads(catalog()),
        },
        "max_age": 30,
        "routes": [
            dict(common, runner="pi", provider="local", family="alpha", model="sample", effort="low", efforts=["low"]),
            dict(common, runner="agy", family="beta", model="test-beta"),
            dict(common, runner="codex", family="gamma", model="test-v1", pool="main", effort="special"),
        ],
        "pools": {
            "shared": {"source": "agy", "bucket": "common", "observed": 100,
                       "data": {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
                           {"name": "private", "buckets": [
                               {"id": "common", "window": "5h", "remaining_amount": 50,
                                "reset_time": "2030-01-01T00:00:00Z"},
                               {"id": "week", "window": "weekly", "remaining_fraction": 0.55,
                                "reset_time": "2030-01-06T00:00:00Z"},
                           ]},
                       ]}}}},
            "main": {"source": "codex", "bucket": "normal", "observed": 110, "data": json.loads(reading())},
        },
        "local_tokens": {"pi": 101, "codex": 112},
    }


def inspect(data: dict[str, Any], now: int = 120) -> roster.Roster:
    return roster.inspect(json.dumps(data).encode(), now=now, installed=frozenset(roster.RUNNERS))


def test_authorized_roster_groups_windows_and_redacts_irrelevant_fields() -> None:
    result = inspect(snapshot())
    report = result.report()
    assert len(report["catalog"]) == 3 and all(r["available"] for r in report["routes"])
    assert report["routes"][0]["provider"] == "local" and report["routes"][0]["family"] == "alpha"
    assert report["routes"][0]["pool"] == report["routes"][1]["pool"] == "shared"
    assert len(report["pools"]) == 2 and len(result.capacity["shared"]) == 2
    assert report["local_tokens"] == {"pi": 101, "codex": 112}
    assert report["pools"]["main"]["windows"][0] == {
        "key": "normal:primary", "window": "300m", "source": "account/rateLimits/read", "observed": 110,
        "reset": 200, "unit": "percent", "remaining": 9, "fresh": True, "floor": 3,
    }
    assert "private" not in json.dumps(report) + result.text()
    assert "reset=200" in result.text() and "agy usage --json" in result.text()


def test_stale_data_unknown_limits_and_login_failure_never_authorize() -> None:
    data = snapshot()
    assert inspect(data, now=145).capacity == {}
    data["pools"]["main"]["data"] = {"error": {"message": "private auth failure"}}
    data["pools"]["shared"]["data"] = {"status": "ERROR", "credits": 5}
    result = inspect(data)
    assert not result.capacity and not any(r["available"] for r in result.report()["routes"])
    assert "private" not in result.text()
    data["catalogs"]["agy"] = "Error: Please sign in"
    assert not inspect(data).routes[1].verified
    assert inspect({"local_tokens": {"pi": 100}}).capacity == {}


def test_missing_binary_ambiguous_alias_or_effort_and_unauthorized_provider() -> None:
    data = snapshot()
    result = roster.inspect(json.dumps(data).encode(), now=120, installed=frozenset({"codex"}))
    assert [r.verified for r in result.routes] == [False, False, True]
    changes: dict[str, Any]
    for changes in ({"verified": False}, {"authorized": False}, {"family": "auto"}, {"model": "alias"},
                    {"provider": "wrong"}, {"efforts": []}):
        data = snapshot()
        data["routes"][0].update(changes)
        assert not inspect(data).routes[0].verified
    data = snapshot()
    data["routes"].append(dict(data["routes"][1], family="alias"))
    data["routes"][2]["effort"] = "unsupported"
    assert [r.verified for r in inspect(data).routes] == [True, False, False, False]


def test_two_names_for_the_same_quota_are_not_extra_capacity() -> None:
    data = snapshot()
    data["pools"]["copy"] = dict(data["pools"]["shared"], bucket="week")
    result = inspect(data)
    assert result.capacity.keys() == {"main"}
    assert result.state["shared"] == result.state["copy"] == "duplicate pool"


def test_headroom_floor_survives_wiring_to_planner() -> None:
    result = inspect(snapshot())
    budgets = {(pool, w.key): Budget(w.unit or "", 7, 1, 0, 0)
               for pool, windows in result.capacity.items() for w in windows}
    decision = plan(result.routes[2:], result.routes[:1], result.capacity, budgets, now=120, max_age=30)
    assert decision.pair is None  # 9 remaining - 7 expected < 3 floor, even with no extra operator reserve.


def test_default_cli_offline(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "argv", ["roster", "--json"])
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: pytest.fail("unexpected process"))
    roster.main()
    report = json.loads(capsys.readouterr().out)
    assert not any(report["installed"].values()) and not report["pools"]
