"""Blame chains: why was a cycle late?

For a missed cycle, every nanosecond between its release and its end is
attributed:

* **running**: the thread's own work.
* **ready**: it could run but did not. Whoever held the CPU is charged.
* **blocked**: it waited on a semaphore, mutex, reply and so on. The thread
  that ended the wait (the *holder*) is followed, and its own timeline over
  the same span is attributed the same way, recursively.

The result is a tree. Each path from the root to a leaf is one reason for
lost time, for example::

    control blocked on SEM 0x8040 -> telemetry ready -> planner ran 5.92 ms

``classify`` turns each path into a cause, such as a priority inversion
through a semaphore. ``analyze`` picks the main cause of every missed cycle
and groups the misses into findings.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass, field

from .model import READY, RUNNING, Cycle, Model, ThreadKey

MAX_DEPTH = 6
LOCK_STATES = {"SEM", "MUTEX", "CONDVAR", "JOIN"}
MSG_STATES = {"SEND", "REPLY"}
WAKE_STATES = {"RECEIVE", "NANOSLEEP", "SIGWAITINFO", "SIGSUSPEND", "INTR"}
OBJ_ARGS = ("sync_p", "coid", "chid", "rcvid")

INVERSION_MECHANISM = {
    "SEM": "semaphore",
    "MUTEX": "mutex_without_pi",
    "CONDVAR": "condvar",
    "REPLY": "fixed_priority_server",
    "SEND": "fixed_priority_server",
}


@dataclass
class Node:
    """One span of a thread's time within the window being explained."""

    kind: str  # running | ready | blocked | ran | irq | unseen
    key: ThreadKey | None  # the thread this node is about
    t0: int
    t1: int
    ns: int  # time attributed to this node
    state: str | None = None
    call: str | None = None  # kernel call that led into a blocked state
    obj: str | None = None  # sync_p / coid / chid of that call
    holder: ThreadKey | None = None  # for blocked nodes: who ended the wait
    waker: str | None = None  # for blocked nodes woken by an interrupt, or never woken
    children: list["Node"] = field(default_factory=list)

    def to_dict(self, model: Model) -> dict:
        d = {"kind": self.kind, "thread": model.short(self.key) if self.key else None, "t0_ns": self.t0, "ns": self.ns}
        for k in ("state", "call", "obj", "waker"):
            if getattr(self, k):
                d[k] = getattr(self, k)
        if self.holder:
            d["holder"] = model.short(self.holder)
        if self.children:
            d["children"] = [c.to_dict(model) for c in self.children]
        return d


@dataclass
class Diagnosis:
    """One reason a cycle lost time, from one root-to-leaf path."""

    cause: str  # inversion | preemption | critical_section | slow_server | execution | cpu_contention | interrupts | late_wakeup | blocked | unknown
    mechanism: str | None
    victim: ThreadKey
    culprit: ThreadKey | None  # the thread that consumed the time
    holder: ThreadKey | None  # the thread the victim was waiting for, if any
    state: str | None  # the victim-side wait state (SEM, REPLY, ...)
    obj: str | None
    call: str | None
    lost_ns: int
    path: list[Node]

    @property
    def group(self) -> tuple:
        return (self.cause, self.mechanism, self.victim, self.culprit, self.holder, self.obj)


@dataclass
class Finding:
    """Missed cycles that share a root cause."""

    cause: str
    mechanism: str | None
    victim: ThreadKey
    culprit: ThreadKey | None
    holder: ThreadKey | None
    state: str | None
    obj: str | None
    call: str | None
    cycles: list[Cycle] = field(default_factory=list)
    lost: list[int] = field(default_factory=list)
    example: Diagnosis | None = None  # the diagnosis from the worst cycle

    @property
    def total_lost_ns(self) -> int:
        return sum(self.lost)

    @property
    def worst_cycle(self) -> Cycle:
        return max(self.cycles, key=lambda c: c.overrun_ns)


@dataclass
class ThreadReport:
    key: ThreadKey
    cycles: list[Cycle]
    missed: list[Cycle]
    findings: list[Finding]
    worst: Cycle | None
    worst_tree: list[Node]
    worst_diagnoses: list[Diagnosis]


# ----------------------------------------------------------------------- chains


def blame_window(model: Model, key: ThreadKey, t0: int, t1: int, depth: int = 0, seen: frozenset = frozenset()) -> list[Node]:
    """Attribute [t0, t1) of thread ``key``'s time to nodes, following waits recursively."""
    th = model.threads.get(key)
    if th is None or t1 <= t0:
        return [Node("unseen", key, t0, t1, max(0, t1 - t0))]
    nodes: list[Node] = []
    cursor = t0
    for iv in th.overlapping(t0, t1):
        a, b = max(iv.start, t0), min(iv.end, t1)
        if a > cursor:
            nodes.append(Node("unseen", key, cursor, a, a - cursor))
        cursor = max(cursor, b)
        if b <= a:
            continue
        if iv.state == RUNNING:
            nodes.append(Node("running", key, a, b, b - a, state=RUNNING))
        elif iv.state == READY:
            cpu = _cpu_it_waited_for(th, iv)
            n = Node("ready", key, a, b, b - a, state=READY)
            for other, ns in model.who_ran(cpu, a, b):
                if other != key:
                    n.children.append(Node("ran", other, a, b, ns))
            irq = model.irq_time(cpu, a, b)
            if irq:
                n.children.append(Node("irq", None, a, b, irq))
            nodes.append(n)
        else:
            n = Node("blocked", key, a, b, b - a, state=iv.state)
            if iv.call is not None:
                obj = next((iv.call.args[k] for k in OBJ_ARGS if k in iv.call.args), None)
                n.call, n.obj = iv.call.name, obj
            w = iv.waker
            if iv.state == "INTR":
                # An interrupt thread waiting for hardware: whoever was running when the
                # interrupt arrived did not cause the wait, so don't follow it.
                n.waker = "a hardware interrupt"
            elif w is not None and w.kind == "thread":
                n.holder = w.key
                if depth < MAX_DEPTH and w.key not in seen and w.key != key:
                    n.children = blame_window(model, w.key, a, b, depth + 1, seen | {key})
            elif w is not None and w.kind == "irq":
                n.waker = f"interrupt {w.vector}"
            elif iv.open:
                n.waker = "still blocked when the trace ended"
            nodes.append(n)
    if cursor < t1:
        nodes.append(Node("unseen", key, cursor, t1, t1 - cursor))
    return nodes


def _cpu_it_waited_for(th, iv) -> int:
    """A READY thread waits for the CPU it runs on next (or last ran on)."""
    ivs = th.intervals
    i = bisect.bisect_left(th._starts, iv.start)
    while i < len(ivs) and ivs[i] is not iv:
        i += 1
    if i == len(ivs):
        return iv.cpu
    for nxt in ivs[i + 1 : i + 64]:
        if nxt.state == RUNNING:
            return nxt.cpu
    for prev in reversed(ivs[max(0, i - 64) : i]):
        if prev.state == RUNNING:
            return prev.cpu
    return iv.cpu


def leaves(nodes: list[Node], path: tuple[Node, ...] = ()):
    """Yield (path, leaf) for every leaf under ``nodes``."""
    for n in nodes:
        if n.children:
            yield from leaves(n.children, path + (n,))
        else:
            yield list(path), n


# --------------------------------------------------------------------- classify


def _prio(model: Model, key: ThreadKey | None) -> int | None:
    th = model.threads.get(key) if key else None
    return th.prio if th else None


def classify(model: Model, victim: ThreadKey, path: list[Node], leaf: Node) -> Diagnosis | None:
    """Name the cause behind one root-to-leaf path."""
    first_block = next((n for n in path if n.kind == "blocked"), None)
    last_block = next((n for n in reversed(path) if n.kind == "blocked"), None)
    state = first_block.state if first_block else None
    obj = first_block.obj if first_block else None
    call = first_block.call if first_block else None
    holder = first_block.holder if first_block else None
    full = path + [leaf]

    def diag(cause, mechanism=None, culprit=None, holder_=holder):
        return Diagnosis(cause, mechanism, victim, culprit, holder_, state, obj, call, leaf.ns, full)

    if leaf.ns <= 0:
        return None

    # The victim was still waiting for its own wake-up (timer pulse, message) after the cycle
    # was due. On QNX 8 timer pulses are delivered by a kernel thread, so the chain below this
    # point is about delivery, not about a resource the victim needed.
    if first_block is not None and first_block.key == victim and first_block.state in WAKE_STATES:
        return diag("late_wakeup", holder_=None)

    if leaf.kind == "running":
        if leaf.key == victim:
            return diag("execution", culprit=victim, holder_=None)
        if last_block is not None and last_block.state in MSG_STATES:
            return diag("slow_server", culprit=leaf.key, holder_=leaf.key)
        if last_block is not None and last_block.state in LOCK_STATES:
            return diag("critical_section", mechanism=last_block.state.lower(), culprit=leaf.key, holder_=leaf.key)
        return diag("blocked", culprit=leaf.key)

    if leaf.kind == "ran":
        waiting = path[-1].key  # the READY thread
        pv, pm = _prio(model, victim), _prio(model, leaf.key)
        if waiting == victim:
            if pv is not None and pm is not None and pm > pv:
                return diag("preemption", culprit=leaf.key, holder_=None)
            return diag("cpu_contention", culprit=leaf.key, holder_=None)
        ph = _prio(model, waiting)
        hop = last_block.state if last_block else None
        if None not in (pv, pm, ph) and pv > pm > ph:
            return diag("inversion", INVERSION_MECHANISM.get(hop, "other"), culprit=leaf.key, holder_=waiting)
        if pv is not None and pm is not None and pm >= pv:
            return diag("preemption", mechanism="via_dependency", culprit=leaf.key, holder_=waiting)
        return diag("cpu_contention", mechanism="via_dependency", culprit=leaf.key, holder_=waiting)

    if leaf.kind == "irq":
        return diag("interrupts")

    if leaf.kind == "blocked":
        if leaf.key == victim and leaf.state in WAKE_STATES:
            return diag("late_wakeup", holder_=None)
        return diag("blocked", culprit=leaf.holder)

    return diag("unknown", holder_=None)


def diagnose_cycle(model: Model, cycle: Cycle) -> tuple[list[Node], list[Diagnosis]]:
    """Blame tree for one cycle and its diagnoses, largest lost time first."""
    if cycle.end_ns is None:
        return [], []
    tree = blame_window(model, cycle.key, cycle.release_ns, cycle.end_ns)
    merged: dict[tuple, Diagnosis] = {}
    for path, leaf in leaves(tree):
        d = classify(model, cycle.key, path, leaf)
        if d is None:
            continue
        if d.group in merged:
            m = merged[d.group]
            m.lost_ns += d.lost_ns
            if d.path[-1].ns > m.path[-1].ns:
                m.path = d.path  # keep the path with the biggest single loss as the example
        else:
            merged[d.group] = d
    return tree, sorted(merged.values(), key=lambda d: -d.lost_ns)


def primary(cycle: Cycle, diagnoses: list[Diagnosis]) -> Diagnosis | None:
    """The main reason a missed cycle was late.

    The thread's own execution counts only if it alone exceeds the deadline.
    Otherwise the biggest loss from anything else is the cause.
    """
    if not diagnoses:
        return None
    own = sum(d.lost_ns for d in diagnoses if d.cause == "execution")
    if cycle.deadline_ns is not None and own > cycle.deadline_ns:
        return next(d for d in diagnoses if d.cause == "execution")
    others = [d for d in diagnoses if d.cause != "execution"]
    return others[0] if others else diagnoses[0]


# ---------------------------------------------------------------------- analyze


def analyze(model: Model, threads: list[ThreadKey] | None = None) -> list[ThreadReport]:
    """Diagnose every missed cycle of every periodic thread (or the given ones)."""
    keys = threads or [t.key for t in model.periodic_threads()]
    reports = []
    for key in keys:
        cycles = [c for c in model.cycles if c.key == key and c.end_ns is not None]
        missed = [c for c in cycles if c.missed]
        groups: dict[tuple, Finding] = {}
        best: dict[tuple, int] = defaultdict(int)
        for c in missed:
            _, diags = diagnose_cycle(model, c)
            d = primary(c, diags)
            if d is None:
                continue
            f = groups.get(d.group)
            if f is None:
                f = groups[d.group] = Finding(
                    d.cause, d.mechanism, d.victim, d.culprit, d.holder, d.state, d.obj, d.call
                )
            f.cycles.append(c)
            f.lost.append(d.lost_ns)
            if c.overrun_ns >= best[d.group]:
                best[d.group] = c.overrun_ns
                f.example = d
        findings = sorted(groups.values(), key=lambda f: (-len(f.cycles), -f.total_lost_ns))
        worst = max(cycles, key=lambda c: c.response_ns or 0) if cycles else None
        tree, diags = diagnose_cycle(model, worst) if worst else ([], [])
        reports.append(ThreadReport(key, cycles, missed, findings, worst, tree, diags))
    return reports
