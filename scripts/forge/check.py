"""Read quota metadata on the host. Suggest a pair; never reserve, dispatch or resume."""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import time
import tomllib
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import roster
from .pairing import Budget, Decision, Route, plan
from .protocol import ProtocolError, identifier, parse, record


async def _codex(executable: str) -> tuple[dict[str, Any], dict[str, Any]]:
    proc = await asyncio.create_subprocess_exec(
        executable, "app-server", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, limit=4_000_000)
    try:
        if not proc.stdin or not proc.stdout:
            raise ProtocolError("Missing RPC channel")
        requests = [
            {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "forge", "version": "0.1"}}},
            {"method": "initialized", "params": {}},
            {"id": 2, "method": "account/rateLimits/read", "params": {}},
            {"id": 3, "method": "model/list", "params": {}},
        ]
        for message in requests:
            proc.stdin.write(json.dumps(message).encode() + b"\n")
        replies: dict[int, dict[str, Any]] = {}
        while len(replies) < 2:
            msg = parse(await proc.stdout.readline())
            key = msg.get("id")
            if type(key) is int and key in (2, 3) and "method" not in msg:
                replies[key] = msg
        return replies[3], replies[2]
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                # The child exited between checking returncode and signalling it.
                await proc.wait()
        await proc.communicate()


def observe(source: str) -> tuple[object, dict[str, Any]]:
    if source not in ("codex", "agy"):
        raise ProtocolError("Unsupported source")
    executable = shutil.which(source)
    if not executable:
        raise ProtocolError("CLI unavailable")
    if source == "codex":
        async def read() -> tuple[dict[str, Any], dict[str, Any]]:
            async with asyncio.timeout(20):
                return await _codex(executable)
        return asyncio.run(read())

    def run(*args: str) -> bytes:
        return subprocess.run([executable, *args], capture_output=True, stdin=subprocess.DEVNULL,
                              check=True, timeout=15).stdout

    return run("models").decode(), parse(run("usage", "--json"))


def check(policy: dict[str, Any]) -> tuple[roster.Roster, Decision]:
    pools: dict[str, dict[str, Any]] = {
        identifier(name): {"source": identifier(row["source"]), "bucket": identifier(row["bucket"])}
        for name, row in record(policy["pools"]).items()
    }
    catalogs: dict[str, object] = {}
    for source in sorted({p["source"] for p in pools.values()}):
        observed = int(time.time())
        try:
            catalog, data = observe(source)
        except (ValueError, OSError, subprocess.SubprocessError):
            continue  # Missing observations disable this source, not the other pools.
        catalogs[source] = catalog
        for pool in pools.values():
            if pool["source"] == source:
                pool.update(observed=observed, data=data)
    rows = policy["routes"]
    snapshot = {"catalogs": catalogs, "pools": pools, "routes": rows, "max_age": 60}
    state = roster.inspect(json.dumps(snapshot).encode(), now=int(time.time()))

    def routes(role: str) -> list[Route]:
        return [r for r, row in zip(state.routes, rows, strict=True)
                if row["role"] == role and r.pool in pools and pools[r.pool]["source"] == r.runner]

    budgets = {}
    developers, reviewers = routes("developer"), routes("reviewer")
    for name, windows in state.capacity.items():
        budget = Budget(**record(policy["pools"][name]["budget"]))
        for window in windows:
            budgets[name, window.key] = budget
        needs = []
        if any(r.pool == name and r.verified for r in developers):
            needs.append(budget.development)
        if any(r.pool == name and r.verified for r in reviewers):
            needs.append(budget.review + budget.review_headroom)
        if not needs:
            state.state[name] = "no verified route"
        elif any(w.unit != budget.unit or w.remaining is None
                 or w.remaining < min(needs) + max(w.floor, budget.operator_reserve) for w in windows):
            state.state[name] = "insufficient budget"

    return state, plan(developers, reviewers, state.capacity, budgets,
                       now=state.now, max_age=state.max_age)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        state, decision = check(tomllib.loads(args.policy.read_text(encoding="utf-8")))
    except (OSError, KeyError, ValueError, TypeError):
        parser.error("Invalid or unreadable policy")
    pair = decision.pair
    if args.json:
        print(json.dumps({"pools": state.report()["pools"], "recommendation": asdict(decision)}))
    else:
        for name, windows in state.windows.items():
            print(f"{name}: {state.state[name]}")
            for w in windows:
                try:
                    reset = datetime.fromtimestamp(w.reset, UTC).astimezone().isoformat() if w.reset else "?"
                except (OSError, OverflowError, ValueError):
                    reset = "?"
                left = "?" if w.remaining is None else f"{w.remaining:.2f} {w.unit}"
                print(f"  {w.key}: {left}, reset {reset}")
        if pair:
            print(f"developer: {pair.developer.runner}/{pair.developer.model}")
            print(f"reviewer:  {pair.reviewer.runner}/{pair.reviewer.model}")
        else:
            print(decision.reason)
    if not pair:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
