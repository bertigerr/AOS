"""Private, host-side admission ledger. Transactions never span a worker call."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path

from .pairing import Budgets, Charge, Observations, Pair, _amount, fresh
from .protocol import Window

type Amounts = Mapping[tuple[str, str], float]


class Ledger:
    """One local file per coordinator. An uncertain dispatch occupies its slot until reconciled."""

    def __init__(self, path: Path, *, slots: int) -> None:
        if type(slots) is not int or slots < 1:
            raise ValueError("Positive slot limit required")
        self.path = path
        self.slots = slots
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS policy(id INTEGER PRIMARY KEY, slots INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs(run TEXT PRIMARY KEY, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quota(
                    pool TEXT, bucket TEXT, unit TEXT, source TEXT, observed INTEGER, reset INTEGER,
                    balance REAL, blocked INTEGER, PRIMARY KEY(pool,bucket));
                CREATE TABLE IF NOT EXISTS holds(
                    run TEXT, pool TEXT, bucket TEXT, work REAL, review REAL, floor REAL,
                    PRIMARY KEY(run,pool,bucket));
            """)
            db.execute("INSERT OR IGNORE INTO policy VALUES(1,?)", (slots,))
            if db.execute("SELECT slots FROM policy WHERE id=1").fetchone()[0] != slots:
                raise ValueError("Conflicting coordinator slot limits")
            db.commit()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def _observe(db: sqlite3.Connection, pool: str, window: Window) -> float | None:
        """A newer reading can lower the balance, never refill a window before a confirmed reset."""
        key = (pool, window.key)
        if db.execute("SELECT 1 FROM quota WHERE source=? AND bucket=? AND pool<>?",
                      (window.source, window.key, pool)).fetchone():
            return None
        old = db.execute("SELECT * FROM quota WHERE pool=? AND bucket=?", key).fetchone()
        remaining = window.remaining
        if remaining is None:
            return None
        if old is not None:
            if (old["unit"] != window.unit or old["source"] != window.source or old["observed"] > window.observed
                    or (old["blocked"] is not None and window.observed <= old["blocked"])):
                return None
            if old["reset"] == window.reset:
                remaining = min(remaining, old["balance"])
            elif window.observed < old["reset"]:
                return None
        db.execute("INSERT OR REPLACE INTO quota VALUES(?,?,?,?,?,?,?,NULL)",
                   (*key, window.unit, window.source, window.observed, window.reset, remaining))
        return remaining

    def reserve(self, run: str, pair: Pair, pools: Observations, *, now: int, max_age: int) -> bool:
        return self._reserve(run, pair.developer.pool, pair.reviewer.pool, pair.charges, pools, now, max_age)

    def reserve_review(self, run: str, pool: str, pools: Observations, budgets: Budgets, *,
                       now: int, max_age: int) -> bool:
        """A third-party review has its own cost, never charge the developer twice."""
        windows = pools.get(pool, ())
        if {w.key for w in windows} != {key for name, key in budgets if name == pool}:
            return False
        charges = []
        for w in windows:
            b = budgets[pool, w.key]
            if not all(_amount(v, b.unit) for v in (b.review, b.review_headroom, b.operator_reserve)) or not b.review:
                return False
            floor = max(b.operator_reserve, w.floor)
            charges.append(Charge(pool, w.key, b.unit, 0, b.review + b.review_headroom, floor))
        return self._reserve(run, None, pool, tuple(charges), pools, now, max_age)

    def _reserve(self, run: str, dev: str | None, rev: str, charges: tuple[Charge, ...],
                 pools: Observations, now: int, max_age: int) -> bool:
        required = {dev, rev} if dev is not None else {rev}
        windows = {(p, w.key): w for p in required for w in pools.get(p, ())}
        keys = {(c.pool, c.key) for c in charges}
        if (not run or max_age <= 0 or not all(pools.get(p) for p in required)
                or len(windows) != sum(len(pools[p]) for p in required)
                or keys != windows.keys() or len(keys) != len(charges)):
            return False
        with self._transaction() as db:
            if (db.execute("SELECT 1 FROM jobs WHERE run=?", (run,)).fetchone()
                    or db.execute("SELECT COUNT(DISTINCT run) FROM holds").fetchone()[0] >= self.slots):
                return False
            for c in charges:
                w = windows[c.pool, c.key]
                if (not fresh(w, now, max_age) or w.unit != c.unit or c.reserve < w.floor
                        or not all(_amount(v, c.unit) for v in (c.work, c.review, c.reserve))
                        or (c.pool == dev and not c.work) or (c.pool == rev and not c.review)):
                    return False
                balance = self._observe(db, c.pool, w)
                held, floor = db.execute(
                    "SELECT COALESCE(SUM(work+review),0), COALESCE(MAX(floor),0) FROM holds WHERE pool=? AND bucket=?",
                    (c.pool, c.key)).fetchone()
                if balance is None or held + c.work + c.review + max(floor, c.reserve) > balance:
                    return False
            db.execute("INSERT INTO jobs VALUES(?, 'reserved')", (run,))
            db.executemany("INSERT INTO holds VALUES(?,?,?,?,?,?)",
                           [(run, c.pool, c.key, c.work, c.review, c.reserve) for c in charges])
            return True

    def start(self, run: str, *, now: int, max_age: int) -> bool:
        """Commit the possible-effect boundary before allowing any worker to launch."""
        with self._transaction() as db:
            windows = db.execute("SELECT * FROM quota JOIN holds USING(pool,bucket) WHERE run=?", (run,)).fetchall()
            if not windows or max_age <= 0:
                return False
            for w in windows:
                required = db.execute("SELECT SUM(work+review)+MAX(floor) FROM holds WHERE pool=? AND bucket=?",
                                      (w["pool"], w["bucket"])).fetchone()[0]
                if (w["blocked"] is not None or not w["observed"] <= now < w["reset"]
                        or now - w["observed"] > max_age or required > w["balance"]):
                    return False
            return db.execute("UPDATE jobs SET state='running' WHERE run=? AND state='reserved'", (run,)).rowcount == 1

    def cancel(self, run: str) -> None:
        with self._transaction() as db:
            if db.execute("UPDATE jobs SET state='cancelled' WHERE run=? AND state='reserved'", (run,)).rowcount:
                db.execute("DELETE FROM holds WHERE run=?", (run,))
            else:
                db.execute("UPDATE jobs SET state='uncertain' WHERE run=? AND state='running'", (run,))

    def settle(self, run: str, amounts: Amounts | None, *, now: int, throttled: bool = False) -> bool:
        """Use provider units only. Unknown spend locks re-admission until a fresh reading."""
        with self._transaction() as db:
            if not db.execute("UPDATE jobs SET state='settled' WHERE run=? AND state IN ('running','uncertain')",
                              (run,)).rowcount:
                return False
            rows = db.execute("SELECT * FROM quota JOIN holds USING(pool,bucket) WHERE run=?", (run,)).fetchall()
            if amounts is not None and amounts.keys() != {(w["pool"], w["bucket"]) for w in rows}:
                raise ValueError("Reconcile all reserved windows together")
            for w in rows:
                key = (w["pool"], w["bucket"])
                bound = w["work"] + w["review"]
                spent = bound if amounts is None else amounts[key]
                if not _amount(spent, w["unit"]) or now < w["observed"]:
                    raise ValueError("Invalid consumption or timestamp")
                blocked = w["blocked"]
                if throttled or amounts is None or spent > bound:
                    blocked = max(now, blocked or 0)
                db.execute("UPDATE quota SET balance=MAX(0,balance-?), blocked=? WHERE pool=? AND bucket=?",
                           (spent, blocked, *key))
            db.execute("DELETE FROM holds WHERE run=?", (run,))
            return True

    def state(self, run: str) -> str | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT state FROM jobs WHERE run=?", (run,)).fetchone()
            return str(row[0]) if row else None

    def pending(self) -> set[str]:
        with closing(sqlite3.connect(self.path)) as db:
            return {str(row[0]) for row in db.execute("SELECT DISTINCT run FROM holds")}

    def preview(self, path: Path) -> Ledger:
        """Admission dry runs operate on a private copy, including all outstanding holds."""
        with closing(sqlite3.connect(self.path)) as db, closing(sqlite3.connect(path)) as copy:
            db.backup(copy)
        return Ledger(path, slots=self.slots)
