"""A tiny single-CPU, QNX-like scheduler that writes traceprinter text.

It runs scripted threads under SCHED_FIFO priorities, with the mechanisms
armctl uses:
- timer pulses
- semaphores (no priority inheritance)
- mutexes with priority inheritance
- MsgSend / MsgReceive / MsgReply, where the server takes its client's
  priority unless the channel is fixed-priority

It logs the kernel events a real system would, through TraceBuilder. The tests
use it to check the blame engine on every armctl --bug mode before real QNX
traces exist.

Simplifications:
- one CPU
- no transitive priority inheritance
- a server returns to its own priority when it replies
- busy-waits ("burn") end at a wall-clock time, like armctl's burn_us()
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterator

from tracebuilder import MONO0, TraceBuilder

PID = 100
INF = float("inf")


@dataclass(eq=False)
class Sem:
    addr: int
    count: int = 1
    waiters: list = field(default_factory=list)


@dataclass(eq=False)
class Mutex:
    addr: int
    owner: "SimThread | None" = None
    waiters: list = field(default_factory=list)


@dataclass(eq=False)
class Chan:
    chid: int
    fixed: bool = False
    queue: list = field(default_factory=list)  # clients SEND-blocked on this channel


@dataclass(eq=False)
class SimThread:
    tid: int
    name: str
    prio: int
    make_program: Callable[["SimThread"], Iterator[tuple]] | None = None
    period_us: int = 0
    phase_us: int = 0
    deadline_us: int = 0
    pid: int = PID
    # Runtime state.
    program: Iterator[tuple] | None = None
    eff: int = 0
    state: str = "READY"
    burn_end: float | None = None
    pulses: int = 0
    seq: int = 0
    rseq: int = 0
    wait: object = None
    serving: "SimThread | None" = None
    serving_chan: Chan | None = None
    boosts: dict = field(default_factory=dict)
    next_fire: float = INF


class Sim:
    def __init__(self, end_us: int):
        self.b = TraceBuilder()
        self.end = end_us
        self.now = 0
        self.threads: list[SimThread] = []
        self.idle = SimThread(tid=1, name="idle", prio=0, pid=1)
        self.ready: list[SimThread] = []
        self.current: SimThread | None = None
        self.counter = 0
        self.objects: dict[str, object] = {}
        self._next_addr = 0x8040

    # -------------------------------------------------------------- setup

    def _new_addr(self) -> int:
        a = self._next_addr
        self._next_addr += 0x10
        return a

    def sem(self, name: str, count: int = 1) -> None:
        self.objects[name] = Sem(self._new_addr(), count)

    def mutex(self, name: str) -> None:
        self.objects[name] = Mutex(self._new_addr())

    def chan(self, name: str, fixed: bool = False) -> None:
        self.objects[name] = Chan(len(self.objects) + 1, fixed)

    def add(self, th: SimThread) -> SimThread:
        self.threads.append(th)
        return th

    # -------------------------------------------------------------- scheduling

    def _emit(self, th: SimThread, state: str) -> None:
        th.state = state
        self.b.th(self.now, state, th.pid, th.tid)

    def _make_ready(self, th: SimThread, head: bool = False) -> None:
        self._emit(th, "READY")
        if th is self.idle:
            return
        self.counter += 1
        th.rseq = -self.counter if head else self.counter  # preempted threads go first
        self.ready.append(th)

    def _best(self) -> SimThread | None:
        return max(self.ready, key=lambda t: (t.eff, -t.rseq)) if self.ready else None

    def _run(self, th: SimThread) -> None:
        if th is not self.idle:
            self.ready.remove(th)
        self.current = th
        self._emit(th, "RUNNING")

    def _dispatch(self) -> None:
        best = self._best()
        self._run(best if best is not None else self.idle)

    def _preempt_check(self) -> None:
        cur, best = self.current, self._best()
        if best is not None and (cur is self.idle or best.eff > cur.eff):
            self._make_ready(cur, head=True)
            self._run(best)

    def _block(self, th: SimThread, state: str, wait: object) -> None:
        th.wait = wait
        self._emit(th, state)
        self.current = None
        self._dispatch()

    def _recompute(self, th: SimThread) -> None:
        base = th.prio
        if th.serving is not None and not th.serving_chan.fixed:
            base = th.serving.eff  # QNX: the server runs at its client's priority
        th.eff = max([base, *th.boosts.values()])

    def _fire_timers(self) -> None:
        due = [t for t in self.threads if t.next_fire <= self.now]
        if not due:
            return
        self.b.irq_enter(self.now)
        for t in due:
            t.next_fire += t.period_us
            if t.state == "RECEIVE" and t.wait == "pulse":
                t.wait = None
                t.eff = t.prio  # the pulse carries the thread's own priority
                self._make_ready(t)
            else:
                t.pulses += 1
        self.b.irq_exit(self.now)
        self._preempt_check()

    # -------------------------------------------------------------- operations

    def _addr(self, obj) -> str:
        return f"0x{obj.addr:08x}"

    def _op_burn(self, th, us):
        th.burn_end = self.now + us

    def _op_reg(self, th):
        self.b.user(
            self.now,
            f"culprit:reg pid={th.pid} tid={th.tid} name={th.name} prio={th.prio} policy=fifo "
            f"period_us={th.period_us} deadline_us={th.deadline_us}",
        )

    def _op_cb(self, th):
        release = th.phase_us + th.seq * th.period_us
        self.b.user(
            self.now,
            f"culprit:cb pid={th.pid} tid={th.tid} seq={th.seq} "
            f"release_ns={MONO0 + release * 1000} now_ns={MONO0 + self.now * 1000}",
        )

    def _op_ce(self, th):
        self.b.user(self.now, f"culprit:ce pid={th.pid} tid={th.tid} seq={th.seq} now_ns={MONO0 + self.now * 1000}")
        th.seq += 1

    def _op_wait_pulse(self, th):
        self.b.kcall(self.now, "MSG_RECEIVEV", 14, chid=f"0x{0x100 + th.tid:08x}")
        if th.pulses:
            th.pulses -= 1
            return
        self._block(th, "RECEIVE", "pulse")

    def _op_sem_wait(self, th, name):
        s = self.objects[name]
        self.b.kcall(self.now, "SYNC_SEM_WAIT", 108, sync_p=self._addr(s), try_op=0)
        if s.count > 0:
            s.count -= 1
            return
        s.waiters.append(th)
        self._block(th, "SEM", s)

    def _op_sem_post(self, th, name):
        s = self.objects[name]
        self.b.kcall(self.now, "SYNC_SEM_POST", 107, sync_p=self._addr(s))
        if s.waiters:
            w = max(s.waiters, key=lambda t: t.eff)
            s.waiters.remove(w)
            w.wait = None
            self._make_ready(w)
            self._preempt_check()
        else:
            s.count += 1

    def _op_lock(self, th, name):
        m = self.objects[name]
        owner = f"0x{m.owner.tid if m.owner else 0:08x}"
        self.b.kcall(self.now, "SYNC_MUTEX_LOCK", 82, sync_p=self._addr(m), count=0, owner=owner)
        if m.owner is None:
            m.owner = th
            return
        m.waiters.append(th)
        m.owner.boosts[m] = max(w.eff for w in m.waiters)  # priority inheritance
        self._recompute(m.owner)
        self._block(th, "MUTEX", m)

    def _op_unlock(self, th, name):
        m = self.objects[name]
        self.b.kcall(self.now, "SYNC_MUTEX_UNLOCK", 83, sync_p=self._addr(m), count=0, owner=f"0x{th.tid:08x}")
        th.boosts.pop(m, None)
        self._recompute(th)
        if not m.waiters:
            m.owner = None
            return
        w = max(m.waiters, key=lambda t: t.eff)
        m.waiters.remove(w)
        m.owner = w
        if m.waiters:
            w.boosts[m] = max(x.eff for x in m.waiters)
            self._recompute(w)
        w.wait = None
        self._make_ready(w)
        self._preempt_check()

    def _op_send(self, th, name):
        c = self.objects[name]
        self.b.kcall(self.now, "MSG_SENDV", 11, coid=f"0x{c.chid:08x}", msg='""')
        srv = next((t for t in self.threads if t.state == "RECEIVE" and t.wait is c), None)
        if srv is None:
            c.queue.append(th)
            self._block(th, "SEND", c)
            return
        srv.wait = None
        srv.serving, srv.serving_chan = th, c
        self._recompute(srv)
        self._make_ready(srv)
        self._block(th, "REPLY", c)

    def _op_receive(self, th, name):
        c = self.objects[name]
        self.b.kcall(self.now, "MSG_RECEIVEV", 14, chid=f"0x{c.chid:08x}")
        if not c.queue:
            self._block(th, "RECEIVE", c)
            return
        client = max(c.queue, key=lambda t: t.eff)
        c.queue.remove(client)
        client.wait = c
        self._emit(client, "REPLY")  # SEND -> REPLY
        th.serving, th.serving_chan = client, c
        self._recompute(th)

    def _op_reply(self, th):
        client = th.serving
        self.b.kcall(self.now, "MSG_REPLYV", 15, rcvid=f"0x{client.tid:08x}", status="0x00000000")
        th.serving = th.serving_chan = None
        self._recompute(th)
        client.wait = None
        self._make_ready(client)
        self._preempt_check()

    # -------------------------------------------------------------- main loop

    def _advance(self, th: SimThread) -> None:
        """Run th's program until it needs CPU time, blocks or is preempted."""
        while self.current is th:
            if th.burn_end is not None:
                if self.now < th.burn_end:
                    return
                th.burn_end = None
            op = next(th.program)
            getattr(self, "_op_" + op[0])(th, *op[1:])

    def run(self) -> str:
        self.b.proc(0, 1, "proc/boot/procnto-smp-instr", ppid=0)
        self.b.proc(0, PID, "/tmp/armctl")
        self.current = self.idle
        self._emit(self.idle, "RUNNING")
        for th in self.threads:
            th.program = th.make_program(th)
            th.next_fire = th.phase_us if th.period_us else INF
            th.eff = th.prio
            self._make_ready(th)
        self._preempt_check()
        while True:
            cur = self.current
            if cur is not self.idle:
                self._advance(cur)
                if self.current is not cur:
                    continue
            t_timer = min((t.next_fire for t in self.threads), default=INF)
            t_done = cur.burn_end if cur is not self.idle and cur.burn_end is not None else INF
            t = min(t_timer, t_done)
            if t >= self.end:
                break
            self.now = max(self.now, t)
            if t_timer <= self.now:
                self._fire_timers()
        return self.b.text()


def armctl(bug: str = "none", end_us: int = 200_000, telem_hold_us: int = 1_500, plan_burst_us: int = 10_000) -> str:
    """Simulate target/demo/armctl.c for one --bug mode and return the trace text."""
    sim = Sim(end_us)
    if bug == "sem":
        sim.sem("state", 1)
        lock, unlock = ("sem_wait", "state"), ("sem_post", "state")
    else:
        sim.mutex("state")
        lock, unlock = ("lock", "state"), ("unlock", "state")
    sim.chan("sensor", fixed=(bug == "fixedprio"))

    def sensor(th):
        yield ("reg",)
        while True:
            yield ("receive", "sensor")
            yield ("burn", 80)
            yield ("reply",)

    def control(th):
        yield ("reg",)
        while True:
            yield ("wait_pulse",)
            yield ("cb",)
            yield ("send", "sensor")
            yield lock
            yield unlock
            yield ("burn", 300)
            yield ("ce",)

    def telemetry(th):
        yield ("reg",)
        while True:
            yield ("wait_pulse",)
            yield lock
            yield ("burn", telem_hold_us)
            yield unlock

    def planner(th):
        yield ("reg",)
        while True:
            yield ("wait_pulse",)
            yield ("burn", plan_burst_us)

    sim.add(SimThread(1, "sensor", 12, sensor))
    sim.add(SimThread(2, "telemetry", 10, telemetry, period_us=20_000))
    sim.add(SimThread(3, "planner", 45 if bug == "prio" else 25, planner, period_us=40_000, phase_us=1_000))
    sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000))
    return sim.run()
