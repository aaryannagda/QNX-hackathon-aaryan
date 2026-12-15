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
    pi: bool = True  # PTHREAD_PRIO_INHERIT (the QNX default); False = PTHREAD_PRIO_NONE


@dataclass(eq=False)
class CondVar:
    addr: int
    pending: int = 0  # signals with no waiter yet (kept, to keep scenarios simple)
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
    timer: bool = True  # False: released by another thread's pulse, not by its own timer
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
    wake_at: float = INF  # end of a nanosleep
    events: int = 0  # pulses from other threads not yet received
    ids: list = field(default_factory=list)  # flow ids carried by those pulses, oldest first
    cur_id: int | None = None  # the flow id this thread is working on
    fseq: int = 0  # flows begun by this thread


class Sim:
    def __init__(self, end_us: int, ncpu: int = 1, lose: tuple[float, float] | None = None):
        # Every thread runs on CPU 0; CPUs 1..ncpu-1 only run their idle threads, as if the
        # app's threads were pinned to CPU 0 by their runmask. ``lose`` drops the trace
        # events in that window (us), as a buffer overflow would.
        self.ncpu = ncpu
        self.b = TraceBuilder(ncpu=ncpu, lose=lose)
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

    def mutex(self, name: str, pi: bool = True) -> None:
        self.objects[name] = Mutex(self._new_addr(), pi=pi)

    def condvar(self, name: str) -> None:
        self.objects[name] = CondVar(self._new_addr())

    def chan(self, name: str, fixed: bool = False) -> None:
        self.objects[name] = Chan(len(self.objects) + 1, fixed)

    def add(self, th: SimThread) -> SimThread:
        self.threads.append(th)
        return th

    # -------------------------------------------------------------- scheduling

    def _emit(self, th: SimThread, state: str) -> None:
        th.state = state
        self.b.th(self.now, state, th.pid, th.tid, prio=th.eff)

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
        old, th.eff = th.eff, max([base, *th.boosts.values()])
        if th.eff != old and th.state in ("READY", "RUNNING"):
            # QNX 8.0 logs a boost (or its end) as a fresh THREADY/THRUNNING event.
            self._emit(th, th.state)

    def _fire_timers(self) -> None:
        due = [t for t in self.threads if t.next_fire <= self.now]
        sleepers = [t for t in self.threads if t.wake_at <= self.now]
        if not due and not sleepers:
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
        for t in sleepers:
            t.wake_at = INF
            t.wait = None
            self._make_ready(t)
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

    def _op_wait_event(self, th):
        """MsgReceive() for a pulse another thread sends (event-driven loop)."""
        self.b.kcall(self.now, "MSG_RECEIVEPULSEV", 14, chid=f"0x{0x200 + th.tid:08x}")
        if th.events:
            th.events -= 1
            th.cur_id = th.ids.pop(0) if th.ids else None
            return
        self._block(th, "RECEIVE", "event")

    def _op_pulse(self, th, target_name):
        """MsgSendPulse() to another thread's channel; the pulse value carries th's flow id."""
        t = next(x for x in self.threads if x.name == target_name)
        self.b.kcall(self.now, "MSG_SEND_PULSE", 21, coid=f"0x{0x200 + t.tid:08x}", priority=th.eff, code=1)
        if t.state == "RECEIVE" and t.wait == "event":
            t.wait = None
            t.cur_id = th.cur_id
            self._make_ready(t)
            self._preempt_check()
        else:
            t.events += 1
            t.ids.append(th.cur_id)

    def _op_flow_begin(self, th, name, deadline_us):
        """culprit_flow_begin() with the current timer release as the flow's origin."""
        k = th.fseq
        origin = th.phase_us + k * th.period_us
        self.b.user(
            self.now,
            f"culprit:fb pid={th.pid} tid={th.tid} flow={name} id={k} origin_ns={MONO0 + origin * 1000} "
            f"now_ns={MONO0 + self.now * 1000} deadline_us={deadline_us}",
            code=104,
        )
        th.cur_id, th.fseq = k, k + 1

    def _op_flow_end(self, th, name):
        if th.cur_id is None:
            return
        self.b.user(
            self.now,
            f"culprit:fe pid={th.pid} tid={th.tid} flow={name} id={th.cur_id} now_ns={MONO0 + self.now * 1000}",
            code=105,
        )

    def _op_latest_id(self, th, source_name):
        """Pick up the newest sample another thread produced (shared memory, no message)."""
        src = next(x for x in self.threads if x.name == source_name)
        th.cur_id = src.fseq - 1 if src.fseq else None

    def _op_sleep(self, th, us):
        self.b.kcall(self.now, "TIMER_TIMEOUT", 75, flags="0x00000001")
        th.wake_at = self.now + us
        self._block(th, "NANOSLEEP", "sleep")

    def _op_intr_wait(self, th, us):
        """InterruptWait(): the device raises its interrupt after ``us``."""
        if us <= 0:
            return
        self.b.kcall(self.now, "INTERRUPT_WAIT", 57, flags="0x00000000")
        th.wake_at = self.now + us
        self._block(th, "INTR", "device")

    def _op_cond_wait(self, th, name):
        cv = self.objects[name]
        self.b.kcall(self.now, "SYNC_CONDVAR_WAIT", 82, sync_p=self._addr(cv))
        if cv.pending:
            cv.pending -= 1
            return
        cv.waiters.append(th)
        self._block(th, "CONDVAR", cv)

    def _op_cond_signal(self, th, name):
        cv = self.objects[name]
        self.b.kcall(self.now, "SYNC_CONDVAR_SIGNAL", 84, sync_p=self._addr(cv))
        if not cv.waiters:
            cv.pending += 1
            return
        w = max(cv.waiters, key=lambda t: t.eff)
        cv.waiters.remove(w)
        w.wait = None
        self._make_ready(w)
        self._preempt_check()

    def _op_block(self, th, state, us):
        """Block in any state (WAITTHREAD, NET_REPLY, STOPPED, ...) for ``us``."""
        if us <= 0:
            return
        th.wake_at = self.now + us
        self._block(th, state, state.lower())

    def _op_intr_wait_until(self, th, t_us):
        """InterruptWait() for a device interrupt due at absolute time ``t_us``."""
        if t_us > self.now:
            self._op_intr_wait(th, t_us - self.now)

    def _op_syscalls(self, th, n, name):
        """``n`` quick kernel calls that do not block."""
        for _ in range(n):
            self.b.kcall(self.now, name, 64, addr="0x00000000")

    def _op_fault(self, th, us):
        """A page fault that takes ``us`` to resolve."""
        if us <= 0:
            return
        th.wake_at = self.now + us
        self._block(th, "WAITPAGE", "page")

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
        if m.pi:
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
        if m.waiters and m.pi:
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
        for cpu in range(1, self.ncpu):
            self.b.th(0, "RUNNING", 1, cpu + 1, cpu=cpu, prio=0)
        for th in self.threads:
            th.program = th.make_program(th)
            th.next_fire = th.phase_us if th.period_us and th.timer else INF
            th.eff = th.prio
            self._make_ready(th)
        self._preempt_check()
        while True:
            cur = self.current
            if cur is not self.idle:
                self._advance(cur)
                if self.current is not cur:
                    continue
            t_timer = min((min(t.next_fire, t.wake_at) for t in self.threads), default=INF)
            t_done = cur.burn_end if cur is not self.idle and cur.burn_end is not None else INF
            t = min(t_timer, t_done)
            if t >= self.end:
                break
            self.now = max(self.now, t)
            if t_timer <= self.now:
                self._fire_timers()
        return self.b.text()


def armctl(
    bug: str = "none",
    end_us: int = 200_000,
    telem_hold_us: int = 1_500,
    plan_burst_us: int = 10_000,
    ncpu: int = 1,
    lose: tuple[float, float] | None = None,
    after: Callable[[TraceBuilder], None] | None = None,
) -> str:
    """Simulate target/demo/armctl.c for one --bug mode and return the trace text.

    ``after`` can append hand-written events once the simulation has ended.
    """
    sim = Sim(end_us, ncpu, lose)
    if bug == "sem":
        sim.sem("state", 1)
        lock, unlock = ("sem_wait", "state"), ("sem_post", "state")
    else:
        sim.mutex("state", pi=(bug != "nopi"))  # "nopi": a mutex set to PTHREAD_PRIO_NONE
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
    text = sim.run()
    if after is not None:
        after(sim.b)
        text = sim.b.text()
    return text


def _planner(th):
    yield ("reg",)
    while True:
        yield ("wait_pulse",)
        yield ("burn", 10_000)


def event(kind: str, end_us: int = 200_000) -> str:
    """Event-driven loops: control (40) is released by a pulse from producer, not by a timer.

    kind="inversion": producer (10) is preempted by planner (25) before it can send.
    kind="slow_producer": producer (30) sometimes runs 6 ms before it sends.
    kind="not_ready": producer (30) is released 5.5 ms after control's cycle is due.
    kind="sleep": control is timer-driven but sleeps 5.2 ms inside every cycle.
    """
    sim = Sim(end_us)

    def control(th):
        yield ("reg",)
        while True:
            yield ("wait_event",) if kind != "sleep" else ("wait_pulse",)
            yield ("cb",)
            if kind == "sleep":
                yield ("sleep", 5_200)
            yield ("burn", 300)
            yield ("ce",)

    def producer(th):
        yield ("reg",)
        n = 0
        while True:
            yield ("wait_pulse",)
            yield ("burn", 6_000 if kind == "slow_producer" and n % 8 == 7 else 100)
            yield ("pulse", "control")
            n += 1

    if kind == "inversion":
        sim.add(SimThread(1, "producer", 10, producer, period_us=5_000))
        sim.add(SimThread(3, "planner", 25, _planner, period_us=40_000, phase_us=1_000))
    elif kind in ("slow_producer", "not_ready"):
        phase = 5_500 if kind == "not_ready" else 0
        sim.add(SimThread(1, "producer", 30, producer, period_us=5_000, phase_us=phase))
    elif kind != "sleep":
        raise ValueError(kind)
    timer = kind == "sleep"
    sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000, timer=timer))
    return sim.run()


def system(kind: str, end_us: int = 200_000) -> str:
    """Waits on the system rather than on another application thread; every 8th cycle is slow.

    kind="driver": control (40) sends to a driver (20) that waits for its device's interrupt.
    kind="own_intr": control waits for a device interrupt itself, mid-cycle.
    kind="paging": control takes a 5.5 ms page fault mid-cycle.
    kind="paging_chain": the driver takes the page fault while control waits for its reply.
    kind="thread_create" / "qnet" / "stopped": control waits 5.5 ms mid-cycle in WAITTHREAD,
        NET_REPLY or STOPPED.
    """
    sim = Sim(end_us)
    slow = lambda n, us: us if n % 8 == 7 else 0  # noqa: E731
    state = {"thread_create": "WAITTHREAD", "qnet": "NET_REPLY", "stopped": "STOPPED"}.get(kind)

    def control(th):
        yield ("reg",)
        n = 0
        while True:
            yield ("wait_pulse",)
            yield ("cb",)
            if kind in ("driver", "paging_chain"):
                yield ("send", "dev")
            elif kind == "own_intr":
                yield ("intr_wait", 200 + slow(n, 6_000))
            elif kind == "paging":
                yield ("fault", slow(n, 5_500))
            elif state is not None:
                yield ("block", state, slow(n, 5_500))
            yield ("burn", 300)
            yield ("ce",)
            n += 1

    def driver(th):
        yield ("reg",)
        n = 0
        while True:
            yield ("receive", "dev")
            if kind == "driver":
                yield ("intr_wait", 200 + slow(n, 6_000))
            else:
                yield ("fault", slow(n, 5_500))
                yield ("burn", 100)
            yield ("reply",)
            n += 1

    if kind in ("driver", "paging_chain"):
        sim.chan("dev")
        sim.add(SimThread(1, "driver", 20, driver))
    elif kind not in ("own_intr", "paging") and state is None:
        raise ValueError(kind)
    sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000))
    return sim.run()


def misc(kind: str, end_us: int = 200_000) -> str:
    """The remaining causes, one scenario each.

    kind="condvar": control (40) waits on a condition variable that logger (10) signals;
        planner (25) preempts logger.
    kind="slow_server": control sends to server (12, inherits 40), which usually takes 80 us
        but every 8th request computes 6 ms before replying.
    kind="contention": hog runs 6 ms at control's own priority (40, FIFO), so control cannot
        preempt it.
    kind="late_irq": control is released by a device interrupt (InterruptWait) every 5 ms;
        every 8th interrupt comes 6 ms late.
    """
    sim = Sim(end_us)

    def control(th):
        yield ("reg",)
        while True:
            if kind == "late_irq":
                yield ("intr_wait_until", th.seq * 5_000 + (6_000 if th.seq % 8 == 7 else 0))
            else:
                yield ("wait_pulse",)
            yield ("cb",)
            if kind == "condvar":
                yield ("cond_wait", "c")
            elif kind == "slow_server":
                yield ("send", "srv")
            yield ("burn", 300)
            yield ("ce",)

    def logger(th):
        yield ("reg",)
        while True:
            yield ("wait_pulse",)
            yield ("burn", 50)
            yield ("cond_signal", "c")

    def server(th):
        yield ("reg",)
        n = 0
        while True:
            yield ("receive", "srv")
            yield ("burn", 6_000 if n % 8 == 7 else 80)
            yield ("reply",)
            n += 1

    def hog(th):
        yield ("reg",)
        while True:
            yield ("wait_pulse",)
            yield ("burn", 6_000)

    if kind == "condvar":
        sim.condvar("c")
        sim.add(SimThread(1, "logger", 10, logger, period_us=5_000, phase_us=500))
        sim.add(SimThread(3, "planner", 25, _planner, period_us=40_000, phase_us=1_000))
    elif kind == "slow_server":
        sim.chan("srv")
        sim.add(SimThread(1, "server", 12, server))
    elif kind == "contention":
        sim.add(SimThread(1, "hog", 40, hog, period_us=40_000, phase_us=4_000))
    elif kind != "late_irq":
        raise ValueError(kind)
    sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000, timer=kind != "late_irq"))
    return sim.run()


def overrun(kind: str, end_us: int = 200_000) -> str:
    """control's own code is too slow.

    kind="slow_path": usually 300 us, but every 8th cycle runs 5.6 ms and makes 20 extra
        MEM_MAP calls (an occasional slow branch).
    kind="slow_loop": every cycle runs 5.2 ms.
    kind="quiet_slow_path": like slow_path, but with no extra kernel calls.
    kind="moderate": usually 3 ms, every 8th cycle 5.6 ms (under twice the usual).
    """
    sim = Sim(end_us)
    usual = {"slow_path": 300, "quiet_slow_path": 300, "slow_loop": 5_200, "moderate": 3_000}[kind]

    def control(th):
        yield ("reg",)
        n = 0
        while True:
            yield ("wait_pulse",)
            yield ("cb",)
            if kind != "slow_loop" and n % 8 == 7:
                if kind == "slow_path":
                    yield ("syscalls", 20, "MEM_MAP")
                yield ("burn", 5_600)
            else:
                yield ("burn", usual)
            yield ("ce",)
            n += 1

    sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000))
    return sim.run()


def pipeline(kind: str, end_us: int = 200_000) -> str:
    """An end-to-end flow "sample": sampler takes a sample every 5 ms; control acts on it.
    The flow's deadline is 5 ms from the sample's release.

    kind="inversion": sampler (10) -> filter (30) -> control (40), each stage releasing the
        next with a pulse. planner (25) preempts the sampler; the filter still outranks it.
    kind="sampling": sampler (30) writes shared memory; control (40) runs on its own timer
        4.8 ms later and picks up the newest sample, so every sample waits for control's tick.
    """
    sim = Sim(end_us)

    def sampler(th):
        yield ("reg",)
        while True:
            yield ("wait_pulse",)
            yield ("burn", 80)
            yield ("flow_begin", "sample", 5_000)
            if kind == "inversion":
                yield ("pulse", "filter")

    def filt(th):
        yield ("reg",)
        while True:
            yield ("wait_event",)
            yield ("burn", 200)
            yield ("pulse", "control")

    def control(th):
        yield ("reg",)
        while True:
            if kind == "inversion":
                yield ("wait_event",)
            else:
                yield ("wait_pulse",)
                yield ("latest_id", "sampler")
            yield ("cb",)
            yield ("burn", 300)
            yield ("flow_end", "sample")
            yield ("ce",)

    if kind == "inversion":
        sim.add(SimThread(1, "sampler", 10, sampler, period_us=5_000))
        sim.add(SimThread(2, "filter", 30, filt))
        sim.add(SimThread(3, "planner", 25, _planner, period_us=40_000, phase_us=1_000))
        sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000, timer=False))
    elif kind == "sampling":
        sim.add(SimThread(1, "sampler", 30, sampler, period_us=5_000))
        sim.add(SimThread(4, "control", 40, control, period_us=5_000, phase_us=4_800, deadline_us=5_000))
    else:
        raise ValueError(kind)
    return sim.run()


def chain(kind: str, end_us: int = 200_000) -> str:
    """Two-link blame chains, where the priority is lost at one link and kept at the other.

    kind="sem_then_mutex": control (40) waits on a semaphore that logger (10) posts;
        logger waits for a mutex held by flusher (8), which inherits logger's 10 and
        is then preempted by planner (25). The semaphore is where control's priority
        is lost; the mutex link works.
    kind="mutex_then_fixed": control (40) waits for a mutex held by client (10);
        client is waiting for a reply from server (12) on a fixed-priority channel.
        The mutex passes 40 on to client, but the server stays at 12 and planner (25)
        preempts it. The fixed-priority channel is where the priority is lost.
    """
    sim = Sim(end_us)
    sim.mutex("m")
    if kind == "sem_then_mutex":
        sim.sem("s", 0)

        def flusher(th):
            yield ("reg",)
            while True:
                yield ("wait_pulse",)
                yield ("lock", "m")
                yield ("burn", 1_500)
                yield ("unlock", "m")

        def logger(th):
            yield ("reg",)
            while True:
                yield ("wait_pulse",)
                yield ("lock", "m")
                yield ("burn", 50)
                yield ("unlock", "m")
                yield ("sem_post", "s")

        def control(th):
            yield ("reg",)
            while True:
                yield ("wait_pulse",)
                yield ("cb",)
                yield ("sem_wait", "s")
                yield ("burn", 300)
                yield ("ce",)

        sim.add(SimThread(1, "flusher", 8, flusher, period_us=20_000))
        sim.add(SimThread(2, "logger", 10, logger, period_us=5_000, phase_us=500))
    elif kind == "mutex_then_fixed":
        sim.chan("srv", fixed=True)

        def server(th):
            yield ("reg",)
            while True:
                yield ("receive", "srv")
                yield ("burn", 2_000)
                yield ("reply",)

        def client(th):
            yield ("reg",)
            while True:
                yield ("wait_pulse",)
                yield ("lock", "m")
                yield ("send", "srv")
                yield ("unlock", "m")

        def control(th):
            yield ("reg",)
            while True:
                yield ("wait_pulse",)
                yield ("cb",)
                yield ("lock", "m")
                yield ("unlock", "m")
                yield ("burn", 300)
                yield ("ce",)

        sim.add(SimThread(1, "server", 12, server))
        sim.add(SimThread(2, "client", 10, client, period_us=20_000, phase_us=500))
    else:
        raise ValueError(kind)
    sim.add(SimThread(3, "planner", 25, _planner, period_us=40_000, phase_us=1_000))
    sim.add(SimThread(4, "control", 40, control, period_us=5_000, deadline_us=5_000))
    return sim.run()
