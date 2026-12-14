"""A single host coordinator admits bounded waves of operator-allowlisted leaves."""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import workspace as ws
from .evidence import CONTROL
from .pairing import Observations, Pair, independent
from .reservations import Amounts, Ledger
from .review import Outcome
from .runner import check_path


@dataclass(frozen=True)
class Job:
    bead: str
    area: str
    scope: frozenset[str]
    pair: Pair | None


@dataclass(frozen=True)
class Receipt:
    bead: str
    state: str
    run: str | None = None
    outcome: Outcome | None = None
    elapsed_ms: int | None = None


type Execute = Callable[[ws.Workspace, Job], tuple[Outcome, Amounts | None]]


def _timed(execute: Execute, work: ws.Workspace, job: Job) -> tuple[Outcome, Amounts | None, int]:
    # Measure each worker, not the time the coordinator spends waiting for earlier futures.
    start = time.monotonic_ns()
    outcome, amounts = execute(work, job)
    return outcome, amounts, (time.monotonic_ns() - start) // 1_000_000


def _binding(job: Job, row: dict[str, Any]) -> str:
    fields = [job.bead, job.area, sorted(job.scope), asdict(job.pair) if job.pair else None,
              row["title"], row.get("description"), row.get("acceptance_criteria")]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _eligible(job: Job, row: dict[str, Any]) -> bool:
    pair = job.pair
    for name in job.scope:
        check_path(name)
    return bool(job.scope and not any(Path(p).name in CONTROL for p in job.scope)
                and f"area:{job.area}" in row.get("labels", []) and "operator-only" not in row.get("labels", [])
                and row.get("acceptance_criteria", "").strip()
                and pair and pair.charges and pair.developer.session is None
                and independent(pair.developer, pair.reviewer))


def _conflict(used: set[Path], scope: frozenset[str]) -> bool:
    return any(a.is_relative_to(b) or b.is_relative_to(a) for a in used for b in map(Path, scope))


def _ready(root: Path, jobs: Sequence[Job]) -> list[tuple[Job, dict[str, Any]]]:
    allowed = {job.bead: job for job in jobs}
    if len(allowed) != len(jobs):
        raise ValueError("Duplicate job")
    queue = []
    for item in ws._bd(root, "ready", "--brief", "--unassigned", "--limit=0"):
        if job := allowed.get(item["id"]):
            row = ws._issue(root, job.bead)
            if ws.leaf(row) and _eligible(job, row):
                queue.append((job, row))
    return sorted(queue, key=lambda x: (x[1]["priority"], x[0].area, x[0].bead))


def dispatch(root: Path, jobs: Sequence[Job], ledger: Ledger, pools: Observations, execute: Execute, *,
             max_age: int, stop: threading.Event, dry_run: bool = False,
             resume: Mapping[str, str] | None = None, clock: Callable[[], float] = time.time) -> list[Receipt]:
    """Preview the first wave or drain a finite queue. A stop prevents further launches.

    Resume only explicit pre-dispatch reservations. An ambiguous effect requires
    operator reconciliation before any more work on this checkout.
    """
    root = root.resolve()
    with ws.coordinator(root), tempfile.TemporaryDirectory() as tmp:
        if dry_run:
            ledger = ledger.preview(Path(tmp) / "preview")
        pending = ledger.pending()
        if pending and (not resume or set(resume.values()) != pending
                        or any(ledger.state(run) != "reserved" for run in pending)):
            raise ws.WorkspaceError("Outstanding runs: inspect and reconcile before dispatch")
        queue = _ready(root, jobs)
        paused = []
        if resume:
            for job in jobs:
                if job.bead in resume:
                    work = ws.recover(root, job.bead, resume[job.bead])
                    row = work.owner()
                    if (not _eligible(job, row) or row["metadata"].get("forge_binding") != _binding(job, row)
                            or ledger.state(work.run_id) != "reserved"):
                        raise ws.WorkspaceError("Resume binding changed")
                    paused.append((job, row))
            if len(paused) != len(resume):
                raise ws.WorkspaceError("Missing resume job")
        queue = paused + queue
        receipts: list[Receipt] = []
        with ThreadPoolExecutor(max_workers=ledger.slots) as pool:
            while queue and not stop.is_set():
                used: set[Path] = set()
                wave: list[tuple[ws.Workspace, Job]] = []
                for job, row in queue.copy():
                    if stop.is_set() or len(wave) == ledger.slots:
                        break
                    if not job.pair or _conflict(used, job.scope):
                        continue
                    run = (resume or {}).get(job.bead)
                    if run is None:
                        run = uuid.uuid4().hex
                        if not ledger.reserve(run, job.pair, pools, now=int(clock()), max_age=max_age):
                            continue
                    used.update(map(Path, job.scope))
                    queue.remove((job, row))
                    if dry_run:
                        receipts.append(Receipt(job.bead, "planned"))
                        continue
                    if resume and job.bead in resume:
                        work = ws.recover(root, job.bead, run)
                    else:
                        try:
                            work = ws.prepare(root, job.bead, run_id=run, revision=row["revision"],
                                              binding=_binding(job, row))
                        except ws.WorkspaceError:
                            ledger.cancel(run)  # No worker could have been dispatched.
                            raise
                    wave.append((work, job))
                if dry_run or not wave:
                    break
                running = []
                for work, job in wave:
                    if stop.is_set() or not ledger.start(work.run_id, now=int(clock()), max_age=max_age):
                        receipts.append(Receipt(job.bead, "paused", work.run_id))
                        stop.set()
                        continue
                    running.append((work, pool.submit(_timed, execute, work, job)))
                for work, future in running:
                    if future.exception() is not None:
                        ledger.cancel(work.run_id)
                        receipts.append(Receipt(work.bead, "uncertain", work.run_id))
                        stop.set()
                        continue
                    outcome, amounts, elapsed_ms = future.result()
                    if not ledger.settle(work.run_id, amounts, now=int(clock())):
                        raise ws.WorkspaceError("Reservation changed during execution")
                    receipts.append(Receipt(work.bead, "settled", work.run_id, outcome, elapsed_ms))
        return receipts
