"""SimClock's hold (tests/test_iron_fly_sim.py), which keeps sim-time runner tests from
racing past a window the test is still setting up while it awaits real I/O. Every
iron-fly broker-stop test relies on it, so its own rules are pinned here."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_iron_fly_sim import SimClock

T0 = datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc)


def _runner(clock: SimClock, step: float = 1.0, steps: int = 10_000):
    async def run():
        for _ in range(steps):
            await clock.sleep(step)
        return clock.now()
    return asyncio.ensure_future(run())


async def _spin_until(clock: SimClock, until: datetime) -> None:
    while clock.now() < until:
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_without_a_hold_the_runner_races_ahead_during_real_io():
    clock = SimClock(T0)
    task = _runner(clock)
    await _spin_until(clock, T0 + timedelta(seconds=60))
    await asyncio.sleep(0.05)                       # a slow DB read, in real time
    assert clock.now() > T0 + timedelta(seconds=120)
    task.cancel()


@pytest.mark.asyncio
async def test_a_hold_parks_the_runner_through_real_io():
    clock = SimClock(T0)
    clock.hold_at(T0 + timedelta(seconds=60))
    task = _runner(clock)
    await _spin_until(clock, T0 + timedelta(seconds=60))
    parked = clock.now()
    await asyncio.sleep(0.05)
    assert clock.now() == parked == T0 + timedelta(seconds=60)
    task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["await", "wait_for", "gather"])
async def test_awaiting_the_runner_lets_it_go(how):
    clock = SimClock(T0)
    clock.hold_at(T0 + timedelta(seconds=60))
    task = _runner(clock, steps=300)
    await _spin_until(clock, T0 + timedelta(seconds=60))
    if how == "await":
        end = await task
    elif how == "wait_for":
        end = await asyncio.wait_for(task, timeout=10)
    else:
        (end,) = await asyncio.gather(task)
    assert end == T0 + timedelta(seconds=300)


@pytest.mark.asyncio
async def test_the_next_hold_moves_the_parking_spot():
    clock = SimClock(T0)
    clock.hold_at(T0 + timedelta(seconds=60))
    task = _runner(clock)
    await _spin_until(clock, T0 + timedelta(seconds=60))
    clock.hold_at(T0 + timedelta(seconds=90))
    await _spin_until(clock, T0 + timedelta(seconds=90))
    await asyncio.sleep(0.05)
    assert clock.now() == T0 + timedelta(seconds=90)
    task.cancel()


@pytest.mark.asyncio
async def test_release_then_rehold_in_one_turn_still_steps_the_runner():
    """Lockstep polling: the test releases and re-holds before the parked runner wakes.
    The runner must still take one step each time (no livelock)."""
    clock = SimClock(T0)
    clock.hold_at(T0)
    task = _runner(clock)
    await _spin_until(clock, T0 + timedelta(seconds=1))
    seen = []
    for _ in range(5):
        clock.hold_at(clock.now())
        await asyncio.sleep(0.01)                   # the test's read, in real time
        seen.append(clock.now())
        clock.release()
        await asyncio.sleep(0)
    assert seen == sorted(seen) and seen[-1] > seen[0]
    assert len(set(seen)) == len(seen)              # moved on every round, one step at a time
    task.cancel()


@pytest.mark.asyncio
async def test_the_test_task_itself_is_never_parked():
    clock = SimClock(T0)
    clock.hold_at(T0)
    await clock.sleep(30)                           # e.g. a runner method called directly
    assert clock.now() == T0 + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_a_forgotten_hold_fails_loudly_instead_of_hanging(monkeypatch):
    monkeypatch.setattr(SimClock, "HOLD_LIMIT", 0.05)
    clock = SimClock(T0)
    clock.hold_at(T0 + timedelta(seconds=5))
    task = _runner(clock)
    await _spin_until(clock, T0 + timedelta(seconds=5))
    done, _ = await asyncio.wait({task}, timeout=5)  # asyncio.wait isn't recognised
    assert task in done
    with pytest.raises(AssertionError, match="never released"):
        task.result()
