"""Command-line interface: ``culprit <command> TRACE``.

TRACE is either traceprinter text (any extension) or a .kev file, in which case
QNX's traceprinter is run to convert it.
"""

from __future__ import annotations

import argparse
import json
import sys
import textwrap
from collections import Counter

from . import __version__
from .blame import analyze
from .explain import describe, report_to_dict, tree_lines
from .fmt import fmt_ns, percentile
from .model import READY, RUNNING, Model, build
from .parse import Trace, load


def _load(args: argparse.Namespace) -> tuple[Trace, Model]:
    trace = load(args.trace, traceprinter=args.traceprinter, cycles_per_sec=args.cps)
    return trace, build(trace)


# ---------------------------------------------------------------------- summary


def cmd_summary(args: argparse.Namespace) -> int:
    trace, model = _load(args)
    out = sys.stdout
    duration = trace.duration_ns or 1

    print(f"Trace     {trace.source}", file=out)
    print(
        f"          {len(trace.events)} events, {trace.ncpu} CPU(s), {fmt_ns(trace.duration_ns)}, "
        f"{trace.cycles_per_sec:,} cycles/s",
        file=out,
    )
    if trace.header.get("TRACE_TRACELOGGER_ARGS"):
        print(f"          captured with: {trace.header['TRACE_TRACELOGGER_ARGS']}", file=out)
    if trace.unparsed:
        print(f"          {len(trace.unparsed)} line(s) not understood (see: culprit dump --unparsed)", file=out)
    print(file=out)

    rows = []
    for th in model.threads.values():
        states = th.time_in_states()
        lat = th.ready_latencies()
        rows.append((states.get(RUNNING, 0), th, states, lat))
    rows.sort(key=lambda r: -r[0])

    print(f"Threads by CPU time (top {args.top} of {len(rows)})", file=out)
    print(f"  {'thread':<34} {'prio':>4} {'cpu%':>6} {'ready p99':>10} {'ready max':>10}  most blocked in", file=out)
    for run, th, states, lat in rows[: args.top]:
        blocked = {s: v for s, v in states.items() if s not in (RUNNING, READY)}
        top_block = max(blocked.items(), key=lambda kv: kv[1]) if blocked else None
        block_txt = f"{top_block[0]} {fmt_ns(top_block[1])}" if top_block else ""
        prio = "" if th.prio is None else str(th.prio)
        print(
            f"  {model.short(th.key)[:22]:<22} {th.pid:>6}/{th.tid:<4} {prio:>4} "
            f"{100 * run / duration:>5.1f}% {fmt_ns(percentile(lat, 99)):>10} "
            f"{fmt_ns(max(lat) if lat else None):>10}  {block_txt}",
            file=out,
        )

    periodic = model.periodic_threads()
    if periodic:
        print(file=out)
        print("Periodic threads (libculprit markers)", file=out)
        for th in periodic:
            cs = [c for c in model.cycles if c.key == th.key and c.end_ns is not None]
            missed = [c for c in cs if c.missed]
            resp = [c.response_ns for c in cs if c.response_ns is not None]
            worst = max(cs, key=lambda c: c.response_ns or 0) if cs else None
            print(
                f"  {model.label(th.key)}: period {fmt_ns((th.period_us or 0) * 1000)}, "
                f"deadline {fmt_ns((th.deadline_us or th.period_us or 0) * 1000)}",
                file=out,
            )
            print(
                f"    {len(cs)} cycles, {len(missed)} missed"
                + (f" ({100 * len(missed) / len(cs):.1f}%)" if cs else "")
                + f", response p50 {fmt_ns(percentile(resp, 50))}, p99 {fmt_ns(percentile(resp, 99))}"
                + (f", worst {fmt_ns(worst.response_ns)} (cycle {worst.seq})" if worst else ""),
                file=out,
            )
    return 0


# ---------------------------------------------------------------------- analyze


def _wrap(label: str, text: str, indent: int) -> str:
    pad = " " * indent
    return textwrap.fill(text, width=100, initial_indent=f"{pad}{label:<5}", subsequent_indent=pad + " " * 5)


def cmd_analyze(args: argparse.Namespace) -> int:
    trace, model = _load(args)
    keys = None
    if args.thread:
        found = model.find_threads(args.thread)
        if not found:
            raise ValueError(f"no thread matches {args.thread!r} (try a name, tid, or pid/tid)")
        keys = [t.key for t in found]
    reports = analyze(model, keys)
    failed = bool(args.fail_on_miss and any(r.missed for r in reports))

    if args.json:
        print(json.dumps(report_to_dict(model, reports), indent=2))
        return 1 if failed else 0

    if not reports:
        print(
            "No periodic threads with cycle markers found. Link the app with libculprit and call "
            "culprit_cycle_begin()/culprit_cycle_end() so Culprit knows each cycle's deadline."
        )
        return 0

    for r in reports:
        cycles, missed = r.cycles, r.missed
        resp = [c.response_ns for c in cycles if c.response_ns is not None]
        deadline = cycles[0].deadline_ns if cycles else None
        print(model.label(r.key))
        if not cycles:
            print("  no complete cycles in the trace\n")
            continue
        share = f" ({100 * len(missed) / len(cycles):.1f}%)" if cycles else ""
        print(
            f"  {len(missed)} of {len(cycles)} cycles missed the {fmt_ns(deadline)} deadline{share}. "
            f"Response p50 {fmt_ns(percentile(resp, 50))}, p99 {fmt_ns(percentile(resp, 99))}, "
            f"worst {fmt_ns(max(resp, default=None))}."
        )
        for i, f in enumerate(r.findings[: args.top], start=1):
            d = describe(model, f)
            worst = f.worst_cycle
            print()
            print(f"  #{i} {d['title']}")
            print(
                f"     {len(f.cycles)} miss(es), {fmt_ns(f.total_lost_ns // len(f.cycles))} lost per miss, "
                f"worst cycle {worst.seq} ({fmt_ns(worst.response_ns)} response)"
            )
            for line in d["chain"]:
                print(f"     {line}")
            print(_wrap("Why", d["why"], 5))
            print(_wrap("Fix", d["fix"], 5))
        if len(r.findings) > args.top:
            print(f"\n  ...and {len(r.findings) - args.top} more finding(s); use --top or --json")
        if args.tree and r.worst is not None and r.worst.response_ns:
            w = r.worst
            print()
            print(
                f"  Blame tree, worst cycle {w.seq}: released at {w.release_ns / 1e6:.3f} ms, finished "
                f"{fmt_ns(w.response_ns)} later (deadline {fmt_ns(w.deadline_ns)})"
            )
            for line in tree_lines(model, r.worst_tree, w.response_ns):
                print(f"  {line}")
        print()
    return 1 if failed else 0


# ------------------------------------------------------------------------- dump


def cmd_dump(args: argparse.Namespace) -> int:
    trace = load(args.trace, traceprinter=args.traceprinter, cycles_per_sec=args.cps)
    if args.unparsed:
        for lineno, text in trace.unparsed:
            print(f"{lineno}: {text}")
        return 0
    if args.classes:
        counts = Counter((e.cls, e.name) for e in trace.events)
        for (cls, name), n in counts.most_common():
            print(f"{n:>8}  {cls}:{name}")
        return 0
    shown = 0
    for e in trace.events:
        if args.cls and e.cls != args.cls:
            continue
        if args.name and e.name != args.name:
            continue
        record = {"ns": e.ns, "cpu": e.cpu, "cls": e.cls, "name": e.name, "args": e.args}
        if e.num is not None:
            record["num"] = e.num
        if e.culprit:
            record["culprit"] = e.culprit
        print(json.dumps(record))
        shown += 1
        if args.limit and shown >= args.limit:
            break
    return 0


# ------------------------------------------------------------------------- main


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="culprit", description="Causal analysis of QNX 8.0 kernel traces.")
    p.add_argument("--version", action="version", version=f"culprit {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("trace", help="traceprinter text output, or a .kev file")
        sp.add_argument("--traceprinter", help="path to QNX traceprinter (for .kev input)")
        sp.add_argument("--cps", type=int, help="cycles per second, if the trace header lacks it")

    a = sub.add_parser("analyze", help="explain every missed deadline: blame chains, causes and fixes")
    add_common(a)
    a.add_argument("--thread", help="only this periodic thread (name, tid or pid/tid)")
    a.add_argument("--top", type=int, default=5, help="findings to show per thread (default 5)")
    a.add_argument("--tree", action="store_true", help="also print the full blame tree of the worst cycle")
    a.add_argument("--json", action="store_true", help="machine-readable report (input for the AI layer)")
    a.add_argument("--fail-on-miss", action="store_true", help="exit 1 if any deadline was missed (for CI)")
    a.set_defaults(func=cmd_analyze)

    s = sub.add_parser("summary", help="threads, CPU use and deadline misses at a glance")
    add_common(s)
    s.add_argument("--top", type=int, default=15, help="how many threads to list (default 15)")
    s.set_defaults(func=cmd_summary)

    d = sub.add_parser("dump", help="print parsed events as JSON lines (for debugging the parser)")
    add_common(d)
    d.add_argument("--cls", help="only this event class, e.g. THREAD or KER_CALL")
    d.add_argument("--name", help="only this event name, e.g. THREADY or SYNC_SEM_WAIT")
    d.add_argument("--limit", type=int, default=0, help="stop after N events")
    d.add_argument("--classes", action="store_true", help="count events by class and name")
    d.add_argument("--unparsed", action="store_true", help="show lines the parser did not understand")
    d.set_defaults(func=cmd_dump)
    return p


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"culprit: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
