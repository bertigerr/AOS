"""Opt-in local measurements. A reviewer verdict alone is not an accepted revision."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import integrate, workspace
from .dispatch import Job, Receipt
from .pairing import Pair, independent
from .protocol import count, parse


def _key(*parts: str | None) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _fill(previous: int | None, current: int | None) -> int | None:
    if current is None:
        return previous
    if previous is not None and current != previous:
        raise ValueError("Conflicting measurement")
    return current


def cohort(area: str, pair: Pair) -> str:
    dev, rev = pair.developer, pair.reviewer
    if not area.strip() or not independent(dev, rev):
        raise ValueError("Require a class and independent pair")
    return _key("cohort", area, (dev.family or "").strip().casefold(), (rev.family or "").strip().casefold(),
                dev.effort, rev.effort)


@dataclass(frozen=True)
class Audit:
    """Operator-confirmed counts, never inferred from findings or message volume."""
    defects: int
    false_positives: int
    regressions: int

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            count(value)


@dataclass(frozen=True)
class Sample:
    key: str
    incident: str
    cohort: str
    status: str
    elapsed_ms: int | None
    retries: int | None
    tokens: int | None
    cost_microusd: int | None
    operator_ms: int | None
    audit: Audit | None = None
    version: int = 1

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != 1:
            raise ValueError("Unsupported outcome version")
        if ((self.audit is not None and type(self.audit) is not Audit)
                or self.status not in ("operator", "uncertain", "reviewed", "accepted", "wait")
                or not all(re.fullmatch("[0-9a-f]{64}", s) for s in (self.key, self.incident, self.cohort))):
            raise ValueError("Invalid outcome")
        for value in (self.elapsed_ms, self.retries, self.tokens, self.cost_microusd, self.operator_ms):
            if value is not None:
                count(value)


def _project(private: Path, job: Job, item: Receipt) -> tuple[str, int | None, int | None]:
    result = item.outcome
    if not job.pair or job.bead != item.bead:
        raise ValueError("Mismatched job")
    if item.state == "uncertain" and result is None:
        return "uncertain", None, None
    if (item.state != "settled" or not result or result.run != item.run
            or result.status not in ("reviewed", "operator", "wait")):
        raise ValueError("Require a bound terminal receipt")
    status = result.status
    for i, attempt in enumerate(result.attempts):
        role, route = ("reviewer", job.pair.reviewer) if i % 2 else ("developer", job.pair.developer)
        if (attempt.round != i // 2 + 1 or attempt.role != role
                or not attempt.matches(route)):
            raise ValueError("Attempt identity does not match cohort")
    journal = private / f"forge-integration-{item.run}.json"
    if journal.exists():
        state = parse(journal.read_bytes())
        if (status != "reviewed" or not result.digest or state.get("bead") != item.bead
                or state.get("digest") != result.digest
                or state.get("binding") != integrate.binding(job.scope, job.pair, result)):
            raise ValueError("Mismatched integration receipt")
        if state.get("phase") == "done":
            if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", state.get("commit", "")):
                raise ValueError("Missing integration commit")
            status = "accepted"
    known = [count(a.tokens) for a in result.attempts if a.tokens is not None]
    tokens = sum(known) if len(known) == len(result.attempts) else None
    return status, max(0, sum(a.role == "developer" for a in result.attempts) - 1), tokens


class History:
    """One replaceable file per run, outside Git's working tree. Never write raw receipts."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    @property
    def directory(self) -> Path:
        folder = self.root / ".git/forge-outcomes"
        if folder.parent.is_symlink() or folder.is_symlink() or not folder.parent.is_dir():
            raise ValueError("Expected private directory in a primary checkout")
        return folder

    def _path(self, run: str | None) -> Path:
        if not run or not re.fullmatch("[0-9a-f]{32}", run):
            raise ValueError("Invalid run")
        return self.directory / (_key("run", run) + ".json")

    @staticmethod
    def _read(path: Path) -> Sample:
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("Unsafe sample")
        data = parse(path.read_bytes())
        if data.get("key") != path.stem or "version" not in data:
            raise ValueError("Invalid sample key or version")
        if data.get("audit") is not None:
            data["audit"] = Audit(**data["audit"])
        return Sample(**data)

    def record(self, job: Job, item: Receipt, *, cost_microusd: int | None = None,
               operator_ms: int | None = None) -> Sample:
        path = self._path(item.run)
        if not job.pair:
            raise ValueError("Unknown pair")
        with workspace.coordinator(self.root) as private:
            status, retries, tokens = _project(private, job, item)
            sample = Sample(path.stem, _key("incident", job.bead), cohort(job.area, job.pair), status,
                            item.elapsed_ms, retries, tokens, cost_microusd, operator_ms)
            if path.exists() or path.is_symlink():
                old = self._read(path)
                # Only fill a previously unknown cost/time or confirm a completed integration.
                sample = replace(sample, audit=old.audit, cost_microusd=_fill(old.cost_microusd, cost_microusd),
                                 operator_ms=_fill(old.operator_ms, operator_ms))
                if old == sample:
                    return old
                if old.status == "reviewed" and status == "accepted":
                    old = replace(old, status=status)
                if replace(old, cost_microusd=sample.cost_microusd, operator_ms=sample.operator_ms) != sample:
                    raise ValueError("Conflicting outcome for run")
            self.directory.mkdir(mode=0o700, exist_ok=True)
            workspace.save_private(path, asdict(sample))
            return sample

    def audit(self, run: str, counts: Audit) -> None:
        path = self._path(run)
        with workspace.coordinator(self.root):
            sample = replace(self._read(path), audit=counts)
            workspace.save_private(path, asdict(sample))

    def delete(self, run: str) -> bool:
        path = self._path(run)
        with workspace.coordinator(self.root):
            if not path.exists():
                return False
            path.unlink()
            return True

    def samples(self, area: str, pair: Pair) -> list[Sample]:
        group = cohort(area, pair)
        return [s for p in sorted(self.directory.glob("*.json")) if (s := self._read(p)).cohort == group]


@dataclass(frozen=True)
class Measure:
    total: int | None
    known: int
    per_accepted: float | None


@dataclass(frozen=True)
class Summary:
    samples: int
    accepted: int
    statuses: dict[str, int]
    elapsed_ms: Measure
    retries: Measure
    tokens: Measure
    cost_microusd: Measure
    operator_ms: Measure
    defects: Measure
    false_positives: Measure
    regressions: Measure


def summarize(samples: Iterable[Sample]) -> Summary:
    """Include abandoned work. Never publish an exact ratio when some inputs are missing."""
    rows = list(samples)
    if len({s.key for s in rows}) != len(rows) or len({s.cohort for s in rows}) > 1:
        raise ValueError("Require distinct runs in one cohort")
    states = Counter(s.status for s in rows)
    accepted = states["accepted"]

    def measure(values: Iterable[int | None]) -> Measure:
        known = [v for v in values if v is not None]
        total = sum(known) if known else None
        ratio = total / accepted if total is not None and accepted and len(known) == len(rows) else None
        return Measure(total, len(known), ratio)

    return Summary(len(rows), accepted, dict(states),
                   measure(s.elapsed_ms for s in rows), measure(s.retries for s in rows),
                   measure(s.tokens for s in rows), measure(s.cost_microusd for s in rows),
                   measure(s.operator_ms for s in rows), measure(s.audit.defects for s in rows if s.audit),
                   measure(s.audit.false_positives for s in rows if s.audit),
                   measure(s.audit.regressions for s in rows if s.audit))
