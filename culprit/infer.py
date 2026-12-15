"""Find periodic loops in a trace that has no libculprit markers.

A timer-driven loop shows up in the kernel trace as a thread that blocks
(MsgReceive for a timer pulse, a sleep, a sigwait) and is woken by the kernel's
timer at a steady period. From those wake-ups we rebuild the release grid and
the cycles:

- period: the median gap between wake-ups, refined by a least-squares fit
  over the grid, so a few late or skipped wake-ups do not skew it;
- release of cycle k: the grid point, anchored on the earliest wake-up relative
  to the grid (wake-ups can only be late, never early);
- a cycle runs from its release until the thread next blocks waiting for the
  timer; if it was still busy with an earlier cycle at the release (an overrun),
  it runs from the release itself;
- deadline: the period (an implicit deadline), unless the user gives one.

Loops released by another thread's message (event-driven) have no timer to
anchor them, so they still need the markers.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from statistics import mean, median

from .model import Cycle, Interval, Model, ThreadKey

KERNEL_PID = 1
RELEASE_STATES = {"RECEIVE", "NANOSLEEP", "SIGWAITINFO", "SIGSUSPEND"}
MIN_CYCLES = 20
MIN_PERIOD_NS = 50_000
REGULAR_SHARE = 0.8  # this share of wake-up gaps must sit near a whole number of periods


@dataclass
class Inferred:
    key: ThreadKey
    period_ns: int
    deadline_ns: int
    cycles: int


def _timer_wake(model: Model, iv: Interval) -> bool:
    """The wait ended because a timer expired (not because another app thread woke it)."""
    if iv.state == "NANOSLEEP":
        return True
    w = iv.waker
    if w is None:
        return False
    if w.kind == "irq":
        return True
    if w.kind == "thread" and w.key is not None and w.key[0] == KERNEL_PID:
        th = model.threads.get(w.key)
        name = (th.name or "").lower() if th else ""
        return not name or "clock" in name or "timer" in name
    return False


def _fit_grid(wakes: list[int], p: float) -> tuple[float, float, list[int]]:
    """Release grid (period, phase) under the wake-ups, and each wake-up's grid index.

    Wake-ups are only ever late, so a plain least-squares fit is dragged upwards by the
    late ones. Fit the lowest quarter of the residuals instead (the on-time wake-ups),
    a few times, then put the grid under the earliest one.
    """
    period = p
    n: list[int] = []
    for _ in range(4):
        n = [round((w - wakes[0]) / period) for w in wakes]
        phase = min(w - x * period for x, w in zip(n, wakes))
        res = [w - (phase + x * period) for x, w in zip(n, wakes)]
        cut = sorted(res)[len(res) // 4]
        pts = [(x, w) for x, w, r in zip(n, wakes, res) if r <= cut]
        if len({x for x, _ in pts}) < 2:
            break
        mn, mw = mean(x for x, _ in pts), mean(w for _, w in pts)
        var = sum((x - mn) ** 2 for x, _ in pts)
        period = sum((x - mn) * (w - mw) for x, w in pts) / var
    n = [round((w - wakes[0]) / period) for w in wakes]
    phase = min(w - x * period for x, w in zip(n, wakes))
    return period, phase, n


def infer_cycles(model: Model, deadline_us: int | None = None, replace: bool = False) -> list[Inferred]:
    """Add cycles for every timer-driven thread without markers. Returns what was found.

    ``replace`` drops any marker cycles first (to compare the two methods).
    """
    if replace:
        model.cycles = []
    have = {c.key for c in model.cycles}
    found: list[Inferred] = []
    for key, th in sorted(model.threads.items()):
        if key[0] == KERNEL_PID or key in have or model.is_idle(key):
            continue
        rw = [iv for iv in th.intervals if iv.state in RELEASE_STATES and not iv.open and _timer_wake(model, iv)]
        if len(rw) < MIN_CYCLES:
            continue
        wakes = [iv.end for iv in rw]
        diffs = [b - a for a, b in zip(wakes, wakes[1:]) if b > a]
        if len(diffs) < MIN_CYCLES - 1:
            continue
        p = median(diffs)
        if p < MIN_PERIOD_NS:
            continue
        regular = sum(1 for d in diffs if round(d / p) >= 1 and abs(d / p - round(d / p)) < 0.15)
        if regular < REGULAR_SHARE * len(diffs):
            continue

        period, phase, n = _fit_grid(wakes, p)
        deadline = deadline_us * 1000 if deadline_us else round(period)

        cycles = []
        for k in range(n[-1] + 1):
            r = int(phase + k * period)
            i = bisect.bisect_left(wakes, r)
            if i >= len(rw):
                break
            if rw[i].start <= r:  # waiting at the release: the cycle starts when it is woken
                if i + 1 >= len(rw):
                    break
                begin, end = rw[i].end, rw[i + 1].start
            else:  # still busy with an earlier cycle at the release
                begin, end = r, rw[i].start
            cycles.append(Cycle(key=key, seq=k, release_ns=r, begin_ns=begin, end_ns=end, deadline_ns=deadline))
        if len(cycles) < MIN_CYCLES:
            continue
        model.cycles.extend(cycles)
        th.period_us = round(period / 1000)
        th.deadline_us = round(deadline / 1000)
        found.append(Inferred(key, round(period), deadline, len(cycles)))
    model.cycles.sort(key=lambda c: (c.key, c.seq))
    return found
