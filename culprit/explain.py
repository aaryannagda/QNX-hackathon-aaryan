"""Plain-English explanations of findings, with no AI needed.

Every finding gets:
- a title,
- the blame chain from its worst cycle, one line per hop,
- a "why" paragraph, and
- a "fix" paragraph.

The text comes from templates keyed by (cause, mechanism). The optional AI
layer starts from the same structured findings (see ``finding_to_dict``).
"""

from __future__ import annotations

from .blame import NO_INHERIT, Finding, Node, ThreadReport
from .fmt import fmt_ns
from .model import Model, ThreadKey

STATE_TEXT = {
    "SEM": "waiting on a semaphore",
    "MUTEX": "waiting for a mutex",
    "CONDVAR": "waiting on a condition variable",
    "REPLY": "waiting for a server's reply",
    "SEND": "waiting for a server to receive its message",
    "RECEIVE": "waiting for a message or pulse",
    "NANOSLEEP": "sleeping",
    "JOIN": "waiting to join a thread",
    "INTR": "waiting for an interrupt",
    "WAITPAGE": "waiting for a page fault to be handled",
    "SIGSUSPEND": "waiting for a signal",
    "SIGWAITINFO": "waiting for a signal",
    "WAITTHREAD": "waiting for a thread to be created",
    "STOPPED": "stopped",
    "STACK": "waiting for its stack to grow",
    "NET_REPLY": "waiting for a reply from another node (Qnet)",
    "NET_SEND": "waiting to send to another node (Qnet)",
}

# "through a mutex": how a waiter is linked to the thread it waits for.
LINK_NOUN = {
    "SEM": "a semaphore",
    "MUTEX": "a mutex",
    "CONDVAR": "a condition variable",
    "REPLY": "a message",
    "SEND": "a message",
    "RECEIVE": "a message or pulse",
    "JOIN": "a join",
}

# What the holder is to the waiter, by the waiter's state.
HOLDER_ROLE = {
    "SEM": "which posts it",
    "MUTEX": "which holds it",
    "CONDVAR": "which signals it",
    "REPLY": "the server",
    "SEND": "the server",
    "RECEIVE": "which sends it",
    "SIGWAITINFO": "which sends it",
    "SIGSUSPEND": "which sends it",
}

FIX_PRIORITIES = (
    "Check the priority plan. If {culprit} is not more urgent than {victim}, give it a priority below {pv}. "
    "If it is, move it to another core with a runmask (ThreadCtl _NTO_TCTL_RUNMASK), "
    "or split its work into shorter pieces."
)

TEMPLATES: dict[tuple[str, str | None], tuple[str, str, str]] = {
    ("inversion", "semaphore"): (
        "Priority inversion through a semaphore",
        "{victim} (prio {pv}) waits on a semaphore that {holder} (prio {ph}) posts. Semaphores have no owner, "
        "so QNX cannot lend {holder} the waiting thread's priority. {culprit} (prio {pm}) outranks {holder}, "
        "so it ran instead, and {victim} sat behind a thread of lower priority than its own.",
        "Protect the shared data with a pthread_mutex_t instead of a sem_t. QNX mutexes use priority "
        "inheritance by default, so {holder} would run at prio {pv} until it unlocked. If it must stay a "
        "semaphore, shorten the section {holder} holds it for, or raise {holder} above {culprit}.",
    ),
    ("inversion", "fixed_priority_server"): (
        "Priority inversion through a fixed-priority server",
        "{victim} (prio {pv}) was waiting for {holder} to handle its message. A QNX server normally runs at "
        "its client's priority while it serves it, but {holder} stayed at prio {ph}, so {culprit} (prio {pm}) "
        "preempted it. Servers stop inheriting priority when their channel is created with "
        "_NTO_CHF_FIXED_PRIORITY.",
        "Create the channel without _NTO_CHF_FIXED_PRIORITY so {holder} inherits its client's priority "
        "(the QNX default), or give {holder} a priority above {culprit}'s.",
    ),
    ("inversion", "mutex_without_pi"): (
        "Priority inversion through a mutex without priority inheritance",
        "{holder} (prio {ph}) held the mutex {victim} (prio {pv}) needed but was not boosted to {victim}'s "
        "priority, so {culprit} (prio {pm}) preempted it. QNX mutexes inherit priority by default, so this "
        "one was probably set up with a different protocol.",
        "Use the default PTHREAD_PRIO_INHERIT protocol, or PTHREAD_PRIO_PROTECT with a ceiling above "
        "{culprit}'s priority.",
    ),
    ("inversion", "condvar"): (
        "Priority inversion through a condition variable",
        "{victim} (prio {pv}) waits on a condition variable that {holder} (prio {ph}) signals. Condition "
        "variables carry no priority, so {culprit} (prio {pm}) kept {holder} from running.",
        "Raise {holder} above {culprit}, or hand the work over with MsgSend() so the priority travels with "
        "the request.",
    ),
    ("inversion", "event"): (
        "Priority inversion through an event",
        "{victim} (prio {pv}) waits for a message or pulse that {holder} (prio {ph}) sends. Waiting for a "
        "pulse lends {holder} none of {victim}'s priority, so {culprit} (prio {pm}) outranked {holder} and ran "
        "instead, and {victim} sat behind a thread of lower priority than its own.",
        "Give {holder} a priority above {culprit}'s: a thread that higher-priority work waits on must "
        "outrank whatever can delay it. Or turn the hand-off around: let {victim} ask for the data with "
        "MsgSend(), so {holder} serves the request at {victim}'s priority.",
    ),
    ("inversion", None): (
        "Priority inversion",
        "{victim} (prio {pv}) was waiting for {holder} (prio {ph}), and {culprit} (prio {pm}) ran instead "
        "of {holder}.",
        "Make sure whatever {victim} waits on passes its priority on to {holder}. Mutexes and message "
        "passing do this; semaphores and condition variables do not.",
    ),
    ("preemption", None): (
        "Preempted by a higher-priority thread",
        "{victim} (prio {pv}) was ready to run, but {culprit} (prio {pm}) outranks it and kept the CPU "
        "for {lost}.",
        FIX_PRIORITIES,
    ),
    ("preemption", "via_dependency"): (
        "Dependency held up by a higher-priority thread",
        "{victim} (prio {pv}) was waiting for {holder}, and {culprit} (prio {pm}), which outranks even "
        "{victim}, kept {holder} off the CPU for {lost}.",
        FIX_PRIORITIES,
    ),
    ("critical_section", None): (
        "Lock held too long",
        "{victim} waited {lost} for {holder} to release {objdesc}. {holder} was running the whole time, "
        "so priorities worked as intended: the lock was simply held for too long.",
        "Do the slow work outside the lock: copy what you need while holding it, release it, then process "
        "the copy.",
    ),
    ("slow_server", None): (
        "Slow server",
        "{victim} waited {lost} for {holder} to reply, and {holder} was busy running its own code for that "
        "time.",
        "Reply as soon as the answer is known and do the slow work afterwards, or give {victim} a dedicated "
        "server thread.",
    ),
    ("execution", None): (
        "Execution overrun",
        "{victim}'s own code ran for {lost}, which on its own exceeds its deadline.",
        "Profile the loop body, move work out of the periodic path, or split it across cycles.",
    ),
    ("cpu_contention", None): (
        "CPU contention",
        "{victim} was ready to run, but {culprit} held the CPU for {lost} even though it does not outrank "
        "{victim}.",
        "Check the runmasks (CPU affinity) of {victim} and {culprit}, and whether another core was free.",
    ),
    ("cpu_contention", "same_priority"): (
        "Same-priority thread kept the CPU",
        "{culprit} runs at {victim}'s own priority ({pv}). A ready thread cannot preempt one of equal "
        "priority, so {victim} waited {lost} until {culprit} blocked or yielded.",
        "Give {victim} a priority above {culprit}'s, or have {culprit} work in shorter bursts. If they "
        "must share a priority, SCHED_RR makes them take turns.",
    ),
    ("cpu_contention", "via_dependency"): (
        "Dependency starved of CPU",
        "{victim} was waiting for {holder}, which was ready to run, but {culprit} held the CPU for {lost}.",
        "Check the priorities and runmasks of {holder} and {culprit}.",
    ),
    ("interrupts", None): (
        "Interrupt load",
        "Interrupt handling took {lost} of the CPU while {victim} needed it.",
        "Look for an interrupt storm, shorten the handlers, or move interrupt handling to another core.",
    ),
    ("interrupts", "kernel"): (
        "Kernel and interrupt work",
        "{holder} was ready, but {culprit}, one of procnto's own threads (they deliver interrupts and "
        "timers), held the CPU for {lost}.",
        "Look for an interrupt storm or a flood of timers on that CPU (a noisy device, many short timers), "
        "and move the busy device's interrupt or {holder} to another core.",
    ),
    ("late_wakeup", None): (
        "Late wake-up",
        "{victim} was still waiting for its wake-up (a timer pulse or interrupt) {lost} after the cycle was "
        "due.",
        "Check the timer's clock period (ClockPeriod) and that nothing delays the pulse.",
    ),
    ("late_wakeup", "upstream"): (
        "Input not ready yet",
        "{victim} was waiting for {holder}, and {holder} was itself still waiting for its own timer or "
        "interrupt for {lost}. The data {victim} needs is produced later than {victim} is released.",
        "Line up the two schedules: release {holder} early enough (period and phase) that its output is "
        "ready when {victim}'s cycle starts, or release {victim} from {holder}'s output instead of its own timer.",
    ),
    ("late_wakeup", "sampling"): (
        "Picked up on the next timer tick",
        "{victim} only takes in new data when its own timer fires, so the data sat waiting {lost} for "
        "{victim}'s next tick.",
        "Release {victim} from the data itself (block on the previous stage's message or pulse) instead of "
        "its own timer, or move its timer's phase to just after the previous stage's.",
    ),
    ("late_input", None): (
        "Late input",
        "{victim} waited {lost} for a message or pulse from {holder}, and {holder} was busy running its own "
        "code for that time before it sent it.",
        "Send as soon as the data is ready and do {holder}'s other work afterwards, or split that work so "
        "the part {victim} needs comes first.",
    ),
    ("sleep", None): (
        "Waiting inside the cycle",
        "{victim} started its cycle and then chose to wait {lost} for a timer (a sleep, delay or timed "
        "receive) before it finished.",
        "Take sleeps (nanosleep, delay, usleep) out of the periodic path. To wait for hardware, block on its "
        "interrupt or pulse rather than a fixed delay; to pace work, split it across cycles.",
    ),
    ("late_wakeup", "interrupt"): (
        "Late interrupt",
        "{victim} was still waiting for its interrupt {lost} after the cycle was due.",
        "Check that the device raises the interrupt on time, and that nothing on that CPU keeps interrupts "
        "masked or locked (InterruptLock, InterruptMask) for long.",
    ),
    ("hardware", "own"): (
        "Waiting on hardware",
        "{victim} waited {lost} inside its cycle for a device to raise an interrupt.",
        "Keep waits for hardware out of the periodic path: let a separate thread talk to the device and have "
        "{victim} use the latest result. If the device is slow to answer, look at the device and its driver.",
    ),
    ("hardware", "chain"): (
        "Waiting on hardware (through {holder})",
        "{victim} was waiting for {holder}, and {holder} was waiting {lost} for its device to raise an "
        "interrupt. {victim}'s cycle includes a blocking I/O round trip.",
        "Keep blocking I/O out of the periodic path: let a lower-priority thread do the I/O with {holder} and "
        "have {victim} use the latest result, or use asynchronous requests. If the device is slow to answer, "
        "look at the device and its driver.",
    ),
    ("paging", "own"): (
        "Page faults",
        "{victim} lost {lost} to page faults: memory it touched (data, code or stack) was not mapped in yet, "
        "so QNX had to map it first.",
        "Lock and touch memory before the periodic loop starts: call mlockall(MCL_CURRENT | MCL_FUTURE) at "
        "startup, write once to every buffer the loop uses, and give the thread a large enough stack "
        "(pthread_attr_setstacksize) that you also touch up front.",
    ),
    ("paging", "chain"): (
        "Page faults (in {holder})",
        "{victim} was waiting for {holder}, which lost {lost} to page faults: memory it touched was not "
        "mapped in yet, so QNX had to map it first.",
        "In {holder}, lock and touch memory at startup: mlockall(MCL_CURRENT | MCL_FUTURE), write once to "
        "its buffers, and give its threads large enough stacks.",
    ),
    ("thread_create", "own"): (
        "Creating a thread inside the cycle",
        "{victim} waited {lost} for a new thread to be created.",
        "Create threads during initialization, not in the periodic path; reuse them (a thread pool).",
    ),
    ("thread_create", "chain"): (
        "Thread creation (in {holder})",
        "{victim} was waiting for {holder}, which waited {lost} for a new thread to be created.",
        "Have {holder} create its threads during initialization and reuse them.",
    ),
    ("network", "own"): (
        "Waiting on another node",
        "{victim} waited {lost} for a message to or from another node over Qnet.",
        "Keep network round trips out of the periodic path, or run the service {victim} needs on this node.",
    ),
    ("network", "chain"): (
        "Waiting on another node (through {holder})",
        "{victim} was waiting for {holder}, which waited {lost} for another node over Qnet.",
        "Keep network round trips out of the periodic path, or run the service on this node.",
    ),
    ("stopped", "own"): (
        "Thread stopped",
        "{victim} was stopped for {lost}, by a debugger or a SIGSTOP.",
        "Measure timing without breakpoints or a stopping debugger attached.",
    ),
    ("stopped", "chain"): (
        "Thread stopped (in {holder})",
        "{victim} was waiting for {holder}, which was stopped for {lost} by a debugger or a SIGSTOP.",
        "Measure timing without breakpoints or a stopping debugger attached.",
    ),
    ("trace_gap", None): (
        "Trace data lost",
        "The trace lost events while these cycles ran ({gapdesc}), so Culprit cannot see what delayed "
        "{victim} and does not guess.",
        "Capture again with more trace buffers: raise tracelogger's -k (kernel buffers per CPU, default 8) "
        "and -b (tracelogger's own buffers, default 64), or leave out event classes you do not need with -F.",
    ),
    ("blocked", None): (
        "Blocked",
        "{victim} was blocked for {lost}.",
        "Read the blame chain to see what it was waiting for.",
    ),
    ("unknown", None): (
        "Unexplained delay",
        "The trace has no events for {victim} covering {lost} of the cycle.",
        "Capture in wide mode with every event class enabled (tracelogger -w).",
    ),
}


def _who(model: Model, key: ThreadKey | None, eff: int | None = None) -> str:
    """``name (prio N)``, plus the priority it actually had when that differs (inheritance)."""
    if key is None:
        return "an unknown thread"
    th = model.threads.get(key)
    base = th.prio if th is not None else None
    if base is None:
        return model.short(key) + (f" (prio {eff})" if eff is not None else "")
    if eff is None or eff == base:
        return f"{model.short(key)} (prio {base})"
    how = "boosted to" if eff > base else "lowered to"
    return f"{model.short(key)} (prio {base}, {how} {eff})"


def _prio(model: Model, key: ThreadKey | None) -> str:
    th = model.threads.get(key) if key else None
    return str(th.prio) if th is not None and th.prio is not None else "?"


def _template(cause: str, mechanism: str | None) -> tuple[str, str, str]:
    return TEMPLATES.get((cause, mechanism)) or TEMPLATES.get((cause, None)) or TEMPLATES[("unknown", None)]


def chain_lines(model: Model, path: list[Node]) -> list[str]:
    """One line per hop of a blame path, indented as a tree."""
    lines = []
    parent: Node | None = None
    for depth, n in enumerate(path):
        pad = "   " * depth + ("└ " if depth else "")
        who = _who(model, n.key, n.prio)
        if parent is not None and parent.kind == "blocked" and n.key == parent.holder:
            who = f"{who}, {HOLDER_ROLE.get(parent.state, 'which woke it')},"
        if n.kind == "blocked":
            what = STATE_TEXT.get(n.state, f"in state {n.state}")
            detail = ""
            if n.obj or n.call:
                detail = " [" + ", ".join(x for x in (n.obj, n.call) if x) + "]"
            woke = f", woken by {n.waker}" if n.waker and not n.children else ""
            lines.append(f"{pad}{who} was blocked {fmt_ns(n.ns)} {what}{detail}{woke}")
        elif n.kind == "ready":
            lines.append(f"{pad}{who} was ready but not running for {fmt_ns(n.ns)}")
        elif n.kind == "ran":
            lines.append(f"{pad}{who} held the CPU for {fmt_ns(n.ns)}")
        elif n.kind == "running":
            own = " its own code" if parent is None else ""
            lines.append(f"{pad}{who} was running{own} for {fmt_ns(n.ns)}")
        elif n.kind == "irq":
            lines.append(f"{pad}interrupt handling took {fmt_ns(n.ns)}")
        else:
            lines.append(f"{pad}{who} has no events in the trace for {fmt_ns(n.ns)}")
        parent = n
    return lines


def _cpu_list(cpus: list[int]) -> str:
    """CPU 3 / CPUs 1-7 / CPUs 1, 3 and 5."""
    if len(cpus) == 1:
        return f"CPU {cpus[0]}"
    if cpus == list(range(cpus[0], cpus[-1] + 1)):
        return f"CPUs {cpus[0]}-{cpus[-1]}"
    return "CPUs " + ", ".join(map(str, cpus[:-1])) + f" and {cpus[-1]}"


def multicore_note(model: Model, path: list[Node]) -> str | None:
    """If a thread in the chain sat ready while other CPUs were idle, say so (and whether it
    only ever ran on one CPU, which points at its runmask)."""
    ready = next((n for n in reversed(path) if n.kind == "ready"), None)
    if ready is None or ready.cpu is None or ready.key is None or ready.ns < 100_000:
        return None
    span = ready.t1 - ready.t0
    idle = {c: model.idle_time(c, ready.t0, ready.t1) for c in model.cpus() if c != ready.cpu}
    free = sorted(c for c, ns in idle.items() if ns * 2 >= span)
    if not free:
        return None
    who = model.short(ready.key)
    were = "was" if len(free) == 1 else "were"
    note = (
        f"While {who} waited for CPU {ready.cpu}, {_cpu_list(free)} {were} idle for at least "
        f"{fmt_ns(min(idle[c] for c in free))} of those {fmt_ns(span)}."
    )
    used = sorted(model.cpus_used(ready.key))
    if used == [ready.cpu]:
        if model.cpus_used(ready.key, 0.0) == {ready.cpu}:
            where = f"only ever ran on CPU {ready.cpu}"
        else:
            where = f"ran on CPU {ready.cpu} for over 99% of its run time"
        note += (
            f" {who} {where} in this trace, so its runmask probably pins it there. "
            f"If it may use another core, widening its runmask (ThreadCtl() with _NTO_TCTL_RUNMASK) lets "
            f"QNX move it to an idle CPU."
        )
    else:
        note += f" {who} has run on {_cpu_list(used)}; check that its runmask includes the idle ones."
    return note


def execution_detail(model: Model, f: Finding) -> tuple[str, str] | None:
    """For an execution overrun: how the slow cycle compares with the thread's usual one.

    Returns (extra "why" text, fix) or None if there is nothing to compare with.
    """
    from collections import Counter
    from statistics import median

    th = model.threads.get(f.victim)
    cycles = [c for c in model.cycles if c.key == f.victim and c.end_ns is not None]
    if th is None or len(cycles) < 3:
        return None
    # From when each cycle actually began, so an earlier cycle that overran is not counted twice.
    own = {c.seq: th.time_in_states(c.begin_ns, c.end_ns).get("RUNNING", 0) for c in cycles}
    calls = {c.seq: Counter(th.calls_in(c.begin_ns, c.end_ns)) for c in cycles}
    w = f.worst_cycle
    if w.seq not in own or own[w.seq] != th.time_in_states(w.begin_ns, w.end_ns).get("RUNNING", 0):
        return None  # a flow instance, not one of the thread's own cycles
    med_own = median(own.values())
    med_calls = median(sum(v.values()) for v in calls.values())
    names = set().union(*calls.values())
    usual = {n: median(v.get(n, 0) for v in calls.values()) for n in names}
    extra = sorted(((calls[w.seq].get(n, 0) - usual[n], n) for n in names), reverse=True)
    extra = [(int(d), n) for d, n in extra if d >= 1][:3]

    who = model.short(f.victim)
    ratio = own[w.seq] / med_own if med_own > 0 else 0.0
    text = f"In cycle {w.seq} {who}'s own code ran {fmt_ns(own[w.seq])}"
    if ratio >= 1.5:
        text += f", {ratio:.1f} times its usual {fmt_ns(int(med_own))} per cycle"
    elif med_own > 0:
        text += f", about its usual {fmt_ns(int(med_own))} per cycle"
    if w.deadline_ns:
        text += f", against a {fmt_ns(w.deadline_ns)} deadline"
    n = sum(calls[w.seq].values())
    text += f". It made {n} kernel call{'' if n == 1 else 's'} (usually {med_calls:g})"
    if extra:
        text += "; the extra ones: " + ", ".join(f"{d} {n}" for d, n in extra)
    text += "."
    if w.deadline_ns and w.start_latency_ns * 10 > w.deadline_ns:
        text += f" It also started {fmt_ns(w.start_latency_ns)} late, because the cycle before it was still running."
    if ratio >= 2:
        fix = (
            f"{who}'s usual cycle is much shorter, so this is an occasional slow path, not a slow loop. Find "
            f"what is different in the slow cycles (input size, a rarely taken branch, the extra kernel "
            f"calls) and move that work out of the periodic path or spread it over several cycles."
        )
        if not extra:
            text += (
                " The slow cycle made no extra kernel calls, so the extra time is in its own code; if that code "
                "path is the same as usual, the CPU itself ran slower (cache misses, frequency scaling, or a "
                "virtual machine's host taking the CPU away), which the trace cannot show."
            )
    elif w.deadline_ns and med_own * 10 >= w.deadline_ns * 8:
        fix = (
            f"Every cycle of {who} takes about this long, close to or over its deadline: profile the loop "
            f"body, then move work out of the periodic path, split it across cycles, or relax the period."
        )
    else:
        fix = "Profile the loop body, then move work out of the periodic path or split it across cycles."
    return text, fix


def describe(model: Model, f: Finding) -> dict:
    """Title, chain, why and fix for a finding."""
    title, why, fix = _template(f.cause, f.mechanism)
    per_miss = f.total_lost_ns // max(1, len(f.cycles))
    objdesc = {"SEM": f"semaphore {f.obj}", "MUTEX": f"mutex {f.obj}"}.get(f.state or "", "the lock") if f.obj else "the lock"
    # In a longer chain the priority can be lost further down: explain that link,
    # with the thread waiting there in the victim's place.
    deeper = f.cause == "inversion" and f.waiter is not None and f.waiter != f.victim
    pv = _prio(model, f.victim)
    inherits = (f.state or "") not in NO_INHERIT
    if deeper:
        # The waiter at the broken link runs at the victim's priority if the first link passes
        # it on (mutex, message); otherwise at its own.
        wnode = next((n for n in (f.example.path if f.example else []) if n.key == f.waiter), None)
        wp = pv if inherits else str(wnode.prio if wnode is not None and wnode.prio is not None else _prio(model, f.waiter))
    fields = {
        "victim": model.short(f.waiter if deeper else f.victim),
        "culprit": model.short(f.culprit) if f.culprit else "another thread",
        "holder": model.short(f.holder) if f.holder else "the thread it waited for",
        "pv": wp if deeper else pv,
        "pm": _prio(model, f.culprit),
        "ph": _prio(model, f.holder),
        "lost": fmt_ns(per_miss),
        "obj": f.obj or "",
        "objdesc": objdesc,
        "gapdesc": _gap_desc(model, f),
    }
    why = why.format(**fields)
    if deeper:
        w = fields["victim"]
        if inherits and _prio(model, f.waiter) != str(wp):
            why = why.replace(f"{w} (prio {wp})", f"{w} (boosted to prio {wp})", 1)
        link = LINK_NOUN.get(f.state or "", "a wait")
        if inherits:
            ok = ", which passes its priority on,"
        else:
            ok = f"; {w} (prio {wp}) still outranked {fields['culprit']},"
        why = (
            f"{model.short(f.victim)} (prio {pv}) was waiting for {w} through {link}{ok} so the priority "
            f"was lost further down the chain. " + why
        )
    if f.ready is not None and f.holder is not None and f.ready != f.holder:
        why += (
            f" {fields['holder']} was itself waiting for {model.short(f.ready)}, and {fields['culprit']} "
            f"kept {model.short(f.ready)} off the CPU."
        )
    fix = fix.format(**fields)
    if f.cause == "execution":
        detail = execution_detail(model, f)
        if detail is not None:
            why, fix = detail
    notes = [multicore_note(model, f.example.path) if f.example else None]
    if f.gap_cycles:
        n = f.gap_cycles
        notes.append(
            f"{n} of these {len(f.cycles)} cycles overlap lost trace data ({_gap_desc(model, f, all_cycles=True)}); "
            f"for {'it' if n == 1 else 'them'} this verdict may be incomplete."
        )
    return {
        "title": title.format(**fields),
        "chain": chain_lines(model, f.example.path) if f.example else [],
        "why": why,
        "fix": fix,
        "note": " ".join(n for n in notes if n) or None,
    }


def _gap_desc(model: Model, f: Finding, all_cycles: bool = False) -> str:
    """'3 buffers lost on CPU 0' for the worst cycle (or all of the finding's cycles)."""
    cycles = f.cycles if all_cycles else [f.worst_cycle]
    gaps = {id(g): g for c in cycles if c.end_ns is not None for g in model.gaps_in(c.release_ns, c.end_ns)}
    if not gaps:
        return "no lost buffers"
    n = sum(g.buffers for g in gaps.values())
    cpus = sorted({g.cpu for g in gaps.values()})
    return f"{n} buffer{'s' if n != 1 else ''} lost on {_cpu_list(cpus)}"


def finding_to_dict(model: Model, f: Finding) -> dict:
    d = describe(model, f)
    worst = f.worst_cycle
    return {
        "title": d["title"],
        "cause": f.cause,
        "mechanism": f.mechanism,
        "victim": model.label(f.victim),
        "culprit": model.label(f.culprit) if f.culprit else None,
        "holder": model.label(f.holder) if f.holder else None,
        "waiter": model.label(f.waiter) if f.waiter else None,
        "ready": model.label(f.ready) if f.ready else None,
        "wait_state": f.state,
        "object": f.obj,
        "kernel_call": f.call,
        "misses": len(f.cycles),
        "lost_ns_per_miss": f.total_lost_ns // max(1, len(f.cycles)),
        "worst_cycle": {"seq": worst.seq, "release_ns": worst.release_ns, "response_ns": worst.response_ns,
                        "deadline_ns": worst.deadline_ns},
        "cycles": [c.seq for c in f.cycles],
        "chain": d["chain"],
        "why": d["why"],
        "fix": d["fix"],
        "note": d["note"],
    }


def report_to_dict(model: Model, reports: list[ThreadReport], flows: list | None = None) -> dict:
    from .fmt import percentile

    out = {
        "trace": {
            "source": model.trace.source,
            "events": len(model.trace.events),
            "cpus": model.trace.ncpu,
            "duration_ns": model.trace.duration_ns,
            "cycles_per_sec": model.trace.cycles_per_sec,
            "lost_buffers": [
                {"cpu": g.cpu, "start_ns": g.start, "end_ns": g.end, "buffers": g.buffers} for g in model.gaps
            ],
        },
        "threads": [],
    }
    for r in reports:
        resp = [c.response_ns for c in r.cycles if c.response_ns is not None]
        out["threads"].append(
            {
                "thread": model.label(r.key),
                "cycles": len(r.cycles),
                "missed": len(r.missed),
                "deadline_ns": r.cycles[0].deadline_ns if r.cycles else None,
                "response_ns": {"p50": percentile(resp, 50), "p99": percentile(resp, 99), "max": max(resp, default=None)},
                "findings": [finding_to_dict(model, f) for f in r.findings],
                "worst_cycle": None
                if r.worst is None
                else {
                    "seq": r.worst.seq,
                    "response_ns": r.worst.response_ns,
                    "tree": [n.to_dict(model) for n in r.worst_tree],
                },
            }
        )
    out["flows"] = []
    for fr in flows or []:
        r = fr.report
        lat = [c.response_ns for c in r.cycles if c.response_ns is not None]
        out["flows"].append(
            {
                "flow": fr.name,
                "from": [model.label(k) for k in fr.begin_keys],
                "to": model.label(r.key),
                "instances": len(r.cycles),
                "missed": len(r.missed),
                "deadline_ns": r.cycles[0].deadline_ns if r.cycles else None,
                "latency_ns": {"p50": percentile(lat, 50), "p99": percentile(lat, 99), "max": max(lat, default=None)},
                "findings": [finding_to_dict(model, f) for f in r.findings],
            }
        )
    return out


def tree_lines(model: Model, nodes: list[Node], window_ns: int, depth: int = 0) -> list[str]:
    """The blame tree for one cycle, hiding nodes under 0.5% of the window."""
    lines = []
    hidden = 0
    for n in nodes:
        if n.ns * 200 < window_ns:
            hidden += 1
            continue
        pad = "  " * depth
        label = {"ran": "ran", "irq": "irq", "unseen": "no events"}.get(n.kind, n.kind)
        extra = ""
        if n.kind == "blocked":
            extra = f" {n.state}" + (f" {n.obj}" if n.obj else "") + (f" ({n.call})" if n.call else "")
            if n.holder:
                extra += f" -> {model.short(n.holder)}"
            elif n.waker:
                extra += f" <- {n.waker}"
        who = "interrupts" if n.kind == "irq" else _who(model, n.key, n.prio)
        lines.append(f"{fmt_ns(n.ns):>10}  {pad}{label:<8} {who}{extra}")
        lines.extend(tree_lines(model, n.children, window_ns, depth + 1))
    if hidden and depth == 0:
        lines.append(f"{'':>10}  ({hidden} smaller span(s) hidden)")
    return lines
