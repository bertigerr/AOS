"""Synthetic prices, deterministic clocks, no API or subscription."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE
from test_service import service_home

from entity import meter
from entity.config import init_agentos_home
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.model import LLMRequest, LLMResponse, UsageStats

TARIFF: dict[str, Any] = dict(strict=True, price="fixed", per_call_micros=80, daily_micros=100,
                              timezone="Europe/Moscow")


def intent(db: KernelDB, task: str = "job") -> int:
    return db.intent(db.start_run(task), "call", "brief", "mock", "text")


def test_atomic_limits_clock_and_unknown_receipt(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    moment = datetime(2026, 1, 1, 20, 59, tzinfo=UTC)
    with KernelDB(path):
        pass
    barrier = Barrier(2)

    def reserve() -> int:
        with KernelDB(path, initialize=False) as db:
            op = intent(db)
            barrier.wait(timeout=10)
            try:
                meter.reserve(db, op, TARIFF, "mock", now=moment)
            except meter.BudgetError:
                return 0
            assert not db.conn.in_transaction
            meter.dispatch(db, op)
            return op

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = list(pool.map(lambda _: reserve(), range(2)))
    assert calls.count(0) == 1
    winner = max(calls)
    with KernelDB(path) as db:
        db.recover()
        today = meter.summary(db.conn, TARIFF, moment)
        assert today["remaining_micros"] == 20 and today["outstanding"][0]["state"] == "held"
        assert today["day"] == "2026-01-01"
        with pytest.raises(meter.BudgetError):
            meter.cancel(db, winner)
        tomorrow = meter.summary(db.conn, TARIFF, moment + timedelta(minutes=2))
        assert tomorrow["day"] == "2026-01-02" and tomorrow["remaining_micros"] == 100
        assert tomorrow["outstanding"] == today["outstanding"]
        with pytest.raises(meter.BudgetError):
            meter.reserve(db, intent(db), {**TARIFF, "task_micros": 90}, "mock", now=moment + timedelta(days=1))
        for _ in range(2):
            meter.settle(db, winner, actual=60, receipt="receipt-1")
        with pytest.raises(meter.BudgetError):
            meter.settle(db, winner, actual=50, receipt="receipt-1")
        assert meter.summary(db.conn, TARIFF, moment)["remaining_micros"] == 40
        for amount in (40, 1, 1):
            op = intent(db)
            if amount == 1:
                with pytest.raises(meter.BudgetError):
                    meter.reserve(db, op, {**TARIFF, "per_call_micros": amount}, "mock", now=moment)
            else:
                meter.reserve(db, op, {**TARIFF, "per_call_micros": amount}, "mock", now=moment)
        assert [row[0] for row in db.conn.execute("SELECT level FROM budget_alerts ORDER BY level")] == [80, 100]


def test_denial_release_and_independent_units(tmp_path: Path) -> None:
    with KernelDB(tmp_path / "ledger") as db:
        for mode in ("unknown", "estimated"):
            with pytest.raises(meter.BudgetError):
                meter.reserve(db, intent(db), {**TARIFF, "price": mode}, "mock")
        with pytest.raises(meter.BudgetError):
            meter.reserve(db, intent(db), TARIFF, "mock", bounded=False)
        op = intent(db)
        meter.reserve(db, op, TARIFF, "mock")
        meter.cancel(db, op)
        with pytest.raises(meter.BudgetError):
            meter.cancel(db, op)
        assert meter.summary(db.conn, TARIFF)["remaining_micros"] == 100
        with pytest.raises(meter.BudgetError):
            meter.reserve(db, intent(db), {**TARIFF, "executor_micros": 50}, "mock")
        sub = intent(db)
        meter.reserve(db, sub, {}, "subscription", bounded=False)
        meter.dispatch(db, sub)
        meter.settle(db, sub, units=1, unit="requests")
        assert tuple(db.conn.execute("SELECT actual,units,unit FROM charges WHERE op=?", (sub,)).fetchone()) == (
            None, 1, "requests")
        est = intent(db)
        meter.reserve(db, est, dict(price="estimated", per_call_micros=50), "mock")
        meter.dispatch(db, est)
        meter.settle(db, est)
        assert meter.summary(db.conn, {})["by_price"] == {"estimated": 1, "unknown": 1}
        with pytest.raises(meter.BudgetError):
            meter.reserve(db, intent(db), TARIFF, "mock")


@pytest.mark.parametrize("price", ["unknown", "free"])
def test_native_worker_distinguishes_fifteen_tokens_and_free(tmp_path: Path, price: str) -> None:
    home = service_home(tmp_path)
    config = home / "kernel.toml"
    config.write_text(config.read_text().replace('price = "unknown"', f'price = "{price}"'))
    stats = UsageStats.compute(input_tokens=10, cached_tokens=2, output_tokens=5, context_window_tokens=10000)
    with KernelRuntime.open(home, llm=_ScriptedLLM([LLMResponse("local", (), stats)])) as rt:
        pid = rt.procmgr.spawn(workbench_id="local", brief_text="read", parent_epoch=1, profile_name="text_only")
        assert rt.procmgr.wait(pid)
        row = rt.db.conn.execute("SELECT state,tokens_used,cost_usd FROM proc_table WHERE pid=?", (pid,)).fetchone()
        assert row["state"] == "DONE" and row["tokens_used"] == 15
        assert row["cost_usd"] == (None if price == "unknown" else 0)
        summary = meter.summary(rt.db.conn, meter.policy(rt.config.home))
        assert summary["unknown"] == int(price == "unknown")
        assert summary["by_price"] == {price: 1}


def test_cache_total_only_requires_counters_on_token_receipts(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home
    with KernelRuntime.open(home) as rt:
        for unit, cached in [("tokens", 12), ("commands", None)]:
            op = intent(rt.db)
            meter.reserve(rt.db, op, {}, "mock")
            meter.dispatch(rt.db, op)
            meter.settle(rt.db, op, units=20, unit=unit, cached=cached)
        cached_sum = rt.db.conn.execute(
            "SELECT SUM(cached) FROM charges WHERE task='job' AND unit='tokens'"
        ).fetchone()[0]
        assert cached_sum == 12


def test_complete_history_not_dashboard_page(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home
    with KernelRuntime.open(home) as rt:
        for i in range(101):
            op = intent(rt.db, f"job-{i}")
            meter.reserve(rt.db, op, dict(price="fixed", per_call_micros=3), "mock")
            meter.dispatch(rt.db, op)
            meter.settle(rt.db, op, units=10)
    with KernelRuntime.open(home) as rt:
        summary = meter.summary(rt.db.conn, meter.policy(rt.config.home))
        assert summary["confirmed_micros"] == 303
        token_sum = rt.db.conn.execute("SELECT SUM(units) FROM charges WHERE unit='tokens'").fetchone()[0]
        assert token_sum == 1010


def test_strict_root_dispatch_no_write_lock_and_uncertain_debit(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home
    config = home / "kernel.toml"
    config.write_text(config.read_text().replace("strict = false", "strict = true"))
    seen = []

    class Timeout:
        def complete(self, request: LLMRequest) -> LLMResponse:
            with KernelDB(home / "runtime/kernel.sqlite", initialize=False) as other:
                other.conn.execute("BEGIN IMMEDIATE")
                seen.append(other.conn.execute("SELECT state FROM charges").fetchone()[0])
            raise TimeoutError("simulated network uncertainty")

    with KernelRuntime.open(home, llm=Timeout()) as rt:
        with pytest.raises(meter.BudgetError):
            rt.handle_user_message("not priced")
        assert not seen
        config.write_text(config.read_text().replace('price = "unknown"', 'price = "fixed"')
                          + "\nper_call_micros=80\ndaily_micros=100\n")
        with pytest.raises(TimeoutError):
            rt.handle_user_message("one")
    with KernelRuntime.open(home, llm=Timeout()) as rt:
        with pytest.raises(meter.BudgetError):
            rt.handle_user_message("two")
        assert seen == ["sent"]
        assert meter.summary(rt.db.conn, meter.policy(rt.config.home))["held_micros"] == 80


def test_reasoning_tokens_and_rate_table_metering_and_daily_cap(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "rate-node").home
    kpath = home / "kernel.toml"
    kpath.write_text(
        kpath.read_text(encoding="utf-8")
        .replace('provider = "anthropic"', 'provider = "gemini"')
        .replace('model = "claude-sonnet-4-5"', 'model = "gemini-4-hydrogen-medium"')
        .replace('price = "unknown"', 'price = "rate"\ndaily_micros = 30000')
        + '\n[budget.rates."gemini-4-hydrogen-medium"]\n'
        + "in_micros_per_1m = 1250000\ncached_micros_per_1m = 312500\n"
        + "out_micros_per_1m = 10000000\nreasoning_micros_per_1m = 10000000\n",
        encoding="utf-8",
    )
    # 1000 uncached in (1250) + 4000 cached (1250) + 500 out (5000) + 2000 reasoning (20000) = 27500 micros.
    usage = UsageStats.compute(
        input_tokens=5_000,
        cached_tokens=4_000,
        output_tokens=500,
        reasoning_tokens=2_000,
        context_window_tokens=1_000_000,
    )
    # Verify OpenAI vs Gemini reasoning billing semantics directly:
    rate_cfg = meter.policy(home)
    assert (
        meter.estimate_token_micros(
            rate_cfg,
            model="gemini-4-hydrogen-medium",
            provider="gemini",
            input_tokens=5_000,
            output_tokens=500,
            cached_tokens=4_000,
            reasoning_tokens=2_000,
        )
        == 27_500
    )
    assert (
        meter.estimate_token_micros(
            rate_cfg,
            model="gemini-4-hydrogen-medium",
            provider="openai_compat",
            input_tokens=5_000,
            output_tokens=2_500,
            cached_tokens=4_000,
            reasoning_tokens=2_000,
        )
        == 27_500
    )

    llm = _ScriptedLLM([LLMResponse("first", (), usage), LLMResponse("second", (), usage)])
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.handle_user_message("turn 1")
        row = rt.db.conn.execute("SELECT actual, price, state, units, cached, reasoning FROM charges").fetchone()
        assert tuple(row) == (27_500, "rate", "settled", 5_500, 4_000, 2_000)
        snap = meter.summary(rt.db.conn, meter.policy(home))
        assert snap["confirmed_micros"] == 27_500
        assert snap["remaining_micros"] == 2_500
        assert snap["tokens_today"] == {"units": 5_500, "cached": 4_000, "reasoning": 2_000}

        # Turn 2 pushes confirmed_micros to 55_000 > daily_micros (30_000); turn 3 must be blocked.
        rt.handle_user_message("turn 2")
        with pytest.raises(meter.BudgetError, match="Budget exhausted"):
            rt.handle_user_message("turn 3")
        levels = [r[0] for r in rt.db.conn.execute("SELECT level FROM budget_alerts ORDER BY level")]
        assert 80 in levels and 100 in levels


def test_two_probe_receipts_have_distinct_ids_and_no_private_input(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    llm = _ScriptedLLM([LLMResponse("ok", (), USAGE)] * 2)
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.mmu.append_user_turn("never in probe")
        rt.complete(meter.PROBE, task="probe", timeout=15.0)
        rt.complete(meter.PROBE, task="probe", timeout=15.0)
        assert llm.requests == [meter.PROBE, meter.PROBE]
        assert rt.db.conn.execute("SELECT count(DISTINCT op) FROM charges WHERE task='probe'").fetchone()[0] == 2
