"""A fake clock and separate database connections model simultaneous coordinators."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from test_forge_pairing import HOUR, REV, WEEK, decide

from scripts.forge.pairing import Pair
from scripts.forge.reservations import Ledger

SCARCE = {"shared": (HOUR, WEEK)}
AMPLE = {"shared": (replace(HOUR, remaining=95), replace(WEEK, remaining=30))}
USED = {("shared", "hour"): 4, ("shared", "week"): 1}


@pytest.fixture
def pair() -> Pair:
    pair = decide(REV).pair
    assert pair
    return pair


@pytest.mark.parametrize("slots", [1, 2])
def test_one_atomic_winner_for_last_slot_or_shared_review_capacity(tmp_path: Path, pair: Pair, slots: int) -> None:
    db = tmp_path / "ledger"
    books = [Ledger(db, slots=slots) for _ in range(2)]
    barrier = threading.Barrier(2, timeout=5)

    def contender(i: int) -> bool:
        barrier.wait()
        return books[i].reserve(str(i), pair, AMPLE if slots == 1 else SCARCE, now=101, max_age=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(contender, range(2)))
    assert sum(result) == 1
    winner, loser = str(result.index(True)), str(result.index(False))
    assert books[0].state(loser) is None
    books[1].cancel(winner)
    books[0].cancel(winner)
    assert books[0].state(winner) == "cancelled"
    assert not books[0].reserve(winner, pair, SCARCE, now=102, max_age=10)
    assert books[0].reserve(loser, pair, SCARCE, now=102, max_age=10)
    with pytest.raises(ValueError, match="Conflicting"):
        Ledger(db, slots=3)


def test_uncertain_work_survives_restart_and_settles_exactly_once(tmp_path: Path, pair: Pair) -> None:
    db = tmp_path / "ledger"
    ledger = Ledger(db, slots=1)
    assert ledger.reserve("a", pair, AMPLE, now=102, max_age=10)
    assert ledger.start("a", now=103, max_age=10)
    assert not ledger.start("a", now=104, max_age=10)
    restarted = Ledger(db, slots=1)
    restarted.cancel("a")
    restarted.cancel("a")
    assert restarted.state("a") == "uncertain"
    assert not ledger.reserve("b", pair, AMPLE, now=105, max_age=10)
    with pytest.raises(ValueError):
        restarted.settle("a", {("shared", "hour"): 1}, now=105)
    assert restarted.state("a") == "uncertain"
    assert restarted.settle("a", USED, now=106)
    assert not ledger.settle("a", USED, now=106)
    assert restarted.state("a") == "settled"
    assert ledger.reserve("b", pair, AMPLE, now=107, max_age=10)


def test_only_confirmed_resets_refill_a_window(tmp_path: Path, pair: Pair) -> None:
    book = Ledger(tmp_path / "ledger", slots=2)
    assert book.reserve("a", pair, SCARCE, now=101, max_age=10) and book.start("a", now=101, max_age=10)
    assert book.settle("a", USED, now=105)
    assert not book.reserve("b", pair, SCARCE, now=106, max_age=10)
    # A later optimistic reading or reset-time change is not a new provider window.
    for new_reset in (200, 201):
        refreshed = {"shared": (replace(HOUR, observed=107, remaining=100, reset=new_reset), WEEK)}
        assert not book.reserve("b", pair, refreshed, now=108, max_age=10)
    assert not book.reserve("b", pair, SCARCE, now=720, max_age=10)
    renewed = {"shared": (replace(HOUR, observed=721, reset=800), replace(WEEK, observed=721, reset=900))}
    assert book.reserve("b", pair, renewed, now=722, max_age=10)
    assert not book.reserve("c", pair, AMPLE, now=108, max_age=10)


@pytest.mark.parametrize("throttled", [True, False])
def test_unknown_spend_or_throttle_needs_fresh_provider_evidence(
    tmp_path: Path, pair: Pair, throttled: bool,
) -> None:
    book = Ledger(tmp_path / "ledger", slots=2)
    assert book.reserve("a", pair, AMPLE, now=101, max_age=10) and book.start("a", now=101, max_age=10)
    assert book.settle("a", USED if throttled else None, throttled=throttled, now=102)
    assert not book.reserve("b", pair, AMPLE, now=103, max_age=10)
    updated = {"shared": tuple(replace(w, observed=104) for w in AMPLE["shared"])}
    assert book.reserve("b", pair, updated, now=105, max_age=10)
    assert not book.start("b", now=115, max_age=10)
    book.cancel("b")


def test_late_lower_observation_blocks_a_pending_launch_and_stale_refund(tmp_path: Path, pair: Pair) -> None:
    book = Ledger(tmp_path / "ledger", slots=2)
    assert book.reserve("a", pair, AMPLE, now=101, max_age=10)
    lower = {"shared": (replace(HOUR, observed=102, remaining=14), WEEK)}
    assert not book.reserve("b", pair, lower, now=103, max_age=10)
    assert not book.start("a", now=103, max_age=10)
    book.cancel("a")
    assert not book.reserve("c", pair, AMPLE, now=104, max_age=10)


def test_cannot_drop_reserve_or_use_a_second_pool_name(tmp_path: Path, pair: Pair) -> None:
    book = Ledger(tmp_path / "ledger", slots=3)
    assert not book.reserve("missing", pair, {"shared": (HOUR,)}, now=102, max_age=30)
    assert not book.reserve("partial", replace(pair, charges=pair.charges[:1]), AMPLE, now=102, max_age=30)
    assert book.reserve("real", pair, AMPLE, now=103, max_age=10)
    alias = Pair(replace(pair.developer, pool="alias"), replace(pair.reviewer, pool="alias"),
                 tuple(replace(c, pool="alias") for c in pair.charges))
    assert not book.reserve("alias", alias, {"alias": AMPLE["shared"]}, now=104, max_age=10)
