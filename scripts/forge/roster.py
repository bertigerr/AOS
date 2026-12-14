"""Read-only local roster. Accept saved observations, never start a client or inspect its login."""
from __future__ import annotations

import argparse
import json
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import agy, codex, pi
from .pairing import Route, fresh, verified_routes
from .protocol import ProtocolError, Window, count, identifier, parse, record

RUNNERS = ("pi", "agy", "codex")


@dataclass(frozen=True)
class Catalog:
    runner: str
    provider: str | None
    model: str
    efforts: tuple[str, ...] | None


@dataclass(frozen=True)
class Roster:
    installed: frozenset[str]
    catalog: tuple[Catalog, ...]
    routes: tuple[Route, ...]
    windows: dict[str, tuple[Window, ...]]
    state: dict[str, str]
    local_tokens: dict[str, int]
    now: int
    max_age: int

    @property
    def capacity(self) -> dict[str, tuple[Window, ...]]:
        return {key: windows for key, windows in self.windows.items() if self.state[key] == "available"}

    def report(self) -> dict[str, Any]:
        return {
            "installed": {name: name in self.installed for name in RUNNERS},
            "catalog": [asdict(c) for c in self.catalog],
            "routes": [{**asdict(r), "available": r.verified and r.pool in self.capacity} for r in self.routes],
            "pools": {pool: {"state": self.state[pool], "windows": [
                {**asdict(w), "fresh": fresh(w, self.now, self.max_age)} for w in windows
            ]} for pool, windows in self.windows.items()},
            "local_tokens": self.local_tokens,
        }

    def text(self) -> str:
        rows = [f"{name}: {'installed' if name in self.installed else 'missing'}" for name in RUNNERS]
        for c in self.catalog:
            rows.append(f"model {c.runner} {c.provider or '-'}/{c.model} efforts={c.efforts or 'unknown'}")
        for r in self.routes:
            rows.append(f"{r.runner} {r.provider or '-'}/{r.model} family={r.family or '?'} effort={r.effort or '?'} "
                        f"pool={r.pool} verified={r.verified} available={r.verified and r.pool in self.capacity}")
        for key, windows in self.windows.items():
            rows.append(f"pool {key}: {self.state[key]}")
            for w in windows:
                rows.append(f"  {w.source} {w.key} {w.window}: {w.remaining} {w.unit or '?'} "
                            f"observed={w.observed} reset={w.reset} fresh={fresh(w, self.now, self.max_age)}")
        rows.append("local tokens (not quota): " + json.dumps(self.local_tokens, sort_keys=True))
        return "\n".join(rows)


def _models(catalogs: dict[str, Any]) -> tuple[Catalog, ...]:
    found: list[Catalog] = []
    for runner, data in catalogs.items():
        try:
            if runner == "pi" and isinstance(data, str):
                found.extend(Catalog("pi", m.provider, m.model, None if m.thinking else ("off",))
                             for m in pi.models(data))
            elif runner == "agy" and isinstance(data, str):
                found.extend(Catalog("agy", None, m, None) for m in agy.models(data))
            elif runner == "codex":
                models = codex.models(json.dumps(data).encode())
                found.extend(Catalog("codex", None, m.model, m.efforts) for m in models)
        except ProtocolError:
            # One invalid catalog contributes no verified routes; other CLIs remain usable.
            continue
    return tuple(found)


def _pool(config: dict[str, Any], now: int, max_age: int) -> tuple[tuple[Window, ...], str]:
    try:
        observed = count(config.get("observed"))
        raw = json.dumps(config.get("data")).encode()
        key = identifier(config.get("bucket"))
        if config.get("source") == "agy":
            windows = next((g for g in agy.usage(raw, observed=observed) if any(w.key == key for w in g)), ())
        elif config.get("source") == "codex":
            limit = next((v for v in codex.limits(raw, observed=observed) if v.id == key), None)
            if not limit or not limit.allowed:
                return (() if not limit else limit.windows), "not authorized"
            windows = limit.windows
        else:
            return (), "unknown"
    except ProtocolError:
        return (), "invalid observation"
    if not windows or any(w.remaining is None or w.reset is None for w in windows):
        return windows, "unknown"
    if not max_age or not all(fresh(w, now, max_age) for w in windows):
        return windows, "stale"
    if any(w.remaining is None or w.remaining <= w.floor for w in windows):
        return windows, "constrained"
    return windows, "available"


def _route(config: dict[str, Any], catalog: tuple[Catalog, ...], installed: frozenset[str]) -> Route:
    runner = identifier(config.get("runner"))
    model = identifier(config.get("model"))
    pool = identifier(config.get("pool"))
    family = identifier(config["family"]) if config.get("family") else None
    provider = identifier(config["provider"]) if config.get("provider") else None
    effort = identifier(config["effort"]) if config.get("effort") else None
    matches = [c for c in catalog if (c.runner, c.provider, c.model) == (runner, provider, model)]
    verified = (runner in installed and len(matches) == 1
                and config.get("authorized") is True and config.get("verified") is True)
    if verified and effort is not None:
        # A generic thinking switch or a model name suffix does not prove a specific level.
        supported = matches[0].efforts
        if supported is None:
            approved = config.get("efforts", [])
            available = pi.LEVELS if runner == "pi" else agy.EFFORTS
            verified = isinstance(approved, list) and effort in approved and effort in available
        else:
            verified = effort in supported
    return Route(runner, model, family, pool, verified, provider, effort)


def inspect(raw: bytes, *, now: int, installed: frozenset[str] | None = None) -> Roster:
    data = parse(raw)
    if installed is None:
        installed = frozenset(name for name in RUNNERS if shutil.which(name))
    catalog = _models(record(data.get("catalogs", {})))
    max_age = count(data.get("max_age", 0))
    windows: dict[str, tuple[Window, ...]] = {}
    state: dict[str, str] = {}
    seen: dict[tuple[str, str], str] = {}
    for key, config in record(data.get("pools", {})).items():
        pool = identifier(key)
        windows[pool], state[pool] = _pool(record(config), now, max_age)
        for w in windows[pool]:
            first = seen.setdefault((w.source, w.key), pool)
            if first != pool:
                state[pool] = state[first] = "duplicate pool"
    rows = data.get("routes", [])
    if not isinstance(rows, list):
        raise ProtocolError("Invalid route list")
    routes = verified_routes([_route(record(r), catalog, installed) for r in rows])
    local = {name: count(n) for name, n in record(data.get("local_tokens", {})).items() if name in RUNNERS}
    return Roster(installed, catalog, routes, windows, state, local, now, max_age)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, help="Local private JSON observations")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        roster = inspect(args.snapshot.read_bytes() if args.snapshot else b"{}", now=int(time.time()))
    except (OSError, ValueError):
        parser.error("Cannot read roster snapshot")
    print(json.dumps(roster.report(), sort_keys=True) if args.json else roster.text())


if __name__ == "__main__":
    main()
