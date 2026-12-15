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
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .model import READY, RUNNING, Cycle, Model, ThreadKey

MAX_DEPTH = 6
LOCK_STATES = {"SEM", "MUTEX", "CONDVAR", "JOIN"}
MSG_STATES = {"SEND", "REPLY"}
WAKE_STATES = {"RECEIVE", "NANOSLEEP", "SIGWAITINFO", "SIGSUSPEND", "INTR"}
OBJ_ARGS = ("sync_p", "coid", "chid", "rcvid")

# Waits another thread can end with a message, pulse or signal (event-driven loops).
EVENT_STATES = {"RECEIVE", "SIGWAITINFO", "SIGSUSPEND"}
KERNEL_PID = 1  # procnto: on QNX 8 timer pulses are delivered by its clock_cpu_N threads

INVERSION_MECHANISM = {
    "SEM": "semaphore",
    "MUTEX": "mutex_without_pi",
    "CONDVAR": "condvar",
    "REPLY": "fixed_priority_server",
    "SEND": "fixed_priority_server",
    "RECEIVE": "event",
    "SIGWAITINFO": "event",
    "SIGSUSPEND": "event",
}
# Waits through which QNX never passes the waiter's priority on to the thread it waits for.
NO_INHERIT = {"SEM", "CONDVAR", "JOIN"} | EVENT_STATES

# Waits on the system itself rather than on another application thread: (cause).
SPECIAL_WAITS = {
    "WAITPAGE": "paging",  # page fault being handled
    "STACK": "paging",  # stack growing into unmapped memory
    "WAITTHREAD": "thread_create",
    "NET_REPLY": "network",  # Qnet: another node
    "NET_SEND": "network",
    "STOPPED": "stopped",  # debugger or SIGSTOP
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
    prio: int | None = None  # effective priority during this span (highest, for "ran" nodes)
    cpu: int | None = None  # for ready nodes: the CPU the thread was waiting for

    def to_dict(self, model: Model) -> dict:
        d = {"kind": self.kind, "thread": model.short(self.key) if self.key else None, "t0_ns": self.t0, "ns": self.ns}
        for k in ("state", "call", "obj", "waker", "prio"):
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
    waiter: ThreadKey | None = None  # for inversions: the thread waiting at the link that lost the priority
    ready: ThreadKey | None = None  # the thread that was ready but kept off the CPU, if any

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
    waiter: ThreadKey | None = None
    ready: ThreadKey | None = None
    gap_cycles: int = 0  # cycles in this finding that overlap lost trace buffers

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
            nodes.append(Node("running", key, a, b, b - a, state=RUNNING, prio=iv.prio))
        elif iv.state == READY:
            cpu = _cpu_it_waited_for(th, iv)
            n = Node("ready", key, a, b, b - a, state=READY, prio=iv.prio, cpu=cpu)
            for other, ns, prio in model.occupants(cpu, a, b):
                # The idle thread never keeps anyone off the CPU; time it "held" while a thread
                # was ready went to interrupt handling or dispatch.
                if other != key and not model.is_idle(other):
                    n.children.append(Node("ran", other, a, b, ns, prio=prio))
            irq = model.irq_time(cpu, a, b)
            if irq:
                n.children.append(Node("irq", None, a, b, irq))
            nodes.append(n)
        else:
            n = Node("blocked", key, a, b, b - a, state=iv.state, prio=iv.prio)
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


def _node_prio(model: Model, n: Node | None) -> int | None:
    """Priority a node's thread had during that span, else its base priority."""
    if n is None:
        return None
    return n.prio if n.prio is not None else _prio(model, n.key)


def _broken_hop(model: Model, path: list[Node], pm: int) -> Node | None:
    """The first wait in the chain where the priority fell below the culprit's (pm).

    Up to that link every thread outranked the culprit, so the culprit could not
    have held them up; from there on it could. Semaphores, condition variables,
    joins and pulses never pass priority on, so such a link is broken as soon as
    the thread being waited for ranks below pm. Mutexes and messages normally do;
    that link counts as broken only when the thread being waited for is seen ready
    or running below pm. A holder that stayed blocked gives no evidence either way,
    so look further down the chain.
    """
    blocked = [(i, n) for i, n in enumerate(path) if n.kind == "blocked" and n.holder is not None]
    for i, n in blocked:
        nxt = path[i + 1] if i + 1 < len(path) else None
        if n.state in NO_INHERIT:
            hp = _node_prio(model, nxt) if nxt is not None else _prio(model, n.holder)
            if hp is not None and hp < pm:
                return n
        elif nxt is not None and nxt.kind in ("ready", "running") and nxt.prio is not None and nxt.prio < pm:
            return n
    return blocked[-1][1] if blocked else None


def _from_thread(n: Node) -> bool:
    """The wait was ended by an application thread, not by the kernel's timer or an interrupt."""
    return n.holder is not None and n.holder[0] != KERNEL_PID


def _wake_kind(model: Model, n: Node) -> str:
    """For a wait not ended by an application thread: "timer" or "interrupt" (hardware).

    On QNX 8 timer expiries are delivered by procnto's clock_cpu_N threads. An InterruptWait()
    shows as the INTR state. Anything else is taken to be a timer, as before.
    """
    if n.state == "INTR":
        return "interrupt"
    if n.state == "NANOSLEEP" or n.holder is None:
        return "timer"
    th = model.threads.get(n.holder)
    name = (th.name or "").lower() if th else ""
    if "clock" in name or "timer" in name:
        return "timer"
    if "intr" in name or "interrupt" in name or "irq" in name:
        return "interrupt"
    return "timer"


def classify(
    model: Model,
    victim: ThreadKey,
    path: list[Node],
    leaf: Node,
    release_wait: Node | None = None,
    in_flow: bool = False,
) -> Diagnosis | None:
    """Name the cause behind one root-to-leaf path.

    ``release_wait`` is the victim's wait for this cycle's trigger (its timer pulse or input),
    if it was still waiting when the cycle was due. Any other wait of the victim's own is one
    it chose mid-cycle, possibly in an earlier cycle that overran into this one.
    ``in_flow``: the window is an end-to-end flow and the victim is its last stage.
    """
    full = path + [leaf]
    first_block = next((n for n in full if n.kind == "blocked"), None)  # the victim's own wait, if any
    last_block = next((n for n in reversed(path) if n.kind == "blocked"), None)  # the wait just above the leaf
    state = first_block.state if first_block else None
    obj = first_block.obj if first_block else None
    call = first_block.call if first_block else None
    holder = first_block.holder if first_block else None

    def diag(cause, mechanism=None, culprit=None, holder_=holder, waiter=None, ready=None):
        return Diagnosis(cause, mechanism, victim, culprit, holder_, state, obj, call, leaf.ns, full, waiter, ready)

    if leaf.ns <= 0:
        return None

    # 1. The victim waited for a timer or an interrupt. On QNX 8 timer pulses are delivered by a
    #    kernel thread, so the chain below this point is about delivery, not about a resource.
    if (
        first_block is not None
        and first_block.key == victim
        and first_block.state in WAKE_STATES
        and not _from_thread(first_block)
    ):
        kind = _wake_kind(model, first_block)
        if in_flow and kind == "timer":  # the last stage only picks data up on its own tick
            return diag("late_wakeup", "sampling", holder_=None)
        if first_block is release_wait:  # still waiting for its release
            return diag("late_wakeup", None if kind == "timer" else "interrupt", holder_=None)
        if kind == "interrupt":  # waited for a device mid-cycle
            return diag("hardware", "own", culprit=victim, holder_=victim)
        return diag("sleep", mechanism=first_block.state.lower(), holder_=None)  # chose to wait mid-cycle
    # A wait ended by another thread's message or pulse (event-driven loops) falls through:
    # the chain below it says why that thread sent it late.

    # 2. Somewhere in the chain a thread waited on the system itself: page faults, thread
    #    creation, another node, a debugger.
    special = next(
        (n for n in full if n.kind == "blocked" and n.state in SPECIAL_WAITS and n.key and n.key[0] != KERNEL_PID),
        None,
    )
    if special is not None:
        own = "own" if special.key == victim else "chain"
        return diag(SPECIAL_WAITS[special.state], own, culprit=special.key, holder_=special.key)

    # 3. Further down the chain an application thread was itself waiting for its own timer or
    #    for hardware. (procnto's own interrupt threads only deliver those; skip them.)
    nested = next(
        (
            n
            for n in reversed(full)
            if n.kind == "blocked"
            and n.key != victim
            and n.key is not None
            and n.key[0] != KERNEL_PID
            and n.state in WAKE_STATES
            and not _from_thread(n)
        ),
        None,
    )
    if nested is not None:
        if _wake_kind(model, nested) == "interrupt":
            return diag("hardware", "chain", culprit=nested.key, holder_=nested.key)
        return diag("late_wakeup", "upstream", culprit=nested.key, holder_=nested.key)

    if leaf.kind == "running":
        if leaf.key == victim:
            return diag("execution", culprit=victim, holder_=None)
        if last_block is not None and last_block.state in EVENT_STATES:
            return diag("late_input", culprit=leaf.key, holder_=leaf.key)
        if last_block is not None and last_block.state in MSG_STATES:
            return diag("slow_server", culprit=leaf.key, holder_=leaf.key)
        if last_block is not None and last_block.state in LOCK_STATES:
            return diag("critical_section", mechanism=last_block.state.lower(), culprit=leaf.key, holder_=leaf.key)
        return diag("blocked", culprit=leaf.key)

    if leaf.kind == "ran" and leaf.key is not None and leaf.key[0] == KERNEL_PID:
        # On QNX 8 interrupts and timers are handled by procnto's own threads (clock_cpu_N and
        # others), so interrupt load shows up as those threads taking the CPU.
        return diag("interrupts", "kernel", culprit=leaf.key, holder_=path[-1].key if path else None)

    if leaf.kind == "ran":
        waiting = path[-1].key  # the READY thread
        # Priorities as QNX logged them at the time, so inheritance boosts count.
        pv = _node_prio(model, path[0]) if path and path[0].key == victim else _prio(model, victim)
        pm = _node_prio(model, leaf)
        if waiting == victim:
            if pv is not None and pm is not None and pm > pv:
                return diag("preemption", culprit=leaf.key, holder_=None)
            same = pv is not None and pv == pm
            return diag("cpu_contention", "same_priority" if same else None, culprit=leaf.key, holder_=None)
        ph = _node_prio(model, path[-1])
        if None not in (pv, pm, ph) and pv > pm > ph:
            hop = _broken_hop(model, path, pm) or last_block
            return diag(
                "inversion",
                INVERSION_MECHANISM.get(hop.state, "other"),
                culprit=leaf.key,
                holder_=hop.holder or waiting,
                waiter=hop.key,
                ready=waiting,
            )
        if pv is not None and pm is not None and pm >= pv:
            return diag("preemption", mechanism="via_dependency", culprit=leaf.key, holder_=waiting, ready=waiting)
        return diag("cpu_contention", mechanism="via_dependency", culprit=leaf.key, holder_=waiting, ready=waiting)

    if leaf.kind == "irq":
        return diag("interrupts")

    if leaf.kind == "blocked":
        if leaf.key == victim and leaf.state in WAKE_STATES:
            return diag("late_wakeup", holder_=None)
        return diag("blocked", culprit=leaf.holder)

    return diag("unknown", holder_=None)


def release_wait(model: Model, cycle: Cycle, tree: list[Node]) -> Node | None:
    """The victim's wait for this cycle's trigger: its last wait that ended before the cycle
    began and started after the previous cycle ended. None if it was not waiting (for example,
    the previous cycle overran and the trigger was already pending)."""
    prev_end = next(
        (c.end_ns for c in model.cycles if c.key == cycle.key and c.seq == cycle.seq - 1 and c.end_ns is not None),
        None,
    )
    found = None
    for n in tree:
        if n.kind != "blocked" or n.t1 > cycle.begin_ns:
            continue
        if prev_end is None or n.t0 >= prev_end:
            found = n
    return found


def diagnose_cycle(model: Model, cycle: Cycle, in_flow: bool = False) -> tuple[list[Node], list[Diagnosis]]:
    """Blame tree for one cycle (or flow) and its diagnoses, largest lost time first."""
    if cycle.end_ns is None:
        return [], []
    tree = blame_window(model, cycle.key, cycle.release_ns, cycle.end_ns)
    rw = None if in_flow else release_wait(model, cycle, tree)
    merged: dict[tuple, Diagnosis] = {}
    for path, leaf in leaves(tree):
        d = classify(model, cycle.key, path, leaf, rw, in_flow)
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
    return [_report(model, key, [c for c in model.cycles if c.key == key and c.end_ns is not None]) for key in keys]


@dataclass
class FlowReport:
    name: str
    begin_keys: list[ThreadKey]  # where the flow starts (usually one thread)
    report: ThreadReport  # cycles are the flow's instances, keyed on its last stage


def analyze_flows(model: Model, end_threads: list[ThreadKey] | None = None) -> list[FlowReport]:
    """Diagnose every late end-to-end flow, blaming back from its last stage.

    Each flow instance becomes a window from its origin to culprit_flow_end(), on the
    thread that ended it. The blame chain follows that thread's waits back through the
    stages before it (messages, pulses, locks), so a late flow is pinned on the stage,
    and the mechanism, that held it up.
    """
    by_name: dict[str, list] = defaultdict(list)
    for fl in model.flows:
        if fl.end_ns is not None and fl.end_key is not None:
            by_name[fl.name].append(fl)
    out = []
    for name, fls in sorted(by_name.items()):
        end_key = Counter(fl.end_key for fl in fls).most_common(1)[0][0]
        if end_threads and end_key not in end_threads:
            continue
        cycles = [
            Cycle(key=fl.end_key, seq=fl.id, release_ns=fl.origin_ns, begin_ns=fl.origin_ns, end_ns=fl.end_ns,
                  deadline_ns=fl.deadline_ns)
            for fl in fls
            if fl.end_key == end_key
        ]
        begins = [k for k, _ in Counter(fl.begin_key for fl in fls).most_common()]
        out.append(FlowReport(name, begins, _report(model, end_key, cycles, in_flow=True)))
    return out


def _report(model: Model, key: ThreadKey, cycles: list[Cycle], in_flow: bool = False) -> ThreadReport:
    """Findings for one thread's cycles (or one flow's instances)."""
    missed = [c for c in cycles if c.missed]
    groups: dict[tuple, Finding] = {}
    best: dict[tuple, int] = defaultdict(int)
    for c in missed:
        lost_trace = model.gap_overlap(c.release_ns, c.end_ns) if model.gaps else 0
        if lost_trace * 5 >= c.end_ns - c.release_ns:
            # A fifth or more of the cycle has no trace data: don't guess.
            d = Diagnosis("trace_gap", None, key, None, None, None, None, None, lost_trace, [])
        else:
            _, diags = diagnose_cycle(model, c, in_flow)
            d = primary(c, diags)
        if d is None:
            continue
        f = groups.get(d.group)
        if f is None:
            f = groups[d.group] = Finding(
                d.cause, d.mechanism, d.victim, d.culprit, d.holder, d.state, d.obj, d.call,
                waiter=d.waiter, ready=d.ready,
            )
        f.cycles.append(c)
        f.lost.append(d.lost_ns)
        if lost_trace and d.cause != "trace_gap":
            f.gap_cycles += 1
        if c.overrun_ns >= best[d.group]:
            best[d.group] = c.overrun_ns
            f.example = d
    findings = sorted(groups.values(), key=lambda f: (-len(f.cycles), -f.total_lost_ns))
    worst = max(cycles, key=lambda c: c.response_ns or 0) if cycles else None
    tree, diags = diagnose_cycle(model, worst, in_flow) if worst else ([], [])
    return ThreadReport(key, cycles, missed, findings, worst, tree, diags)
