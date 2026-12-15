"""Thread timelines, CPU occupancy and control-loop cycles built from a Trace.

The model answers the questions the blame engine asks:

* What state was thread T in at time t, and since when?  (``Thread.state_at``)
* Which kernel call put T into that blocked state?       (``Interval.call``)
* Who ended T's wait (posted the semaphore, replied, unlocked)? (``Interval.waker``)
* Who held CPU c between t0 and t1?                      (``Model.who_ran``)
* When was each control-loop cycle released, started and finished? (``Model.cycles``)

Kernel-call events carry no pid or tid, so they are attributed to whichever
thread was running on that CPU at the time. Likewise, the thread running on
the CPU where a blocked thread was made READY is the one that woke it. If an
interrupt was in progress on that CPU, the waker is the interrupt.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .parse import Event, Trace, parse_int

ThreadKey = tuple[int, int]  # (pid, tid)

RUNNING = "RUNNING"
READY = "READY"
LIFECYCLE = {"CREATE", "DESTROY"}  # THCREATE / THDESTROY are events, not states
NOT_BLOCKED = {RUNNING, READY}


@dataclass(slots=True)
class Waker:
    """What ended a blocked interval."""

    kind: str  # "thread", "irq" or "unknown"
    key: ThreadKey | None = None
    vector: str | None = None


@dataclass(slots=True)
class Interval:
    """A span of time one thread spent in one scheduling state."""

    start: int
    end: int
    state: str  # RUNNING, READY, SEM, MUTEX, REPLY, SEND, RECEIVE, NANOSLEEP, ...
    cpu: int  # CPU that logged the transition into this state
    call: Event | None = None  # kernel call that led into a blocked state
    waker: Waker | None = None  # who ended a blocked state
    open: bool = False  # still in this state when the trace ended
    prio: int | None = None  # effective priority QNX logged on the event that began this span

    @property
    def duration(self) -> int:
        return self.end - self.start


@dataclass
class Thread:
    pid: int
    tid: int
    name: str | None = None
    prio: int | None = None
    policy: str | None = None
    period_us: int | None = None
    deadline_us: int | None = None
    created_ns: int | None = None
    destroyed_ns: int | None = None
    kernel_calls: int = 0
    intervals: list[Interval] = field(default_factory=list)
    _starts: list[int] = field(default_factory=list, repr=False)
    calls: list[tuple[int, str]] = field(default_factory=list, repr=False)  # (ns, kernel call name)

    @property
    def key(self) -> ThreadKey:
        return (self.pid, self.tid)

    def calls_in(self, t0: int, t1: int) -> list[str]:
        """Names of the kernel calls this thread made in [t0, t1)."""
        i = bisect.bisect_left(self.calls, (t0, ""))
        out = []
        for ns, name in self.calls[i:]:
            if ns >= t1:
                break
            out.append(name)
        return out

    def state_at(self, t: int) -> Interval | None:
        """The interval covering time t, if the trace saw this thread then."""
        i = bisect.bisect_right(self._starts, t) - 1
        if i >= 0 and self.intervals[i].start <= t < self.intervals[i].end:
            return self.intervals[i]
        return None

    def overlapping(self, t0: int, t1: int) -> list[Interval]:
        """Intervals overlapping [t0, t1), in time order."""
        i = max(bisect.bisect_right(self._starts, t0) - 1, 0)
        out = []
        for iv in self.intervals[i:]:
            if iv.start >= t1:
                break
            if iv.end > t0:
                out.append(iv)
        return out

    def time_in_states(self, t0: int | None = None, t1: int | None = None) -> dict[str, int]:
        """Nanoseconds spent in each state, optionally clipped to [t0, t1)."""
        totals: dict[str, int] = defaultdict(int)
        ivs = self.intervals if t0 is None or t1 is None else self.overlapping(t0, t1)
        for iv in ivs:
            a = iv.start if t0 is None else max(iv.start, t0)
            b = iv.end if t1 is None else min(iv.end, t1)
            if b > a:
                totals[iv.state] += b - a
        return dict(totals)

    def ready_latencies(self) -> list[int]:
        """Durations of READY spans that ended with the thread running (scheduling latency)."""
        out = []
        for a, b in zip(self.intervals, self.intervals[1:]):
            if a.state == READY and b.state == RUNNING and not a.open:
                out.append(a.duration)
        return out


@dataclass(slots=True)
class Cycle:
    """One iteration of a periodic loop, from libculprit's cb/ce markers."""

    key: ThreadKey
    seq: int
    release_ns: int  # when the cycle should have started (trace time)
    begin_ns: int  # culprit_cycle_begin() ran
    end_ns: int | None = None  # culprit_cycle_end() ran
    deadline_ns: int | None = None  # relative deadline

    @property
    def response_ns(self) -> int | None:
        return None if self.end_ns is None else self.end_ns - self.release_ns

    @property
    def start_latency_ns(self) -> int:
        return self.begin_ns - self.release_ns

    @property
    def missed(self) -> bool:
        r = self.response_ns
        return r is not None and self.deadline_ns is not None and r > self.deadline_ns

    @property
    def overrun_ns(self) -> int:
        r = self.response_ns
        if r is None or self.deadline_ns is None:
            return 0
        return max(0, r - self.deadline_ns)


@dataclass(slots=True)
class Flow:
    """One piece of data travelling through threads, from libculprit's fb/fe markers."""

    name: str
    id: int
    begin_key: ThreadKey  # the thread that called culprit_flow_begin()
    origin_ns: int  # trace time the flow's clock started (e.g. the sample's release)
    deadline_ns: int | None
    end_key: ThreadKey | None = None  # the thread that called culprit_flow_end()
    end_ns: int | None = None

    @property
    def latency_ns(self) -> int | None:
        return None if self.end_ns is None else self.end_ns - self.origin_ns

    @property
    def missed(self) -> bool:
        lat = self.latency_ns
        return lat is not None and self.deadline_ns is not None and lat > self.deadline_ns


@dataclass(slots=True)
class Mark:
    ns: int
    key: ThreadKey | None
    text: str


@dataclass(slots=True)
class TraceGap:
    """Trace buffers lost on one CPU: events in [start, end) on that CPU are missing."""

    cpu: int
    start: int
    end: int
    buffers: int


@dataclass(slots=True)
class Span:
    """A thread occupying a CPU."""

    start: int
    end: int
    key: ThreadKey
    prio: int | None = None


@dataclass
class Model:
    trace: Trace
    threads: dict[ThreadKey, Thread]
    processes: dict[int, str]
    cycles: list[Cycle]
    marks: list[Mark]
    cpu_spans: dict[int, list[Span]]
    irq_spans: dict[int, list[tuple[int, int, str]]]
    _span_starts: dict[int, list[int]] = field(default_factory=dict, repr=False)
    gaps: list[TraceGap] = field(default_factory=list)  # lost trace buffers
    flows: list[Flow] = field(default_factory=list)  # end-to-end flows, in begin order

    def gaps_in(self, t0: int, t1: int) -> list[TraceGap]:
        return [g for g in self.gaps if g.start < t1 and g.end > t0]

    def gap_overlap(self, t0: int, t1: int) -> int:
        """Nanoseconds of [t0, t1) during which some CPU's events were lost."""
        spans = sorted((max(g.start, t0), min(g.end, t1)) for g in self.gaps_in(t0, t1))
        total, cur_a, cur_b = 0, None, None
        for a, b in spans:
            if cur_b is None or a > cur_b:
                if cur_b is not None:
                    total += cur_b - cur_a
                cur_a, cur_b = a, b
            else:
                cur_b = max(cur_b, b)
        if cur_b is not None:
            total += cur_b - cur_a
        return total

    # ------------------------------------------------------------------ lookup

    def thread(self, key: ThreadKey) -> Thread:
        return self.threads[key]

    def label(self, key: ThreadKey | None) -> str:
        """Human label: ``control (armctl 1234/4, prio 40)``."""
        if key is None:
            return "unknown"
        th = self.threads.get(key)
        proc = self.processes.get(key[0], str(key[0]))
        name = th.name if th and th.name else f"tid {key[1]}"
        prio = f", prio {th.prio}" if th and th.prio is not None else ""
        return f"{name} ({proc} {key[0]}/{key[1]}{prio})"

    def short(self, key: ThreadKey | None) -> str:
        if key is None:
            return "unknown"
        th = self.threads.get(key)
        return th.name if th and th.name else f"{self.processes.get(key[0], key[0])}/{key[1]}"

    def find_threads(self, query: str) -> list[Thread]:
        """Threads matching a name, ``tid``, ``pid/tid`` or process name."""
        q = query.strip()
        if "/" in q:
            pid, _, tid = q.partition("/")
            k = (parse_int(pid, -1), parse_int(tid, -1))
            return [self.threads[k]] if k in self.threads else []
        out = [t for t in self.threads.values() if t.name == q]
        if not out:
            out = [t for t in self.threads.values() if self.processes.get(t.pid) == q]
        if not out and q.isdigit():
            out = [t for t in self.threads.values() if t.tid == int(q) or t.pid == int(q)]
        return out

    # ------------------------------------------------------------------ queries

    def who_ran(self, cpu: int, t0: int, t1: int) -> list[tuple[ThreadKey, int]]:
        """Threads that held ``cpu`` during [t0, t1), with nanoseconds each, largest first."""
        return [(k, ns) for k, ns, _ in self.occupants(cpu, t0, t1)]

    def occupants(self, cpu: int, t0: int, t1: int) -> list[tuple[ThreadKey, int, int | None]]:
        """Like ``who_ran``, plus the highest priority each thread ran at in the window."""
        spans = self.cpu_spans.get(cpu, [])
        starts = self._span_starts.get(cpu, [])
        i = max(bisect.bisect_right(starts, t0) - 1, 0)
        while i > 0 and spans[i - 1].end > t0:
            i -= 1
        totals: dict[ThreadKey, int] = defaultdict(int)
        prios: dict[ThreadKey, int | None] = {}
        for s in spans[i:]:
            if s.start >= t1:
                break
            a, b = max(s.start, t0), min(s.end, t1)
            if b > a:
                totals[s.key] += b - a
                p = prios.get(s.key)
                prios[s.key] = s.prio if p is None else (p if s.prio is None else max(p, s.prio))
        return sorted(((k, ns, prios.get(k)) for k, ns in totals.items()), key=lambda kv: -kv[1])

    def is_idle(self, key: ThreadKey) -> bool:
        """procnto's per-CPU idle threads (idle_cpu_N, priority 0)."""
        if key[0] != 1:
            return False
        th = self.threads.get(key)
        return th is not None and ((th.name or "").startswith("idle") or th.prio == 0)

    def idle_time(self, cpu: int, t0: int, t1: int) -> int:
        """Nanoseconds of [t0, t1) in which ``cpu`` ran nothing but its idle thread."""
        busy = sum(ns for k, ns in self.who_ran(cpu, t0, t1) if not self.is_idle(k))
        return max(0, (t1 - t0) - busy)

    def cpus(self) -> list[int]:
        """CPUs the trace saw run anything."""
        return sorted(self.cpu_spans)

    def cpus_used(self, key: ThreadKey, min_share: float = 0.01) -> set[int]:
        """CPUs this thread spent at least ``min_share`` of its running time on. The floor hides
        a brief run elsewhere before the app set its runmask at startup."""
        th = self.threads.get(key)
        if th is None:
            return set()
        per_cpu: dict[int, int] = defaultdict(int)
        for iv in th.intervals:
            if iv.state == RUNNING and iv.end > iv.start:
                per_cpu[iv.cpu] += iv.end - iv.start
        total = sum(per_cpu.values())
        return {c for c, ns in per_cpu.items() if total and ns >= min_share * total}

    def irq_time(self, cpu: int, t0: int, t1: int) -> int:
        total = 0
        for a, b, _ in self.irq_spans.get(cpu, []):
            lo, hi = max(a, t0), min(b, t1)
            if hi > lo:
                total += hi - lo
        return total

    def periodic_threads(self) -> list[Thread]:
        keys = {c.key for c in self.cycles}
        return [self.threads[k] for k in sorted(keys) if k in self.threads]


# ---------------------------------------------------------------------- building


def build(trace: Trace) -> Model:
    threads: dict[ThreadKey, Thread] = {}
    processes: dict[int, str] = {}
    cycles: dict[tuple[ThreadKey, int], Cycle] = {}
    cycle_list: list[Cycle] = []
    marks: list[Mark] = []
    flows: dict[tuple[str, int], Flow] = {}
    irq_spans: dict[int, list[tuple[int, int, str]]] = defaultdict(list)

    current: dict[ThreadKey, Interval] = {}
    running: dict[int, ThreadKey | None] = {}
    last_running: dict[int, ThreadKey] = {}
    last_call: dict[ThreadKey, Event] = {}
    irq_stack: dict[int, list[tuple[int, str]]] = defaultdict(list)

    def get(key: ThreadKey) -> Thread:
        th = threads.get(key)
        if th is None:
            th = threads[key] = Thread(pid=key[0], tid=key[1])
        return th

    def owner(cpu: int) -> ThreadKey | None:
        return running.get(cpu) or last_running.get(cpu)

    # Each CPU numbers its trace buffers 1, 2, 3...; a jump means buffers were lost.
    last_ns: dict[int, int] = {}
    buf_seq: dict[int, int] = {}
    gaps: list[TraceGap] = []

    for ev in trace.events:
        cls = ev.cls
        if cls == "CONTROL" and ev.name == "BUFFER":
            seq = parse_int(ev.args.get("sequence", ""), None)
            if seq is not None:
                prev = buf_seq.get(ev.cpu)
                if prev is not None and seq > prev + 1:
                    gaps.append(TraceGap(ev.cpu, last_ns.get(ev.cpu, ev.ns), ev.ns, seq - prev - 1))
                buf_seq[ev.cpu] = seq
        last_ns[ev.cpu] = ev.ns

        if cls == "THREAD" and ev.name.startswith("TH"):
            pid, tid = ev.arg_int("pid"), ev.arg_int("tid")
            if pid is None or tid is None:
                continue
            key = (pid, tid)
            th = get(key)
            state = ev.name[2:]
            if state == "CREATE":
                th.created_ns = ev.ns
                continue
            if state == "DESTROY":
                th.destroyed_ns = ev.ns
                continue
            prio = ev.arg_int("priority", ev.arg_int("prio"))
            if prio is not None and th.prio is None:
                th.prio = prio

            prev = current.get(key)
            if prev is not None:
                prev.end = ev.ns
                if prev.state not in NOT_BLOCKED:
                    # Includes blocked -> blocked, e.g. SEND -> REPLY when the server receives.
                    prev.waker = _waker(ev.cpu, key, irq_stack, owner)
                if prev.state == RUNNING and running.get(prev.cpu) == key:
                    running[prev.cpu] = None

            iv = Interval(start=ev.ns, end=ev.ns, state=state, cpu=ev.cpu, prio=prio)
            if state not in NOT_BLOCKED:
                lc = last_call.get(key)
                ran_from = prev.start if prev is not None and prev.state == RUNNING else None
                if lc is not None and (ran_from is None or lc.ns >= ran_from):
                    iv.call = lc
            if state == RUNNING:
                running[ev.cpu] = key
                last_running[ev.cpu] = key
            th.intervals.append(iv)
            th._starts.append(iv.start)
            current[key] = iv

        elif cls == "KER_CALL":
            k = owner(ev.cpu)
            if k is not None:
                last_call[k] = ev
                th = get(k)
                th.kernel_calls += 1
                th.calls.append((ev.ns, ev.name))

        elif cls == "INT_ENTR":
            irq_stack[ev.cpu].append((ev.ns, ev.name))

        elif cls == "INT_EXIT":
            if irq_stack[ev.cpu]:
                start, vector = irq_stack[ev.cpu].pop()
                irq_spans[ev.cpu].append((start, ev.ns, vector))

        elif cls == "PROCESS":
            pid, name = ev.arg_int("pid"), ev.args.get("name")
            tid = ev.arg_int("tid")
            if pid is not None and name:
                name = name.strip('"')
                if tid is not None:  # PROCTHREAD_NAME: a thread's name, not its process's
                    th = get((pid, tid))
                    th.name = th.name or name
                else:
                    processes[pid] = PurePosixPath(name).name or name

        # Thread names from any event that carries pid, tid and name (e.g. PROCTHREAD_NAME).
        if (
            ev.culprit is None
            and cls not in ("PROCESS", "KER_CALL", "KER_EXIT")
            and "name" in ev.args
            and "tid" in ev.args
        ):
            pid, tid = ev.arg_int("pid"), ev.arg_int("tid")
            if pid is not None and tid is not None:
                th = get((pid, tid))
                th.name = th.name or ev.args["name"].strip('"')

        if ev.culprit is not None:
            _culprit_marker(ev, get, owner, cycles, cycle_list, marks, flows)

    end = trace.duration_ns
    for iv in current.values():
        iv.end = max(end, iv.start)
        iv.open = True
    for th in threads.values():
        th.calls.sort()
        for c in (c for c in cycle_list if c.key == th.key and c.deadline_ns is None):
            us = th.deadline_us or th.period_us
            c.deadline_ns = us * 1000 if us else None

    cpu_spans: dict[int, list[Span]] = defaultdict(list)
    for th in threads.values():
        for iv in th.intervals:
            if iv.state == RUNNING and iv.end > iv.start:
                cpu_spans[iv.cpu].append(Span(iv.start, iv.end, th.key, iv.prio))
    for spans in cpu_spans.values():
        spans.sort(key=lambda s: s.start)

    model = Model(
        trace=trace,
        threads=threads,
        processes=processes,
        cycles=sorted(cycle_list, key=lambda c: (c.key, c.seq)),
        marks=marks,
        cpu_spans=dict(cpu_spans),
        irq_spans=dict(irq_spans),
        gaps=gaps,
        flows=sorted(flows.values(), key=lambda f: (f.name, f.origin_ns)),
    )
    model._span_starts = {cpu: [s.start for s in spans] for cpu, spans in model.cpu_spans.items()}
    return model


def _waker(cpu, key, irq_stack, owner) -> Waker:
    if irq_stack[cpu]:
        return Waker("irq", vector=irq_stack[cpu][-1][1])
    k = owner(cpu)
    if k is not None and k != key:
        return Waker("thread", key=k)
    return Waker("unknown")


def _culprit_marker(ev, get, owner, cycles, cycle_list, marks, flows) -> None:
    f = ev.culprit
    pid, tid = parse_int(f.get("pid", ""), None), parse_int(f.get("tid", ""), None)
    key = (pid, tid) if pid is not None and tid is not None else owner(ev.cpu)
    if key is None:
        return
    kind = f.get("kind")
    if kind == "reg":
        th = get(key)
        th.name = f.get("name") or th.name
        th.prio = parse_int(f.get("prio", ""), th.prio)
        th.policy = f.get("policy") or th.policy
        th.period_us = parse_int(f.get("period_us", ""), None) or th.period_us
        th.deadline_us = parse_int(f.get("deadline_us", ""), None) or th.deadline_us
    elif kind == "cb":
        seq = parse_int(f.get("seq", ""), None)
        if seq is None:
            return
        now_ns = parse_int(f.get("now_ns", ""), None)
        release_ns = parse_int(f.get("release_ns", ""), None)
        lateness = now_ns - release_ns if now_ns is not None and release_ns is not None else 0
        th = get(key)
        us = th.deadline_us or th.period_us
        c = Cycle(
            key=key,
            seq=seq,
            release_ns=ev.ns - lateness,
            begin_ns=ev.ns,
            deadline_ns=us * 1000 if us else None,
        )
        cycles[(key, seq)] = c
        cycle_list.append(c)
    elif kind == "ce":
        seq = parse_int(f.get("seq", ""), None)
        c = cycles.get((key, seq))
        if c is not None:
            c.end_ns = ev.ns
    elif kind == "mark":
        marks.append(Mark(ev.ns, key, f.get("text", "")))
    elif kind == "fb":
        fid = parse_int(f.get("id", ""), None)
        if fid is None:
            return
        now_ns = parse_int(f.get("now_ns", ""), None)
        origin = parse_int(f.get("origin_ns", ""), None)
        age = now_ns - origin if now_ns is not None and origin is not None else 0
        us = parse_int(f.get("deadline_us", ""), None)
        name = f.get("flow") or "flow"
        flows[(name, fid)] = Flow(name, fid, key, ev.ns - age, us * 1000 if us else None)
    elif kind == "fe":
        fid = parse_int(f.get("id", ""), None)
        fl = flows.get((f.get("flow") or "flow", fid))
        if fl is not None and fl.end_ns is None:
            fl.end_key, fl.end_ns = key, ev.ns
