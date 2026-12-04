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

from .blame import Finding, Node, ThreadReport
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
}

# What the holder is to the waiter, by the waiter's state.
HOLDER_ROLE = {
    "SEM": "which posts it",
    "MUTEX": "which holds it",
    "CONDVAR": "which signals it",
    "REPLY": "the server",
    "SEND": "the server",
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
    ("late_wakeup", None): (
        "Late wake-up",
        "{victim} was still waiting for its wake-up (a timer pulse or message) {lost} after the cycle was "
        "due.",
        "Check the timer's clock period (ClockPeriod) and that nothing delays the pulse.",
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


def _who(model: Model, key: ThreadKey | None) -> str:
    if key is None:
        return "an unknown thread"
    th = model.threads.get(key)
    prio = f" (prio {th.prio})" if th is not None and th.prio is not None else ""
    return model.short(key) + prio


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
        who = _who(model, n.key)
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
            lines.append(f"{pad}no events for {who} for {fmt_ns(n.ns)}")
        parent = n
    return lines


def describe(model: Model, f: Finding) -> dict:
    """Title, chain, why and fix for a finding."""
    title, why, fix = _template(f.cause, f.mechanism)
    per_miss = f.total_lost_ns // max(1, len(f.cycles))
    objdesc = {"SEM": f"semaphore {f.obj}", "MUTEX": f"mutex {f.obj}"}.get(f.state or "", "the lock") if f.obj else "the lock"
    fields = {
        "victim": model.short(f.victim),
        "culprit": model.short(f.culprit) if f.culprit else "another thread",
        "holder": model.short(f.holder) if f.holder else "the thread it waited for",
        "pv": _prio(model, f.victim),
        "pm": _prio(model, f.culprit),
        "ph": _prio(model, f.holder),
        "lost": fmt_ns(per_miss),
        "obj": f.obj or "",
        "objdesc": objdesc,
    }
    return {
        "title": title,
        "chain": chain_lines(model, f.example.path) if f.example else [],
        "why": why.format(**fields),
        "fix": fix.format(**fields),
    }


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
    }


def report_to_dict(model: Model, reports: list[ThreadReport]) -> dict:
    from .fmt import percentile

    out = {
        "trace": {
            "source": model.trace.source,
            "events": len(model.trace.events),
            "cpus": model.trace.ncpu,
            "duration_ns": model.trace.duration_ns,
            "cycles_per_sec": model.trace.cycles_per_sec,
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
        who = "interrupts" if n.kind == "irq" else _who(model, n.key)
        lines.append(f"{fmt_ns(n.ns):>10}  {pad}{label:<8} {who}{extra}")
        lines.extend(tree_lines(model, n.children, window_ns, depth + 1))
    if hidden and depth == 0:
        lines.append(f"{'':>10}  ({hidden} smaller span(s) hidden)")
    return lines
