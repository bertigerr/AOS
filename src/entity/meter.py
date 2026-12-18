"""One exact debit per operation. A missing receipt is not a zero or an automatic refund."""
from __future__ import annotations

import sqlite3
import tomllib
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from entity.db import KernelDB, utc_now_iso
from entity.model import ChatMessage, LLMRequest

PROBE = LLMRequest("Answer OK. " + "Static synthetic context. " * 350, "", (ChatMessage("user", "Cache check"),), ())


def micros(usd: object) -> int:
    value = Decimal(str(usd)) * 1_000_000
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise ValueError("Invalid USD amount or precision")
    return amount(int(value))


def sync_worker(db: KernelDB, pid: str) -> None:
    with db.conn:
        db.conn.execute("UPDATE proc_table SET cost_usd=(SELECT CASE WHEN COUNT(actual)=COUNT(*) "
                        "THEN SUM(actual)/1000000.0 END FROM charges WHERE task=? AND state!='cancelled') "
                        "WHERE pid=?", (pid, pid))



class BudgetError(ValueError):
    """No effect authorized, or the receipt needs operator review."""


def policy(home: Path) -> dict[str, Any]:
    table = tomllib.loads((home / "kernel.toml").read_text()).get("budget", {})
    if not isinstance(table, dict) or type(table.get("strict", False)) is not bool:
        raise BudgetError("Invalid budget policy")
    return table


def day(config: dict[str, Any], now: datetime | None = None) -> str:
    zone = ZoneInfo(config.get("timezone", "UTC"))
    return (now.astimezone(zone) if now else datetime.now(zone)).date().isoformat()


def amount(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 10**15:
        raise BudgetError("Expected non-negative integer USD millionths")
    return value


def _signal(conn: sqlite3.Connection, window: str, level: int) -> None:
    if conn.execute("INSERT OR IGNORE INTO budget_alerts VALUES(?,?)", (window, level)).rowcount:
        row = conn.execute("INSERT INTO inbox_queue(priority,source,event_type,payload,status,created_at) "
                           "VALUES(2,'budget','notice','','DONE',?)", (utc_now_iso(),))
        conn.execute("INSERT INTO deliveries(event_id,target,body) VALUES(?,'cli',?)",
                     (row.lastrowid, f"Budget {window}: {level}% threshold; inspect entity budget"))


def reserve(db: KernelDB, op: int, config: dict[str, Any], executor: str, *, local: bool = False,
            bounded: bool = True, task_limit: int | None = None, now: datetime | None = None) -> None:
    """Only free local work or an operator-declared flat fee is enforceable without token metering."""
    window = day(config, now)
    strict = config.get("strict", False)
    mode = "free" if local else config.get("price", "unknown") if bounded else "unknown"
    if mode not in ("free", "unknown", "fixed", "estimated", "rate"):
        raise BudgetError("Unsupported price")
    if mode in ("fixed", "estimated"):
        maximum = amount(config.get("per_call_micros"))
    elif mode == "rate":
        maximum = amount(config.get("per_call_micros", 0))
    else:
        maximum = 0
    if mode == "fixed" and not maximum:
        raise BudgetError("Declare free explicitly")
    cap = amount(config["daily_micros"]) if "daily_micros" in config else None
    blocked = ""
    with db.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT r.task_id FROM runs r JOIN operations o ON r.id=o.run_id "
                           "WHERE o.id=? AND o.status='intent'", (op,)).fetchone()
        if row is None:
            raise BudgetError("Operation not open")
        task = row[0]
        if strict and (mode not in ("free", "fixed") or (maximum and cap is None)):
            blocked = "No enforceable maximum"
        totals = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN window=? THEN COALESCE(actual,held) END),0),"
            "COALESCE(SUM(CASE WHEN task=? THEN COALESCE(actual,held) END),0),"
            "COALESCE(SUM(CASE WHEN executor=? AND window=? THEN COALESCE(actual,held) END),0) "
            "FROM charges WHERE window=? OR task=?", (window, task, executor, window, window, task)).fetchone()
        if maximum and "task_micros" in config:
            # One assignment cannot multiply its budget by spawning another worker.
            parent = conn.execute("SELECT r.task_id FROM spawned s JOIN runs r ON r.id=s.parent_run WHERE pid=?",
                                  (task,)).fetchone()
            assignment = parent[0] if parent else task
            used_task = conn.execute(
                "SELECT COALESCE(SUM(COALESCE(actual,held)),0) FROM charges WHERE task=? OR task IN "
                "(SELECT s.pid FROM spawned s JOIN runs r ON r.id=s.parent_run WHERE r.task_id=?)",
                (assignment, assignment)).fetchone()[0]
            if used_task + maximum > amount(config["task_micros"]):
                blocked = "Assignment budget exhausted"
        limits = (cap, config.get("task_micros"), config.get("executor_micros"))
        if strict and maximum and conn.execute(
            "SELECT 1 FROM charges WHERE (window=? OR task=?) AND state IN ('unknown','estimated','held','sent') "
            "AND price IN ('unknown','estimated') LIMIT 1", (window, task)).fetchone():
            blocked = "Reconcile earlier unbounded usage first"
        if maximum and task_limit is not None and totals[1] + maximum > task_limit:
            blocked = "Profile budget exhausted"
        for limit, used in zip(limits, totals, strict=True):
            if limit is not None and (
                (maximum and used + maximum > amount(limit))
                or (mode == "rate" and not maximum and used >= amount(limit))
            ):
                blocked = "Budget exhausted"
        if blocked:
            conn.execute("UPDATE operations SET status='denied' WHERE id=?", (op,))
            if cap is not None and (
                totals[0] + maximum > cap or (mode == "rate" and not maximum and totals[0] >= cap)
            ):
                _signal(conn, window, 100)
        else:
            conn.execute("INSERT INTO charges(op,window,task,executor,held,price,state) "
                         "VALUES(?,?,?,?,?,?,'reserved')", (op, window, task, executor, maximum, mode))
            if cap and (maximum or mode == "rate"):
                for level in (80, 100):
                    if (totals[0] + maximum) * 100 >= cap * level:
                        _signal(conn, window, level)
    if blocked:
        raise BudgetError(blocked)


def dispatch(db: KernelDB, op: int) -> None:
    with db.conn:
        if not db.conn.execute("UPDATE charges SET state='sent' WHERE op=? AND state='reserved'", (op,)).rowcount:
            raise BudgetError("Not a new reservation")


def cancel(db: KernelDB, op: int) -> None:
    with db.conn:
        if not db.conn.execute("UPDATE charges SET state='cancelled',held=0 WHERE op=? AND state='reserved'",
                               (op,)).rowcount:
            raise BudgetError("Cannot prove unsent")
        db.conn.execute("UPDATE operations SET status='cancelled' WHERE id=?", (op,))


def uncertain(db: KernelDB, op: int) -> None:
    with db.conn:
        db.conn.execute("UPDATE charges SET state='held' WHERE op=? AND state='sent'", (op,))
        db.conn.execute("UPDATE operations SET status='unknown' WHERE id=? AND status='intent'", (op,))


def estimate_token_micros(
    config: dict[str, Any],
    *,
    model: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int | None = None,
    reasoning_tokens: int | None = None,
) -> int | None:
    """Compute USD millionths from optional [budget.rates.<model>] table; returns None if unconfigured."""
    rates = config.get("rates")
    if not isinstance(rates, dict):
        return None
    entry = rates.get(model) or rates.get(f"{provider}/{model}") or rates.get("default")
    if not isinstance(entry, dict):
        return None
    in_rate = amount(int(entry.get("in_micros_per_1m", 0)))
    out_rate = amount(int(entry.get("out_micros_per_1m", 0)))
    cached_rate = amount(int(entry.get("cached_micros_per_1m", in_rate)))
    reasoning_rate = amount(int(entry.get("reasoning_micros_per_1m", out_rate)))
    safe_in = max(0, int(input_tokens))
    safe_cached = max(0, min(int(cached_tokens or 0), safe_in))
    uncached_in = max(0, safe_in - safe_cached)
    safe_out = max(0, int(output_tokens))
    safe_reas = max(0, int(reasoning_tokens or 0))
    if provider in {"openai_compat", "chatgpt"}:
        # OpenAI completion_tokens already includes reasoning_tokens as a subset.
        billable_reas = min(safe_reas, safe_out)
        billable_out = max(0, safe_out - billable_reas)
    else:
        # Gemini thoughtsTokenCount and Anthropic thinking tokens are billed alongside output tokens.
        billable_out = safe_out
        billable_reas = safe_reas
    numerator = (
        uncached_in * in_rate
        + safe_cached * cached_rate
        + billable_out * out_rate
        + billable_reas * reasoning_rate
    )
    return 0 if numerator <= 0 else (numerator + 999_999) // 1_000_000


def settle(db: KernelDB, op: int, *, actual: int | None = None, units: int | None = None,
           cached: int | None = None, reasoning: int | None = None, rate_micros: int | None = None,
           unit: str = "tokens", receipt: str = "") -> None:
    """An explicit receipt supersedes an unpriced response once; a repeated identical receipt is inert."""
    with db.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        charge = conn.execute("SELECT * FROM charges WHERE op=?", (op,)).fetchone()
        if not charge or charge["state"] not in ("sent", "held", "unknown", "estimated", "rate", "settled"):
            raise BudgetError("No outstanding dispatch")
        if charge["state"] == "settled":
            if receipt and receipt == charge["receipt"] and actual == charge["actual"]:
                return
            raise BudgetError("Settlement conflict")
        price, held = charge["price"], charge["held"]
        if actual is not None:
            amount(actual)
            if price in ("fixed", "free") and actual > held:
                raise BudgetError("Charge exceeds the authorized bound; reconcile tariff")
            if not receipt or len(receipt) > 128:
                raise BudgetError("Receipt id required")
            price = "measured"
        elif price == "fixed":
            actual, price = held, "measured"
        elif price == "free":
            actual = 0
        elif price == "rate" and rate_micros is not None:
            actual = amount(rate_micros)
        elif charge["state"] != "sent":
            raise BudgetError("Need a verifiable receipt")
        state = "settled" if actual is not None else price
        conn.execute("UPDATE charges SET state=?,actual=?,held=?,price=?,receipt=?,units=COALESCE(?,units),"
                     "cached=COALESCE(?,cached),reasoning=COALESCE(?,reasoning),unit=COALESCE(unit,?) WHERE op=?",
                     (state, actual, 0 if actual is not None else held, price, receipt or None,
                      units, cached, reasoning, unit, op))


def summary(conn: sqlite3.Connection, config: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    window = day(config, now)
    row = conn.execute(
        "SELECT COALESCE(SUM(actual),0),COALESCE(SUM(held),0),"
        "COUNT(*) FILTER(WHERE actual IS NULL AND state!='cancelled'),"
        "COUNT(*) FILTER(WHERE price='free' AND state='settled') FROM charges WHERE window=?", (window,)).fetchone()
    tok = conn.execute(
        "SELECT COALESCE(SUM(units),0),COALESCE(SUM(cached),0),COALESCE(SUM(reasoning),0) "
        "FROM charges WHERE window=? AND unit='tokens' AND state!='cancelled'",
        (window,),
    ).fetchone()
    cap = config.get("daily_micros")
    outstanding = [dict(zip(("op", "day", "held", "state", "price"), record, strict=True)) for record in conn.execute(
        "SELECT op,window,held,state,price FROM charges "
        "WHERE state IN ('held','sent','reserved','estimated','unknown','rate') "
        "ORDER BY op")]
    prices = {r[0]: r[1] for r in conn.execute(
        "SELECT price,COUNT(*) FROM charges WHERE window=? AND state!='cancelled' GROUP BY price", (window,))}
    return {"day": window, "by_price": prices, "confirmed_micros": row[0], "held_micros": row[1], "unknown": row[2],
            "free": row[3], "remaining_micros": None if cap is None else max(0, cap - row[0] - row[1]),
            "tokens_today": {"units": tok[0], "cached": tok[1], "reasoning": tok[2]},
            "outstanding": outstanding}
