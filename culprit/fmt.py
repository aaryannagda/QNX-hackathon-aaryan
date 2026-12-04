"""Small formatting helpers shared by the CLI and the explanations."""

from __future__ import annotations


def fmt_ns(ns: int | None) -> str:
    """Compact duration: 812 ns, 41.3 us, 6.42 ms, 3.512 s."""
    if ns is None:
        return "-"
    a = abs(ns)
    if a < 1_000:
        return f"{ns} ns"
    if a < 1_000_000:
        return f"{ns / 1e3:.1f} us"
    if a < 1_000_000_000:
        return f"{ns / 1e6:.2f} ms"
    return f"{ns / 1e9:.3f} s"


def percentile(values: list[int], p: float) -> int | None:
    if not values:
        return None
    s = sorted(values)
    i = min(len(s) - 1, max(0, round(p / 100 * (len(s) - 1))))
    return s[i]
